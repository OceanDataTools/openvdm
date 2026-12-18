#!/usr/bin/env python3
"""Utilities for testing and connecting to remote systems.

Provides the connection checks and command builders used by the transfer
workers for the transfer types: local directory, rsync server, SMB share,
SSH server, FTP server and rclone remote. Low-level connection tests return
``(bool, str)`` tuples (success flag plus detail); the higher-level
source/destination tests return ``list[dict]`` with
``partName``/``result``/``reason`` keys.
"""

import calendar
import glob
import json
import os
import re
import sys
import uuid
import logging
import tempfile
import subprocess
import time
import configparser
import fnmatch
from contextlib import contextmanager, nullcontext
from datetime import datetime
from typing import Optional
from os.path import dirname, realpath

sys.path.append(dirname(dirname(dirname(realpath(__file__)))))
from server.lib.file_utils import test_write_access, temporary_directory

# Integer fields that PHP/PDO returns as strings but Python code compares with == 1 / == 0
_TRANSFER_INT_FIELDS = frozenset([
    'transferType', 'staleness', 'removeSourceFiles', 'useStartDate',
    'skipEmptyDirs', 'skipEmptyFiles', 'syncFromSource', 'syncToDest',
    'bandwidthLimit', 'cruiseOrLowering', 'localDirIsMountPoint',
    'sshUseKey', 'includeOVDMFiles', 'status', 'enable',
    'collectionSystemTransferID', 'cruiseDataTransferID',
    'collectionSystem', 'extraDirectory',
])


def has_wildcard(s):
    """Return whether a string contains glob wildcard characters (``*``, ``?``, ``[``).

    Args:
        s: The string to check, e.g. a source directory.

    Returns:
        bool: ``True`` if *s* contains a wildcard.
    """
    return any(c in s for c in ('*', '?', '['))


def normalize_transfer_config(cfg):
    """Return a copy of a transfer configuration with its integer fields as ints.

    PHP/PDO returns every database column as a string, so fields such as
    ``transferType``, ``sshUseKey`` or ``removeSourceFiles`` arrive as ``'1'``;
    callers that compare with ``== 1`` / ``== 0`` need real ints. Values that
    can't be converted are left unchanged.

    Args:
        cfg: A collection system or cruise data transfer configuration.

    Returns:
        dict: A copy of *cfg* with the known integer fields converted.
    """
    result = dict(cfg)
    for field in _TRANSFER_INT_FIELDS:
        if field in result and isinstance(result[field], str):
            try:
                result[field] = int(result[field])
            except (ValueError, TypeError):
                pass
    return result


def get_transfer_type(transfer_type):
    """Return the name of a transfer type code.

    Args:
        transfer_type: The ``transferType`` value (``1``-``5``, as int or str).

    Returns:
        str | None: ``'local'`` (1), ``'rsync'`` (2), ``'smb'`` (3),
        ``'ssh'`` (4) or ``'ftp'`` (5), or ``None`` for any other value.
    """

    transfer_type = str(transfer_type)

    if transfer_type == "1": # Local directory
        return 'local'

    if  transfer_type == "2": # Rsync server
        return 'rsync'

    if  transfer_type == "3": # SMB server
        return 'smb'

    if  transfer_type == "4": # SSH server
        return 'ssh'

    if  transfer_type == "5": # FTP server
        return 'ftp'

    return None


def get_rclone_remote_type(remote_name, config_path=None):
        """Return the type of an rclone remote from the rclone config file.

        Args:
            remote_name: Name of the remote (the part of ``remote:path`` before ``:``).
            config_path: rclone config file. Defaults to
                ``~/.config/rclone/rclone.conf``.

        Returns:
            The remote's ``type`` (e.g. ``'local'``, ``'smb'``, ``'sftp'``,
            ``'google cloud storage'``), or ``None`` if the config file doesn't
            exist or doesn't define the remote (or its type).
        """
        # Default rclone config path
        if config_path is None:
            config_path = os.path.expanduser("~/.config/rclone/rclone.conf")

        if not os.path.isfile(config_path):
            logging.error("rclone config file %s not found", config_path)
            return None

        config = configparser.ConfigParser()
        config.read(config_path)

        if remote_name not in config:
            logging.error("rclone remote %s not found in %s", remote_name, config_path)
            return None

        return config[remote_name].get('type')


def check_darwin(cfg):
    """Return whether a transfer's SSH server runs macOS (Darwin).

    Runs ``uname -s`` on the server over SSH, using ``sshpass`` when the
    transfer doesn't use a key. rsync on macOS doesn't support
    ``--protect-args``.

    Args:
        cfg: Transfer configuration with ``sshServer``, ``sshUser``,
            ``sshUseKey`` and ``sshPass``.

    Returns:
        bool: ``True`` if the server reports ``Darwin``; ``False`` otherwise,
        including when the SSH command fails.
    """

    cfg = normalize_transfer_config(cfg)
    cmd = ['ssh', f"{cfg['sshUser']}@{cfg['sshServer']}", "uname -s"]

    try:
        with sshpass_command(cmd, cfg) as cmd:
            logging.debug("check_darwin cmd: %s", ' '.join(cmd))
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        return any(line.strip() == 'Darwin' for line in proc.stdout.splitlines())
    except (subprocess.SubprocessError, OSError) as exc:
        logging.error("SSH command to check for Darwin (macOS) failed: %s", str(exc))
        return False


@contextmanager
def smb_credentials_file(cfg):
    """Write a transfer's SMB username and password to a temporary credentials file.

    ``mount.cifs`` (``credentials=``) and ``smbclient`` (``-A``) read the
    login from the file, which keeps the password off the command line: a
    failed command's error text, and ``ps``, would show it there (#424). The
    file is readable by its owner only and deleted on exit.

    Args:
        cfg: Transfer configuration with ``smbUser`` and ``smbPass``.

    Yields:
        str: Path of the credentials file.
    """
    with _secret_file(f"username={cfg['smbUser']}\npassword={cfg.get('smbPass') or ''}\n",
                      'openvdm_smb_') as path:
        yield path


@contextmanager
def ssh_password_file(password):
    """Write an SSH password to a temporary file for ``sshpass -f``.

    Keeps the password off the command line, where ``ps`` and a failed
    command's error text would show it (#426). The file is readable by its
    owner only and deleted on exit.

    Args:
        password: The SSH password; ``None`` is written as an empty password.

    Yields:
        str: Path of the password file.
    """
    with _secret_file(f"{password or ''}\n", 'openvdm_ssh_') as path:
        yield path


@contextmanager
def sshpass_command(cmd, cfg):
    """Prefix a command with ``sshpass -f`` when a transfer logs in to SSH with a password.

    Use as ``with sshpass_command(cmd, cfg) as cmd:`` and run the command
    inside the block; the password file is deleted when it ends.

    Args:
        cmd: The command (``ssh``, or ``rsync -e ssh``) as an argument list.
        cfg: Transfer configuration with ``sshUseKey`` and ``sshPass``.

    Yields:
        list[str]: *cmd* prefixed with ``sshpass -f <file>`` if ``sshUseKey``
        is 0, otherwise *cmd* unchanged.
    """
    if normalize_transfer_config(cfg).get('sshUseKey') != 0:
        yield cmd
        return
    with ssh_password_file(cfg.get('sshPass')) as path:
        yield ['sshpass', '-f', path] + cmd


@contextmanager
def _secret_file(content, prefix):
    """Write *content* to a temporary file readable by its owner only, deleted on exit.

    Args:
        content: The text to write.
        prefix: The file name's prefix.

    Yields:
        str: Path of the file.
    """
    fd, path = tempfile.mkstemp(prefix=prefix)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(content)
        yield path
    finally:
        os.remove(path)


# smbclient errors that mean the server didn't answer, not that it refused the
# login: version detection tries again after one of these (#727)
SMB_TRANSIENT_ERRORS = re.compile(
    r'NT_STATUS_(IO_TIMEOUT|HOST_UNREACHABLE|NETWORK_UNREACHABLE|CONNECTION_REFUSED'
    r'|CONNECTION_RESET|CONNECTION_DISCONNECTED|CONNECTION_ABORTED)')

# Seconds between version detection's attempts (#727)
SMB_RETRY_DELAY = 5


def detect_smb_version(cfg, attempts=2):
    """Detect which SMB protocol version to mount a transfer's server with.

    Lists the server's shares with ``smbclient`` (as guest if ``smbUser`` is
    ``'guest'``). Windows XP-era servers (``OS=[Windows 5.1]``) get ``'1.0'``;
    all others get ``'2.1'``. The login is passed in a credentials file
    (:func:`smb_credentials_file`), not on the command line.

    When the server doesn't answer (a timeout, or an ``NT_STATUS`` error in
    :data:`SMB_TRANSIENT_ERRORS`), the listing is tried again after
    :data:`SMB_RETRY_DELAY` seconds, up to *attempts* times in all, so a short
    network drop doesn't fail the transfer. A refused login isn't tried again,
    which could lock the account (#727).

    Args:
        cfg: Transfer configuration with ``smbServer``, ``smbDomain``,
            ``smbUser`` and ``smbPass``.
        attempts: How many times to list the server's shares before giving up.

    Returns:
        tuple[str | None, str]: ``(version, "")`` on success, or ``(None,
        detail)`` with the error output if the server can't be reached or
        authentication fails.
    """
    attempt = 1
    while True:
        version, detail, transient = _detect_smb_version_once(cfg)
        if version or not transient or attempt >= attempts:
            return version, detail
        logging.warning("SMB server %s didn't answer (%s); trying again in %s s",
                        cfg['smbServer'], detail, SMB_RETRY_DELAY)
        time.sleep(SMB_RETRY_DELAY)
        attempt += 1


def _detect_smb_version_once(cfg):
    """List a server's shares once for :func:`detect_smb_version`.

    Returns:
        tuple[str | None, str, bool]: The version (``None`` on failure), the
        error output, and whether the failure means the server didn't answer.
    """
    cmd = ['smbclient', '-L', cfg['smbServer'], '-W', cfg['smbDomain'], '-m', 'SMB2', '-g']

    try:
        if cfg.get('smbUser') == 'guest':
            proc = _run_smbclient(cmd + ['-N'])
        else:
            with smb_credentials_file(cfg) as credentials:
                proc = _run_smbclient(cmd + ['-A', credentials])

        if proc.returncode != 0 or "NT_STATUS" in proc.stderr or "failed" in proc.stderr.lower():
            detail = proc.stderr.strip()
            logging.error("Failed to connect to SMB server: %s", detail)
            return None, detail, bool(SMB_TRANSIENT_ERRORS.search(detail))

        for line in proc.stdout.splitlines():
            if line.startswith('OS=[Windows 5.1]'):
                return '1.0', "", False
        return '2.1', "", False

    except subprocess.TimeoutExpired as exc:
        detail = str(exc)
        logging.error("SMB version detection failed: %s", detail)
        return None, detail, True
    except (subprocess.SubprocessError, OSError) as exc:
        detail = str(exc)
        logging.error("SMB version detection failed: %s", detail)
        return None, detail, False


def smb_server_failure(cfg, detail):
    """Return the reason for an SMB server that version detection couldn't reach.

    The same reason in Test Setup, the test at the start of each run and the
    transfer itself (#727).

    Args:
        cfg: Transfer configuration with ``smbServer`` and ``smbUser``.
        detail: The error from :func:`detect_smb_version`, or ``""``.

    Returns:
        str: "Could not connect to SMB server: <server> as <user>", followed by
        the error if there is one.
    """
    reason = f"Could not connect to SMB server: {cfg['smbServer']} as {cfg['smbUser']}"
    return f"{reason} — {detail}" if detail else reason


def _run_smbclient(cmd):
    """Run an ``smbclient`` command with a 10 s timeout and return the completed process."""
    logging.debug("detect_smb_version cmd: %s", ' '.join(cmd))
    return subprocess.run(cmd, capture_output=True, text=True, timeout=10)


def mount_smb_share(cfg, mntpoint, smb_version):
    """Mount a transfer's SMB share (CIFS) on a local directory.

    The share is mounted read-write if the transfer removes source files
    (``removeSourceFiles``), otherwise read-only. The login is passed in a
    credentials file (:func:`smb_credentials_file`), not on the command line,
    which also lets a password contain commas. On failure the mount point is
    unmounted again. Requires root.

    Args:
        cfg: Transfer configuration with ``smbServer`` (the share path),
            ``smbDomain``, ``smbUser`` and ``smbPass``.
        mntpoint: Existing local directory to mount the share on.
        smb_version: SMB protocol version, from :func:`detect_smb_version`.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with the error output.
    """

    cfg = normalize_transfer_config(cfg)
    # Logic handles if cfg is a cst or cdt
    read_write = 'rw' if cfg.get('removeSourceFiles', 1) == 1 else 'ro'

    opts = f"{read_write},domain={cfg['smbDomain']},vers={smb_version}"

    try:
        if cfg['smbUser'] == 'guest':
            _run_mount(cfg, mntpoint, opts + ",guest")
        else:
            # The login goes in a credentials file, off the command line (#424)
            with smb_credentials_file(cfg) as credentials:
                _run_mount(cfg, mntpoint, opts + f",credentials={credentials}")
        logging.info("Successfully mounted %s to %s", cfg['smbServer'], mntpoint)
        return True, ""
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or '').strip() or str(exc)
    except OSError as exc:
        detail = str(exc)

    logging.error("Failed to mount SMB share: %s.  Are you running as root?", detail)

    # Try to unmount in case of partial mount
    subprocess.run(['umount', mntpoint], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return False, detail


def _run_mount(cfg, mntpoint, opts):
    """Run ``mount -t cifs`` for a transfer's share.

    Raises:
        subprocess.CalledProcessError: If ``mount`` fails.
    """
    cmd = ['mount', '-t', 'cifs', cfg['smbServer'], mntpoint, '-o', opts]
    logging.debug("mount_smb_share cmd: %s", ' '.join(cmd))
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def build_rsync_command(flags, extra_args, source_dir, dest_dir, include_filepath,
                        exclude_filepath=None):
    """Build an rsync command line as an argument list for ``subprocess``.

    Args:
        flags: rsync options, e.g. from :func:`build_rsync_options`.
        extra_args: Additional arguments added after *flags*, or ``None``.
        source_dir: The source path.
        dest_dir: The destination path, or ``None`` to list *source_dir* only.
        include_filepath: File listing the files to transfer (passed as
            ``--files-from``), or ``None``.
        exclude_filepath: File listing patterns to skip (passed as
            ``--exclude-from``), or ``None``.

    Returns:
        list[str]: The command, starting with ``rsync``.
    """

    cmd = ['rsync'] + flags
    if extra_args is not None:
        cmd += extra_args

    if include_filepath is not None:
        cmd.append(f"--files-from={include_filepath}")

    if exclude_filepath is not None:
        cmd.append(f"--exclude-from={exclude_filepath}")

    cmd += [source_dir] if dest_dir is None else [source_dir, dest_dir]
    return cmd


def build_rclone_command(copy_sync: str, flags: Optional[list], extra_args: Optional[list],
                         source_dir: str, dest_dir: str, include_filepath: Optional[str] = None,
                         exclude_filepath: Optional[str] = None) -> list:
    """Build an rclone copy or sync command line as an argument list for ``subprocess``.

    Both directories get exactly one trailing ``/``.

    Args:
        copy_sync: ``'copy'`` or ``'sync'``, e.g. from :func:`build_rclone_options`.
        flags: rclone options, e.g. from :func:`build_rclone_options`, or ``None``.
        extra_args: Additional arguments added after *flags* (e.g.
            ``['--config', path]``), or ``None``.
        source_dir: The source path.
        dest_dir: The destination path or ``remote:path``.
        include_filepath: File listing the files to transfer (passed as
            ``--files-from``), or ``None``.
        exclude_filepath: File listing patterns to skip (passed as
            ``--exclude-from``), or ``None``.

    Returns:
        list[str]: The command, starting with ``rclone``.

    Raises:
        ValueError: If *copy_sync* isn't ``'copy'`` or ``'sync'``.
    """

    if copy_sync not in ('copy', 'sync'):
        raise ValueError("Rclone type has to be 'copy' or 'sync'")

    cmd = ['rclone', copy_sync, source_dir.rstrip('/') + '/', dest_dir.rstrip('/') + '/']
    if flags is not None:
        cmd += flags

    if extra_args is not None:
        cmd += extra_args

    if include_filepath is not None:
        cmd += ["--files-from", include_filepath]

    if exclude_filepath is not None:
        cmd += ["--exclude-from", exclude_filepath]

    return cmd


def rsync_dest_path(server: str, dest_dir: str) -> str:
    """Join an rsync server and a cruise data transfer's destination directory.

    The CDT form saves an rsync ``destDir`` relative to the module (``backups``),
    so it can't be appended to the server as is (#228).

    Args:
        server: rsync server, as ``host/module``.
        dest_dir: Directory within the module, with or without a leading ``/``;
            blank or ``/`` for the module's top level.

    Returns:
        str: ``host/module`` or ``host/module/dest_dir``, joined with one ``/``.
    """

    dest_dir = (dest_dir or '').strip('/')
    return f"{server.rstrip('/')}/{dest_dir}" if dest_dir else server.rstrip('/')


def test_rsync_connection(server, user, password_file=None):
    """Test that an rsync server accepts the transfer's credentials.

    Args:
        server: rsync server, as ``host`` or ``host/module``.
        user: rsync username.
        password_file: File holding the rsync password, or ``None``.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with the error output.
    """

    flags = ['--no-motd', '--contimeout=5']
    extra_args = None

    if password_file is not None:
        extra_args = [f'--password-file={password_file}']

    cmd = build_rsync_command(flags, extra_args, f'rsync://{user}@{server}', None, None)

    logging.debug("test_rsync_connection cmd: %s", ' '.join(cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode not in [0, 24]:
            detail = proc.stderr.strip()
            logging.error("rsync connection test failed: %s", detail)
            return False, detail
        return True, ""
    except Exception as exc:
        detail = str(exc)
        logging.error("rsync connection test failed: %s", detail)
        return False, detail


def rsync_listing_dirs(listing: str, pattern: str) -> list:
    """Return the directories in an rsync listing whose names match a wildcard pattern.

    Parses what ``rsync`` prints when it lists a directory's contents (a
    source ending in ``/`` and no destination): one line per entry with its
    permissions, size, date, time and name. Only entries listed as
    directories (``d``) count, so a symbolic link to a directory doesn't.
    The collection system transfer expands a wildcard source with it, and the
    Source Test checks that one matches (#725).

    Args:
        listing: rsync's output.
        pattern: ``fnmatch`` pattern for the directory names, e.g. ``ODT2601*``.

    Returns:
        list[str]: The matching directory names, sorted.
    """
    matches = []
    for line in listing.splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        file_or_dir, _, _, _, name = parts
        if file_or_dir.startswith('d') and name not in ('.', '..') and fnmatch.fnmatch(name, pattern):
            matches.append(name)
    return sorted(matches)


def list_rsync_matching_dirs(server: str, user: str, parent: str, pattern: str,
                             password_file: Optional[str] = None) -> tuple:
    """List the directories on an rsync server that match a wildcard source.

    Lists *parent* with the same connection options as
    :func:`test_rsync_connection` and keeps the directories whose names match
    *pattern* (:func:`rsync_listing_dirs`) (#725).

    Args:
        server: rsync server, as ``host`` or ``host/module``.
        user: rsync username.
        parent: The wildcard source's parent directory within the module.
        pattern: The wildcard source's last component, e.g. ``ODT2601*``.
        password_file: File holding the rsync password, or ``None``.

    Returns:
        tuple[bool, list | str]: ``(True, names)`` with the matching directory
        names (possibly none), or ``(False, detail)`` with the error output if
        *parent* can't be listed.
    """
    flags = ['--no-motd', '--contimeout=5']
    extra_args = [f'--password-file={password_file}'] if password_file is not None else None
    source = f"rsync://{user}@{server}{parent.rstrip('/')}/"
    cmd = build_rsync_command(flags, extra_args, source, None, None)

    logging.debug("list_rsync_matching_dirs cmd: %s", ' '.join(cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
    except (subprocess.SubprocessError, OSError) as exc:
        logging.error("rsync listing of %s failed: %s", parent, exc)
        return False, str(exc)
    if proc.returncode not in [0, 24]:
        detail = proc.stderr.strip()
        logging.error("rsync listing of %s failed: %s", parent, detail)
        return False, detail
    return True, rsync_listing_dirs(proc.stdout, pattern)


def test_rsync_write_access(server, user, tmpdir, password_file=None):
    """Test that the transfer can write to an rsync server.

    Uploads a ``write_test.txt`` file, then deletes it again by syncing an
    empty directory with ``--delete`` and a filter that only matches that file
    (#233). A failed delete is logged as a warning but doesn't fail the test,
    since the write worked.

    Args:
        server: rsync server, as ``host`` or ``host/module``.
        user: rsync username.
        tmpdir: Local temporary directory to create the test file in.
        password_file: File holding the rsync password, or ``None``.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with the error output.
    """

    flags = ['--no-motd', '--contimeout=5']

    if password_file is not None:
        flags.extend([f'--password-file={password_file}'])

    write_test_dir = os.path.join(tmpdir, "write_test")
    os.mkdir(write_test_dir)
    write_test_file = os.path.join(write_test_dir, 'write_test.txt')

    with open(write_test_file, 'w', encoding='utf-8') as f:
        f.write("this is a write test file used by OpenVDM to determine if destination is writable")

    cmd = build_rsync_command(flags, ['--remove-source-files'], write_test_file, f'rsync://{user}@{server}', None)

    logging.debug("test_rsync_write_access cmd: %s", ' '.join(cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode not in [0, 24]:
            detail = proc.stderr.strip()
            logging.error("rsync write test failed: %s", detail)
            return False, detail
    except Exception as exc:
        detail = str(exc)
        logging.error("rsync write test failed: %s", detail)
        return False, detail

    # rsync can't delete a remote file directly: sync an empty directory to
    # the destination (--dirs: that directory only), deleting only the test file
    empty_dir = os.path.join(tmpdir, "write_test_empty")
    os.mkdir(empty_dir)
    cmd = build_rsync_command(flags, ['--dirs', '--delete', '--include=/write_test.txt', '--exclude=*'],
                              f'{empty_dir}/', f'rsync://{user}@{server.rstrip("/")}/', None)

    logging.debug("test_rsync_write_access cleanup cmd: %s", ' '.join(cmd))
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode not in [0, 24]:
            logging.warning("Could not delete write_test.txt from rsync://%s: %s", server, proc.stderr.strip())
    except Exception as exc:
        logging.warning("Could not delete write_test.txt from rsync://%s: %s", server, exc)

    return True, ""


def build_ssh_command(flags, user, server, post_cmd, passwd_file, use_pubkey):
    """Build an ssh command line as an argument list for ``subprocess``.

    Both forms use a 5 s connection timeout and skip host key checking. With a
    key the command runs in batch mode; with a password it's prefixed with
    ``sshpass -f`` and public-key authentication is disabled.

    Args:
        flags: Extra ssh options, or ``None``.
        user: SSH username.
        server: SSH server hostname or address.
        post_cmd: Command to run on the server.
        passwd_file: File holding the SSH password, from
            :func:`ssh_password_file`; ignored when *use_pubkey* is true.
        use_pubkey: Authenticate with the local user's SSH key instead of a
            password.

    Returns:
        list[str]: The command.

    Raises:
        ValueError: If there's no password file and *use_pubkey* is false.
    """

    if not passwd_file and use_pubkey is False:
        raise ValueError("Must specify either a passwd_file or use_pubkey")

    cmd = ['ssh', '-o', 'StrictHostKeyChecking=no', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=5'] if use_pubkey else ['sshpass', '-f', passwd_file, 'ssh', '-o', 'PubkeyAuthentication=no','-o', 'StrictHostKeyChecking=no', '-o', 'ConnectTimeout=5']
    cmd += flags or []
    cmd += [f'{user}@{server}', post_cmd]
    return cmd


def _run_ssh_test(post_cmd, user, server, passwd, use_pubkey, label):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Run a command on an SSH server for a connection test.

    Like :func:`_run_ssh_command`, without the command's output.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with the error output.

    Raises:
        ValueError: If there's no password and *use_pubkey* is false.
    """
    success, output = _run_ssh_command(post_cmd, user, server, passwd, use_pubkey, label)
    return success, "" if success else output


def _run_ssh_command(post_cmd, user, server, passwd, use_pubkey, label):  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Run a command on an SSH server for a connection test and return its output.

    The password, if used, is passed to ``sshpass`` in a file
    (:func:`ssh_password_file`), not on the command line (#426).

    Args:
        post_cmd: Command to run on the server.
        user: SSH username.
        server: SSH server hostname or address.
        passwd: SSH password; ignored when *use_pubkey* is true.
        use_pubkey: Authenticate with the local user's SSH key instead of a
            password.
        label: The test's name for log messages, e.g. ``"SSH connection test"``.

    Returns:
        tuple[bool, str]: ``(True, stdout)`` on success, or ``(False,
        detail)`` with the error output.

    Raises:
        ValueError: If there's no password and *use_pubkey* is false.
    """

    if not passwd and use_pubkey is False:
        raise ValueError("Must specify either a passwd or use_pubkey")

    try:
        with nullcontext() if use_pubkey else ssh_password_file(passwd) as passwd_file:
            cmd = build_ssh_command(None, user, server, post_cmd, passwd_file, use_pubkey)
            logging.debug("%s cmd: %s", label, ' '.join(cmd))
            proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            detail = proc.stderr.strip()
            logging.error("%s failed (exit %s): %s", label, proc.returncode, detail)
            return False, detail
    except Exception as exc:
        detail = str(exc)
        logging.error("%s failed: %s", label, detail)
        return False, detail
    return True, proc.stdout


def test_ssh_connection(server, user, passwd, use_pubkey):
    """Test that an SSH server accepts the transfer's credentials.

    Args:
        server: SSH server hostname or address.
        user: SSH username.
        passwd: SSH password; ignored when *use_pubkey* is true.
        use_pubkey: Authenticate with the local user's SSH key instead of a
            password.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with the error output.
    """

    return _run_ssh_test('ls', user, server, passwd, use_pubkey, "SSH connection test")


def test_ssh_remote_directory(server, user, remote_dir, passwd, use_pubkey):
    """Test that a directory exists on an SSH server.

    Args:
        server: SSH server hostname or address.
        user: SSH username.
        remote_dir: Absolute path of the directory on the server.
        passwd: SSH password; ignored when *use_pubkey* is true.
        use_pubkey: Authenticate with the local user's SSH key instead of a
            password.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with the error output.
    """

    return _run_ssh_test(f'ls "{remote_dir}"', user, server, passwd, use_pubkey,
                         "SSH destination test")


def list_ssh_matching_dirs(server: str, user: str, parent: str, pattern: str,
                           passwd: Optional[str], use_pubkey: bool) -> tuple:  # pylint: disable=too-many-arguments,too-many-positional-arguments
    """List the directories on an SSH server that match a wildcard source.

    Runs ``ls -1Ap`` on *parent*, which marks directories with a trailing
    ``/`` (a symbolic link to a directory isn't marked, as the transfer's rsync
    listing doesn't count it either), and keeps the directories whose names
    match *pattern* (#725).

    Args:
        server: SSH server hostname or address.
        user: SSH username.
        parent: Absolute path of the wildcard source's parent directory.
        pattern: The wildcard source's last component, e.g. ``ODT2601*``.
        passwd: SSH password; ignored when *use_pubkey* is true.
        use_pubkey: Authenticate with the local user's SSH key instead of a
            password.

    Returns:
        tuple[bool, list | str]: ``(True, names)`` with the matching directory
        names (possibly none), or ``(False, detail)`` with the error output if
        *parent* can't be listed.

    Raises:
        ValueError: If there's no password and *use_pubkey* is false.
    """
    success, output = _run_ssh_command(f'ls -1Ap "{parent}"', user, server, passwd, use_pubkey,
                                       "SSH source listing")
    if not success:
        return False, output
    names = [line[:-1] for line in output.splitlines() if line.endswith('/')]
    return True, sorted(name for name in names
                        if name not in ('./', '../') and fnmatch.fnmatch(name, pattern))


def test_ssh_write_access(server, user, dest_dir, passwd, use_pubkey):
    """Test that the transfer can create and delete a file in a directory on an SSH server.

    Args:
        server: SSH server hostname or address.
        user: SSH username.
        dest_dir: Absolute path of the directory on the server.
        passwd: SSH password; ignored when *use_pubkey* is true.
        use_pubkey: Authenticate with the local user's SSH key instead of a
            password.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with the error output.
    """

    test_file = os.path.join(dest_dir, 'writeTest.txt')
    success, detail = _run_ssh_test(f"touch {test_file}", user, server, passwd, use_pubkey,
                                    "SSH write test")
    if not success:
        return False, detail
    return _run_ssh_test(f"rm {test_file}", user, server, passwd, use_pubkey,
                         "SSH write test cleanup")


# OpenSSH's default private keys in ~/.ssh, in the order ssh tries them
DEFAULT_SSH_IDENTITIES = ('id_rsa', 'id_ecdsa', 'id_ecdsa_sk', 'id_ed25519', 'id_ed25519_sk',
                          'id_xmss', 'id_dsa')


def _ssh_host_matches(patterns: list, host: str) -> bool:
    """Return True if ssh_config host patterns match *host*.

    As ssh does: patterns may use ``*`` and ``?``, matching is case-sensitive,
    and a matching negated pattern (``!pattern``) rules them out.
    """
    matched = False
    for pattern in patterns:
        negated = pattern.startswith('!')
        if fnmatch.fnmatchcase(host, pattern.lstrip('!')):
            if negated:
                return False
            matched = True
    return matched


def ssh_identity_file(host: str, user: str = '', ssh_dir: Optional[str] = None) -> Optional[str]:
    """Return the private key ssh would use to log in to *host*.

    The first ``IdentityFile`` that exists in the ``Host`` blocks of
    ``~/.ssh/config`` (and ``Match all`` / ``Match host`` blocks) that match
    *host*, with ``*``/``?`` wildcards, ``!`` negation, case-insensitive
    keywords, ``keyword value`` or ``keyword=value``, ``~`` and the
    ``%d %h %r %u %%`` tokens; or else the first of OpenSSH's default keys
    that exists (``id_rsa``, ``id_ecdsa``, ``id_ed25519`` ...). Other ``Match``
    criteria aren't evaluated, so those blocks are skipped, and ``Include``
    isn't followed (#340).

    Args:
        host: The SSH server, as given in the transfer (``sshServer``).
        user: The remote user (``sshUser``), for the ``%r`` token.
        ssh_dir: The ``.ssh`` directory to use; defaults to ``~/.ssh``.

    Returns:
        The key's path, or ``None`` if there's no key.
    """
    home = os.path.expanduser('~')
    ssh_dir = ssh_dir or os.path.join(home, '.ssh')
    tokens = {'d': home, 'h': host, 'r': user, 'u': os.environ.get('USER', ''), '%': '%'}

    configured = []
    config_path = os.path.join(ssh_dir, 'config')
    if os.path.isfile(config_path):
        applies = True  # options before the first Host line apply to every host
        with open(config_path, encoding='utf-8', errors='replace') as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                parts = re.split(r'\s*=\s*|\s+', line, maxsplit=1)
                keyword, value = parts[0].lower(), (parts[1].strip() if len(parts) > 1 else '')
                if keyword == 'host':
                    applies = _ssh_host_matches(value.split(), host)
                elif keyword == 'match':
                    # "Match all" and "Match host a,b,!c"; other criteria aren't evaluated
                    criteria = value.split()
                    if criteria and criteria[0].lower() == 'all' and len(criteria) == 1:
                        applies = True
                    elif len(criteria) == 2 and criteria[0].lower() == 'host':
                        applies = _ssh_host_matches(criteria[1].split(','), host)
                    else:
                        applies = False
                elif keyword == 'identityfile' and applies and value:
                    value = re.sub(r'%(.)', lambda m: tokens.get(m.group(1), m.group(0)), value.strip('"'))
                    if value.startswith('~'):
                        value = home + value[1:]
                    configured.append(value if os.path.isabs(value) else os.path.join(home, value))

    for path in configured + [os.path.join(ssh_dir, name) for name in DEFAULT_SSH_IDENTITIES]:
        if os.path.isfile(path):
            return path
    return None


def build_rclone_config_for_ssh(cfg, rclone_config):
    """Write an rclone SFTP remote for a transfer's SSH server to a config file.

    The remote authenticates with the transfer's password (obscured with
    ``rclone obscure``) or, when ``sshUseKey`` is set, with the private key
    ssh would use for the host (``ssh_identity_file()``).

    Args:
        cfg: Transfer configuration with ``sshServer``, ``sshUser``,
            ``sshUseKey`` and ``sshPass``.
        rclone_config: Path of the rclone config file to write.

    Returns:
        The remote's name: the SSH server with ``.`` replaced by ``_``.

    Raises:
        subprocess.CalledProcessError: If ``rclone obscure`` fails.
        FileNotFoundError: If ``sshUseKey`` is set and there's no SSH key.
    """
    cfg = normalize_transfer_config(cfg)
    target_host = cfg["sshServer"]
    rclone_remote = target_host.replace('.','_')

    # Build rclone config section
    out = configparser.ConfigParser()
    out[rclone_remote] = {
        "type": "sftp",
        "host": target_host,
        "user": cfg["sshUser"]
    }

    # If password provided, obscure it; otherwise use key file
    if cfg["sshUseKey"] == 0:
        try:
            # Read from stdin: on the command line, a failure's error text
            # would show the password (#424)
            result = subprocess.run(
                ["rclone", "obscure", "-"],
                input=cfg["sshPass"],
                capture_output=True,
                text=True,
                check=True,
            )
            obscured_pass = result.stdout.strip()
            out[rclone_remote]["pass"] = obscured_pass
        except subprocess.CalledProcessError as e:
            logging.error("Failed to obscure password with rclone: %s", e)
            raise
    else:
        identity_file = ssh_identity_file(target_host, cfg["sshUser"])
        if identity_file is None:
            raise FileNotFoundError(
                f"No SSH key for {target_host}: none configured in ~/.ssh/config and none of "
                f"~/.ssh/{', '.join(DEFAULT_SSH_IDENTITIES)} exists")
        out[rclone_remote]["key_file"] = identity_file

    # Print for debugging; the obscured password can be revealed with
    # "rclone reveal", so it's masked (#430)
    logging.debug(f"[{rclone_remote}]")
    for k, v in out[rclone_remote].items():
        logging.debug(f"{k} = {'****' if k == 'pass' else v}")

    # Write config, overwriting existing file
    with open(rclone_config, "w") as f:
        out.write(f)

    return rclone_remote


# Keep connection tests quick when a server can't be reached; by default rclone
# retries for minutes.
RCLONE_TEST_FLAGS = ['--contimeout', '15s', '--timeout', '30s',
                     '--retries', '1', '--low-level-retries', '1']

FTP_REMOTE = 'ftp_source'

# How long mount_ftp_source() waits for the mount to appear
FTP_MOUNT_TIMEOUT = 30


def rclone_error(stderr: str) -> str:
    """Return rclone's last error line, without its timestamp/level prefix.

    Args:
        stderr: rclone's error output.

    Returns:
        The last non-empty line, or a placeholder if there is none.
    """
    lines = [line.strip() for line in (stderr or '').splitlines() if line.strip()]
    if not lines:
        return 'rclone failed with no error message'
    # Fatal errors ("Failed to ...") have a timestamp but no level
    return re.sub(r'^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}\s+(?:[A-Z]+\s*:\s*)?', '', lines[-1])


FTP_DEFAULT_PORT = 21


def split_ftp_server(value: str) -> tuple:
    """Split an FTP Server field into host and port.

    The field is ``host``, ``host:port``, ``[ipv6]:port`` or a bare IPv6
    address; the port defaults to 21 (#224).

    Args:
        value: The transfer's ``ftpServer``.

    Returns:
        tuple[str, int]: The host (IPv6 without brackets) and the port.

    Raises:
        ValueError: If the port isn't a number from 1 to 65535, or the
            brackets of an IPv6 address don't match.
    """
    value = (value or '').strip()
    if value.startswith('['):
        match = re.match(r'^\[([^\]]+)\](?::(\d*))?$', value)
        if not match:
            raise ValueError(f"Invalid FTP server: {value}")
        host, port = match.group(1), match.group(2)
    elif value.count(':') == 1:
        host, port = value.split(':')
    else:
        host, port = value, None   # hostname, IPv4, or bare IPv6 (default port)

    if port is None or port == '':
        return host, FTP_DEFAULT_PORT
    if not port.isdigit() or not 1 <= int(port) <= 65535:
        raise ValueError(f"Invalid FTP port in {value}: must be a number from 1 to 65535")
    return host, int(port)


def ftp_server_label(value: str) -> str:
    """Return an FTP Server field as ``host:port``, for messages.

    Args:
        value: The transfer's ``ftpServer``.

    Returns:
        ``host:port`` (``[ipv6]:port``), or *value* unchanged if it can't
        be parsed.
    """
    try:
        host, port = split_ftp_server(value)
    except ValueError:
        return value
    return f"[{host}]:{port}" if ':' in host else f"{host}:{port}"


def build_rclone_config_for_ftp(cfg: dict, rclone_config: str) -> str:
    """Write an rclone FTP remote for a transfer's FTP server to a config file.

    The password is obscured with ``rclone obscure``, reading it from stdin so
    it doesn't appear in the process list. Anonymous access without a
    password uses the conventional password ``anonymous``.

    Args:
        cfg: Transfer configuration with ``ftpServer`` (``host[:port]``, see
            :func:`split_ftp_server`), ``ftpUser`` and ``ftpPass``.
        rclone_config: Path of the rclone config file to write.

    Returns:
        The remote's name, :data:`FTP_REMOTE`.

    Raises:
        subprocess.CalledProcessError: If ``rclone obscure`` fails.
        ValueError: If ``ftpServer`` has an invalid port.
    """
    cfg = normalize_transfer_config(cfg)
    host, port = split_ftp_server(cfg["ftpServer"])

    out = configparser.ConfigParser()
    out[FTP_REMOTE] = {
        "type": "ftp",
        # rclone joins host and port with ":", so an IPv6 host needs brackets
        "host": f"[{host}]" if ':' in host else host,
        "port": str(port),
        "user": cfg.get("ftpUser") or "anonymous",
    }

    password = cfg.get("ftpPass") or ("anonymous" if out[FTP_REMOTE]["user"] == "anonymous" else "")
    if password:
        result = subprocess.run(["rclone", "obscure", "-"], input=password,
                                capture_output=True, text=True, check=True)
        out[FTP_REMOTE]["pass"] = result.stdout.strip()

    with open(rclone_config, "w", encoding="utf-8") as f:
        out.write(f)
    os.chmod(rclone_config, 0o600)

    return FTP_REMOTE


def test_ftp_connection(rclone_config: str, remote: str, path: str = '/') -> tuple:
    """Test logging in to an FTP server by listing a directory.

    List the directory the transfer will use (see :func:`ftp_mount_base`)
    rather than ``/``, which some accounts can't list (#209). A failure
    whose detail says the directory wasn't found (rclone's ``directory not
    found``, or the server's own wording such as ``No such directory``) means
    the login worked but *path* can't be listed.

    Args:
        rclone_config: rclone config file, from :func:`build_rclone_config_for_ftp`.
        remote: Name of the FTP remote in *rclone_config*.
        path: Directory on the server to list.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with rclone's error.
    """
    cmd = ['rclone', 'lsf', f'{remote}:{path}', '--config', rclone_config,
           '--max-depth', '1'] + RCLONE_TEST_FLAGS
    try:
        subprocess.run(cmd, capture_output=True, text=True, check=True)
        return True, ""
    except subprocess.CalledProcessError as exc:
        return False, _ftp_rclone_error(exc.stderr)
    except FileNotFoundError:
        return False, 'rclone is not installed'


def ere_escape(text: str) -> str:
    """Escape *text* for use as a literal in a POSIX extended regular expression.

    For ``pkill -f``/``pgrep -f`` patterns (#242). :func:`re.escape` isn't
    suitable: it also escapes characters such as ``-``, ``#`` and ``~``, and a
    backslash before a character that isn't special is undefined in POSIX
    regular expressions.

    Args:
        text: The literal text.

    Returns:
        *text* with every POSIX ERE special character backslash-escaped.
    """
    return re.sub(r'([\\.\[\]()*+?{}|^$])', r'\\\1', text)


def ftp_mount_base(source_dir: str) -> str:
    """Return the FTP directory to mount for a source directory.

    The source directory itself, or for a wildcard source (wildcards only in
    the last component) its parent. Mounting the server root instead would
    need the account to be able to list ``/`` and every directory down to
    the source, which some servers don't allow (#209).

    Args:
        source_dir: The transfer's source directory on the FTP server.

    Returns:
        The absolute directory to mount.
    """
    base = os.path.dirname(source_dir) if has_wildcard(os.path.basename(source_dir)) else source_dir
    return '/' + base.strip('/') if base.strip('/') else '/'


def mount_path(mntpoint: str, path: str, mount_base: str = None) -> str:
    """Return where *path* on the remote is in a mount of *mount_base*.

    Args:
        mntpoint: Local mount point.
        path: Path on the remote (FTP) or within the share (SMB).
        mount_base: Remote directory mounted at *mntpoint*; ``None`` (or
            ``/``) when the root of the server or share is mounted.

    Returns:
        The local path.
    """
    if not mount_base or mount_base == '/':
        return os.path.join(mntpoint, path.lstrip('/'))
    rel = os.path.relpath('/' + path.strip('/'), mount_base)
    return mntpoint if rel == '.' else os.path.join(mntpoint, rel)


def _ftp_rclone_error(stderr: str) -> str:
    """Return rclone's error for an FTP remote, without the internal remote name.

    Drops the ``Failed to create file system for "ftp_source:/": `` prefix,
    which only names :data:`FTP_REMOTE`.
    """
    return re.sub(r'^Failed to create file system for "[^"]*": (NewFs: )?', '',
                  rclone_error(stderr))


def _rfc3339_to_epoch(value: str) -> float:
    """Convert an rclone ``ModTime`` (RFC 3339, up to nanoseconds) to seconds since the epoch.

    Args:
        value: e.g. ``2019-08-11T19:03:35Z`` or ``2019-08-11T19:03:35.123456789-04:00``.

    Returns:
        The time as a Unix timestamp.

    Raises:
        ValueError: If *value* isn't in that format.
    """
    match = re.match(r'^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?(Z|[+-]\d\d:\d\d)$', value)
    if not match:
        raise ValueError(f"Unrecognized time: {value}")
    base, fraction, zone = match.groups()
    seconds = calendar.timegm(datetime.strptime(base, '%Y-%m-%dT%H:%M:%S').timetuple())
    if fraction:
        seconds += float(f"0.{fraction}")
    if zone != 'Z':
        sign = 1 if zone[0] == '+' else -1
        seconds -= sign * (int(zone[1:3]) * 3600 + int(zone[4:6]) * 60)
    return seconds


def list_ftp_source(rclone_config: str, remote: str, source_dir: str,
                    exclude_patterns: Optional[list] = None, with_dirs: bool = False) -> tuple:
    """List every file under an FTP source directory with one ``rclone lsjson -R``.

    Listing through the rclone mount would ``stat`` each file over FTP, and
    shows a subdirectory the server refuses to list as empty. ``lsjson``
    lists each directory once and fails on such errors, so a listing that
    can't be trusted fails the transfer instead of looking like missing files
    (#206, #208).

    Args:
        rclone_config: rclone config file, from :func:`build_rclone_config_for_ftp`.
        remote: Name of the FTP remote in *rclone_config*.
        source_dir: Directory on the FTP server to list, e.g. ``/data``.
        exclude_patterns: rclone ``--exclude`` patterns; excluded folders
            aren't listed (#265).
        with_dirs: Also list the directories, with ``None`` as their size,
            for a transfer that creates empty directories (#659).

    Returns:
        tuple[bool, list | str]: ``(True, files)`` with ``(path, size, mtime)``
        tuples (*path* relative to *source_dir*, *mtime* in seconds since the
        epoch), or ``(False, detail)`` with rclone's error.
    """
    cmd = ['rclone', 'lsjson', '-R', '--no-mimetype', '--config', rclone_config,
           f"{remote}:{source_dir}", '--contimeout', '15s', '--timeout', '30s']
    if not with_dirs:
        cmd.insert(3, '--files-only')
    cmd += [f'--exclude={pattern}' for pattern in exclude_patterns or []]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, check=True)
    except FileNotFoundError:
        return False, 'rclone is not installed'
    except subprocess.CalledProcessError as exc:
        return False, _ftp_rclone_error(exc.stderr)

    try:
        return True, [(entry['Path'], None if entry.get('IsDir') else int(entry['Size']),
                       _rfc3339_to_epoch(entry['ModTime']))
                      for entry in json.loads(proc.stdout)]
    except (ValueError, KeyError, TypeError) as exc:
        return False, f"Unreadable rclone lsjson output: {exc}"


def test_ftp_write_access(rclone_config: str, remote: str, path: str) -> tuple:
    """Test writing to a directory on an FTP server.

    Uploads a small test file to *path* and deletes it again, with the same
    timeouts as the other rclone tests.

    Args:
        rclone_config: rclone config file, from :func:`build_rclone_config_for_ftp`.
        remote: Name of the FTP remote in *rclone_config*.
        path: Directory on the server.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with rclone's error.
    """
    remote_file = f"{remote}:{path.rstrip('/')}/.openvdm-write-test-{uuid.uuid4().hex}.txt"
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False) as tmp:
        tmp.write('OpenVDM write test')
    try:
        for cmd in (['rclone', 'copyto', tmp.name, remote_file],
                    ['rclone', 'deletefile', remote_file]):
            subprocess.run(cmd + ['--config', rclone_config] + RCLONE_TEST_FLAGS,
                           capture_output=True, text=True, check=True)
        return True, ""
    except subprocess.CalledProcessError as exc:
        return False, _ftp_rclone_error(exc.stderr)
    except FileNotFoundError:
        return False, 'rclone is not installed'
    finally:
        os.remove(tmp.name)


def mount_ftp_source(cfg: dict, mntpoint: str, rclone_config: str, mount_base: str = '/') -> tuple:
    """Mount a directory of a transfer's FTP server on a local directory with ``rclone mount``.

    *mount_base* (from :func:`ftp_mount_base`: the source directory, or a
    wildcard source's parent) is mounted read-write if the transfer removes
    source files (``removeSourceFiles``), otherwise read-only. Use
    :func:`mount_path` to find a server path in the mount. The files to copy are listed
    with :func:`list_ftp_source`, not through the mount, so rclone's default
    directory cache is fine. :func:`~server.lib.file_utils.temporary_directory`
    unmounts it. Requires
    FUSE (``fuse3``) and root.

    Success means *mntpoint* is actually mounted: rclone versions without
    ``--daemon-wait`` (e.g. 1.53 on Ubuntu 22.04) return before the mount is
    ready, and walking an unmounted directory would look like an empty
    source (#206).

    Args:
        cfg: Transfer configuration.
        mntpoint: Existing local directory to mount the server on.
        rclone_config: rclone config file, from :func:`build_rclone_config_for_ftp`.
        mount_base: Directory on the FTP server to mount.

    Returns:
        tuple[bool, str]: ``(True, "")`` on success, or ``(False, detail)``
        with rclone's error.
    """
    cfg = normalize_transfer_config(cfg)
    log_file = os.path.join(os.path.dirname(rclone_config), 'rclone_mount.log')

    cmd = ['rclone', 'mount', f'{FTP_REMOTE}:{mount_base}', mntpoint, '--config', rclone_config,
           '--daemon', '--contimeout', '15s', '--timeout', '30s',
           '--log-level', 'ERROR', '--log-file', log_file]
    if cfg.get('removeSourceFiles', 0) != 1:
        cmd.append('--read-only')

    logging.debug("mount_ftp_source cmd: %s", ' '.join(cmd))
    # The daemonized rclone inherits stdout/stderr and keeps them open while
    # mounted, so they go to the log file: waiting on a pipe would never end.
    try:
        with open(log_file, 'a', encoding='utf-8') as log:
            subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=log, stderr=log, check=True)
    except FileNotFoundError:
        return False, 'rclone is not installed'
    except subprocess.CalledProcessError:
        with open(log_file, encoding='utf-8') as f:
            detail = rclone_error(f.read())
        logging.error("Failed to mount FTP server: %s", detail)
        subprocess.run(['umount', mntpoint], stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=False)
        return False, detail

    deadline = time.monotonic() + FTP_MOUNT_TIMEOUT
    while not os.path.ismount(mntpoint):
        if time.monotonic() > deadline:
            with open(log_file, encoding='utf-8') as f:
                log_text = f.read()
            detail = (rclone_error(log_text) if log_text.strip()
                      else f"not mounted after {FTP_MOUNT_TIMEOUT} s")
            logging.error("FTP server mount not ready: %s", detail)
            # rclone may still be trying: stop it so it can't mount later
            subprocess.run(['umount', mntpoint], stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=False)
            subprocess.run(['pkill', '-f', ere_escape(f'rclone mount {FTP_REMOTE}:{mount_base} {mntpoint}')],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            return False, detail
        time.sleep(0.2)

    logging.info("Mounted FTP server %s on %s", cfg['ftpServer'], mntpoint)
    return True, ""


FTP_PASS_MISSING = ("ftpPass not available — worker API token may be misconfigured "
                    "or the password is not set for this transfer")


def prepare_ftp_config(cfg: dict, tmpdir: str) -> tuple:
    """Check an FTP transfer's password is available and write its rclone config.

    First step of setting up an FTP source, shared by Test Setup and the
    transfer (#214). Test Setup then tests the connection; both then call
    :func:`prepare_ftp_mount`.

    Args:
        cfg: Collection system transfer configuration.
        tmpdir: The transfer's temporary directory; the config is written there.

    Returns:
        tuple[bool, str]: ``(True, rclone_config_path)``, or ``(False,
        reason)`` if the password wasn't sent by the web app (worker API
        token), the FTP Server field has an invalid port, rclone isn't
        installed, or the config can't be written.
    """
    cfg = normalize_transfer_config(cfg)
    if cfg.get('ftpUser') != 'anonymous' and cfg.get('ftpPass') is None:
        return False, FTP_PASS_MISSING

    rclone_config = os.path.join(tmpdir, 'rclone.conf')
    try:
        build_rclone_config_for_ftp(cfg, rclone_config)
    except FileNotFoundError:
        return False, 'rclone is not installed'
    except ValueError as exc:
        return False, str(exc)
    except (subprocess.CalledProcessError, OSError) as exc:
        return False, f"Unable to write rclone config: {exc}"
    return True, rclone_config


def prepare_ftp_mount(cfg: dict, tmpdir: str, rclone_config: str, mount_base: str) -> tuple:
    """Mount an FTP transfer's source at ``<tmpdir>/mntpoint``.

    Second step of setting up an FTP source, shared by Test Setup and the
    transfer (#214). :func:`~server.lib.file_utils.temporary_directory`
    unmounts it.

    Args:
        cfg: Collection system transfer configuration.
        tmpdir: The transfer's temporary directory.
        rclone_config: rclone config file, from :func:`prepare_ftp_config`.
        mount_base: Directory on the FTP server to mount, from
            :func:`ftp_mount_base`.

    Returns:
        tuple[bool, str]: ``(True, mntpoint)``, or ``(False, detail)`` with
        rclone's error.
    """
    mntpoint = os.path.join(tmpdir, 'mntpoint')
    os.makedirs(mntpoint, mode=0o755, exist_ok=True)
    success, detail = mount_ftp_source(cfg, mntpoint, rclone_config, mount_base)
    return (True, mntpoint) if success else (False, detail)


# rclone limits for copies to local and mounted destinations when the
# rcloneConcurrency block of openvdm.yaml doesn't set them. Many jobs copying
# to the same disks or NAS at rclone's defaults (4 transfers, 8 checkers)
# mostly contend with each other; these are close to the one file at a time
# of rsync, which these transfers used before 2.12 (#465).
RCLONE_LOCAL_CONCURRENCY = {'transfers': 1, 'checkers': 2, 'multiThreadStreams': 0}

# rclone option for each rcloneConcurrency setting
_RCLONE_CONCURRENCY_FLAGS = {
    'transfers': '--transfers',
    'checkers': '--checkers',
    'multiThreadStreams': '--multi-thread-streams',
}

# Smallest valid value of each rcloneConcurrency setting
_RCLONE_CONCURRENCY_MINIMUMS = {'transfers': 1, 'checkers': 1, 'multiThreadStreams': 0}


def _rclone_concurrency_value(destination: str, key: str, value) -> Optional[int]:
    """Return an ``rcloneConcurrency`` setting as an int, or ``None`` if it's invalid.

    An invalid value is logged, and its default is then used (#487).

    Args:
        destination: ``'local'`` or ``'remote'``, for the log message.
        key: The setting's name.
        value: The setting's value from ``openvdm.yaml``.

    Returns:
        int | None: The value, or ``None`` if it isn't a whole number at
        least the setting's minimum.
    """
    minimum = _RCLONE_CONCURRENCY_MINIMUMS[key]
    try:
        number = None if isinstance(value, bool) else int(str(value).strip())
    except ValueError:
        number = None
    if number is None or number < minimum:
        logging.warning("Ignoring rcloneConcurrency %s %s: %r isn't a whole number >= %d",
                        destination, key, value, minimum)
        return None
    return number


def rclone_destination(transfer_type: str, dest_dir: str) -> str:
    """Return which ``rcloneConcurrency`` section applies to an rclone copy.

    SMB shares (copied to their mount point) and local directories without a
    ``:`` are ``'local'``; rclone remotes (SSH and FTP destinations, and
    ``remote:path`` local directories) are ``'remote'`` (#465).

    Args:
        transfer_type: The transfer type, from :func:`get_transfer_type`.
        dest_dir: The directory rclone copies to: a path, or ``remote:path``.

    Returns:
        str: ``'local'`` or ``'remote'``.
    """

    if transfer_type == 'smb' or (transfer_type == 'local' and ':' not in dest_dir):
        return 'local'
    return 'remote'


def rclone_concurrency(config: dict, destination: str) -> Optional[dict]:
    """Return the rclone limits from ``openvdm.yaml`` for a kind of destination.

    The ``rcloneConcurrency`` block has a ``local`` section, for local
    directories and mounted SMB shares, and a ``remote`` section, for rclone
    remotes (SSH, FTP and ``remote:path`` destinations). Unset ``local``
    settings default to ``RCLONE_LOCAL_CONCURRENCY``; ``remote`` has no
    defaults, so rclone's own are used (#465). An invalid setting is logged
    and treated as unset (#487).

    Args:
        config: The ``openvdm.yaml`` settings, e.g. ``OpenVDM.config``.
        destination: ``'local'`` or ``'remote'``.

    Returns:
        dict | None: The settings for :func:`build_rclone_options`, or
        ``None`` if there are none (``remote`` with nothing set).
    """

    block = config.get('rcloneConcurrency')
    section = block.get(destination) if isinstance(block, dict) else None
    if not isinstance(section, dict):
        section = {}
    settings = {}
    for key, value in section.items():
        if key in _RCLONE_CONCURRENCY_FLAGS and value not in (None, ''):
            number = _rclone_concurrency_value(destination, key, value)
            if number is not None:
                settings[key] = number

    if destination == 'local':
        return {**RCLONE_LOCAL_CONCURRENCY, **settings}
    return settings or None


def build_rclone_options(
        cfg: dict, mode: str = 'dry-run', concurrency: Optional[dict] = None
) -> tuple[str, list[str]]:
    """Return the rclone subcommand and options for a cruise data transfer.

    Uses ``sync`` if the transfer mirrors deletions (``syncToDest``), otherwise
    ``copy``. Adds ``--create-empty-src-dirs`` unless ``skipEmptyDirs`` is set,
    ``--dry-run`` in dry-run mode (otherwise ``-v``, so rclone logs each file
    it copies or deletes), ``--bwlimit`` for a bandwidth limit, and the
    Google Cloud Storage options when the destination remote is a GCS bucket.

    Args:
        cfg: Cruise data transfer configuration.
        mode: ``'dry-run'`` to only list what would be transferred; any other
            value for a real transfer.
        concurrency: rclone limits from :func:`rclone_concurrency`
            (``transfers``, ``checkers``, ``multiThreadStreams``); a setting
            that's missing or blank adds no option. ``None`` adds none.

    Returns:
        tuple[str, list[str]]: ``('copy' | 'sync', flags)``.
    """

    cfg = normalize_transfer_config(cfg)
    if ':' in cfg['destDir']:
        remote_name, _ = cfg['destDir'].split(':',1)
        remote_type = get_rclone_remote_type(remote_name)
    else:
        remote_type = 'local'

    flags = ["--progress"]
    copy_sync = "sync" if cfg.get('syncToDest', 0) == 1 else "copy"

    if cfg.get('skipEmptyDirs') == 0:
        flags.append('--create-empty-src-dirs')

    if mode == 'dry-run':
        flags.append('--dry-run')
    else:
        # Log each copied/deleted file, for the transfer's file lists (#230)
        flags.append('-v')

    if remote_type == 'google cloud storage':
        flags.extend(["--gcs-bucket-policy-only", "--local-no-set-modtime"])

    if cfg.get('bandwidthLimit') not in (None, 0):
        flags.extend(["--bwlimit", f"{cfg['bandwidthLimit']}k" ])

    for key, flag in _RCLONE_CONCURRENCY_FLAGS.items():
        value = (concurrency or {}).get(key)
        if value not in (None, ''):
            flags.extend([flag, str(value)])

    return copy_sync, flags


def build_rsync_options(cfg, mode='dry-run', is_darwin=False, io_timeout=0):
    """Return the rsync options for a transfer.

    Dry runs use ``-trinv --dry-run --stats``; real transfers use ``-triv
    --progress`` plus ``--bwlimit``, ``--remove-source-files`` and ``--delete``
    as configured (and ``--no-motd`` for rsync servers). Both add
    ``--min-size=1`` (``skipEmptyFiles``), ``-m`` (``skipEmptyDirs``), and
    ``--protect-args`` unless the other end is macOS.

    Args:
        cfg: Collection system or cruise data transfer configuration.
        mode: ``'dry-run'`` to only list what would be transferred; any other
            value for a real transfer.
        is_darwin: The remote end runs macOS, whose rsync doesn't support
            ``--protect-args`` (see :func:`check_darwin`).
        io_timeout: For a real transfer, rsync's ``--timeout``: seconds with
            nothing received before it gives up; 0 for none. Given for copies
            to or from another host (#711).

    Returns:
        list[str]: The rsync options.
    """

    cfg = normalize_transfer_config(cfg)
    transfer_type = get_transfer_type(cfg['transferType'])

    flags = ['-trinv'] if mode == 'dry-run' else ['-triv', '--progress']

    if not is_darwin:
        flags.insert(1, '--protect-args')

    if cfg.get('skipEmptyFiles', 0) == 1:
        flags.insert(1, '--min-size=1')

    if cfg.get('skipEmptyDirs', 0) == 1:
        flags.insert(1, '-m')

    if mode == 'dry-run':
        flags.append('--dry-run')
        flags.append('--stats')

    else:
        if transfer_type == 'rsync':
            flags.append('--no-motd')

        if io_timeout:
            flags.append(f'--timeout={io_timeout}')

        if cfg.get('bandwidthLimit') not in (None, 0):
            flags.insert(1, f"--bwlimit={cfg['bandwidthLimit']}")

        # Logic handles if cfg is a cst or cdt
        if cfg.get('removeSourceFiles', 0) == 1:
            flags.insert(2, '--remove-source-files')

        # Logic handles if cfg is a cst or cdt
        if cfg.get('syncToDest', 0) == 1:
            flags.insert(2, '--delete')

    return flags


# Directories where drives and network shares are usually mounted. A local
# destination under one of them must be on a mounted filesystem even if it
# isn't marked as a mount point, so that a drive or share that isn't mounted
# fails the transfer instead of filling the root disk (#464).
MOUNT_PARENT_DIRS = ('/mnt', '/media', '/net')


def under_mount_parent_dir(dest_dir: str) -> bool:
    """Return whether a directory is inside one of ``MOUNT_PARENT_DIRS``.

    Args:
        dest_dir: Absolute path of the directory.

    Returns:
        bool: ``True`` for e.g. ``/mnt/backup``; ``False`` for ``/mnt`` itself
        or a directory elsewhere.
    """

    path = os.path.normpath(dest_dir)
    return any(path.startswith(parent.rstrip(os.sep) + os.sep) for parent in MOUNT_PARENT_DIRS)


def _on_root_filesystem(path: str) -> bool:
    """Return whether ``path`` is on the same filesystem as ``/``."""

    return os.stat(path).st_dev == os.stat(os.sep).st_dev


def test_local_destination(dest_dir, is_mountpoint=0):
    """Test a local destination directory for a cruise data transfer.

    Checks that the directory exists, that it's mounted, and that it's
    writable. If it's marked as a mount point, its top-level mount point (the
    first two path components, e.g. ``/mnt/usb``) must be mounted. Otherwise,
    a directory inside ``MOUNT_PARENT_DIRS`` must not be on the root
    filesystem (#464).

    Args:
        dest_dir: Absolute path of the destination directory.
        is_mountpoint: ``1`` if the directory must be on a mounted filesystem.

    Returns:
        list[dict]: Test parts with ``partName``/``result``/``reason`` keys.
    """
    results = []
    check_mounted = is_mountpoint != 1 and under_mount_parent_dir(dest_dir)

    dest_dir_exists = os.path.isdir(dest_dir)

    if not dest_dir_exists:
        reason = f"Unable to find destination directory: {dest_dir} on the data warehouse"
        results.extend([{"partName": "Destination directory", "result": "Fail", "reason": reason}])

        if is_mountpoint == 1:
            results.extend([{"partName": "Destination directory is a mount point", "result": "Fail", "reason": reason}])
        elif check_mounted:
            results.extend([{"partName": "Destination directory is mounted", "result": "Fail", "reason": reason}])

        results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

        return results

    results.extend([{"partName": "Destination directory", "result": "Pass"}])

    if is_mountpoint == 1:
        mnt_dir = os.sep + os.path.join(*dest_dir.strip(os.sep).split(os.sep)[:2])
        if not os.path.ismount(mnt_dir):
            reason = f"{mnt_dir} is not a mount point on the data warehouse"
            results.extend([{
                "partName": "Destination directory is a mount point",
                "result": "Fail",
                "reason": reason
            }])
            results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

            return results

        results.extend([{"partName": "Destination directory is a mount point", "result": "Pass"}])

    elif check_mounted:
        if _on_root_filesystem(dest_dir):
            reason = (f"{dest_dir} is on the root filesystem: is its drive or share mounted? "
                      f"Destinations in {', '.join(MOUNT_PARENT_DIRS)} must be mounted")
            results.extend([{"partName": "Destination directory is mounted", "result": "Fail", "reason": reason}])
            results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

            return results

        results.extend([{"partName": "Destination directory is mounted", "result": "Pass"}])

    if not test_write_access(dest_dir):
        reason = f"Unable to write to destination directory: {dest_dir}"
        results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

        return results

    results.extend([{"partName": "Write test", "result": "Pass"}])
    return results


def test_smb_destination(cdt_cfg, mntpoint, smb_version, smb_detail=""):
    """Test an SMB share destination for a cruise data transfer.

    Reports the SMB server check, mounts the share at *mntpoint*, then runs
    :func:`test_local_destination` on the destination directory within it. The
    caller is responsible for unmounting the share.

    Args:
        cdt_cfg: Cruise data transfer configuration (SMB server, share,
            credentials and ``destDir``).
        mntpoint: Local directory to mount the share on.
        smb_version: Detected SMB protocol version, or empty if detection
            failed.
        smb_detail: Error detail from SMB version detection, used as the
            failure reason.

    Returns:
        list[dict]: Test parts with ``partName``/``result``/``reason`` keys.
    """
    results = []

    if not smb_version:
        reason = smb_server_failure(cdt_cfg, smb_detail)
        logging.error(reason)
        results.extend([
            {"partName": "SMB server", "result": "Fail", "reason": reason},
            {"partName": "SMB share", "result": "Fail", "reason": reason},
            {"partName": "Destination directory", "result": "Fail", "reason": reason},
            {"partName": "Write test", "result": "Fail", "reason": reason}
        ])

        return results

    results.extend([{"partName": "SMB server", "result": "Pass"}])

    mnt_success, mnt_detail = mount_smb_share(cdt_cfg, mntpoint, smb_version)
    if not mnt_success:
        reason = f"Could not connect to SMB share: {cdt_cfg['smbServer']} as {cdt_cfg['smbUser']}"
        if mnt_detail:
            reason += f" — {mnt_detail}"
        logging.error(reason)
        results.extend([
            {"partName": "SMB share", "result": "Fail", "reason": reason},
            {"partName": "Destination directory", "result": "Fail", "reason": reason},
            {"partName": "Write test", "result": "Fail", "reason": reason}
        ])

        return results

    results.extend([{"partName": "SMB share", "result": "Pass"}])

    smb_dest_dir = os.path.join(mntpoint, cdt_cfg['destDir'].lstrip('/'))
    results.extend(test_local_destination(smb_dest_dir))

    return results


def _test_mounted_source(mntpoint: str, source_dir: str, remove_source_files: bool,
                         location: str, mount_base: str = None) -> list:
    """Check a source directory on a mounted SMB share or FTP server.

    Checks that the source directory exists (for a wildcard source, that its
    parent exists and at least one directory matches) and, if the transfer
    removes source files, that the directory is writable.

    Args:
        mntpoint: Where the share or server is mounted.
        source_dir: Source directory within the mount; may end in a wildcard.
        remove_source_files: Whether the transfer deletes source files.
        location: Where the source is, for failure reasons (e.g. ``'SMB share'``).
        mount_base: Remote directory mounted at *mntpoint* (see
            :func:`mount_path`); ``None`` for the root of a share.

    Returns:
        list[dict]: Test parts with ``partName``/``result``/``reason`` keys.
    """
    results = []

    if has_wildcard(source_dir):
        wildcard_parent = os.path.dirname(source_dir)
        wildcard_pattern = os.path.basename(source_dir)
        mnt_parent = mount_path(mntpoint, wildcard_parent, mount_base)
        if not os.path.isdir(mnt_parent):
            reason = f"Unable to find parent directory: {wildcard_parent} on {location}"
            results.extend([{"partName": "Source directory", "result": "Fail", "reason": reason}])
            if remove_source_files:
                results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
            return results
        matches = sorted([d for d in glob.glob(os.path.join(mnt_parent, wildcard_pattern)) if os.path.isdir(d)])
        if not matches:
            reason = f"No directories matching wildcard pattern: {source_dir} on {location}"
            results.extend([{"partName": "Source directory", "result": "Fail", "reason": reason}])
            if remove_source_files:
                results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
            return results
        results.extend([{"partName": "Source directory", "result": "Pass"}])
        if remove_source_files:
            if not test_write_access(matches[0]):
                reason = f"Unable to delete source files from: {matches[0]} on {location}"
                results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
                return results
            results.extend([{"partName": "Write test", "result": "Pass"}])
        return results

    mnt_source_dir = mount_path(mntpoint, source_dir, mount_base)
    if not os.path.isdir(mnt_source_dir):
        reason = f"Unable to find source directory: {source_dir} on {location}"
        results.extend([{"partName": "Source directory", "result": "Fail", "reason": reason}])

        if remove_source_files:
            results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

        return results

    results.extend([{"partName": "Source directory", "result": "Pass"}])

    if remove_source_files:
        if not test_write_access(mnt_source_dir):
            reason = f"Unable to delete source files from: {source_dir} on {location}"
            results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

            return results

        results.extend([{"partName": "Write test", "result": "Pass"}])

    return results


def test_cst_source(cst_cfg, source_dir):
    """Test a collection system transfer's source.

    Checks the transfer type, then, depending on it, the SMB server and share,
    rsync, SSH or FTP connection (and FTP mount), the source directory (and, if required, that it's
    a mount point), and write access when the transfer removes source files.

    Args:
        cst_cfg: Collection system transfer configuration.
        source_dir: The source directory to test (with any cruise/lowering
            substitutions already applied).

    Returns:
        list[dict]: Test parts with ``partName``/``result``/``reason`` keys.
    """

    cst_cfg = normalize_transfer_config(cst_cfg)

    results = []

    mntpoint = None
    smb_version = None
    transfer_type = get_transfer_type(cst_cfg['transferType'])

    if not transfer_type:
        results.extend([{"partName": "Transfer type", "result": "Fail", "reason": "Unknown transfer type"}])
        return results

    source_has_wildcard = has_wildcard(source_dir)
    wildcard_parent = os.path.dirname(source_dir) if source_has_wildcard else None
    wildcard_pattern = os.path.basename(source_dir) if source_has_wildcard else None

    with temporary_directory() as tmpdir:
        password_file = os.path.join(tmpdir, 'passwordFile')

        # Tests for local
        if transfer_type == 'local':
            if source_has_wildcard:
                if not os.path.isdir(wildcard_parent):
                    reason = f"Unable to find parent directory: {wildcard_parent} on the data warehouse"
                    results.extend([{"partName": "Source directory", "result": "Fail", "reason": reason}])
                    if cst_cfg['localDirIsMountPoint'] == 1:
                        results.extend([{"partName": "Source directory is a mount point", "result": "Fail", "reason": reason}])
                    if cst_cfg['removeSourceFiles'] == 1:
                        results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
                    return results
                matches = sorted([d for d in glob.glob(os.path.join(wildcard_parent, wildcard_pattern)) if os.path.isdir(d)])
                if not matches:
                    reason = f"No directories matching wildcard pattern: {source_dir}"
                    results.extend([{"partName": "Source directory", "result": "Fail", "reason": reason}])
                    if cst_cfg['removeSourceFiles'] == 1:
                        results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
                    return results
                results.extend([{"partName": "Source directory", "result": "Pass"}])
                if cst_cfg['localDirIsMountPoint'] == 1:
                    mnt_dir = os.sep + os.path.join(*matches[0].strip(os.sep).split(os.sep)[:2])
                    if not os.path.ismount(mnt_dir):
                        reason = f"{mnt_dir} is not a mount point on the data warehouse"
                        results.extend([{"partName": "Source directory is a mount point", "result": "Fail", "reason": reason}])
                        if cst_cfg['removeSourceFiles'] == 1:
                            results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
                        return results
                    results.extend([{"partName": "Source directory is a mount point", "result": "Pass"}])
                if cst_cfg['removeSourceFiles'] == 1:
                    if not test_write_access(matches[0]):
                        reason = f"Unable to delete source files from: {matches[0]} on the data warehouse"
                        results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
                        return results
                    results.extend([{"partName": "Write test", "result": "Pass"}])
            else:
                source_dir_exists = os.path.isdir(source_dir)
                if not source_dir_exists:
                    reason = f"Unable to find source directory: {source_dir} on the data warehouse"
                    results.extend([{"partName": "Source directory", "result": "Fail", "reason": reason}])

                    if cst_cfg['localDirIsMountPoint'] == 1:
                        results.extend([{"partName": "Source directory is a mount point", "result": "Fail", "reason": reason}])

                    if cst_cfg['removeSourceFiles'] == 1:
                        results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

                    return results

                results.extend([{"partName": "Source directory", "result": "Pass"}])

                if cst_cfg['localDirIsMountPoint'] == 1:
                    mnt_dir = os.sep + os.path.join(*source_dir.strip(os.sep).split(os.sep)[:2])
                    if not os.path.ismount(mnt_dir):
                        results.extend([{"partName": "Source directory is a mount point", "result": "Fail", "reason": f"{mnt_dir} is not a mount point on the data warehouse"}])

                        if cst_cfg['removeSourceFiles'] == 1:
                            results.extend([{"partName": "Write test", "result": "Fail", "reason": f"{mnt_dir} is not a mount point on the data warehouse"}])

                        return results

                    results.extend([{"partName": "Source directory is a mount point", "result": "Pass"}])

                if cst_cfg['removeSourceFiles'] == 1:
                    if not test_write_access(source_dir):
                        reason = f"Unable to delete source files from: {source_dir} on the data warehouse"
                        results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

                        return results

                    results.extend([{"partName": "Write test", "result": "Pass"}])

        # Tests for smb
        if transfer_type == 'smb':

            if cst_cfg.get('smbUser') != 'guest' and cst_cfg.get('smbPass') is None:
                reason = ("smbPass not available — worker API token may be misconfigured "
                          "or the password is not set for this transfer")
                results.extend([
                    {"partName": "SMB server", "result": "Fail", "reason": reason},
                    {"partName": "SMB share", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])
                return results

            mntpoint = os.path.join(tmpdir, 'mntpoint')
            os.mkdir(mntpoint, 0o755)
            smb_version, smb_detail = detect_smb_version(cst_cfg)

            if not smb_version:
                reason = smb_server_failure(cst_cfg, smb_detail)
                results.extend([
                    {"partName": "SMB server", "result": "Fail", "reason": reason},
                    {"partName": "SMB share", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])

                if cst_cfg['removeSourceFiles'] == 1:
                    results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

                return results

            results.extend([{"partName": "SMB server", "result": "Pass"}])

            mnt_success, mnt_detail = mount_smb_share(cst_cfg, mntpoint, smb_version)
            if not mnt_success:
                # The server answered: it's the share that failed (#520)
                reason = f"Could not connect to SMB share: {cst_cfg['smbServer']} as {cst_cfg['smbUser']}"
                if mnt_detail:
                    reason += f" — {mnt_detail}"
                results.extend([
                    {"partName": "SMB share", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])

                if cst_cfg['removeSourceFiles'] == 1:
                    results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

                return results

            results.extend([{"partName": "SMB share", "result": "Pass"}])

            results.extend(_test_mounted_source(mntpoint, source_dir,
                                                cst_cfg['removeSourceFiles'] == 1, 'SMB share'))

        # Tests for FTP
        if transfer_type == 'ftp':

            config_success, rclone_config = prepare_ftp_config(cst_cfg, tmpdir)
            if not config_success:
                results.extend([
                    {"partName": "FTP server", "result": "Fail", "reason": rclone_config},
                    {"partName": "Source directory", "result": "Fail", "reason": rclone_config}
                ])
                return results

            server = ftp_server_label(cst_cfg['ftpServer'])
            mount_base = ftp_mount_base(source_dir)
            contest_success, contest_detail = test_ftp_connection(rclone_config, FTP_REMOTE, mount_base)

            # rclone says "directory not found"; servers vary, e.g. "501 No such directory."
            if not contest_success and re.search(r'directory not found|no such', contest_detail, re.I):
                # Logged in, but the source (or wildcard parent) can't be listed
                results.extend([{"partName": "FTP server", "result": "Pass"}])
                # Same rule as ftp_mount_base(): the parent is mounted only for a
                # wildcard source; comparing the paths misreads '/data/xbt/' (#242)
                if has_wildcard(os.path.basename(source_dir)):
                    reason = f"Unable to find parent directory: {mount_base} on FTP server"
                else:
                    reason = f"Unable to find source directory: {source_dir} on FTP server"
                results.extend([{"partName": "Source directory", "result": "Fail", "reason": reason}])
                if cst_cfg['removeSourceFiles'] == 1:
                    results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])
                return results

            if not contest_success:
                reason = f"Could not connect to FTP server: {server} as {cst_cfg['ftpUser']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "FTP server", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])

                if cst_cfg['removeSourceFiles'] == 1:
                    results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

                return results

            results.extend([{"partName": "FTP server", "result": "Pass"}])

            mnt_success, mount_result = prepare_ftp_mount(cst_cfg, tmpdir, rclone_config, mount_base)
            if not mnt_success:
                reason = f"Could not mount FTP server: {server}"
                if mount_result:
                    reason += f" — {mount_result}"
                results.extend([
                    {"partName": "Mount FTP server", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])

                if cst_cfg['removeSourceFiles'] == 1:
                    results.extend([{"partName": "Write test", "result": "Fail", "reason": reason}])

                return results

            results.extend([{"partName": "Mount FTP server", "result": "Pass"}])
            mntpoint = mount_result

            results.extend(_test_mounted_source(mntpoint, source_dir,
                                                cst_cfg['removeSourceFiles'] == 1, 'FTP server',
                                                mount_base))

        # Tests for rsync
        if transfer_type == 'rsync':
            if cst_cfg['rsyncUser'] != 'anonymous':
                rsync_pass = cst_cfg.get('rsyncPass')
                if rsync_pass is None:
                    reason = ("rsyncPass not available — worker API token may be misconfigured "
                              "or the password is not set for this transfer")
                    results.extend([
                        {"partName": "Writing temporary rsync password file", "result": "Fail", "reason": reason},
                        {"partName": "Rsync connection", "result": "Fail", "reason": reason},
                        {"partName": "Source directory", "result": "Fail", "reason": reason}
                    ])
                    return results
                # Build password file
                try:
                    with open(password_file, 'w', encoding='utf-8') as f:
                        f.write(rsync_pass)
                    os.chmod(password_file, 0o600)
                except IOError:
                    reason = f"Unable to create temporary rsync password file: {password_file}"
                    results.extend([
                        {"partName": "Writing temporary rsync password file", "result": "Fail", "reason": reason},
                        {"partName": "Rsync connection", "result": "Fail", "reason": reason},
                        {"partName": "Source directory", "result": "Fail", "reason": reason}
                    ])

                    return results
            else:
                password_file = None

            contest_success, contest_detail = test_rsync_connection(cst_cfg['rsyncServer'], cst_cfg['rsyncUser'], password_file)
            if not contest_success:
                reason = f"Could not connect to rsync server: {cst_cfg['rsyncServer']} as {cst_cfg['rsyncUser']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Rsync connection", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])
                return results

            results.append({"partName": "Rsync connection", "result": "Pass"})

            if source_has_wildcard:
                # The parent existing isn't enough: a directory must match (#725)
                contest_success, listing = list_rsync_matching_dirs(
                    cst_cfg['rsyncServer'], cst_cfg['rsyncUser'], wildcard_parent, wildcard_pattern,
                    password_file)
                contest_detail = '' if contest_success else listing
                if contest_success and not listing:
                    reason = f"No directories matching wildcard pattern: {source_dir} on the Rsync Server: {cst_cfg['rsyncServer']}"
                    results.append({"partName": "Source directory", "result": "Fail", "reason": reason})
                    return results
            else:
                contest_success, contest_detail = test_rsync_connection(f"{cst_cfg['rsyncServer']}{source_dir}", cst_cfg['rsyncUser'], password_file)
            if not contest_success:
                if source_has_wildcard:
                    reason = f"Unable to find parent directory: {wildcard_parent} on the Rsync Server: {cst_cfg['rsyncServer']}"
                else:
                    reason = f"Unable to find source directory: {source_dir} on the Rsync Server: {cst_cfg['rsyncServer']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])

                return results

            results.append({"partName": "Source directory", "result": "Pass"})

        # Tests for SSH
        if transfer_type == 'ssh':

            use_pubkey = cst_cfg['sshUseKey'] == 1
            ssh_pass = cst_cfg.get('sshPass')
            if not use_pubkey and ssh_pass is None:
                reason = ("sshPass not available — worker API token may be misconfigured "
                          "or the password is not set for this transfer")
                results.extend([
                    {"partName": "SSH connection", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])
                return results

            contest_success, contest_detail = test_ssh_connection(cst_cfg['sshServer'], cst_cfg['sshUser'], passwd=ssh_pass, use_pubkey=use_pubkey)

            if not contest_success:
                reason = f"Unable to connect to SSH server: {cst_cfg['sshServer']} as {cst_cfg['sshUser']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "SSH connection", "result": "Fail", "reason": reason},
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])

                return results

            results.extend([{"partName": "SSH connection", "result": "Pass"}])

            if source_has_wildcard:
                # The parent existing isn't enough: a directory must match (#725)
                contest_success, listing = list_ssh_matching_dirs(
                    cst_cfg['sshServer'], cst_cfg['sshUser'], wildcard_parent, wildcard_pattern,
                    ssh_pass, use_pubkey)
                contest_detail = '' if contest_success else listing
                if contest_success and not listing:
                    reason = f"No directories matching wildcard pattern: {source_dir}"
                    results.append({"partName": "Source directory", "result": "Fail", "reason": reason})
                    return results
            else:
                contest_success, contest_detail = test_ssh_remote_directory(cst_cfg['sshServer'], cst_cfg['sshUser'], source_dir, ssh_pass, use_pubkey)

            if not contest_success:
                if source_has_wildcard:
                    reason = f"Unable to find parent directory: {wildcard_parent}"
                else:
                    reason = f"Unable to find source directory: {source_dir}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Source directory", "result": "Fail", "reason": reason}
                ])

                return results

            results.extend([{"partName": "Source directory", "result": "Pass"}])

        return results

def test_cdt_destination(cdt_cfg):
    """Test a cruise data transfer's destination.

    Checks, depending on the transfer type, the local directory (or rclone
    remote), rsync server, SMB share, SSH server or FTP server, the
    destination directory, and write access.

    Args:
        cdt_cfg: Cruise data transfer configuration.

    Returns:
        list[dict]: Test parts with ``partName``/``result``/``reason`` keys.
    """

    cdt_cfg = normalize_transfer_config(cdt_cfg)

    results = []

    mntpoint = None
    smb_version = None
    transfer_type = get_transfer_type(cdt_cfg['transferType'])

    if not transfer_type:
        logging.error("Unknown transfer type")
        results.extend([{"partName": "Transfer type", "result": "Fail", "reason": "Unknown transfer type"}])
        return results

    with temporary_directory() as tmpdir:
        password_file = os.path.join(tmpdir, 'passwordFile')

        # Tests for local
        if transfer_type == 'local':
            results.extend(test_local_destination(cdt_cfg['destDir'], cdt_cfg['localDirIsMountPoint']))

            if results[-1].get('result') == 'Fail':
                return results

        # Tests for smb
        if transfer_type == 'smb':

            if cdt_cfg.get('smbUser') != 'guest' and cdt_cfg.get('smbPass') is None:
                reason = ("smbPass not available — worker API token may be misconfigured "
                          "or the password is not set for this transfer")
                results.extend([
                    {"partName": "SMB server", "result": "Fail", "reason": reason},
                    {"partName": "SMB share", "result": "Fail", "reason": reason},
                    {"partName": "Destination directory", "result": "Fail", "reason": reason},
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])
                return results

            mntpoint = os.path.join(tmpdir, 'mntpoint')
            os.mkdir(mntpoint, 0o755)
            smb_version, smb_detail = detect_smb_version(cdt_cfg)

            results.extend(test_smb_destination(cdt_cfg, mntpoint, smb_version, smb_detail))
            if results[-1].get('result') == 'Fail':
                return results

        # Tests for rsync
        if transfer_type == 'rsync':
            if cdt_cfg['rsyncUser'] != 'anonymous':
                rsync_pass = cdt_cfg.get('rsyncPass')
                if rsync_pass is None:
                    reason = ("rsyncPass not available — worker API token may be misconfigured "
                              "or the password is not set for this transfer")
                    results.extend([
                        {"partName": "Writing temporary rsync password file", "result": "Fail", "reason": reason},
                        {"partName": "Rsync connection", "result": "Fail", "reason": reason},
                        {"partName": "Destination directory", "result": "Fail", "reason": reason}
                    ])
                    return results
                # Build password file
                try:
                    with open(password_file, 'w', encoding='utf-8') as f:
                        f.write(rsync_pass)
                    os.chmod(password_file, 0o600)
                except IOError:
                    reason = f"Unable to create temporary rsync password file: {password_file}"
                    results.extend([
                        {"partName": "Writing temporary rsync password file", "result": "Fail", "reason": reason},
                        {"partName": "Rsync connection", "result": "Fail", "reason": reason},
                        {"partName": "Destination directory", "result": "Fail", "reason": reason}
                    ])

                    return results
            else:
                password_file = None

            contest_success, contest_detail = test_rsync_connection(cdt_cfg['rsyncServer'], cdt_cfg['rsyncUser'], password_file)
            if not contest_success:
                reason = f"Could not connect to rsync server: {cdt_cfg['rsyncServer']} as {cdt_cfg['rsyncUser']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Rsync connection", "result": "Fail", "reason": reason},
                    {"partName": "Destination directory", "result": "Fail", "reason": reason}
                ])
                return results

            results.append({"partName": "Rsync connection", "result": "Pass"})

            contest_success, contest_detail = test_rsync_connection(rsync_dest_path(cdt_cfg['rsyncServer'], cdt_cfg['destDir']), cdt_cfg['rsyncUser'], password_file)
            if not contest_success:
                reason = f"Unable to find destination directory: {cdt_cfg['destDir']} on the Rsync Server: {cdt_cfg['rsyncServer']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Destination directory", "result": "Fail", "reason": reason}
                ])

                return results

            results.append({"partName": "Destination directory", "result": "Pass"})

            contest_success, contest_detail = test_rsync_write_access(rsync_dest_path(cdt_cfg['rsyncServer'], cdt_cfg['destDir']), cdt_cfg['rsyncUser'], tmpdir, password_file)
            if not contest_success:
                reason = f"Unable to write to: {cdt_cfg['destDir']} on the Rsync Server: {cdt_cfg['rsyncServer']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])

                return results

            results.append({"partName": "Write test", "result": "Pass"})

        # Tests for SSH
        if transfer_type == 'ssh':

            use_pubkey = cdt_cfg['sshUseKey'] == 1
            ssh_pass = cdt_cfg.get('sshPass')
            if not use_pubkey and ssh_pass is None:
                reason = ("sshPass not available — worker API token may be misconfigured "
                          "or the password is not set for this transfer")
                results.extend([
                    {"partName": "SSH connection", "result": "Fail", "reason": reason},
                    {"partName": "Destination directory", "result": "Fail", "reason": reason},
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])
                return results

            contest_success, contest_detail = test_ssh_connection(cdt_cfg['sshServer'], cdt_cfg['sshUser'], passwd=ssh_pass, use_pubkey=use_pubkey)

            if not contest_success:
                reason = f"Unable to connect to SSH server: {cdt_cfg['sshServer']} as {cdt_cfg['sshUser']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "SSH connection", "result": "Fail", "reason": reason},
                    {"partName": "Destination directory", "result": "Fail", "reason": reason},
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])

                return results

            results.extend([{"partName": "SSH connection", "result": "Pass"}])

            contest_success, contest_detail = test_ssh_remote_directory(cdt_cfg['sshServer'], cdt_cfg['sshUser'], cdt_cfg['destDir'], passwd=ssh_pass, use_pubkey=use_pubkey)

            if not contest_success:
                reason = f"Unable to find destination directory: {cdt_cfg['destDir']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Destination directory", "result": "Fail", "reason": reason},
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])

                return results

            results.extend([{"partName": "Destination directory", "result": "Pass"}])

            contest_success, contest_detail = test_ssh_write_access(cdt_cfg['sshServer'], cdt_cfg['sshUser'], cdt_cfg['destDir'], passwd=ssh_pass, use_pubkey=use_pubkey)

            if not contest_success:
                reason = f"No write access on ssh server: {cdt_cfg['sshServer']} as {cdt_cfg['sshUser']} at {cdt_cfg['destDir']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])

                return results

            results.extend([{"partName": "Write test", "result": "Pass"}])

        # Tests for FTP (#199): destDir is an absolute path on the server
        if transfer_type == 'ftp':
            dest_dir = cdt_cfg['destDir']
            config_success, rclone_config = prepare_ftp_config(cdt_cfg, tmpdir)
            if not config_success:
                results.extend([
                    {"partName": "FTP server", "result": "Fail", "reason": rclone_config},
                    {"partName": "Destination directory", "result": "Fail", "reason": rclone_config},
                    {"partName": "Write test", "result": "Fail", "reason": rclone_config}
                ])
                return results

            server = ftp_server_label(cdt_cfg['ftpServer'])
            contest_success, contest_detail = test_ftp_connection(rclone_config, FTP_REMOTE, dest_dir)

            # rclone says "directory not found"; servers vary, e.g. "501 No such directory."
            if not contest_success and re.search(r'directory not found|no such', contest_detail, re.I):
                reason = f"Unable to find destination directory: {dest_dir} on FTP server"
                results.extend([
                    {"partName": "FTP server", "result": "Pass"},
                    {"partName": "Destination directory", "result": "Fail", "reason": reason},
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])
                return results

            if not contest_success:
                reason = f"Could not connect to FTP server: {server} as {cdt_cfg['ftpUser']}"
                if contest_detail:
                    reason += f" — {contest_detail}"
                results.extend([
                    {"partName": "FTP server", "result": "Fail", "reason": reason},
                    {"partName": "Destination directory", "result": "Fail", "reason": reason},
                    {"partName": "Write test", "result": "Fail", "reason": reason}
                ])
                return results

            results.extend([
                {"partName": "FTP server", "result": "Pass"},
                {"partName": "Destination directory", "result": "Pass"}
            ])

            write_success, write_detail = test_ftp_write_access(rclone_config, FTP_REMOTE, dest_dir)
            if not write_success:
                reason = f"Unable to write to: {dest_dir} on FTP server"
                if write_detail:
                    reason += f" — {write_detail}"
                results.append({"partName": "Write test", "result": "Fail", "reason": reason})
                return results

            results.append({"partName": "Write test", "result": "Pass"})

        return results

def test_cdt_rclone_destination(cfg):
    """Test an rclone destination for a cruise data transfer.

    ``destDir`` is either a local path or an rclone ``remote:path``. Local
    directories and SMB shares get their own tests. Any other rclone remote
    (SFTP, FTP, S3, Google Cloud Storage, Google Drive, WebDAV, ...) is tested
    with rclone itself: for bucket-based remotes (S3, GCS, B2, Azure Blob, ...)
    that the bucket exists, otherwise that the destination directory exists,
    then that a test file can be written and deleted. Failures include
    rclone's error message.

    Args:
        cfg: Cruise data transfer configuration.

    Returns:
        list[dict]: Test parts with ``partName``/``result``/``reason`` keys.
    """

    def _run_rclone(args):
        """Run ``rclone <args>``; return ``(True, stdout)`` or ``(False, error)``."""
        try:
            proc = subprocess.run(['rclone'] + args + RCLONE_TEST_FLAGS,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  check=True, text=True)
            return True, proc.stdout
        except subprocess.CalledProcessError as exc:
            return False, rclone_error(exc.stderr)
        except FileNotFoundError:
            return False, 'rclone is not installed'

    def _remote_features(remote_name):
        """Return ``(True, features)`` for the remote, or ``(False, error)`` if rclone can't open it."""
        success, output = _run_rclone(['backend', 'features', f'{remote_name}:'])
        if not success:
            return False, output
        try:
            return True, json.loads(output).get('Features', {})
        except ValueError:
            return True, {}

    def _verify_write_access(remote_path, gcs=False):
        """Copy a small file to ``remote_path`` and delete it; return ``(ok, error)``."""
        temp_file = tempfile.NamedTemporaryFile(delete=False)
        temp_file.write(b"rclone write test")
        temp_file.close()

        # Create a unique name to avoid conflicts
        remote_test_path = f"{remote_path.rstrip('/')}/.rclone-write-test-{uuid.uuid4().hex}.txt"
        cmd = ["copyto", temp_file.name, remote_test_path]

        if gcs:
            cmd += ["--gcs-bucket-policy-only", "--local-no-set-modtime"]

        try:
            success, detail = _run_rclone(cmd)
            if not success:
                return False, detail
            return _run_rclone(["deletefile", remote_test_path])
        finally:
            os.remove(temp_file.name)

    results = []
    if ':' not in cfg['destDir']:
        remote_name = None
        remote_path = cfg['destDir']
        remote_type = get_transfer_type(cfg['transferType'])
    else:
        remote_name, remote_path = cfg['destDir'].split(':', 1)
        remote_type = get_rclone_remote_type(remote_name)

        if remote_type is None:
            reason = "rclone remote does not exist or rclone config file not found"
            results.extend([
                {"partName": "Rclone remote config", "result": "Fail", "reason": reason}
            ])

            return results

        results.append({"partName": "Rclone remote config", "result": "Pass"})

    if remote_type == 'local':
        results.extend(test_local_destination(remote_path, cfg.get('localDirIsMountPoint', 0)))
        return results

    if remote_type == 'smb':
        with temporary_directory() as tmpdir:
            mntpoint = os.path.join(tmpdir, 'mntpoint')
            os.mkdir(mntpoint, 0o755)
            smb_version, smb_detail = detect_smb_version(cfg)

            results.extend(test_smb_destination(cfg, mntpoint, smb_version, smb_detail))
        return results

    if remote_name is None:
        return results

    # Any other rclone remote. Opening it also connects to it, so a remote
    # that can't be reached fails here rather than timing out again below.
    is_gcs = remote_type == 'google cloud storage'
    success, features = _remote_features(remote_name)
    if not success:
        # Label it as the check that would have run: bucket or directory
        if is_gcs:
            part_name = "Verify GCS bucket"
        elif remote_type in ('s3', 'b2', 'azureblob', 'swift', 'oracleobjectstorage', 'qingstor'):
            part_name = "Verify bucket"
        else:
            part_name = "Destination directory"
        reason = f"Unable to connect to rclone remote {remote_name}: {features}"
        results.extend([
            {"partName": part_name, "result": "Fail", "reason": reason},
            {"partName": "Write test", "result": "Fail", "reason": reason}
        ])
        return results

    if is_gcs or features.get('BucketBased', False):
        # Buckets have no real directories, so check the bucket itself
        part_name = "Verify GCS bucket" if is_gcs else "Verify bucket"
        bucket_name = remote_path.lstrip('/').split('/', 1)[0]
        if not bucket_name:
            reason = f"No bucket in destination {cfg['destDir']}; use {remote_name}:<bucket>/<path>"
            success = False
        else:
            success, detail = _run_rclone(['lsd', f"{remote_name}:{bucket_name}"])
            reason = f"Bucket {bucket_name} not found or not accessible: {detail}"
    else:
        part_name = "Destination directory"
        success, detail = _run_rclone(['lsf', cfg['destDir']])
        reason = f"Destination directory {cfg['destDir']} not found or not accessible: {detail}"

    if not success:
        results.extend([
            {"partName": part_name, "result": "Fail", "reason": reason},
            {"partName": "Write test", "result": "Fail", "reason": reason}
        ])
        return results

    results.append({"partName": part_name, "result": "Pass"})

    success, detail = _verify_write_access(cfg['destDir'], gcs=is_gcs)
    if not success:
        reason = f"No write access to {cfg['destDir']}: {detail}"
        results.append({"partName": "Write test", "result": "Fail", "reason": reason})
        return results

    results.append({"partName": "Write test", "result": "Pass"})

    return results

