#!/usr/bin/env python3
"""Gearman worker that transfers data from collection systems to the Shipboard Data Warehouse.

Registers the ``runCollectionSystemTransfer`` Gearman task.  Supports five
transfer types (local directory, rsync server, SMB share, SSH server, rclone)
as determined by the collection system transfer configuration stored in the
OpenVDM database.

Key responsibilities:

- Mount SMB shares and unmount them on completion.
- Apply per-transfer include/exclude filename filters and date-range filters.
- Handle wildcard source directories.
- Submit a ``updateDataDashboard`` job after a successful transfer.
- Log transferred file counts and sizes.
"""

import argparse
import calendar
import fnmatch
import glob as glob_module
import json
import logging
import os
import sys
import re
import signal
import subprocess
import time
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from os.path import dirname, realpath
from random import randint
from typing import Optional
import python3_gearman

sys.path.append(dirname(dirname(dirname(realpath(__file__)))))
from server.lib import transfer_utils
from server.lib.terms import fetch_terms
from server.lib.transfer_utils import TransferCommandError, redact_payload
from server.lib.transfer_lock import CST, acquire_transfer_lock, release_transfer_lock
from server.lib.transfer_jobs import IN_PROGRESS_REASON
from server.lib.file_utils import write_list_file, is_ascii, is_default_ignore, is_default_ignore_dir, transfer_exclude_patterns, delete_from_dest, output_json_data_to_file, set_owner_group_permissions, temporary_directory, start_orphan_cleanup
from server.lib.connection_utils import FTP_REMOTE, build_rsync_command, build_rsync_options, check_darwin, detect_smb_version, ftp_mount_base, get_transfer_type, has_wildcard, list_ftp_source, mount_path, mount_smb_share, prepare_ftp_config, prepare_ftp_mount, rsync_listing_dirs, smb_server_failure, sshpass_command, test_cst_source
from server.lib.openvdm import OpenVDM

# Gearman task names this worker registers.
TASK_NAMES = {
    'RUN_COLLECTION_SYSTEM_TRANSFER': 'runCollectionSystemTransfer'
}

def build_filters(cst_cfg: dict, cruise_id: str, lowering_id: str | None) -> dict:
    """Return a transfer's include, exclude and ignore filters, with their placeholders filled in.

    ``{cruiseID}`` and ``{loweringID}`` become the IDs (``{loweringID}``
    stays as written without a lowering); the date placeholders become
    patterns for their digits (``{YYYY}`` is ``20[0-9][0-9]``, and so on).
    The File Naming Guide (``www/app/Helpers/FileNamingGuide.php``) explains
    the filters this way, and a test checks it against this function (#451).

    Args:
        cst_cfg: The collection system transfer, with ``includeFilter``,
            ``excludeFilter`` and ``ignoreFilter`` (comma-separated patterns).
        cruise_id: The cruise.
        lowering_id: The lowering, or ``None``.

    Returns:
        dict: ``include_filters``, ``exclude_filters`` and ``ignore_filters``,
        each a list of patterns.
    """

    context = {
        '{cruiseID}': cruise_id,
        '{loweringID}': lowering_id or '{loweringID}',
        '{YYYY}': '20[0-9][0-9]',
        '{YY}': '[0-9][0-9]',
        '{mm}': '[0-1][0-9]',
        '{DD}': '[0-3][0-9]',
        '{HH}': '[0-2][0-9]',
        '{MM}': '[0-5][0-9]',
        '{SS}': '[0-5][0-9]',
    }

    filters = {}
    for key in ['includeFilter', 'excludeFilter', 'ignoreFilter']:
        expanded = cst_cfg.get(key, '')
        for placeholder, value in context.items():
            expanded = expanded.replace(placeholder, value)
        filters[key.replace('Filter', '_filters')] = expanded.split(',') if expanded else []

    return filters


def classify_file(filepath: str, size: int, mod_time: float, filters: dict,
                  data_start_time: float, data_end_time: float):
    """Decide whether a listed file is transferred, reported as excluded or ignored.

    Applies the default-ignore patterns, the date-range bounds (modification
    time), the ASCII filename requirement and the transfer's ignore, include
    and exclude filters.

    Args:
        filepath: Path of the file (matched against the filters).
        size: File size in bytes.
        mod_time: Modification time as a Unix epoch float.
        filters: Dict with ``ignore_filters``, ``include_filters`` and
            ``exclude_filters`` keys, each a list of glob patterns.
        data_start_time: Earliest allowed modification time (inclusive).
        data_end_time: Latest allowed modification time (inclusive).

    Returns:
        tuple | None: ``("include", filepath, size_str)``, ``("exclude",
        filepath, None)``, or ``None`` for a file that is skipped entirely.
    """

    if is_default_ignore(filepath):
        return None

    if not data_start_time <= mod_time <= data_end_time:
        return None

    if not is_ascii(filepath):
        return ("exclude", filepath, None)

    if any(fnmatch.fnmatch(filepath, p) for p in filters['ignore_filters']):
        return None

    if any(fnmatch.fnmatch(filepath, p) for p in filters['include_filters']):
        if any(fnmatch.fnmatch(filepath, p) for p in filters['exclude_filters']):
            return ("exclude", filepath, None)

        return ("include", filepath, str(size))

    return ("exclude", filepath, None)


def process_batch(batch: list, filters: dict, data_start_time: float, data_end_time: float,
                  should_stop=None) -> list:
    """Filter a batch of local file paths against transfer criteria.

    Each file is ``stat``ed and evaluated with :func:`classify_file`.
    Symlinks and files that disappear are skipped.

    Args:
        batch: List of absolute file paths to evaluate.
        filters: Dict with ``ignore_filters``, ``include_filters``, and
            ``exclude_filters`` keys, each containing a list of glob patterns.
        data_start_time: Earliest allowed modification time as a Unix epoch
            float (inclusive).
        data_end_time: Latest allowed modification time as a Unix epoch float
            (inclusive).
        should_stop: Polled before each file; when it returns ``True`` the
            rest of the batch is skipped (#473).

    Returns:
        List of ``(action, filepath, size_str)`` tuples where *action* is
        ``"include"`` or ``"exclude"``.  Files that are skipped entirely
        (symlinks, default-ignored, out-of-range) are omitted from the result.
    """

    results = []

    for filepath in batch:
        if should_stop and should_stop():
            break
        try:
            if os.path.islink(filepath):
                continue
            stat = os.stat(filepath)
        except FileNotFoundError:
            continue

        result = classify_file(filepath, stat.st_size, stat.st_mtime, filters, data_start_time, data_end_time)
        if result:
            results.append(result)
    return results


def process_listed_batch(batch: list, filters: dict, data_start_time: float, data_end_time: float) -> list:
    """Filter a batch of already-listed files (e.g. from ``rclone lsjson``) against transfer criteria.

    Like :func:`process_batch`, but the size and modification time come from
    the listing, so nothing is ``stat``ed.

    Args:
        batch: ``(filepath, size, mod_time)`` tuples.
        filters: Dict with ``ignore_filters``, ``include_filters``, and
            ``exclude_filters`` keys, each containing a list of glob patterns.
        data_start_time: Earliest allowed modification time (inclusive).
        data_end_time: Latest allowed modification time (inclusive).

    Returns:
        List of ``(action, filepath, size_str)`` tuples, as for :func:`process_batch`.
    """

    results = []
    for filepath, size, mod_time in batch:
        result = classify_file(filepath, size, mod_time, filters, data_start_time, data_end_time)
        if result:
            results.append(result)
    return results


def process_rsync_batch(batch, filters, data_start_time, data_end_time, epoch):
    """Classify a batch of files from an rsync listing against the transfer's filters.

    Args:
        batch: rsync output lines (one file each).
        filters: Dict of ``include_filters``, ``exclude_filters`` and
            ``ignore_filters`` glob patterns.
        data_start_time: Start of the transfer's data window, in seconds since
            *epoch*.
        data_end_time: End of the data window, in seconds since *epoch*.
        epoch: The ``datetime`` that file modification times are measured from.

    Returns:
        list[tuple]: ``('include', path, size)`` or ``('exclude', path, None)``
        for each file; ignored files and files outside the data window are left
        out.
    """

    def _process_rsync_line(line, filters, data_start_time, data_end_time, epoch):
        """
        Process a single line of rsync output.
        """

        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            logging.warning("Skipping malformed rsync line: %s", line)
            return None

        file_or_dir, size, mdate, mtime, filepath = parts

        if not file_or_dir.startswith('-'):
            return None

        if is_default_ignore(filepath):
            return None

        try:
            file_mod_time = datetime.strptime(f"{mdate} {mtime}", "%Y/%m/%d %H:%M:%S")
        except ValueError as exc:
            logging.warning("Could not parse date/time from line: %s (%s)", line, str(exc))
            return None

        file_mod_time_seconds = (file_mod_time - epoch).total_seconds()
        if not (data_start_time <= file_mod_time_seconds <= data_end_time):
            return None

        if not is_ascii(filepath):
            return ('exclude', filepath, None)

        if any(fnmatch.fnmatch(filepath, p) for p in filters['ignore_filters']):
            return None

        if any(fnmatch.fnmatch(filepath, p) for p in filters['include_filters']):
            if any(fnmatch.fnmatch(filepath, p) for p in filters['exclude_filters']):
                return ('exclude', filepath, None)

            return ('include', filepath, size)

        return ('exclude', filepath, None)


    results = []
    for filepath in batch:
        result = _process_rsync_line(filepath, filters, data_start_time, data_end_time, epoch)
        if result:
            results.append(result)
    return results


def empty_directories(dirs: list, paths: list, filters: dict) -> list:
    """Return the source's empty directories, which the transfer creates in the destination.

    rsync's ``--files-from`` list only creates the directories of the files it
    copies, so with "Skip empty directories" off the transfer creates the
    others itself (#659). A directory is empty when nothing else in the
    listing is under it, apart from default-ignored files; creating it
    creates its parents. Like a file, it's left out when its name isn't
    ASCII or ``<path>/`` matches the transfer's ignore or exclude filters
    (so a filter for everything under a directory also covers it), but its
    modification time doesn't matter.

    Args:
        dirs: The directories in the listing, as paths of the same form as
            the files (absolute for a walked source, relative for an rsync
            listing).
        paths: Everything else in the listing (files and links).
        filters: Dict with ``ignore_filters`` and ``exclude_filters`` keys,
            each a list of glob patterns.

    Returns:
        list[str]: The empty directories, sorted.
    """
    parents = set()
    for path in list(dirs) + [path for path in paths if not is_default_ignore(path)]:
        parent = os.path.dirname(path.rstrip('/'))
        while parent and parent not in parents and parent != os.path.dirname(parent):
            parents.add(parent)
            parent = os.path.dirname(parent)

    patterns = filters['ignore_filters'] + filters['exclude_filters']
    return sorted(d for d in dirs
                  if d not in parents and is_ascii(d)
                  and not any(fnmatch.fnmatch(d.rstrip('/') + '/', p) for p in patterns))


def _add_files(all_files: dict, dest_name: Optional[str], files: dict) -> None:
    """Add one source directory's new, updated and excluded files to the transfer's totals.

    Args:
        all_files: The transfer's file lists, updated in place.
        dest_name: The directory the source is copied into for a wildcard
            match (its paths are prefixed with it), or ``None``.
        files: The source directory's ``new``, ``updated`` and ``exclude``
            lists.
    """
    for key in ('new', 'updated', 'exclude'):
        all_files[key].extend([os.path.join(dest_name, f) for f in files[key]] if dest_name
                              else files[key])


def _listing_time_limit_reason(message: str, time_limit: int) -> str:
    """Return the failure reason for a source listing ended by its time limit (#689).

    Args:
        message: What was ended, e.g. ``"Listing source directory /data"``.
        time_limit: The limit, in seconds.

    Returns:
        *message*, the limit, and the setting that changes it.
    """
    return (f"{message} took longer than {time_limit} s and was ended "
            "(rsyncTimeouts listingTimeLimit in openvdm.yaml)")


class SourceListingFailed(Exception):
    """A source listing failed or was ended by ``listingTimeLimit``; its message is the failure reason.

    Raised by ``_enumerate_sources()`` when it can't list a wildcard source's
    parent directory, so the transfer fails with the cause rather than "No
    source directories found matching" (#731, #736).
    """


def _rsync_listing_error(message: str, proc: subprocess.CompletedProcess) -> str:
    """Return the failure reason for an rsync source listing that failed.

    Args:
        message: What failed, e.g. ``"Error listing source directory /data"``.
        proc: The finished rsync listing.

    Returns:
        *message* with rsync's exit code and its most specific error line.
    """
    reason = f"{message}: rsync exited with code {proc.returncode}"
    lines = (proc.stdout + proc.stderr).splitlines()
    # The sending side's error is the cause; a receiver's "read error" or
    # "Broken pipe" that follows it is only the connection closing (#284)
    sender_errors = [line for line in lines if line.startswith('rsync: [sender]')]
    detail = sender_errors[0] if sender_errors else transfer_utils.error_detail('rsync', lines)
    return f"{reason}: {detail}" if detail else reason


def _copied_files(dest_dir: str, paths: list) -> list:
    """Return the paths that exist in the destination directory.

    rsync lists a file when it starts sending it, so after a failed or
    stopped transfer the last file listed may never have been copied (#262).

    Args:
        dest_dir: The local destination directory.
        paths: File paths relative to *dest_dir*.

    Returns:
        The paths in *paths* that are files in *dest_dir*.
    """
    return [path for path in paths if os.path.isfile(os.path.join(dest_dir, path))]


# An rsync listing error about a directory inside the source, e.g.
# 'rsync: [sender] opendir "/data/sub" failed: Permission denied (13)', or
# '... opendir "/data/sub" (in module) failed: ...' from an rsync daemon
RSYNC_SUBDIR_ERROR_RE = re.compile(r'^rsync: (?:\[sender\] )?opendir "(?P<path>[^"]*)"(?: \(in [^)]*\))? failed')


def _rsync_listing_failure(message: str, proc: subprocess.CompletedProcess,
                           sync_from_source: bool) -> Optional[str]:
    """Return the failure reason for an rsync source listing, or ``None`` if it can be used.

    Code 23 (a partial listing) fails with **Sync from source**, which would
    delete the unlisted files from the destination (#238). Without it, a
    listing whose only errors are directories inside the source that can't be
    read is used, and the errors are logged as warnings (#264). Any other
    code-23 error fails the transfer, e.g. the source directory itself can't
    be entered (``change_dir``) or listed (``opendir "<source>/."``), which
    gives an empty listing (#284).

    Args:
        message: What failed, e.g. ``"Error listing source directory /data"``.
        proc: The finished rsync listing.
        sync_from_source: Whether the transfer deletes destination files
            that aren't in the source.

    Returns:
        The reason the transfer fails, or ``None``.
    """
    if proc.returncode in transfer_utils.RSYNC_OK_CODES:
        return None
    if proc.returncode == 23 and not sync_from_source:
        errors = [line for line in proc.stderr.splitlines() if line.startswith('rsync:')]
        matches = [RSYNC_SUBDIR_ERROR_RE.match(line) for line in errors]
        if errors and all(match and not match.group('path').endswith('/.') for match in matches):
            for line in errors[:10]:
                logging.warning("Skipping unreadable source path: %s", line)
            if len(errors) > 10:
                logging.warning("... and %d more unreadable source paths", len(errors) - 10)
            return None
    return _rsync_listing_error(message, proc)


def run_transfer_command(worker: "OVDMGearmanWorker", current_job, cmd: list, file_count: int,  # pylint: disable=too-many-arguments,too-many-positional-arguments
                         dest_dir: str, idle_timeout: int = 0) -> tuple:
    """Run an rsync transfer command and collect the new and updated files.

    Uses :func:`server.lib.transfer_utils.run_transfer_command`, reporting
    progress to the Gearman job and honouring ``worker.stop``. When the
    transfer fails or is stopped, only the files that are in *dest_dir* are
    returned, since the one rsync was sending may not have been copied (#262).

    Args:
        worker: The active :py:class:`OVDMGearmanWorker` instance.
        current_job: The Gearman job object, or ``None`` when called outside
            a Gearman context (e.g. from ``cruise.py``).
        cmd: The rsync command as a list of strings.
        file_count: Expected number of files to transfer; when 0 the command
            is skipped entirely.
        dest_dir: The local directory rsync copies into.
        idle_timeout: Seconds rsync may receive nothing before the copy is
            ended and fails; 0 for none (#711).

    Returns:
        A two-tuple ``(new_files, updated_files)`` where each element is a
        list of file paths relative to *dest_dir*.

    Raises:
        TransferCommandError: If rsync exits with an error (#230). Its
            ``files`` holds what rsync copied before failing (#239).
    """

    def _progress(percent):
        if current_job:
            worker.send_job_status(current_job, int(90 * percent / 100) + 5, 100) # 95 - 5

    try:
        result = transfer_utils.run_transfer_command(cmd, file_count, _progress,
                                                     lambda: worker.stop, idle_timeout)
    except TransferCommandError as exc:
        for key in ('new', 'updated'):
            exc.files[key] = _copied_files(dest_dir, exc.files[key])
        raise
    if result['stopped']:
        return _copied_files(dest_dir, result['new']), _copied_files(dest_dir, result['updated'])
    return result['new'], result['updated']


class OVDMGearmanWorker(python3_gearman.GearmanWorker):  # pylint: disable=too-many-instance-attributes
    """Gearman worker for collection system data ingestion.

    Attributes:
        stop: Flag set to ``True`` to halt after the current job.
        ovdm: OpenVDM API client.
        cruise_id: Current cruise identifier.
        lowering_id: Current lowering identifier, or ``None``.
        system_status: Cached system status string.
        collection_system_transfer: Configuration dict for the active transfer.
        shipboard_data_warehouse_config: Warehouse configuration snapshot.
        cruise_dir: Absolute path to the cruise data directory.
        lowering_dir: Absolute path to the lowering data directory, or
            ``None``.
    """

    def __init__(self):
        self.stop = False
        self.ovdm = OpenVDM()
        self.cruise_id = None
        self.lowering_id = None
        self.collection_system_transfer = None
        self.shipboard_data_warehouse_config = None
        self.transfer_lock = None

        self.cruise_dir = None
        self.source_dir = None
        self.dest_dir = None

        self.data_start_date = None
        self.data_end_date = None
        self.transfer_start_date = None

        super().__init__(host_list=[self.ovdm.get_gearman_server()])


    def keyword_replace(self, s):
        """Replace the ``{cruiseID}``-style placeholders in a path.

        The placeholders are ``{cruiseID}``, ``{loweringID}`` and
        ``{loweringDataBaseDir}``.

        Args:
            s: Path or filter string that may contain placeholders.

        Returns:
            str | None: *s* with the placeholders replaced, or ``None`` if *s*
            is ``None``.
        """

        if not isinstance(s, str):
            return None

        return (s.replace('{cruiseID}', self.cruise_id)
                .replace('{loweringDataBaseDir}', self.shipboard_data_warehouse_config['loweringDataBaseDir'])
                .replace('{loweringID}', self.lowering_id if self.lowering_id is not None else '{loweringID}')
                .rstrip('/')
               ) if s != '/' else s


    def build_rel_dir(self):
        """Return the transfer's destination directory, relative to the cruise directory.

        Lowering-level transfers are placed under
        ``<loweringDataBaseDir>/<loweringID>/``.

        Returns:
            str | None: The relative destination directory with placeholders
            replaced, or ``None`` if the transfer has no ``destDir``.
        """

        if not self.collection_system_transfer:
            return None

        dest_dir = self.keyword_replace(self.collection_system_transfer['destDir']).lstrip('/')

        if self.collection_system_transfer.get('cruiseOrLowering') == 1:
            if self.lowering_id is None:
                return None

            return os.path.join(self.shipboard_data_warehouse_config['loweringDataBaseDir'], self.lowering_id, dest_dir)

        return dest_dir


    def build_source_dir(self):
        """Return the transfer's source directory with its placeholders replaced.

        Returns:
            str | None: The ``sourceDir`` with ``{cruiseID}``-style
            placeholders replaced, or ``None`` if it isn't set.
        """

        return self.keyword_replace(self.collection_system_transfer['sourceDir']) if self.collection_system_transfer else None


    def build_dest_dir(self):
        """Return the transfer's absolute destination directory.

        Returns:
            str: The cruise directory joined with :meth:`build_rel_dir`.
        """

        return os.path.join(self.cruise_dir, self.build_rel_dir())


    def build_logfile_dirpath(self):
        """Return the transfer log directory, creating it if needed.

        Returns:
            str: The directory from ``OpenVDM.get_transfer_log_dir()``.
        """

        log_dir = self.ovdm.get_transfer_log_dir()
        os.makedirs(log_dir, exist_ok=True)
        return log_dir


    def _enumerate_sources(self, transfer_type, source_dir, prefix=None, password_file=None, is_darwin=False, mount_base=None):
        """
        Enumerate concrete source directories when source_dir contains glob wildcard characters.
        Returns a list of (concrete_source_dir, dest_basename) tuples.
        dest_basename is the directory name to create under dest_dir; None if no wildcard.
        Returns an empty list if wildcards are present but no directories match.
        Raises SourceListingFailed when listing an rsync or SSH source's parent
        directory fails (#736) or takes longer than listingTimeLimit (#731).
        """

        if not has_wildcard(source_dir):
            return [(source_dir, None)]

        parent = os.path.dirname(source_dir)
        pattern = os.path.basename(source_dir)

        if not parent or has_wildcard(parent):
            logging.warning("Wildcard expansion only supported in the last path component: %s", source_dir)
            return [(source_dir, None)]

        cst_cfg = self.collection_system_transfer

        if transfer_type in ['local', 'smb', 'ftp']:
            local_parent = mount_path(prefix, parent, mount_base) if prefix else parent
            matched = sorted([
                d for d in glob_module.glob(os.path.join(local_parent, pattern))
                if os.path.isdir(d)
            ])
            if not matched:
                logging.warning("No directories matched wildcard: %s", source_dir)
                return []
            return [(os.path.join(parent, os.path.basename(m)), os.path.basename(m)) for m in matched]

        # A listing that stalls fails instead of holding the transfer (#689)
        limits = transfer_utils.rsync_timeouts(self.ovdm.config)

        if transfer_type == 'rsync':
            rsync_flags = ['--no-motd', f"--timeout={limits['ioTimeout']}"]
            if password_file is not None:
                rsync_flags.append(f'--password-file={password_file}')
            cmd = ['rsync'] + rsync_flags + [f"rsync://{cst_cfg['rsyncUser']}@{cst_cfg['rsyncServer']}{parent}/"]
            proc, ended = transfer_utils.run_listing_command(cmd, lambda: self.stop, limits['listingTimeLimit'])
            if ended == 'stopped':
                return []
            if ended:
                raise SourceListingFailed(_listing_time_limit_reason(
                    f"Listing {parent} to expand wildcard {pattern}", limits['listingTimeLimit']))
            if proc.returncode != 0:
                raise SourceListingFailed(_rsync_listing_error(
                    f"Error listing {parent} to expand wildcard {pattern}", proc))
            matches = rsync_listing_dirs(proc.stdout, pattern)
            if not matches:
                logging.warning("No directories matched wildcard: %s", source_dir)
                return []
            return [(os.path.join(parent, m), m) for m in matches]

        if transfer_type == 'ssh':
            user = cst_cfg['sshUser']
            host = cst_cfg['sshServer']
            cmd = ['rsync', f"--timeout={limits['ioTimeout']}", '-e',
                   transfer_utils.ssh_command(limits['ioTimeout']),
                   f"{user}@{host}:{parent}/"]
            if not is_darwin:
                cmd.insert(1, '--protect-args')
            with sshpass_command(cmd, cst_cfg) as cmd:
                proc, ended = transfer_utils.run_listing_command(cmd, lambda: self.stop, limits['listingTimeLimit'])
            if ended == 'stopped':
                return []
            if ended:
                raise SourceListingFailed(_listing_time_limit_reason(
                    f"Listing {parent} to expand wildcard {pattern}", limits['listingTimeLimit']))
            if proc.returncode != 0:
                raise SourceListingFailed(_rsync_listing_error(
                    f"Error listing {parent} to expand wildcard {pattern}", proc))
            matches = rsync_listing_dirs(proc.stdout, pattern)
            if not matches:
                logging.warning("No directories matched wildcard: %s", source_dir)
                return []
            return [(os.path.join(parent, m), m) for m in matches]

        return [(source_dir, None)]


    def build_cst_filelist(self, prefix=None, rsync_password_filepath=None, is_darwin=False, batch_size=500, max_workers=16, override_source_dir=None, rclone_config=None):
        """Build the lists of files to transfer and exclude for the collection system transfer.

        Lists the source with rsync, then classifies the files in parallel
        batches (see :func:`process_rsync_batch`).

        Args:
            prefix: Path prefix to strip from the listed files, or ``None``.
            rsync_password_filepath: rsync password file, for rsync-server
                sources.
            is_darwin: The source is a macOS host (affects rsync options).
            batch_size: Number of files per classification batch.
            max_workers: Number of parallel classification workers.
            override_source_dir: Source directory to use instead of
                ``self.source_dir`` (e.g. for one match of a wildcard source).
            rclone_config: rclone config file with the FTP remote, for FTP
                sources, which are listed with ``rclone lsjson`` rather than
                through the mount (#208).

        Returns:
            dict: ``{'verdict': True, 'files': {'include', 'exclude', 'new',
            'updated', 'dirs'}}`` (*dirs*: the empty directories to create,
            with "Skip empty directories" off, #659), or ``{'verdict': False, 'reason':
            ...}``. When the job is stopped while the source is listed,
            ``{'verdict': True, 'stopped': True}`` with no files (#473).
        """

        def _verify_staleness_batch(paths_sizes):
            """
            Verify a file hasn't changed size
            """

            verified = []
            for filepath, old_size in paths_sizes:
                if self.stop:
                    break
                try:
                    if os.stat(filepath).st_size == int(old_size):
                        verified.append((filepath, old_size))
                except FileNotFoundError:
                    continue
            return verified


        raw_source_dir = override_source_dir if override_source_dir is not None else self.source_dir
        source_dir = os.path.join(prefix, raw_source_dir.lstrip('/')) if prefix else raw_source_dir
        cst_cfg = self.collection_system_transfer
        transfer_type = get_transfer_type(cst_cfg['transferType'])
        filters = build_filters(cst_cfg, self.cruise_id, self.lowering_id)
        logging.debug("filters: %s", filters)
        epoch = datetime.strptime('1970/01/01 00:00:00', "%Y/%m/%d %H:%M:%S")
        data_start_time = calendar.timegm(time.strptime(self.data_start_date, "%Y/%m/%d %H:%M"))
        data_end_time = calendar.timegm(time.strptime(self.data_end_date, "%Y/%m/%d %H:%M:%S"))

        return_files = {'include': [], 'exclude': [], 'new': [], 'updated': [], 'filesize': []}
        # The source's directories, for the empty ones to create (#659)
        create_dirs = cst_cfg.get('skipEmptyDirs') == 0
        dirs = []
        # Stopped while listing: no files, so nothing is copied or deleted (#473)
        stopped = {'verdict': True, 'stopped': True,
                   'files': {'include': [], 'exclude': [], 'new': [], 'updated': []}}

        # Ignored folders aren't listed: they may be unreadable, which fails
        # the listing (#264), or large, such as snapshots (#265)
        exclude_patterns = transfer_exclude_patterns()

        # Get file list based on transfer_type
        if transfer_type == 'ftp':
            # One rclone listing, not a walk and a stat per file through the
            # mount, which is slow over FTP and shows a directory the server
            # refuses to list as empty (#208)
            success, listing = list_ftp_source(rclone_config, FTP_REMOTE, raw_source_dir,
                                               exclude_patterns, with_dirs=create_dirs)
            if not success:
                return {'verdict': False,
                        'reason': f"Error listing source directory {raw_source_dir}: {listing}"}
            dirs = [os.path.join(source_dir, path) for path, size, _ in listing if size is None]
            filepaths = [(os.path.join(source_dir, path), size, mod_time)
                         for path, size, mod_time in listing if size is not None]
            entries = [path for path, _, _ in filepaths]
        elif transfer_type in ['local', 'smb']:
            # A missing source or a listing error must not look like an empty
            # source: with syncFromSource that would delete the destination (#206)
            if not os.path.isdir(source_dir):
                return {'verdict': False, 'reason': f"Source directory {raw_source_dir} not found"}

            walk_errors = []
            filepaths = []
            for root, dirnames, filenames in os.walk(source_dir, onerror=walk_errors.append):
                if self.stop:
                    return stopped
                dirnames[:] = [d for d in dirnames if not is_default_ignore_dir(os.path.join(root, d))]
                if create_dirs:
                    dirs.extend(os.path.join(root, d) for d in dirnames)
                for filename in filenames:
                    filepaths.append(os.path.join(root, filename))
            entries = filepaths

            if walk_errors:
                if transfer_type == 'smb':
                    # On a mounted share or FTP server this is usually a
                    # network error, so the listing can't be trusted
                    return {'verdict': False,
                            'reason': f"Error listing source directory {raw_source_dir}: {walk_errors[0]}"}
                for exc in walk_errors:
                    logging.warning("Skipping unreadable source path: %s", exc)
        else:
            # A listing that stalls fails instead of holding the transfer (#689)
            limits = transfer_utils.rsync_timeouts(self.ovdm.config)
            command = ['rsync', '-r', f"--timeout={limits['ioTimeout']}"]
            if cst_cfg.get('skipEmptyFiles') == 1:
                command.append('--min-size=1')

            if cst_cfg.get('skipEmptyDirs') == 1:
                command.append('-m')

            command += [f'--exclude={pattern}' for pattern in exclude_patterns]

            if transfer_type == 'rsync':
                command += [f'--password-file={rsync_password_filepath}', '--no-motd',
                            f"rsync://{cst_cfg['rsyncUser']}@"
                            f"{cst_cfg['rsyncServer']}"
                            f"{raw_source_dir}/"]
            elif transfer_type == 'ssh':
                command += ['-e', transfer_utils.ssh_command(limits['ioTimeout']),
                            f"{cst_cfg['sshUser']}@"
                            f"{cst_cfg['sshServer']}:{raw_source_dir}/"]
                if not is_darwin:
                    command.insert(2, '--protect-args')

            # The SSH password goes to sshpass in a file, not on the command line (#426)
            with sshpass_command(command, cst_cfg) if transfer_type == 'ssh' else nullcontext(command) as run_cmd:
                logging.debug("File list Command: %s", ' '.join(run_cmd))
                proc, ended = transfer_utils.run_listing_command(run_cmd, lambda: self.stop,
                                                                 limits['listingTimeLimit'])
            if ended == 'stopped':
                return stopped
            if ended:
                return {'verdict': False, 'reason': _listing_time_limit_reason(
                    f"Listing source directory {raw_source_dir}", limits['listingTimeLimit'])}
            # A failed or partial listing looks like missing files, and
            # with syncFromSource those are deleted from the destination (#238)
            reason = _rsync_listing_failure(f"Error listing source directory {raw_source_dir}",
                                            proc, cst_cfg['syncFromSource'] == 1)
            if reason:
                return {'verdict': False, 'reason': reason}
            lines = proc.stdout.splitlines()
            filepaths = [line for line in lines if line.startswith('-')]
            entries = []
            if create_dirs:
                for line in lines:
                    parts = line.split(None, 4)
                    if len(parts) == 5 and parts[4] != '.':
                        (dirs if parts[0].startswith('d') else entries).append(parts[4])

        total_files = len(filepaths)
        logging.debug("Discovered %d files", total_files)

        # Batch and process
        batches = [filepaths[i:i + batch_size] for i in range(0, total_files, batch_size)]

        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            if transfer_type == 'ftp':
                futures = [executor.submit(process_listed_batch, batch, filters, data_start_time, data_end_time)
                           for batch in batches]
            elif transfer_type in ['local', 'smb']:
                futures = [executor.submit(process_batch, batch, filters, data_start_time, data_end_time,
                                           lambda: self.stop)
                           for batch in batches]
            else:
                futures = [executor.submit(process_rsync_batch, batch, filters, data_start_time, data_end_time, epoch)
                           for batch in batches]

            for future in as_completed(futures):
                result = future.result()
                if result:
                    for item in result:
                        if item[0] == 'include':
                            return_files['include'].append(item[1])
                            return_files['filesize'].append(item[2])
                        elif item[0] == 'exclude':
                            return_files['exclude'].append(item[1])

        if self.stop:
            return stopped

        return_files['dirs'] = empty_directories(dirs, entries, filters) if create_dirs else []

        # Optional staleness check
        staleness = cst_cfg.get('staleness')
        if staleness and staleness != 0:
            logging.debug("Checking staleness (wait %ss)...", staleness)
            time.sleep(int(staleness))

            if transfer_type == 'ftp':
                success, listing = list_ftp_source(rclone_config, FTP_REMOTE, raw_source_dir,
                                                   exclude_patterns)
                if not success:
                    return {'verdict': False,
                            'reason': f"Error re-listing source directory {raw_source_dir}: {listing}"}
                current_sizes = {os.path.join(source_dir, path): str(size) for path, size, _ in listing}
                kept = [(path, size) for path, size in zip(return_files['include'], return_files['filesize'])
                        if current_sizes.get(path) == size]
                return_files['include'] = [path for path, _ in kept]
                return_files['filesize'] = [size for _, size in kept]
            elif transfer_type in ['local', 'smb']:
                paths_sizes = list(zip(return_files['include'], return_files['filesize']))
                stale_batches = [paths_sizes[i:i + batch_size] for i in range(0, len(paths_sizes), batch_size)]
                verified_paths = []
                verified_sizes = []
                with ThreadPoolExecutor(max_workers=max_workers) as executor:
                    futures = [executor.submit(_verify_staleness_batch, batch) for batch in stale_batches]
                    for future in as_completed(futures):
                        for filepath, size in future.result():
                            verified_paths.append(filepath)
                            verified_sizes.append(size)
                if self.stop:
                    return stopped
                return_files['include'] = verified_paths
                return_files['filesize'] = verified_sizes
            else:
                # A password file of its own: the listing's was deleted when it finished (#688)
                with sshpass_command(command, cst_cfg) if transfer_type == 'ssh' else nullcontext(command) as run_cmd:
                    proc, ended = transfer_utils.run_listing_command(run_cmd, lambda: self.stop,
                                                                     limits['listingTimeLimit'])
                if ended == 'stopped':
                    return stopped
                if ended:
                    return {'verdict': False, 'reason': _listing_time_limit_reason(
                        f"Re-listing source directory {raw_source_dir}", limits['listingTimeLimit'])}
                # Otherwise the staleness check is silently skipped (#238)
                reason = _rsync_listing_failure(f"Error re-listing source directory {raw_source_dir}",
                                                proc, cst_cfg['syncFromSource'] == 1)
                if reason:
                    return {'verdict': False, 'reason': reason}
                current_sizes = {}
                for line in proc.stdout.splitlines():
                    parts = line.split(None, 4)
                    if len(parts) == 5 and parts[0].startswith('-'):
                        current_sizes[parts[4]] = parts[1]
                # Keep only the files listed again with the same size: a file
                # missing from the re-listing (vanished, or in a directory that
                # became unreadable) hasn't been checked (#284)
                kept = [(path, size) for path, size in zip(return_files['include'], return_files['filesize'])
                        if current_sizes.get(path) == size]
                return_files['include'] = [path for path, _ in kept]
                return_files['filesize'] = [size for _, size in kept]

        # Format final output
        del return_files['filesize']
        if transfer_type in ['local', 'smb', 'ftp']:
            base_len = len(source_dir.rstrip(os.sep)) + 1
            return_files['include'] = [f[base_len:] for f in return_files['include']]
            return_files['exclude'] = [f[base_len:] for f in return_files['exclude']]
            return_files['dirs'] = [f[base_len:] for f in return_files['dirs']]

        return {'verdict': True, 'files': return_files}


    def test_destination_dir(self):
        """Check that the transfer's destination directory exists.

        The directory is in the cruise directory (or the lowering's, for
        lowering-level transfers).

        Returns:
            list[dict]: Test parts with ``partName``/``result``/``reason``
            keys.
        """

        results = []

        dest_dir_exists = os.path.isdir(self.dest_dir)
        if not dest_dir_exists:
            reason = f"Unable to find destination directory: {self.dest_dir}"
            results.extend([{"partName": "Verify destination directory", "result": "Fail", "reason": reason}])

            return results

        results.extend([{"partName": "Verify destination directory", "result": "Pass"}])

        return results


    def transfer_from_source(self, current_job):
        """Copy new and updated files from the source into the cruise (or lowering) directory.

        Mounts SMB shares and FTP servers first. Expands wildcard source
        directories, builds the file list for each, and runs rsync with the
        transfer's options.

        Args:
            current_job: The Gearman job, for progress updates.

        Returns:
            dict: ``{'verdict': True, 'files': ..., 'dirs_created': n}`` with
            the ``new``, ``updated`` and ``exclude`` files (and ``deleted``,
            when the transfer syncs deletions) and how many of the source's
            empty directories were created (#659), or ``{'verdict': False, 'reason':
            ...}``. Stopped while listing, ``'stopped': True`` with no files:
            nothing is copied or deleted (#473).
        """

        cst_cfg = self.collection_system_transfer
        transfer_type = get_transfer_type(cst_cfg['transferType'])

        if not transfer_type:
            reason = 'Unknown transfer type'
            logging.error(reason)
            return {'verdict': False, 'reason': reason}

        source_dir = self.source_dir
        dest_dir = self.dest_dir

        prefix = None
        mntpoint = None
        mount_base = None
        rclone_config = None
        is_darwin = False

        with temporary_directory() as tmpdir:
            include_file = os.path.join(tmpdir, 'rsyncFileList.txt')
            password_file = os.path.join(tmpdir, 'passwordFile')

            # Adjustments for SMB
            if transfer_type == 'smb':
                # Mount SMB Share
                mntpoint = os.path.join(tmpdir, 'mntpoint')
                os.mkdir(mntpoint, 0o755)
                smb_version, smb_detail = detect_smb_version(cst_cfg)
                # Without a version the mount fails with "Unknown vers= option
                # specified: None", hiding why the server didn't answer (#727)
                if not smb_version:
                    return {'verdict': False, 'reason': smb_server_failure(cst_cfg, smb_detail)}
                success, mount_detail = mount_smb_share(cst_cfg, mntpoint, smb_version)
                if not success:
                    reason = 'Failed to mount SMB share'
                    if mount_detail:
                        reason += f' — {mount_detail}'
                    return {'verdict': False, 'reason': reason}
                prefix = mntpoint

            # Adjustments for FTP
            if transfer_type == 'ftp':
                success, rclone_config = prepare_ftp_config(cst_cfg, tmpdir)
                if not success:
                    return {'verdict': False, 'reason': rclone_config, 'files': []}
                # Mount the source directory (or wildcard parent), not the
                # server root, which the account may not be able to list (#209)
                mount_base = ftp_mount_base(source_dir)
                success, mount_result = prepare_ftp_mount(cst_cfg, tmpdir, rclone_config, mount_base)
                if not success:
                    reason = 'Failed to mount FTP server'
                    if mount_result:
                        reason += f' — {mount_result}'
                    return {'verdict': False, 'reason': reason}
                mntpoint = prefix = mount_result

            # Adjustments for RSYNC
            if transfer_type == 'rsync':
                rsync_pass = cst_cfg.get('rsyncPass')
                if rsync_pass is None:
                    return {'verdict': False,
                            'reason': 'rsyncPass not available — worker API token may be '
                                      'misconfigured or password not set for this transfer',
                            'files': []}
                # Build password file
                try:
                    with open(password_file, 'w', encoding='utf-8') as f:
                        f.write(rsync_pass)
                    os.chmod(password_file, 0o600)
                except IOError:
                    return {'verdict': False, 'reason': 'Error writing rsync password file', 'files': []}
            else:
                password_file = None

            # Adjustments for SSH
            if transfer_type == 'ssh':
                is_darwin = check_darwin(cst_cfg)

            # Enumerate source directories (expands wildcards if present)
            try:
                source_pairs = self._enumerate_sources(transfer_type, source_dir, prefix, password_file,
                                                       is_darwin, mount_base)
            except SourceListingFailed as exc:
                return {'verdict': False, 'reason': str(exc), 'files': []}

            all_files = {'new': [], 'updated': [], 'exclude': []}
            dirs_created = 0
            if cst_cfg['syncFromSource'] == 1:
                all_files['deleted'] = []

            # Stopped while expanding the wildcard (#689)
            if self.stop:
                logging.warning("Stopped while listing %s; nothing was copied", source_dir)
                return {'verdict': True, 'stopped': True, 'files': all_files}

            if not source_pairs:
                return {'verdict': False, 'reason': f'No source directories found matching: {source_dir}', 'files': []}

            # A copy from another host that stalls fails instead of holding the transfer (#711)
            io_timeout = (transfer_utils.rsync_timeouts(self.ovdm.config)['ioTimeout']
                          if transfer_type in ('rsync', 'ssh') else 0)
            rsync_flags = build_rsync_options(cst_cfg, mode='real', is_darwin=is_darwin, io_timeout=io_timeout)

            # List every source directory before copying anything. A listing
            # that fails fails the transfer: skipping it would report success,
            # and an empty list with syncFromSource deletes the destination (#206).
            file_lists = []
            for src_dir, dest_name in source_pairs:
                filelist_result = self.build_cst_filelist(
                    prefix=prefix,
                    rsync_password_filepath=password_file,
                    is_darwin=is_darwin,
                    override_source_dir=src_dir,
                    rclone_config=rclone_config
                )

                if not filelist_result['verdict']:
                    reason = filelist_result.get('reason', 'Unknown error')
                    logging.error("Filelist build failed for %s: %s", src_dir, reason)
                    return {'verdict': False, 'reason': f"Unable to list source files: {reason}", 'files': []}

                if filelist_result.get('stopped'):
                    logging.warning("Stopped while listing %s; nothing was copied", src_dir)
                    return {'verdict': True, 'stopped': True, 'files': all_files}

                file_lists.append((src_dir, dest_name, filelist_result['files']))

            for src_dir, dest_name, files in file_lists:
                effective_dest = os.path.join(dest_dir, dest_name) if dest_name else dest_dir
                if dest_name:
                    os.makedirs(effective_dest, exist_ok=True)

                # Write file list
                if not write_list_file(files['include'], include_file):
                    # Skipping the source would report success (#238)
                    logging.error("Error writing file list for %s", src_dir)
                    return {'verdict': False, 'reason': f"Unable to write the file list for {src_dir}",
                            'files': []}

                # Build rsync source path
                if transfer_type == 'local':
                    source_path = src_dir if src_dir == '/' else src_dir.rstrip('/')
                elif transfer_type == 'rsync':
                    source_path = f"rsync://{cst_cfg['rsyncUser']}@{cst_cfg['rsyncServer']}{src_dir}"
                elif transfer_type == 'ssh':
                    source_path = f"{cst_cfg['sshUser']}@{cst_cfg['sshServer']}:{src_dir}"
                elif transfer_type in ['smb', 'ftp']:
                    source_path = mount_path(mntpoint, src_dir, mount_base).rstrip('/')

                source_path += '/'

                extra_args = []
                if transfer_type == 'ssh':
                    extra_args = ['-e', transfer_utils.ssh_command(io_timeout)]
                elif transfer_type == 'rsync':
                    extra_args = [f"--password-file={password_file}"]

                cmd = build_rsync_command(rsync_flags, extra_args, source_path, effective_dest, include_file)

                try:
                    with sshpass_command(cmd, cst_cfg) if transfer_type == 'ssh' else nullcontext(cmd) as cmd:
                        new_files, updated_files = run_transfer_command(
                            self, current_job, cmd, len(files['include']), effective_dest, io_timeout
                        )
                except TransferCommandError as exc:
                    # Don't report a failed transfer as successful (#230), but
                    # return what was copied (here and from any earlier
                    # wildcard matches), so the hooks still process it (#239)
                    _add_files(all_files, dest_name, {'new': exc.files['new'],
                                                      'updated': exc.files['updated'],
                                                      'exclude': files['exclude']})
                    return {'verdict': False, 'reason': f"Transfer failed: {exc}", 'files': all_files}
                files['new'] = new_files
                files['updated'] = updated_files

                # Create the source's empty directories, which the file list
                # leaves out (#659)
                missing = [os.path.join(effective_dest, d) for d in files.get('dirs', [])
                           if not os.path.isdir(os.path.join(effective_dest, d))]
                for directory in missing:
                    try:
                        os.makedirs(directory, exist_ok=True)
                    except OSError as exc:
                        _add_files(all_files, dest_name, files)
                        return {'verdict': False, 'files': all_files,
                                'reason': f"Transfer failed: unable to create directory {directory}: {exc}"}
                if missing:
                    logging.info("Created %d empty director%s", len(missing),
                                 'ies' if len(missing) > 1 else 'y')
                    dirs_created += len(missing)

                # Delete files if sync'ing with source
                if cst_cfg['syncFromSource'] == 1:
                    deleted = delete_from_dest(effective_dest, files['include'], files.get('dirs'))
                    if dest_name:
                        all_files['deleted'].extend([os.path.join(dest_name, f) for f in deleted])
                    else:
                        all_files['deleted'].extend(deleted)

                _add_files(all_files, dest_name, files)

        return {'verdict': True, 'files': all_files, 'dirs_created': dirs_created}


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

        Reads the job's JSON payload (``collectionSystemTransfer``,
        ``cruiseID``, ``loweringID``, ``systemStatus``; any it omits default to
        the current cruise/lowering settings), loads what the task needs from
        the OpenVDM API, then runs the task handler.

        Args:
            current_job: The Gearman job.

        Returns:
            str: The job result: the task handler's JSON result, or an early
            failure result (e.g. if the payload can't be parsed).
        """
        self.stop = False

        try:
            payload_obj = json.loads(current_job.data)
            logging.debug("payload: %s", redact_payload(current_job.data))

            cst_cfg = payload_obj.get('collectionSystemTransfer', {})
            cst_id = cst_cfg.get('collectionSystemTransferID')

            self.collection_system_transfer = self.ovdm.get_collection_system_transfer(cst_id)

            if self.collection_system_transfer is None:
                self.collection_system_transfer = {
                    'name': "UNKNOWN"
                }

                return self._fail_job(current_job, "Retrieve collection system transfer",
                                      "Could not retrieve collection system transfer for transferring files")

        except Exception:
            reason = "Failed to parse current job payload"
            logging.exception(reason)
            return self._fail_job(current_job, "Retrieve collection system transfer data", reason)

        # Set logging format with cruise transfer name
        logging.getLogger().handlers[0].setFormatter(logging.Formatter(
            f"%(asctime)-15s %(levelname)s - {self.collection_system_transfer['name']}: %(message)s"
        ))

        # verify the transfer is NOT already in-progress: the job running it
        # holds its lock, whatever the transfer's status says (#478)
        try:
            self.transfer_lock = acquire_transfer_lock(CST, self.collection_system_transfer['collectionSystemTransferID'])
        except OSError as exc:
            logging.exception("Unable to lock the transfer")
            return self._fail_job(current_job, "Lock transfer", f"Unable to lock the transfer: {exc}")

        if self.transfer_lock is None:
            logging.info("Transfer already in-progress")
            return self._ignore_job(current_job, "Transfer in-Progress", IN_PROGRESS_REASON)

        start_time = time.gmtime()
        self.transfer_start_date = time.strftime("%Y%m%dT%H%M%SZ", start_time)

        logging.info("Job Started: %s", current_job.handle)

        system_status = payload_obj.get('systemStatus', self.ovdm.get_system_status())
        self.collection_system_transfer.update(payload_obj['collectionSystemTransfer'])

        if system_status == "Off" or self.collection_system_transfer['enable'] == 0:
            logging.info("Transfer disabled for %s", self.collection_system_transfer['name'])
            return self._ignore_job(current_job, "Transfer Enabled", "Transfer is disabled")

        self.cruise_id = payload_obj.get('cruiseID', self.ovdm.get_cruise_id())
        self.lowering_id = payload_obj.get('loweringID', self.ovdm.get_lowering_id())

        # Check for empty lowering ID passed via payload
        if self.lowering_id is not None and len(self.lowering_id) == 0:
            self.lowering_id = None

        # fail if lowering ID is required but not found
        if (self.collection_system_transfer.get('cruiseOrLowering') == 1  or '{loweringID}' in self.collection_system_transfer.get('destDir')) and self.lowering_id is None:
            terms = fetch_terms(self.ovdm)
            return self._fail_job(current_job, f"Verify {terms.lowering_lower} ID",
                                  f"{terms.lowering} ID is undefined")

        self.shipboard_data_warehouse_config = self.ovdm.get_shipboard_data_warehouse_config()

        self.cruise_dir = os.path.join(self.shipboard_data_warehouse_config['shipboardDataWarehouseBaseDir'], self.cruise_id)
        self.dest_dir = self.build_dest_dir()
        self.source_dir = self.build_source_dir()

        ### Set temporal bounds for transfer
        self.data_start_date = "1970/01/01 00:00"
        self.data_end_date = "9999/12/31 23:59:59"

        # if requested, set to specified bounds for the corresponding cruise/lowering
        if self.collection_system_transfer['useStartDate'] == 1:
            if self.collection_system_transfer['cruiseOrLowering'] == 0:
                logging.debug("Using cruise Time bounds")
                self.data_start_date = self.ovdm.get_cruise_start_date() or "1970/01/01 00:00"
                cruise_end = self.ovdm.get_cruise_end_date()
                self.data_end_date = f"{cruise_end}:59" if cruise_end else "9999/12/31 23:59:59"
            else:
                logging.debug("Using lowering Time bounds")
                self.data_start_date = self.ovdm.get_lowering_start_date() or "1970/01/01 00:00"
                lowering_end = self.ovdm.get_lowering_end_date()
                self.data_end_date = f"{lowering_end}:59" if lowering_end else "9999/12/31 23:59:59"

            if self.collection_system_transfer['staleness'] != 0:
                staleness_dt = datetime.now(timezone.utc) - timedelta(seconds=int(self.collection_system_transfer['staleness']))
                data_end_dt = datetime.strptime(f"{self.data_end_date}+0000", "%Y/%m/%d %H:%M:%S%z")
                if staleness_dt < data_end_dt:
                    self.data_end_date = staleness_dt.strftime("%Y/%m/%d %H:%M:%S")

        # Todo - there's a chance the dates are not set and stay set to None... which errors here.
        logging.debug("Start date/time filter: %s", self.data_start_date)
        logging.debug("End date/time filter: %s", self.data_end_date)

        return super().on_job_execute(current_job)


    def on_job_exception(self, current_job, exc_info):
        """Handle an exception raised while running the job.

        Sets the collection system transfer's status to error and sends it back
        to Gearman as a failed job part.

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

        cst_id = self.collection_system_transfer.get('collectionSystemTransferID')

        if cst_id:
            try:
                self.ovdm.set_error_collection_system_transfer(cst_id, f'Worker crashed: {reason}')
            except Exception:
                # The API may be what failed (#661)
                logging.exception("Unable to set the transfer's status")

        return super().on_job_exception(current_job, exc_info)


    def on_job_complete(self, current_job, job_result):
        """Record the job's outcome, then report completion to Gearman.

        The outcome is the last entry in the result's ``parts``: ``Fail`` sets
        the collection system transfer's status to error, with that part's
        reason; ``Ignore`` leaves the status unchanged; anything else sets it
        to idle.

        If the transfer produced new, updated or deleted files, submits the
        hook tasks configured for ``runCollectionSystemTransfer`` in
        ``openvdm.yaml`` with those file lists. That includes a failed
        transfer's files that were copied before it failed (#239).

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
        cst_id = self.collection_system_transfer.get('collectionSystemTransferID')

        logging.debug("Job Results: %s", json.dumps(results, indent=2))
        logging.info("Job Completed: %s", current_job.handle)

        if not cst_id or not final_verdict or final_verdict == "Ignore":
            return super().send_job_complete(current_job, job_result)

        if final_verdict == "Fail":
            reason = final_part.get('reason', "undefined")
            self.ovdm.set_error_collection_system_transfer(cst_id, reason)

        # Prepare follow-up jobs for the files transferred, also by a failed
        # transfer before it failed (#239)
        new_files = results.get('files', {}).get('new', [])
        updated_files = results.get('files', {}).get('updated', [])
        deleted_files = results.get('files', {}).get('deleted', [])

        if new_files or updated_files or deleted_files:
            logging.info("Preparing subsequent Gearman jobs")
            rel_dir = self.build_rel_dir()
            gm_client = python3_gearman.GearmanClient([self.ovdm.get_gearman_server()])

            job_data = {
                'cruiseID': self.cruise_id,
                'collectionSystemTransferID': cst_id,
                'files': {
                    'new': [os.path.join(rel_dir, f) for f in new_files],
                    'updated': [os.path.join(rel_dir, f) for f in updated_files],
                    'deleted': [os.path.normpath(os.path.join(rel_dir, f)) for f in deleted_files],
                }
            }

            for task in self.ovdm.get_tasks_for_hook(current_job.task):
                logging.info("Adding post task: %s", task)
                gm_client.submit_job(task, json.dumps(job_data), background=True)

        # Always set idle at the end if not failed
        if final_verdict != "Fail":
            self.ovdm.set_idle_collection_system_transfer(cst_id)

        return super().send_job_complete(current_job, job_result)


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


def task_run_collection_system_transfer(worker, current_job): # pylint: disable=too-many-return-statements,too-many-branches,too-many-statements
    """Gearman task: run a collection system transfer.

    Checks the transfer isn't already running and is enabled, tests the source
    and destination, copies new and updated files into the cruise (or lowering)
    directory, sets ownership and permissions, and writes the transfer and
    exclude logs.

    Args:
        worker: The worker, set up by ``on_job_execute()``.
        current_job: The Gearman job.

    Returns:
        str: JSON job results: ``parts`` (each with ``partName``, ``result``
        and, on failure, ``reason``) and ``files`` (new, updated and excluded
        files).
    """

    time.sleep(randint(0,2))

    cst_cfg = worker.collection_system_transfer

    job_results = {
        'parts': [
            {"partName": "Transfer In-Progress", "result": "Pass"},
            {"partName": "Transfer Enabled", "result": "Pass"}
        ],
        'files': {
            'new': [],
            'updated':[],
            'exclude':[]
        }
    }

    logging.debug("Setting transfer status to 'Running'")
    worker.ovdm.set_running_collection_system_transfer(cst_cfg['collectionSystemTransferID'], os.getpid(), current_job.handle)

    logging.info("Testing source")
    worker.send_job_status(current_job, 1, 100)

    results = test_cst_source(cst_cfg, worker.source_dir)

    if results[-1]['result'] == "Fail": # Final Verdict
        logging.warning("Source test failed, quitting job")
        job_results['parts'].append({"partName": "Source Test", "result": "Fail", "reason": results[-1]['reason']})
        return json.dumps(job_results)

    job_results['parts'].append({"partName": "Source Test", "result": "Pass"})

    logging.info("Testing destination")
    worker.send_job_status(current_job, 2, 100)

    results = worker.test_destination_dir()

    if results[-1]['result'] == "Fail": # Final Verdict
        logging.warning("Destination test failed, quitting job")
        job_results['parts'].append({"partName": "Destination Test", "result": "Fail", "reason": results[-1]['reason']})
        return json.dumps(job_results)

    job_results['parts'].append({"partName": "Destination Test", "result": "Pass"})

    logging.info("Transferring files")
    worker.send_job_status(current_job, 5, 100)

    results = worker.transfer_from_source(current_job)

    if not results['verdict']:
        logging.error("Transfer of remote files failed: %s", results['reason'])
        # Files copied before the failure still get their ownership set and
        # are passed to the hooks by on_job_complete() (#239)
        copied = results.get('files') or {}
        if copied.get('new') or copied.get('updated') or copied.get('deleted'):
            job_results['files'] = copied
            if copied.get('new') or copied.get('updated'):
                perms = set_owner_group_permissions(
                    worker.shipboard_data_warehouse_config['shipboardDataWarehouseUsername'], worker.dest_dir)
                if not perms['verdict']:
                    logging.error("Error setting destination directory file/directory ownership/permissions: %s",
                                  worker.dest_dir)
        job_results['parts'].append({"partName": "Transfer Files", "result": "Fail", "reason": results['reason']})
        return json.dumps(job_results)

    if results.get('stopped'):
        # Leave the transfer and exclude logs from the last full run (#473)
        job_results['parts'].append({"partName": "Transfer Files", "result": "Pass"})
        return json.dumps(job_results)

    job_results['files'] = results['files']
    job_results['parts'].append({"partName": "Transfer Files", "result": "Pass"})
    dirs_created = results.get('dirs_created')

    if len(job_results['files']['new']) > 0:
        logging.debug("%s file(s) added", len(job_results['files']['new']))
    if len(job_results['files']['updated']) > 0:
        logging.debug("%s file(s) updated", len(job_results['files']['updated']))
    if len(job_results['files']['exclude']) > 0:
        logging.debug("%s misnamed file(s) encountered", len(job_results['files']['exclude']))
    if job_results['files'].get('deleted') and len(job_results['files']['deleted']) > 0:
        logging.debug("%s file(s) deleted", len(job_results['files']['deleted']))

    if job_results['files']['new'] or job_results['files']['updated'] or dirs_created:
        logging.info("Setting file permissions")
        worker.send_job_status(current_job, 96, 100)

        results = set_owner_group_permissions(worker.shipboard_data_warehouse_config['shipboardDataWarehouseUsername'], worker.dest_dir)

        if not results['verdict']:
            logging.error("Error setting destination directory file/directory ownership/permissions: %s", worker.dest_dir)
            job_results['parts'].append({"partName": "Setting file/directory ownership/permissions", "result": "Fail", "reason": results['reason']})
            return json.dumps(job_results)

        job_results['parts'].append({"partName": "Setting file/directory ownership/permissions", "result": "Pass"})

        logging.info("Writing transfer logfile")
        worker.send_job_status(current_job, 97, 100)

        logfile_filename = f"{worker.cruise_id}_{cst_cfg['name']}_{worker.transfer_start_date}.log"
        logfile_contents = {
            'files': {
                'new': job_results['files']['new'],
                'updated': job_results['files']['updated']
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

    logfile_filename = f"{worker.cruise_id}_{cst_cfg['name']}_Exclude.log"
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
    parser = argparse.ArgumentParser(description='Handle collection system transfer related tasks')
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

        logging.getLogger().handlers[0].setFormatter(logging.Formatter(LOGGING_FORMAT))

        logging.warning("QUIT Signal Received")
        new_worker.stop_task()

    def sigint_handler(_signo, _stack_frame):
        """Handle SIGINT: stop the current task and shut down the worker.

        Args:
            _signo: Signal number (unused).
            _stack_frame: Current stack frame (unused).
        """

        logging.getLogger().handlers[0].setFormatter(logging.Formatter(LOGGING_FORMAT))

        logging.warning("INT Signal Received")
        new_worker.quit_worker()

    signal.signal(signal.SIGQUIT, sigquit_handler)
    signal.signal(signal.SIGINT, sigint_handler)

    logging.info("Registering worker tasks...")

    logging.info("\tTask: %s", TASK_NAMES['RUN_COLLECTION_SYSTEM_TRANSFER'])
    new_worker.register_task(TASK_NAMES['RUN_COLLECTION_SYSTEM_TRANSFER'], task_run_collection_system_transfer)

    # Mounts and directories of a killed predecessor (#490)
    start_orphan_cleanup()

    logging.info("Waiting for jobs...")
    new_worker.work()
