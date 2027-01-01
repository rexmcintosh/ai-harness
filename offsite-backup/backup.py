#!/usr/bin/env python3
"""Encrypted home backups with online SQLite copies and fail-closed retention."""
import argparse
from contextlib import ExitStack, closing, contextmanager
from datetime import datetime, timezone
import errno
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
import tempfile
from zoneinfo import ZoneInfo
import socket

SKIP_DIRS = {'node_modules', '.venv', 'venv', '__pycache__', '.cache', '.npm', '.rustup'}
# The runner's own credentials are machine-bound and kept in the recovery record instead.
# ultimate-portugal/dist is build output: a site build replaces it during the backup and
# made the run fail (2026-12-11). Rebuild it with `npm run build`. Rex, 2026-12-24.
EXCLUDED_RELATIVE = ('.local/share/pipx/venvs', '.cargo/registry', '.config/restic-offsite',
                     'projects/ultimate-portugal/dist')
# T3 Code's undo points, in every ordinary checkout. Automatic `git gc` moves loose refs
# into packed-refs, and many of these vanished while restic read them (2026-12-27). Their
# commits are backed up like other Git objects; README's recipe rebuilds most refs. Never
# widen this to other refs: a vanished branch is a gap in the snapshot and must fail the run.
EXCLUDED_ANYWHERE = ('.git/refs/t3',)
CONFIG = Path.home() / '.config/restic-offsite/config.json'
STDERR_TAIL = 32768
STDOUT_LIMIT = 1024 * 1024
TERMINAL = ('ok', 'failed', 'interrupted')
DISK_RESERVE = 512 * 1024 * 1024
STATE_RELATIVE = Path('.local/state/restic-offsite')
# Kept restic metadata cache for the backup step only. Without it every unchanged
# folder costs a round trip to the cloud to read its previous listing; on 2027-01-01
# that was about 0.65 s per folder, and runs neared restic_timeout. Safe to delete.
BACKUP_CACHE = 'backup-cache'


class Terminated(RuntimeError):
    """A stop signal arrived; raised so the run records a failed status."""


def _terminate(signum, frame):
    # Let cleanup and status writes finish after the first stop request.
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, signal.SIG_IGN)
    raise Terminated('stopped by ' + signal.Signals(signum).name)


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + '.', dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(value, file, indent=2)
            file.write('\n')
            file.flush()
            os.fsync(file.fileno())
        tmp.replace(path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        tmp.unlink(missing_ok=True)


def _layout():
    home = Path.home()
    state = home / STATE_RELATIVE
    if (not home.is_absolute() or home == home.parent or not home.is_dir()
            or home.resolve(strict=True) != home or state.resolve() != state):
        raise ValueError('Unsafe backup paths: expected a real runner home and state directory')
    return home, state


def backup_paths(config):
    """Only configure()'s exact layout is safe for recursive scratch cleanup."""
    home, state = _layout()
    if config.get('home') != str(home) or config.get('state') != str(state):
        raise ValueError('Unsafe backup paths: configured home or backup state directory differs')
    return home, state


def _check_state(state, locked):
    if locked.resolve(strict=True) != state or not locked.samefile(state):
        raise OSError('Backup state directory changed during the run')


@contextmanager
def _runtime_lock():
    """Keep a private lock outside the state tree, even if a parent of state moves."""
    uid = os.geteuid()
    runtime = Path(os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{uid}')
    if not runtime.is_absolute() or runtime.resolve(strict=True) != runtime:
        raise ValueError('Expected a real, absolute runtime directory')
    with ExitStack() as stack:
        directory = os.open(runtime, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, directory)
        info = os.fstat(directory)
        if info.st_uid != uid or info.st_mode & 0o077:
            raise ValueError('Expected a private runtime directory owned by the runner')
        # Leave the name in place. Closing the descriptor releases the lock.
        fd = os.open('restic-offsite.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                     0o600, dir_fd=directory)
        stack.callback(os.close, fd)
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                or info.st_uid != uid or info.st_mode & 0o077):
            raise ValueError('Expected a private, regular runtime lock file')
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


@contextmanager
def _directory_lock(state):
    with _runtime_lock():
        state.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield fd
        finally:
            os.close(fd)


@contextmanager
def run_lock(state):
    """Keep local writes and cleanup on the directory we locked even if it moves."""
    with _directory_lock(state) as fd:
        locked = Path('/proc/self/fd') / str(fd)
        _check_state(state, locked)
        # Keep the file lock for compatibility with older runs.
        lock_fd = os.open('run.lock', os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                          0o600, dir_fd=fd)
        with os.fdopen(lock_fd, 'a') as lock:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise ValueError('Unsafe backup paths: expected a regular lock file')
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield locked



def restic(config, args, capture=False):
    env = os.environ.copy()
    # Do not inherit another repository, password command or cloud session token.
    for key in list(env):
        if key.startswith(('RESTIC_', 'AWS_')):
            env.pop(key)
    env.update(RESTIC_REPOSITORY=config['repository'], RESTIC_PASSWORD=config['password'],
               AWS_ACCESS_KEY_ID=config['access_key'], AWS_SECRET_ACCESS_KEY=config['secret_key'])
    # Only the backup step passes a kept cache (see run_backup); every other command,
    # including manual ones, runs without one.
    cache = config.get('_cache_dir')
    cache_args = ['--cache-dir', cache] if cache else ['--no-cache']
    command = [config.get('restic', '/usr/bin/restic'), *cache_args, *args]
    timeout = config.get('restic_timeout', 10 * 60 * 60)
    if '_deadline' in config:
        # Stay inside the run budget so the runner, not systemd, records a timeout.
        timeout = min(timeout, max(1, config['_deadline'] - time.monotonic()))
    if not capture:
        return subprocess.run(command, env=env, check=True, timeout=timeout)
    # Drain both pipes concurrently; keep only a bounded stderr tail, never spooled to disk.
    process = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    stdout, tail, cut, overflow = [], bytearray(), [False], [False]
    def drain_stdout():
        # Captured commands print one summary line or one probe; refuse anything larger.
        stdout.append(process.stdout.read(STDOUT_LIMIT + 1))
        while process.stdout.read1(65536):
            overflow[0] = True
        overflow[0] = overflow[0] or len(stdout[0]) > STDOUT_LIMIT
    def drain_stderr():
        for chunk in iter(lambda: process.stderr.read1(65536), b''):
            tail.extend(chunk)
            if len(tail) > STDERR_TAIL:
                del tail[:-STDERR_TAIL]
                cut[0] = True
    readers = [threading.Thread(target=f, daemon=True) for f in (drain_stdout, drain_stderr)]
    for reader in readers:
        reader.start()
    try:
        returncode = process.wait(timeout=timeout)
    except BaseException:
        process.kill()
        process.wait()
        for reader in readers:
            reader.join(timeout=5)
        raise
    for reader in readers:
        reader.join()
    process.stdout.close()
    process.stderr.close()
    if overflow[0] and returncode == 0:
        raise RuntimeError(f'restic {args[0]} printed more output than expected')
    result = subprocess.CompletedProcess(command, returncode, stdout[0] if stdout else b'', None)
    if returncode == 0:
        return result
    tail, start = bytes(tail), cut[0]
    if start:
        # Drop the partial first line so a cut-off credential cannot escape redaction.
        tail = tail.partition(b'\n')[2]
    # Keep diagnostics, never dump restored stdout or credentials.
    detail = tail.decode('utf-8', errors='replace')
    for field in ('password', 'secret_key', 'access_key'):
        if config.get(field):
            detail = detail.replace(config[field], '[redacted]')
    try:
        _, state = backup_paths(config)
        atomic_json(state / 'last-error.json', {
            'operation': args[0] if args else 'unknown', 'exit_code': returncode,
            'stderr': detail[-STDERR_TAIL:], 'stderr_truncated': bool(start),
            'at': datetime.now(timezone.utc).isoformat()})
    except Exception:
        # Diagnostics are best effort; preserve the actual command failure.
        print('Could not save private command diagnostics.', file=sys.stderr)
    raise subprocess.CalledProcessError(returncode, command, result.stdout,
                                        detail[-STDERR_TAIL:].encode())



def _open_directory(root, relative):
    """Reopen each component without following links or retaining a descriptor per level."""
    fd = os.dup(root)
    try:
        for part in relative.parts:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            os.close(fd)
            fd = child
        return fd
    except BaseException:
        os.close(fd)
        raise


def _database_info(directory, name):
    # A regular entry can be replaced by a link or FIFO after enumeration.
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP):
            return None
        raise
    try:
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and os.read(fd, 16) == b'SQLite format 3\x00':
            return info
    finally:
        os.close(fd)


def _readonly_files():
    """SQLite exposes the filename but no fileno(). Find possible read-only handles."""
    files = set()
    for entry in os.listdir('/proc/self/fd'):
        try:
            info = os.fstat(int(entry))
            flags = fcntl.fcntl(int(entry), fcntl.F_GETFL)
        except OSError as error:
            if error.errno == errno.EBADF:  # listdir's own descriptor has closed
                continue
            raise
        if stat.S_ISREG(info.st_mode) and not flags & os.O_PATH and flags & os.O_ACCMODE == os.O_RDONLY:
            files.add((int(entry), info.st_dev, info.st_ino))
    return files


@contextmanager
def _open_source(source, discovered):
    """Pin the discovered inode and keep SQLite's real path for WAL lookup."""
    try:
        fd = os.open(source, os.O_PATH | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield None
        return
    try:
        pinned = Path('/proc/self/fd') / str(fd)
        if not os.path.samestat(discovered, os.fstat(fd)) or pinned.resolve(strict=True) != source:
            raise RuntimeError('Database path changed after discovery')
        before = _readonly_files()
        expected = (discovered.st_dev, discovered.st_ino)
        cached = sum((dev, ino) == expected for _, dev, ino in before)
        with ExitStack() as connections:
            # Staging is single-threaded. SQLite can reuse a descriptor held
            # for a local WAL writer. Hold reused connections without querying
            # them until we can identify one fresh descriptor for this open.
            for _ in range(cached + 1):
                try:
                    # backup() retries busy pages via progress(). Do not wait inside SQLite.
                    db = sqlite3.connect(pinned.as_uri() + '?mode=ro', uri=True, timeout=0)
                except sqlite3.OperationalError:
                    if not source.exists():
                        yield None
                        return
                    raise
                connections.callback(db.close)
                added = _readonly_files() - before
                if added:
                    break
            if len(added) != 1 or next(iter(added))[1:] != expected:
                raise RuntimeError('Database path changed while opening')
            # SQLite resolves procfs paths. A rename during open can change
            # the database name and hence which WAL SQLite would consult.
            opened = db.execute('PRAGMA database_list').fetchone()[2]
            if opened != str(source) or not os.path.samestat(discovered, source.lstat()):
                raise RuntimeError('Database path changed while opening')
            yield db
    finally:
        os.close(fd)


def _databases(home, stage, check_budget):
    """Check time during enumeration too. os.walk builds a whole directory before yielding."""
    excluded = {home / relative for relative in EXCLUDED_RELATIVE}
    excluded.update((stage.resolve(), home / '.codex/recovery-backups', home / 'migration-archive'))
    pending = [Path()]
    root = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        while pending:
            check_budget()
            parent = pending.pop()
            try:
                directory = _open_directory(root, parent)
            except (FileNotFoundError, NotADirectoryError):
                continue
            try:
                with os.scandir(directory) as entries:
                    for entry in entries:
                        check_budget()
                        relative = parent / entry.name
                        if entry.is_dir(follow_symlinks=False):
                            if entry.name not in SKIP_DIRS and entry.name != '.git' and home / relative not in excluded:
                                pending.append(relative)
                        elif entry.is_file(follow_symlinks=False):
                            info = _database_info(directory, entry.name)
                            if info is not None:
                                yield home / relative, info
            finally:
                os.close(directory)
    finally:
        os.close(root)


# A SQLite progress callback cannot run while the engine waits for a lock.
# Check the closed copy in an isolated interpreter the parent can stop.
# Query-only keeps SQL read-only while letting SQLite remove empty WAL sidecars
# when it closes the private copy. A mode=ro connection leaves them in staging.
_QUICK_CHECK = """\
import sqlite3, sys
from contextlib import closing
with closing(sqlite3.connect(sys.argv[1], uri=True)) as db:
    db.execute('PRAGMA query_only=ON')
    if db.execute('PRAGMA quick_check').fetchone() != ('ok',):
        sys.exit(1)
"""


def _check_copy(target, deadline, run_deadline):
    run_first = run_deadline is not None and run_deadline <= deadline
    limit = run_deadline if run_first else deadline
    message = ('Backup run budget exhausted during database integrity check' if run_first
               else 'Database integrity check timed out')
    uri = target.resolve(strict=True).as_uri() + '?mode=rw'
    command = [sys.executable, '-I', '-B', '-S', '-c', _QUICK_CHECK, uri]
    remaining = limit - time.monotonic()
    if remaining <= 0:
        raise TimeoutError(message)
    try:
        result = subprocess.run(command, timeout=remaining, stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except subprocess.TimeoutExpired as error:
        raise TimeoutError(message) from error
    if time.monotonic() >= limit:
        raise TimeoutError(message)
    if result.returncode:
        raise RuntimeError('Database copy failed integrity check')


def snapshot_databases(home, stage, timeout=600, discovered=None, run_deadline=None):
    """Include committed WAL transactions. Run before starting any I/O threads.

    Identifying SQLite's file descriptor requires exclusive access to this
    process's regular file opens. Other processes can keep using the database.
    """
    databases = []
    def check_run_budget():
        if run_deadline is not None and time.monotonic() >= run_deadline:
            raise TimeoutError('Backup run budget exhausted during database copies')
    for path, info in _databases(home, stage, check_run_budget):
        databases.append((path, info))
        if discovered is not None:
            discovered.append(path.relative_to(home))
    # Keep space for the OS and for DB growth during online backup.
    def size(path):
        check_run_budget()
        try:
            return path.stat().st_size
        except FileNotFoundError:
            return 0
    required = sum(size(p) + size(Path(str(p) + '-wal')) for p, _ in databases)
    check_run_budget()
    if shutil.disk_usage(home).free < required * 2 + DISK_RESERVE:
        raise RuntimeError('Insufficient disk space for consistent database copies')
    stage.mkdir(parents=True, mode=0o700)
    manifest = []
    for source, info in databases:
        check_run_budget()
        if shutil.disk_usage(stage).free < DISK_RESERVE:
            raise RuntimeError('Disk space fell below the reserve during database copies')
        relative = source.relative_to(home)
        target = stage / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        check_run_budget()
        deadline = time.monotonic() + timeout
        def progress(status, remaining, total):
            if time.monotonic() >= deadline:
                raise TimeoutError('Database snapshot timed out')
            check_run_budget()
            # Databases can grow after the estimate; stop while the reserve still remains.
            if shutil.disk_usage(stage).free < DISK_RESERVE:
                raise RuntimeError('Disk space fell below the reserve during database copies')
        with _open_source(source, info) as src:
            if src is None:  # The caller counts missing copies before allowing an upload.
                continue
            with closing(sqlite3.connect(target)) as dst:
                src.backup(dst, pages=256, progress=progress, sleep=0.05)
        _check_copy(target, deadline, run_deadline)
        target.chmod(0o600)
        manifest.append(str(relative))
    check_run_budget()
    atomic_json(stage / 'manifest.json', manifest)
    return manifest


def clear_stale_locks(config):
    """Remove repository locks left by a killed run, before this run needs the repository.

    A run stopped mid-way (a restart, the memory guard) leaves its restic lock behind, and
    every later run then fails on it: on 2026-11-27 one stale lock failed the next backup.
    Plain `restic unlock` (never --remove-all) removes only stale locks: one from a process
    on this host that no longer exists, or one not refreshed for 30 minutes. A live lock is
    never touched. Best effort: a failure here is printed and the backup goes on, so a lock
    that is really in use is still reported by the backup command itself."""
    try:
        restic(dict(config, restic_timeout=300), ['unlock'])
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as error:
        print(f'Could not check for stale repository locks ({type(error).__name__}); continuing.',
              file=sys.stderr)


def run_backup(config):
    # One budget for the whole run, below the service's TimeoutStartSec of 12 hours.
    config = dict(config, _deadline=time.monotonic() + config.get('run_timeout', 11 * 60 * 60))
    home, configured_state = backup_paths(config)
    if (configured_state / 'sqlite').is_symlink():
        raise ValueError('Unsafe backup paths: database staging must not be a symlink')
    with run_lock(configured_state) as state:
        stage = state / 'sqlite'
        status = {'status': 'running', 'stage': 'sqlite', 'verified': False,
                  'started_at': datetime.now(timezone.utc).isoformat()}
        try:
            previous = json.loads((state / 'status.json').read_text())
        except FileNotFoundError:
            previous = {}
        except (OSError, ValueError):
            previous = {'status': 'unknown'}
        if not isinstance(previous, dict):
            previous = {'status': 'unknown'}
        if previous.get('status', 'ok') not in ('ok', 'failed'):
            # The lock is ours, so that run was killed before it recorded a result.
            status['previous_run_interrupted'] = {k: previous.get(k) for k in ('started_at', 'stage')}
        atomic_json(state / 'status.json', status)
        try:
            clear_stale_locks(config)
            _check_state(configured_state, state)
            # Only this runner owns this exact staging directory and its verify caches.
            if stage.exists():
                shutil.rmtree(stage)
            for stale_cache in state.glob('verify-cache-*'):
                try:
                    if stale_cache.is_dir() and not stale_cache.is_symlink():
                        shutil.rmtree(stale_cache)
                    else:
                        stale_cache.unlink()
                except OSError:
                    # Excluded from backups, so a leftover cache only costs local space.
                    print(f'Could not remove stale {stale_cache.name}; continuing.', file=sys.stderr)
            discovered = []
            manifest = snapshot_databases(home, stage, timeout=config.get('sqlite_timeout', 600),
                                          discovered=discovered, run_deadline=config['_deadline'])
            _check_state(configured_state, state)
            copied = set(manifest)
            missing = sum(str(relative) not in copied for relative in discovered)
            status.update(database_count=len(manifest), skipped_database_count=missing)
            # A skipped path could return and disappear again during the upload.
            if missing:
                raise RuntimeError('A discovered database disappeared before copying. Retry the backup.')
            probe = secrets.token_hex(32)
            (stage / 'recovery-probe.txt').write_text(probe)
            # The child reads the staged files via the validated home, never
            # through the parent process's private directory descriptor.
            # --quiet keeps JSON output to the final summary; status lines would
            # otherwise accumulate in memory for the whole multi-hour upload.
            args = ['backup', str(home), '--host', config['host'], '--tag', 'bebop-offsite',
                    '--json', '--quiet']
            for directory in sorted(SKIP_DIRS):
                args += ['--exclude', directory]
            # Exclude every discovered live SQLite file and journal, even one deleted and
            # recreated during copying; restore the consistent copies instead.
            for relative in discovered:
                for suffix in ('', '-wal', '-shm', '-journal'):
                    path = str(home / relative) + suffix
                    pattern = ''.join('\\' + c if c in '\\*?[]' else c for c in path)
                    args += ['--exclude', pattern]
            for relative in EXCLUDED_RELATIVE:
                args += ['--exclude', str(home / relative)]
            for pattern in EXCLUDED_ANYWHERE:
                args += ['--exclude', pattern]
            # A verify cache left by a killed run is scratch metadata, not data to keep.
            escaped_state = ''.join('\\' + c if c in '\\*?[]' else c for c in str(configured_state))
            args += ['--exclude', escaped_state + '/verify-cache-*']
            # The kept cache holds encrypted copies of repository metadata, not data to keep.
            args += ['--exclude', escaped_state + '/' + BACKUP_CACHE]
            status['stage'] = 'backup'
            atomic_json(state / 'status.json', status)
            cache_config = dict(config, _cache_dir=_backup_cache(configured_state, state))
            result = restic(cache_config, args, capture=True)
            events = (json.loads(line) for line in reversed(result.stdout.splitlines()) if line)
            summary = next(e for e in events if e.get('message_type') == 'summary')
            # The run stays "running" until cleanup; only last-success records a verified snapshot.
            status.update(snapshot_id=summary['snapshot_id'], probe=probe,
                          uploaded_at=datetime.now(timezone.utc).isoformat())
            status['stage'] = 'verification'
            atomic_json(state / 'status.json', status)
            verified = _verify_locked(config, state, dict(status))
            atomic_json(state / 'last-success.json', verified)
            status.update(verified=True, verified_at=verified['verified_at'], stage='retention')
            atomic_json(state / 'status.json', status)
            retention = ['forget', '--host', config['host'], '--tag', 'bebop-offsite',
                         '--group-by', 'host,tags', '--keep-daily', '30', '--keep-monthly', '6']
            # Weekly pruning frees old data; retention itself runs after each good backup.
            if datetime.now(ZoneInfo('Europe/Lisbon')).weekday() == 6:
                retention += ['--prune']
            restic(config, retention)
            _check_state(configured_state, state)
            # Report success only after this run's staging is gone.
            status['stage'] = 'cleanup'
            atomic_json(state / 'status.json', status)
            shutil.rmtree(stage)
            status.update(status='ok', stage='complete', finished_at=datetime.now(timezone.utc).isoformat())
            atomic_json(state / 'status.json', status)
            print('Backup and recovery check passed.', flush=True)
        except Exception as error:
            status.update(status='failed', failed_stage=status['stage'],
                          error_type=type(error).__name__,
                          restic_exit_code=getattr(error, 'returncode', None),
                          failed_at=datetime.now(timezone.utc).isoformat())
            status['finished_at'] = status['failed_at']
            atomic_json(state / 'status.json', status)
            raise
        finally:
            if stage.exists():
                already_failed = sys.exc_info()[0] is not None
                try:
                    shutil.rmtree(stage)
                except OSError:
                    if not already_failed:
                        raise
                    print('Could not remove database staging; original failure preserved.', file=sys.stderr)


def _backup_cache(configured_state, state):
    """Return the kept cache path for restic; it must be a private real directory."""
    locked = state / BACKUP_CACHE
    if locked.is_symlink() or (locked.exists() and not locked.is_dir()):
        # Never follow a link or delete a file placed at this name; stop visibly instead.
        raise ValueError('Unsafe backup paths: backup cache must be a real directory')
    locked.mkdir(mode=0o700, exist_ok=True)
    info = locked.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError('Unsafe backup paths: backup cache must be a private directory')
    if stat.S_IMODE(info.st_mode) & 0o077:
        locked.chmod(0o700)
    # Child processes need the real path. Only this process holds the directory fd.
    return str(configured_state / BACKUP_CACHE)


def verify(config):
    _, configured_state = backup_paths(config)
    with run_lock(configured_state) as state:
        try:
            current = json.loads((state / 'status.json').read_text()).get('status')
        except (OSError, ValueError, AttributeError):
            current = None
        if current == 'ok':
            return _verify_locked(config, state)
        # A later failed run does not erase an earlier verified snapshot; check that one
        # without overwriting the failed current state.
        try:
            last = json.loads((state / 'last-success.json').read_text())
        except (OSError, ValueError):
            last = None
        if not isinstance(last, dict) or not last.get('verified'):
            raise RuntimeError('No complete backup available to verify')
        verified = _verify_locked(config, state, dict(last))
        atomic_json(state / 'last-success.json', verified)
        print(f"Latest run is {current or 'unknown'}; verified last successful snapshot "
              f"{verified['snapshot_id'][:8]}.", flush=True)
        return verified


def _verify_locked(config, state, status=None):
    configured_state = Path(config['state'])
    _check_state(configured_state, state)
    in_run = status is not None
    if not in_run:
        status = json.loads((state / 'status.json').read_text())
        if status['status'] != 'ok':
            raise RuntimeError('No complete backup available to verify')
    # Every run checks repository structure and restores an exact snapshot's probe.
    # A fresh, temporary cache avoids fetching the same remote metadata pack
    # for every tree. It never carries previously cached data into the check.
    with tempfile.TemporaryDirectory(prefix='verify-cache-', dir=state) as cache:
        # Child processes need the real path. Only this process holds the directory fd.
        cache_path = str(configured_state / Path(cache).name)
        restic(config, ['check', '--no-cache=false', '--cache-dir', cache_path, '--with-cache'])
    _check_state(configured_state, state)
    probe_path = str(configured_state / 'sqlite/recovery-probe.txt')
    actual = restic(config, ['dump', status['snapshot_id'], probe_path], capture=True).stdout.decode()
    _check_state(configured_state, state)
    if actual != status['probe']:
        raise RuntimeError('Restored recovery probe does not match')
    status.update(status='ok', verified=True, verified_at=datetime.now(timezone.utc).isoformat())
    if not in_run:
        atomic_json(state / 'status.json', status)
    return status


def show_status(config):
    _, state = backup_paths(config)
    def read(directory):
        value = json.loads((directory / 'status.json').read_text())
        if not isinstance(value, dict):
            raise ValueError('status is not an object')
        return value

    try:
        status = read(state)
        if status.get('status') not in TERMINAL:
            try:
                with run_lock(state) as locked:
                    # The run may have completed between the first read and the lock.
                    status = read(locked)
                    if status.get('status') not in TERMINAL:
                        status.update(status='interrupted', note='Run stopped without a result; check the journal.',
                                      interrupted_detected_at=datetime.now(timezone.utc).isoformat())
                        atomic_json(locked / 'status.json', status)
            except BlockingIOError:
                pass
    except (OSError, ValueError) as error:
        print(json.dumps({'status': 'unknown', 'note': f'Status file unreadable ({type(error).__name__}); '
                          'check the journal and last-success.json.'}, indent=2))
        return
    print(json.dumps(status, indent=2))


def configure():
    home, state = _layout()
    restic_binary = shutil.which('restic')
    if not restic_binary:
        raise RuntimeError('Install restic before configuring the backup')
    if CONFIG.exists():
        raise RuntimeError('Configuration already exists; refusing to overwrite recovery credentials')
    print('Create a PRIVATE B2 bucket. Use a bucket-scoped Read and Write application key.')
    print('Save the endpoint, bucket, key ID, application key and a new backup password in Bitwarden.')
    endpoint = input('B2 S3 endpoint (s3.REGION.backblazeb2.com): ').strip()
    bucket = input('Bucket name: ').strip()
    if not re.fullmatch(r's3\.[a-z0-9-]+\.backblazeb2\.com', endpoint):
        raise ValueError('Use the S3 endpoint displayed for your B2 bucket')
    if not re.fullmatch(r'[a-zA-Z0-9-]{6,63}', bucket):
        raise ValueError('Invalid B2 bucket name')
    key_id = getpass.getpass('Application key ID: ').strip()
    app_key = getpass.getpass('Application key: ').strip()
    password = getpass.getpass('Backup password saved in Bitwarden (at least 20 characters): ')
    repeat = getpass.getpass('Repeat backup password: ')
    if not key_id or not app_key or len(password) < 20 or password != repeat:
        raise ValueError('Keys must be present; passwords must match and contain at least 20 characters')
    CONFIG.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    CONFIG.parent.chmod(0o700)
    atomic_json(CONFIG, {'home': str(home),
                        'state': str(state),
                        'machine_id': Path('/etc/machine-id').read_text().strip(),
                        'host': socket.gethostname() + '-' + Path('/etc/machine-id').read_text().strip()[:12],
                        'restic': restic_binary,
                        'sqlite_timeout': 600, 'restic_timeout': 36000,
                        'repository': f's3:https://{endpoint}/{bucket}',
                        'password': password, 'access_key': key_id, 'secret_key': app_key})
    print('Private configuration saved. Credentials were not placed in shell history.')


def load_config():
    for path, mode in ((CONFIG.parent, '700'), (CONFIG, '600')):
        info = path.stat()
        if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
            raise RuntimeError(f'Configuration must be private to its owner: chmod {mode} {path}')
    config = json.loads(CONFIG.read_text())
    if config['machine_id'] != Path('/etc/machine-id').read_text().strip():
        raise RuntimeError('Configuration belongs to another machine; configure this machine separately')
    backup_paths(config)
    return config


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=['configure', 'init', 'backup', 'verify', 'status', 'restic'])
    parser.add_argument('args', nargs=argparse.REMAINDER)
    args = parser.parse_args()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _terminate)
    if args.command == 'configure':
        configure()
        return
    config = load_config()
    if args.command == 'init':
        restic(config, ['init'])
    elif args.command == 'backup':
        run_backup(config)
    elif args.command == 'verify':
        verify(config)
    elif args.command == 'status':
        show_status(config)
    else:
        restic(config, args.args)


if __name__ == '__main__':
    try:
        main()
    except BlockingIOError:
        print('Backup or verification already running; this operation did not change its state.', file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        # Do not dump config or subprocess output; either can contain private data.
        if isinstance(error, subprocess.CalledProcessError):
            detail = f'restic exit code {error.returncode}'
        elif isinstance(error, (RuntimeError, ValueError, OSError)):
            detail = str(error)
        else:
            detail = type(error).__name__
        print(f'Backup operation failed: {detail}. Check status and the run journal.', file=sys.stderr)
        sys.exit(1)
