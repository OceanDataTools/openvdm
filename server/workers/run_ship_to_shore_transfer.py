#!/usr/bin/env python3
"""Gearman worker that transfers cruise data from the Shipboard Data Warehouse to a Shoreside Data Warehouse.

Registers the ``runShipToShoreTransfer`` Gearman task.  The shoreside
destination (SSDW) is the special required cruise data transfer named
``"SSDW"`` in the OpenVDM database.  Supported destination types are rsync
server, SSH (via rclone), and generic rclone remote.

Key responsibilities:

- Test the shoreside destination before transferring.
- Apply per-file include/exclude filters in parallel batches.
- Report real-time transfer progress to the Gearman job.
- Restart automatically every hour (via ``stopJob`` submitted by the
  :py:mod:`scheduler` worker).
"""

import argparse
import fnmatch
import json
import logging
import os
import sys
import signal
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from os.path import dirname, realpath
from random import randint
import python3_gearman

sys.path.append(dirname(dirname(dirname(realpath(__file__)))))
from server.lib.file_utils import is_ascii, is_default_ignore, output_json_data_to_file, set_owner_group_permissions, temporary_directory, write_list_file, start_orphan_cleanup
from server.lib import transfer_utils
from server.lib.terms import fetch_terms
from server.lib.transfer_utils import TransferCommandError, redact_payload
from server.lib.transfer_lock import CDT, acquire_transfer_lock, release_transfer_lock
from server.lib.transfer_jobs import IN_PROGRESS_REASON
from server.lib.connection_utils import build_rclone_command, build_rclone_options, build_rsync_command, build_rsync_options, check_darwin, normalize_transfer_config, rclone_concurrency, sshpass_command, test_cdt_destination, test_cdt_rclone_destination
from server.lib.openvdm import OpenVDM
from server.lib.placeholders import fill_placeholders


# Gearman task names this worker registers.
TASK_NAMES = {
    'RUN_SHIP_TO_SHORE_TRANSFER': 'runShipToShoreTransfer'
}

def process_batch(batch: list, filters: dict) -> list:
    """Filter a batch of file paths against ship-to-shore transfer criteria.

    Each file is evaluated for default-ignore status, ASCII filename
    requirement, and priority-ordered include/exclude filter patterns.

    Args:
        batch: List of absolute file paths to evaluate.
        filters: Ordered dict mapping priority keys to lists of glob patterns.
            Files are matched against patterns in priority order; the first
            match determines the action.

    Returns:
        List of ``(action, filepath, priority)`` tuples where *action* is
        ``"include"`` or ``"exclude"``.  Symlinks, default-ignored files, and
        unmatched files are omitted.
    """

    def _process_filepath(filepath, filters):
        """
        Process a file path to determine if it should be included or excluded from
        the data transfer
        """

        try:
            if os.path.islink(filepath):
                return None

            if is_default_ignore(filepath):
                return None

            if not is_ascii(filepath):
                return ("exclude", filepath)

            for priority, patterns in filters.items():
                for pattern in patterns:
                    if fnmatch.fnmatch(filepath, pattern):
                        return ("include", filepath, priority)

        except FileNotFoundError:
            return None

    results = []

    for filepath in batch:
        result = _process_filepath(filepath, filters)
        if result:
            results.append(result)

    return results


class OVDMGearmanWorker(python3_gearman.GearmanWorker):
    """Gearman worker for ship-to-shore data transfers.

    Attributes:
        stop: Flag set to ``True`` to halt after the current job.
        ovdm: OpenVDM API client.
        cruise_id: Current cruise identifier.
        system_status: Cached system status string.
        cruise_data_transfer: Configuration dict for the SSDW transfer.
        shipboard_data_warehouse_config: Warehouse configuration snapshot.
        cruise_dir: Absolute path to the cruise data directory.
    """

    def __init__(self):
        self.stop = False
        self.ovdm = OpenVDM()
        self.cruise_id = None
        self.lowerings = None
        self.system_status = None
        self.transfer_start_date = None
        self.cruise_data_transfer = None
        self.shipboard_data_warehouse_config = None
        self.transfer_lock = None

        self.cruise_dir = None

        super().__init__(host_list=[self.ovdm.get_gearman_server()])


    def build_filelist(self, batch_size=10, max_workers=16):
        """Build the list of files selected by the enabled ship-to-shore transfers.

        Args:
            batch_size: Number of files per classification batch.
            max_workers: Number of parallel classification workers.

        Returns:
            dict: ``{'verdict': True, 'files': {'include', 'exclude', 'new',
            'updated'}}``, or ``{'verdict': False, 'reason': ...}``.
        """

        def _keyword_replace_and_split(raw_filter):
            """Fill in the placeholders and split the comma-separated filters.

            ``{cruiseID}`` and the OpenVDM file names the required transfers
            use (#679); ``{loweringID}`` is filled in for each lowering later.
            """

            def _expand_placeholders(template: str, context: dict) -> str:
                for key, value in context.items():
                    template = template.replace(key, value)
                return template


            warehouse = self.shipboard_data_warehouse_config
            context = {
                '{cruiseID}': self.cruise_id,
                '{cruise_config_fn}': warehouse['cruiseConfigFn'],
                '{md5_summary_fn}': warehouse['md5SummaryFn'],
                '{md5_summary_md5_fn}': warehouse['md5SummaryMd5Fn'],
            }

            return [flt.strip() for flt in _expand_placeholders(raw_filter, context).split(',')
                    if flt.strip()]

        transfers = (
            self.ovdm.get_required_ship_to_shore_transfers()
            + self.ovdm.get_ship_to_shore_transfers()
        )

        return_files = {'include': [], 'new': [], 'updated': [], 'exclude': []}

        proc_filters = {'1':[],'2':[],'3':[],'4':[],'5':[]}
        for priority in map(str, range(1, 6)):
            for t in transfers:
                t = normalize_transfer_config(t)

                #filters transfers
                if str(t['priority']) != priority or t['enable'] != 1:
                    continue

                # replace {cruiseID}
                raw_filters = _keyword_replace_and_split(t.get('includeFilter', ''))

                base_path = self.cruise_dir
                rare_filters = []

                #if transfer is from a cst
                if t['collectionSystem'] != 0:
                    cs = self.ovdm.get_collection_system_transfer(t['collectionSystem'])
                    if int(cs.get('cruiseOrLowering', 0)) == 1:
                        base_path = f"{base_path}/{self.shipboard_data_warehouse_config['loweringDataBaseDir']}/{{loweringID}}"
                    # {cruiseID} and {loweringDataBaseDir} filled in, {loweringID} for each lowering below (#635)
                    path_prefix = os.path.join(base_path, fill_placeholders(
                        cs['destDir'], self.cruise_id, self.shipboard_data_warehouse_config['loweringDataBaseDir']).strip('/')).rstrip('/')
                    rare_filters.extend([f"{path_prefix}/{f}" for f in raw_filters])

                #if transfer is from an ed
                if t['extraDirectory'] != 0:
                    ed = self.ovdm.get_extra_directory(t['extraDirectory'])
                    if int(ed.get('cruiseOrLowering', 0)) == 1:
                        base_path = f"{base_path}/{self.shipboard_data_warehouse_config['loweringDataBaseDir']}/{{loweringID}}"
                    # {cruiseID} and {loweringDataBaseDir} filled in, {loweringID} for each lowering below (#635)
                    path_prefix = os.path.join(base_path, fill_placeholders(
                        ed['destDir'], self.cruise_id, self.shipboard_data_warehouse_config['loweringDataBaseDir']).strip('/')).rstrip('/')
                    rare_filters.extend([f"{path_prefix}/{f}" for f in raw_filters])

                #if neither
                if t['collectionSystem'] == 0 and t['extraDirectory'] == 0:
                    path_prefix = base_path
                    rare_filters.extend([f"{path_prefix}/{f}" for f in raw_filters])

                for flt in rare_filters:
                    if "{loweringID}" in flt:
                        proc_filters[priority].extend(
                            flt.replace("{loweringID}", lid) for lid in self.lowerings
                        )
                    else:
                        proc_filters[priority].append(flt)

        logging.debug("build_filelist, proc_filters: %s", json.dumps(proc_filters, indent=2))

        filepaths = []
        for root, _, filenames in os.walk(self.cruise_dir):
            for filename in filenames:
                filepaths.append(os.path.join(root, filename))

        # Batch and process
        total_files = len(filepaths)
        batches = [filepaths[i:i + batch_size] for i in range(0, total_files, batch_size)]

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = [executor.submit(process_batch, batch, proc_filters)
                       for batch in batches]
            for future in as_completed(futures):
                result = future.result()
                if result:
                    for item in result:
                        if item[0] == 'include':
                            return_files['include'].append((item[1], int(item[2])))
                        elif item[0] == 'exclude':
                            return_files['exclude'].append(item[1])



        return_files['include'].sort(key=lambda x: x[1])
        return_files['include'] = [filepath for filepath, _ in return_files['include']]

        base_len = len(self.cruise_dir.rstrip(os.sep)) + 1
        return_files['include'] = [f[base_len:] for f in return_files['include']]
        return_files['exclude'] = [f[base_len:] for f in return_files['exclude']]

        logging.debug("build_filelist, return_files, %s", json.dumps(return_files, indent=2))
        return {'verdict': True, 'files': return_files}


    def build_logfile_dirpath(self):
        """Return the transfer log directory, creating it if needed.

        Returns:
            str: The directory from ``OpenVDM.get_transfer_log_dir()``.
        """

        log_dir = self.ovdm.get_transfer_log_dir()
        os.makedirs(log_dir, exist_ok=True)
        return log_dir


    def test_destination(self):
        """Run the connection tests for the transfer's destination.

        Uses ``test_cdt_rclone_destination()`` for rclone destinations (a
        ``remote:path`` ``destDir``) and ``test_cdt_destination()`` otherwise.

        Returns:
            list[dict]: Test parts with ``partName``/``result``/``reason``
            keys.
        """
        if ':' in self.cruise_data_transfer['destDir']:
            return test_cdt_rclone_destination(self.cruise_data_transfer)

        return test_cdt_destination(self.cruise_data_transfer)


    def run_transfer_command(self, current_job, command, file_count, idle_timeout=0):
        """Run an rsync or rclone transfer command and collect the files it transferred.

        Uses :func:`server.lib.transfer_utils.run_transfer_command`, reporting
        progress to the Gearman job and honouring ``self.stop``.

        Args:
            current_job: The Gearman job, for progress updates.
            command: The rsync or rclone command as an argument list.
            file_count: Number of files expected; with ``0`` the command isn't
                run.
            idle_timeout: Seconds rsync may receive nothing before the copy is
                ended and fails; 0 for none (#711).

        Returns:
            tuple[list, list, list]: ``(new_files, updated_files, deleted_files)``.

        Raises:
            TransferCommandError: If the command exits with an error (#230).
        """

        def _progress(percent):
            self.send_job_status(current_job, int(90 * percent/100) + 5, 100)

        result = transfer_utils.run_transfer_command(command, file_count, _progress, lambda: self.stop,
                                                     idle_timeout)
        return result['new'], result['updated'], result['deleted']


    def transfer_to_destination(self, current_job):
        """Copy the selected files to the ship-to-shore destination.

        Args:
            current_job: The Gearman job, for progress updates.

        Returns:
            dict: ``{'verdict': True, 'files': ...}`` with the transferred
            files, or ``{'verdict': False, 'reason': ...}``.
        """

        cdt_cfg = self.cruise_data_transfer
        is_darwin = False

        with temporary_directory() as tmpdir:

            include_file = os.path.join(tmpdir, 'rsyncFileList.txt')

            results = self.build_filelist()

            if not results['verdict']:
                return {'verdict': False, 'reason': results.get('reason', 'Unknown')}

            files = results['files']

            if not write_list_file([f'{self.cruise_id}/{filepath}' for filepath in files['include']], include_file):
                return {'verdict': False, 'reason': 'Failed to write include file'}


            use_sshpass = False
            io_timeout = 0    # rclone has its own timeouts (#711)
            if ':' in self.cruise_data_transfer['destDir']:

                # Only rclone remotes are copied with rclone here (#465)
                copy_sync, flags = build_rclone_options(
                    cdt_cfg, mode='real', concurrency=rclone_concurrency(self.ovdm.config, 'remote'))

                cmd = build_rclone_command(copy_sync, flags, None, self.shipboard_data_warehouse_config['shipboardDataWarehouseBaseDir'], self.cruise_data_transfer['destDir'], include_file)

            else:
                is_darwin = check_darwin(cdt_cfg)
                dest_dir = f"{cdt_cfg['sshUser']}@{cdt_cfg['sshServer']}:{cdt_cfg['destDir']}"

                # A copy that stalls fails instead of holding the transfer (#711)
                io_timeout = transfer_utils.rsync_timeouts(self.ovdm.config)['ioTimeout']
                flags = build_rsync_options(cdt_cfg, mode='real', is_darwin=is_darwin,
                                            io_timeout=io_timeout)
                extra_args = ['-e', transfer_utils.ssh_command(io_timeout)]
                cmd = build_rsync_command(flags, extra_args, self.shipboard_data_warehouse_config['shipboardDataWarehouseBaseDir'].rstrip('/') + '/', dest_dir.rstrip('/') + '/', include_file)

                use_sshpass = True

            try:
                # The SSH password goes to sshpass in a file, not on the command line (#426)
                with sshpass_command(cmd, cdt_cfg) if use_sshpass else nullcontext(cmd) as cmd:
                    files['new'], files['updated'], files['deleted'] = self.run_transfer_command(
                        current_job, cmd, len(files['include']), io_timeout)
            except TransferCommandError as exc:
                # Don't report a failed transfer as successful (#230)
                return {'verdict': False, 'reason': f"Transfer failed: {exc}"}
            return {'verdict': True, 'files': files}


    def on_job_execute(self, current_job):
        """Run a job for this worker's task, then release the transfer's lock.

        Args:
            current_job: The Gearman job.

        Returns:
            str: The job result from :meth:`_run_job`, or :meth:`on_job_exception`'s
            if it raises.
        """
        try:
            return self._run_job(current_job)
        except Exception:
            # An error outside the task handler, e.g. the OpenVDM API failing
            # while the job is set up or its status is set, fails the job
            # instead of ending the worker (#661)
            return self.on_job_exception(current_job, sys.exc_info())
        finally:
            release_transfer_lock(self.transfer_lock)
            self.transfer_lock = None


    def _run_job(self, current_job):
        """Set up and run a job for this worker's task.

        The job only runs if it can take the transfer's lock: another job
        holding it is running the transfer, so this one is ignored (#478).

        Reads the job's JSON payload (``cruiseDataTransfer``, ``cruiseID``,
        ``systemStatus``, ``bandwidthLimitStatus``; any it omits default to the
        current cruise/lowering settings), loads what the task needs from the
        OpenVDM API, then runs the task handler.

        Args:
            current_job: The Gearman job.

        Returns:
            str: The job result: the task handler's JSON result, or an early
            failure result (e.g. if the payload can't be parsed).
        """

        self.stop = False

        try:
            payload_obj = json.loads(current_job.data)
            logging.debug("Payload: %s", redact_payload(payload_obj, indent=2))

            self.cruise_data_transfer = self.ovdm.get_required_cruise_data_transfer_by_name("SSDW")

            if not self.cruise_data_transfer:
                self.cruise_data_transfer = {
                    'name': "UNKNOWN"
                }

                terms = fetch_terms(self.ovdm)
                return self._fail_job(current_job, f"Located {terms.cruise} Data Transfer Data",
                                      f"Could not find configuration data for {terms.cruise_lower} data transfer")

            self.cruise_data_transfer.update(payload_obj.get('cruiseDataTransfer', {}))

            logging.debug('bandwidthLimitStatus: %s', payload_obj.get('bandwidthLimitStatus', self.ovdm.get_ship_to_shore_bw_limit_status()))
            if not payload_obj.get('bandwidthLimitStatus', self.ovdm.get_ship_to_shore_bw_limit_status()):
                self.cruise_data_transfer['bandwidthLimit'] = 0

        except Exception:
            logging.exception("Failed to retrieve cruise data transfer config")
            terms = fetch_terms(self.ovdm)
            return self._fail_job(current_job, f"Located {terms.cruise} Data Transfer Data",
                                  f"Could not retrieve data for {terms.cruise_lower} data transfer from OpenVDM API")

        # Set logging format with cruise transfer name
        logging.getLogger().handlers[0].setFormatter(logging.Formatter(
            f"%(asctime)-15s %(levelname)s - {self.cruise_data_transfer['name']}: %(message)s"
        ))

        # verify the transfer is NOT already in-progress: the job running it
        # holds its lock, whatever the transfer's status says (#478)
        try:
            self.transfer_lock = acquire_transfer_lock(CDT, self.cruise_data_transfer['cruiseDataTransferID'])
        except OSError as exc:
            logging.exception("Unable to lock the transfer")
            return self._fail_job(current_job, "Lock transfer", f"Unable to lock the transfer: {exc}")

        if self.transfer_lock is None:
            logging.info("Transfer already in-progress for %s", self.cruise_data_transfer['name'])
            return self._ignore_job(current_job, "Transfer In-Progress", IN_PROGRESS_REASON)

        start_time = time.gmtime()
        self.transfer_start_date = time.strftime("%Y%m%dT%H%M%SZ", start_time)

        logging.info("Job Started: %s", current_job.handle)

        self.system_status = payload_obj.get('systemStatus', self.ovdm.get_system_status())

        if self.system_status == "Off" or self.cruise_data_transfer['enable'] == 0:
            logging.info("Transfer disabled for %s", self.cruise_data_transfer['name'])
            return self._ignore_job(current_job, "Transfer Enabled", "Transfer is disabled")

        self.cruise_id = payload_obj.get('cruiseID', self.ovdm.get_cruise_id())
        self.lowerings = self.ovdm.get_lowerings()
        self.shipboard_data_warehouse_config = self.ovdm.get_shipboard_data_warehouse_config()

        self.cruise_dir = os.path.join(self.shipboard_data_warehouse_config['shipboardDataWarehouseBaseDir'], self.cruise_id)

        return super().on_job_execute(current_job)


    def on_job_exception(self, current_job, exc_info):
        """Handle an exception raised while running the job.

        Sets the cruise data transfer's status to error and sends it back to
        Gearman as a failed job part.

        Args:
            current_job: The Gearman job.
            exc_info: ``(type, value, traceback)`` of the exception.

        Returns:
            The base ``GearmanWorker`` exception result.
        """

        logging.error("Job Failed: %s", current_job.handle)

        exc_type, exc_value, exc_tb = exc_info
        # Report the frame that raised, not the outermost one (python3_gearman's worker.py)
        frame = traceback.extract_tb(exc_tb)[-1] if exc_tb else None
        fname = os.path.split(frame.filename)[1] if frame else "unknown"
        lineno = frame.lineno if frame else "?"
        logging.error("%s in %s line %s", exc_type, fname, lineno)

        exc_name = exc_type.__name__ if exc_type else "UnknownError"
        exc_msg = str(exc_value) if exc_value else ""
        location = f"{fname}, line {lineno}"
        reason = f"{exc_name}: {exc_msg} ({location})" if exc_msg else f"{exc_name} ({location})"

        self.send_job_data(current_job, json.dumps(
            [{"partName": "Worker crashed", "result": "Fail", "reason": reason}]
        ))

        cdt_id = self.cruise_data_transfer.get('cruiseDataTransferID')

        if cdt_id:
            try:
                self.ovdm.set_error_cruise_data_transfer(cdt_id, f'Worker crashed: {reason}')
            except Exception:
                # The API may be what failed (#661)
                logging.exception("Unable to set the transfer's status")

        return super().on_job_exception(current_job, exc_info)


    def on_job_complete(self, current_job, job_result):
        """Record the job's outcome, then report completion to Gearman.

        The outcome is the last entry in the result's ``parts``: ``Fail`` sets
        the cruise data transfer's status to error, with that part's reason;
        ``Ignore`` leaves the status unchanged; anything else sets it to idle.

        Args:
            current_job: The Gearman job.
            job_result: The task handler's JSON result.

        Returns:
            The base ``GearmanWorker`` completion result.
        """

        results = json.loads(job_result)
        parts = results.get('parts', [])
        final_part = parts[-1] if parts else {}
        final_verdict = final_part.get("result", None)
        cdt_id = self.cruise_data_transfer.get('cruiseDataTransferID')

        logging.debug("Job Results: %s", json.dumps(results, indent=2))
        logging.info("Job Completed: %s", current_job.handle)

        if not cdt_id or not final_verdict or final_verdict == "Ignore":
            return super().send_job_complete(current_job, job_result)

        if final_verdict == "Fail":
            reason = final_part.get('reason', "undefined")
            self.ovdm.set_error_cruise_data_transfer(cdt_id, reason)
            return super().send_job_complete(current_job, job_result)

        # Always set idle at the end if not failed
        self.ovdm.set_idle_cruise_data_transfer(cdt_id)

        return super().send_job_complete(current_job, job_result)


    def shutdown(self, *args, **kwargs):
        """Mark the ship-to-shore transfer idle, ask the running job to stop, and shut down.

        Args:
            *args: Passed to ``GearmanWorker.shutdown()``.
            **kwargs: Passed to ``GearmanWorker.shutdown()``.

        Returns:
            The result of ``GearmanWorker.shutdown()``.
        """
        logging.info("Shutdown requested: signaling current job to stop...")
        # Before its first job the worker has no transfer to mark idle (#526)
        cdt_id = (self.cruise_data_transfer or {}).get('cruiseDataTransferID')
        if cdt_id:
            self.ovdm.set_idle_cruise_data_transfer(cdt_id)
        # run_transfer_command() polls this to stop the copy
        self.stop = True
        return super().shutdown(*args, **kwargs)


    def stop_task(self):
        """
        Function to stop the current job
        """

        self.stop = True
        logging.warning("Stopping current task...")


    def quit_worker(self):
        """
        Function to quit the worker
        """

        self.stop = True
        logging.warning("Quitting worker...")
        self.shutdown()


    # --- Helper Methods ---
    def _fail_job(self, current_job, part_name, reason):
        """
        Shortcut for completing the current job as failed
        """

        return self.on_job_complete(current_job, json.dumps({
            'parts': [{"partName": part_name, "result": "Fail", "reason": reason}],
            'files': {'new': [], 'updated': [], 'exclude': []}
        }))


    def _ignore_job(self, current_job, part_name, reason):
        """
        Shortcut for completing the current job as ignored
        """

        return self.on_job_complete(current_job, json.dumps({
            'parts': [{"partName": part_name, "result": "Ignore", "reason": reason}],
            'files': {'new': [], 'updated': [], 'exclude': []}
        }))


def task_run_ship_to_shore_transfer(worker, current_job): # pylint: disable=too-many-statements
    """Gearman task: run the ship-to-shore transfer.

    Checks the transfer isn't already running and is enabled, tests the
    destination, copies the files selected by the ship-to-shore transfers, and
    writes the transfer and exclude logs.

    Args:
        worker: The worker, set up by ``on_job_execute()``.
        current_job: The Gearman job.

    Returns:
        str: JSON job results: ``parts`` (each with ``partName``, ``result``
        and, on failure, ``reason``) and ``files`` (the transferred files).
    """

    time.sleep(randint(0,2))

    cdt_cfg = worker.cruise_data_transfer

    job_results = {
        'parts': [
            {"partName": "Transfer In-Progress", "result": "Pass"},
            {"partName": "Transfer Enabled", "result": "Pass"}
        ],
        'files':{}
    }

    logging.debug("Setting transfer status to 'Running'")
    worker.send_job_status(current_job, 1, 100)
    worker.ovdm.set_running_cruise_data_transfer(cdt_cfg['cruiseDataTransferID'], os.getpid(), current_job.handle)

    logging.info("Testing configuration")
    worker.send_job_status(current_job, 2, 100)

    results = worker.test_destination()

    if results[-1]['result'] == "Fail": # Final Verdict
        logging.warning("Connection test failed, quitting job")
        job_results['parts'].append({"partName": "Connection test", "result": "Fail", "reason": results[-1]['reason']})
        return json.dumps(job_results)

    job_results['parts'].append({"partName": "Destination test", "result": "Pass"})

    logging.info("Transferring files")
    worker.send_job_status(current_job, 4, 10)

    results = worker.transfer_to_destination(current_job)

    if not results['verdict']:
        logging.error("Transfer of remote files failed: %s", results['reason'])
        job_results['parts'].append({"partName": "Transfer files", "result": "Fail", "reason": results['reason']})
        return json.dumps(job_results)

    job_results['files'] = results['files']
    job_results['parts'].append({"partName": "Transfer files", "result": "Pass"})

    if len(job_results['files']['new']) > 0:
        logging.debug("%s file(s) added", len(job_results['files']['new']))
    if len(job_results['files']['updated']) > 0:
        logging.debug("%s file(s) updated", len(job_results['files']['updated']))
    if len(job_results['files']['exclude']) > 0:
        logging.debug("%s file(s) intentionally skipped", len(job_results['files']['exclude']))
    if job_results['files'].get('deleted') and len(job_results['files']['deleted']) > 0:
        logging.debug("%s file(s) deleted", len(job_results['files']['deleted']))

    if job_results['files']['new'] or job_results['files']['updated']:
        logging.info("Writing transfer logfile")
        worker.send_job_status(current_job, 96, 100)

        logfile_filename = f"{worker.cruise_id}_{cdt_cfg['name']}_{worker.transfer_start_date}.log"
        _cruise_prefix = f'{worker.cruise_id}/'
        logfile_contents = {
            'files': {
                'new': [file.removeprefix(_cruise_prefix) for file in job_results['files']['new']],
                'updated': [file.removeprefix(_cruise_prefix) for file in job_results['files']['updated']]
            }
        }

        results = output_json_data_to_file(os.path.join(worker.build_logfile_dirpath(), logfile_filename), logfile_contents['files'])

        if not results['verdict']:
            logging.error("Error writing transfer logfile: %s", logfile_filename)
            job_results['parts'].append({"partName": "Write transfer logfile", "result": "Fail", "reason": results['reason']})
            return json.dumps(job_results)

        results = set_owner_group_permissions(worker.shipboard_data_warehouse_config['shipboardDataWarehouseUsername'], os.path.join(worker.build_logfile_dirpath(), logfile_filename))

        if not results['verdict']:
            job_results['parts'].append({"partName": "Set OpenVDM config file ownership/permissions", "result": "Fail", "reason": results['reason']})
            return json.dumps(job_results)

        job_results['parts'].append({"partName": "Write transfer logfile", "result": "Pass"})

    logging.info("Writing exclude logfile")
    worker.send_job_status(current_job, 98, 100)

    logfile_filename = f"{worker.cruise_id}_{cdt_cfg['name']}_Exclude.log"
    logfile_contents = {
        'files': {
            'exclude': job_results['files']['exclude']
        }
    }
    results = output_json_data_to_file(os.path.join(worker.build_logfile_dirpath(), logfile_filename), logfile_contents['files'])

    if not results['verdict']:
        logging.error("Error writing transfer logfile: %s", results['reason'])
        job_results['parts'].append({"partName": "Write exclude logfile", "result": "Fail", "reason": results['reason']})
        return json.dumps(job_results)

    results = set_owner_group_permissions(worker.shipboard_data_warehouse_config['shipboardDataWarehouseUsername'], os.path.join(worker.build_logfile_dirpath(), logfile_filename))

    if not results['verdict']:
        logging.error("Error setting ownership/permissions for transfer logfile: %s", logfile_filename)
        job_results['parts'].append({"partName": "Set transfer logfile ownership/permissions", "result": "Fail", "reason": results['reason']})
        return json.dumps(job_results)

    job_results['parts'].append({"partName": "Write exclude logfile", "result": "Pass"})

    worker.send_job_status(current_job, 10, 10)
    return json.dumps(job_results)


# -------------------------------------------------------------------------------------
# Required python code for running the script as a stand-alone utility
# -------------------------------------------------------------------------------------
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description='Handle ship-to-shore transfer related tasks')
    parser.add_argument('-v', '--verbosity', dest='verbosity',
                        default=0, action='count',
                        help='Increase output verbosity')

    parsed_args = parser.parse_args()

    ############################
    # Set up logging before we do any other argument parsing (so that we
    # can log problems with argument parsing).

    LOGGING_FORMAT = '%(asctime)-15s %(levelname)s - %(message)s'
    logging.basicConfig(format=LOGGING_FORMAT)

    LOG_LEVELS = {0: logging.WARNING, 1: logging.INFO, 2: logging.DEBUG}
    parsed_args.verbosity = min(parsed_args.verbosity, max(LOG_LEVELS))
    logging.getLogger().setLevel(LOG_LEVELS[parsed_args.verbosity])

    new_worker = OVDMGearmanWorker()
    new_worker.set_client_id(__file__)

    def sigquit_handler(_signo, _stack_frame):
        """Handle SIGQUIT: stop the current task; the worker keeps running.

        Args:
            _signo: Signal number (unused).
            _stack_frame: Current stack frame (unused).
        """

        logging.warning("QUIT Signal Received")
        new_worker.stop_task()

    def sigint_handler(_signo, _stack_frame):
        """Handle SIGINT: stop the current task and shut down the worker.

        Args:
            _signo: Signal number (unused).
            _stack_frame: Current stack frame (unused).
        """

        logging.warning("INT Signal Received")
        new_worker.quit_worker()

    signal.signal(signal.SIGQUIT, sigquit_handler)
    signal.signal(signal.SIGINT, sigint_handler)

    logging.info("Registering worker tasks...")

    logging.info("\tTask: %s", TASK_NAMES['RUN_SHIP_TO_SHORE_TRANSFER'])
    new_worker.register_task(TASK_NAMES['RUN_SHIP_TO_SHORE_TRANSFER'], task_run_ship_to_shore_transfer)

    # Mounts and directories of a killed predecessor (#490)
    start_orphan_cleanup()

    logging.info("Waiting for jobs...")
    new_worker.work()
