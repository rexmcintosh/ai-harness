import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
import contextlib
import io
from types import SimpleNamespace

spec = importlib.util.spec_from_file_location('backup', Path(__file__).with_name('backup.py'))
backup = importlib.util.module_from_spec(spec)
if spec.loader and Path(spec.origin).exists():
    spec.loader.exec_module(backup)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        self.home = self.base / 'home'
        self.home.mkdir()
        self.runtime = self.base / 'runtime'
        self.runtime.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), XDG_RUNTIME_DIR=str(self.runtime)))
        self.state = self.home / '.local/state/restic-offsite'
        self.state.mkdir(parents=True)
        self.config = {'home': str(self.home), 'state': str(self.state),
                       'repository': str(self.base / 'repo'), 'password': 'test-only-secret',
                       'host': 'test-vm-a', 'access_key': '', 'secret_key': '', 'restic': '/usr/bin/restic'}

    def make_db(self):
        db = self.home / r'projects/app/state[work]?*\data.sqlite'
        db.parent.mkdir(parents=True)
        conn = sqlite3.connect(db)
        self.addCleanup(conn.close)
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('CREATE TABLE notes (text TEXT)')
        conn.execute("INSERT INTO notes VALUES ('survives live WAL')")
        conn.commit()
        return db

    # Copying only the main file would lose committed WAL rows.
    def test_sqlite_online_snapshot_includes_committed_wal(self):
        self.make_db()
        backup.snapshot_databases(self.home, self.state / 'sqlite')
        copies = self.state / 'sqlite' / 'projects/app'
        self.assertEqual([p.name for p in copies.iterdir()], [r'state[work]?*\data.sqlite'])
        with sqlite3.connect(self.state / r'sqlite/projects/app/state[work]?*\data.sqlite') as conn:
            self.assertEqual(conn.execute('SELECT text FROM notes').fetchall(),
                             [('survives live WAL',)])

    def test_repeated_copy_while_an_in_process_wal_writer_stays_open(self):
        source = self.make_db()
        unrelated = self.base / 'other.txt'
        unrelated.write_text('unrelated')
        self.enterContext(unrelated.open('rb'))
        for n in range(3):
            stage = self.base / f'stage-{n}'
            backup.snapshot_databases(self.home, stage)
            with contextlib.closing(sqlite3.connect(stage / source.relative_to(self.home))) as db:
                self.assertEqual(db.execute('SELECT text FROM notes').fetchone(), ('survives live WAL',))

    def test_failed_cloud_command_keeps_error_without_credentials(self):
        executable = self.base / 'cloud-error'
        executable.write_text('#!/bin/sh\nprintf "storage cap exceeded: %s %s\\n" "$AWS_SECRET_ACCESS_KEY" "$RESTIC_PASSWORD" >&2\nexit 1\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        self.config['secret_key'] = 'test-cloud-secret'
        with self.assertRaises(subprocess.CalledProcessError):
            backup.restic(self.config, ['backup', str(self.home)], capture=True)
        error = json.loads((self.state / 'last-error.json').read_text())
        self.assertIn('storage cap exceeded', error['stderr'])
        self.assertNotIn('test-cloud-secret', error['stderr'])
        self.assertNotIn('test-only-secret', error['stderr'])
        self.assertEqual(error['exit_code'], 1)
        self.assertEqual((self.state / 'last-error.json').stat().st_mode & 0o777, 0o600)

    def test_diagnostic_write_failure_preserves_original_command_error(self):
        executable = self.base / 'command-error'
        executable.write_text('#!/bin/sh\nprintf "original failure\\n" >&2\nexit 17\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        # A real filesystem failure during atomic replacement.
        (self.state / 'last-error.json').mkdir()
        for args in (['backup'], []):
            with self.subTest(args=args):
                with self.assertRaises(subprocess.CalledProcessError) as caught:
                    backup.restic(self.config, args, capture=True)
                self.assertEqual(caught.exception.returncode, 17)
                self.assertIn(b'original failure', caught.exception.stderr)

    def test_excluded_dependency_database_is_not_staged(self):
        db = self.home / '.local/share/pipx/venvs/tool/data.sqlite'
        db.parent.mkdir(parents=True)
        with sqlite3.connect(db) as conn:
            conn.execute('CREATE TABLE derived (value TEXT)')
        self.assertEqual(backup.snapshot_databases(self.home, self.state / 'sqlite'), [])
        self.assertFalse((self.state / 'sqlite/.local/share/pipx').exists())

    def test_database_timeout_stops_incomplete_copy(self):
        self.make_db()
        with self.assertRaises(TimeoutError):
            backup.snapshot_databases(self.home, self.state / 'sqlite', timeout=0)

    def test_run_deadline_interrupts_a_locked_quick_check_and_records_failure(self):
        source = self.home / 'locked-copy.db'
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.execute('CREATE TABLE sample (n INTEGER)')
        target = self.state / 'sqlite' / source.name
        connect = sqlite3.connect
        blockers = []

        class LockAfterCopy(sqlite3.Connection):
            def backup(self, *args, **kwargs):
                super().backup(*args, **kwargs)
                blocker = connect(target)
                blocker.execute('BEGIN EXCLUSIVE')
                blockers.append(blocker)

        def lock_copy(path, *args, **kwargs):
            if kwargs.get('uri'):
                kwargs['factory'] = LockAfterCopy
            return connect(path, *args, **kwargs)

        self.addCleanup(lambda: [db.close() for db in blockers])
        started = time.monotonic()
        with patch.object(backup.sqlite3, 'connect', side_effect=lock_copy), patch.object(backup, 'restic') as run:
            with self.assertRaisesRegex(TimeoutError, 'run budget'):
                backup.run_backup(dict(self.config, run_timeout=1))
        self.assertTrue(blockers)
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual([call.args[1] for call in run.call_args_list], [['unlock']])
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['status'], status['failed_stage'], status['error_type']),
                         ('failed', 'sqlite', 'TimeoutError'))
        self.assertFalse(status['verified'])
        self.assertFalse(target.parent.exists())

    def test_source_lock_wait_cannot_consume_the_rest_of_the_run(self):
        source = self.home / 'locked-source.db'
        with contextlib.closing(sqlite3.connect(source, check_same_thread=False)) as db:
            db.execute('CREATE TABLE sample (n INTEGER)')
            db.execute('BEGIN EXCLUSIVE')
            # Bound a regression even if the source uses its old 30-second busy timeout.
            release = threading.Timer(3, db.rollback)
            release.start()
            started = time.monotonic()
            try:
                with self.assertRaisesRegex(TimeoutError, 'run budget'):
                    backup.snapshot_databases(self.home, self.state / 'sqlite', run_deadline=started + 0.3)
                self.assertLess(time.monotonic() - started, 2)
            finally:
                release.cancel()
                release.join()

    def test_integrity_check_rejects_an_invalid_copy(self):
        bad = self.base / 'damaged.sqlite'
        bad.write_bytes(b'not a database')
        with self.assertRaisesRegex(RuntimeError, 'failed integrity check'):
            backup._check_copy(bad, time.monotonic() + 10, None)

    def test_run_deadline_is_checked_between_files_in_one_directory(self):
        for n in range(12):
            (self.home / f'file-{n}').write_text('ordinary file')
        opened = []
        def watch_open(real_open):
            def open_file(path, *args, **kwargs):
                if Path(path).name.startswith('file-'):
                    opened.append(Path(path).name)
                return real_open(path, *args, **kwargs)
            return open_file

        with (patch.object(os, 'open', watch_open(os.open)),
              patch.object(Path, 'open', watch_open(Path.open)),
              patch.object(backup.time, 'monotonic', side_effect=lambda: 2 if opened else 0)):
            with self.assertRaisesRegex(TimeoutError, 'run budget'):
                backup.snapshot_databases(self.home, self.state / 'sqlite', run_deadline=1)
        self.assertEqual(len(opened), 1)
        self.assertFalse((self.state / 'sqlite').exists())

    def test_deadline_also_limits_directory_enumeration(self):
        for n in range(12):
            (self.home / f'entry-{n}').touch()
        seen = []
        scandir = os.scandir

        @contextlib.contextmanager
        def slow_scan(path):
            def entries(items):
                for item in items:
                    seen.append(item.name)
                    yield item
            with scandir(path) as items:
                yield entries(items)

        with patch.object(backup.os, 'scandir', slow_scan), patch.object(
                backup.time, 'monotonic', side_effect=lambda: 2 if seen else 0):
            with self.assertRaisesRegex(TimeoutError, 'run budget'):
                backup.snapshot_databases(self.home, self.state / 'sqlite', run_deadline=1)
        self.assertEqual(len(seen), 1)

    def test_a_queued_directory_replaced_by_a_link_is_not_searched(self):
        queued = self.home / 'queued'
        queued.mkdir()
        external = self.base / 'external'
        external.mkdir()
        with contextlib.closing(sqlite3.connect(external / 'outside.db')) as db:
            db.execute('CREATE TABLE sample (n INTEGER)')
        scandir = os.scandir

        @contextlib.contextmanager
        def swap_after_listing(path):
            with scandir(path) as items:
                yield items
            if (os.path.samestat(os.fstat(path), self.home.stat()) if isinstance(path, int)
                    else Path(path) == self.home):
                queued.rmdir()
                queued.symlink_to(external, target_is_directory=True)

        with patch.object(backup.os, 'scandir', swap_after_listing):
            self.assertEqual(backup.snapshot_databases(self.home, self.state / 'sqlite'), [])
        self.assertTrue(queued.is_symlink())

    def test_a_directory_swapped_just_before_scandir_cannot_redirect_the_scan(self):
        queued = self.home / 'queued'
        queued.mkdir()
        other = self.base / 'other'
        other.mkdir()
        with contextlib.closing(sqlite3.connect(other / 'outside.db')) as db:
            db.execute('CREATE TABLE sample (n INTEGER)')
        scandir = os.scandir

        def swap(path):
            if not queued.is_symlink() and (os.path.samestat(os.fstat(path), queued.stat())
                                            if isinstance(path, int) else Path(path) == queued):
                queued.rename(self.base / 'moved')
                queued.symlink_to(other, target_is_directory=True)
            return scandir(path)

        with patch.object(backup.os, 'scandir', swap):
            self.assertEqual(backup.snapshot_databases(self.home, self.state / 'sqlite'), [])
        self.assertTrue(queued.is_symlink())

    def test_a_file_swapped_to_a_fifo_cannot_block_discovery(self):
        candidate = self.home / 'candidate'
        candidate.touch()
        # A child gives this regression a hard upper bound even on the old blocking open.
        child = """
import importlib.util, os, sys
from pathlib import Path
spec = importlib.util.spec_from_file_location('backup', sys.argv[1])
backup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(backup)
home = Path(sys.argv[2])
candidate = home / 'candidate'
raw_open, path_open = os.open, Path.open
def swap():
    candidate.unlink()
    os.mkfifo(candidate)
def replace_at_open(path, *args, **kwargs):
    if Path(path).name == candidate.name:
        swap()
    return raw_open(path, *args, **kwargs)
def replace_at_path_open(path, *args, **kwargs):
    if path == candidate:
        swap()
    return path_open(path, *args, **kwargs)
os.open, Path.open = replace_at_open, replace_at_path_open
assert backup.snapshot_databases(home, home / 'stage') == []
"""
        subprocess.run([sys.executable, '-I', '-B', '-c', child, backup.__file__, self.home],
                       check=True, timeout=3)
        self.assertTrue(candidate.is_fifo())

    def test_discovered_database_cannot_be_redirected_before_copy(self):
        db = self.home / 'example.db'
        other = self.base / 'other.db'
        for path in (db, other):
            with contextlib.closing(sqlite3.connect(path)) as conn:
                conn.execute('CREATE TABLE sample (n INTEGER)')
        usage = backup.shutil.disk_usage

        def swap(path):
            if path == self.home:
                db.unlink()
                db.symlink_to(other)
            return usage(path)

        with patch.object(backup.shutil, 'disk_usage', side_effect=swap):
            with self.assertRaisesRegex(RuntimeError, 'Database path changed'):
                backup.snapshot_databases(self.home, self.state / 'sqlite')
        self.assertFalse((self.state / 'sqlite' / db.name).exists())

    def test_substitution_during_connect_cannot_copy_a_different_database(self):
        source = self.home / 'source.db'
        moved = self.base / 'moved.db'
        other = self.base / 'other.db'
        with contextlib.closing(sqlite3.connect(source)) as db:
            db.execute('CREATE TABLE original (n INTEGER)')
        with contextlib.closing(sqlite3.connect(other)) as db:
            db.execute('CREATE TABLE unrelated (n INTEGER)')
        connect = sqlite3.connect

        def substitute(path, *args, **kwargs):
            if not kwargs.get('uri'):
                return connect(path, *args, **kwargs)
            source.rename(moved)
            source.symlink_to(other)
            try:
                return connect(path, *args, **kwargs)
            finally:
                source.unlink()
                moved.rename(source)

        with patch.object(backup.sqlite3, 'connect', side_effect=substitute):
            with self.assertRaisesRegex(RuntimeError, 'Database path changed'):
                backup.snapshot_databases(self.home, self.state / 'sqlite')
        self.assertFalse((self.state / 'sqlite' / source.name).exists())

    def test_regular_database_replaced_after_discovery_is_refused(self):
        source = self.home / 'source.db'
        other = self.base / 'other.db'
        for path in (source, other):
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE sample (n INTEGER)')
        usage = backup.shutil.disk_usage

        def swap(path):
            if path == self.home:
                other.replace(source)
            return usage(path)

        with patch.object(backup.shutil, 'disk_usage', side_effect=swap):
            with self.assertRaisesRegex(RuntimeError, 'Database path changed'):
                backup.snapshot_databases(self.home, self.state / 'sqlite')
        self.assertFalse((self.state / 'sqlite' / source.name).exists())

    def test_sqlite_must_hold_the_discovered_inode_even_after_path_resolution(self):
        source = self.home / 'source.db'
        moved = self.base / 'moved.db'
        other = self.base / 'other.db'
        for path in (source, other):
            with contextlib.closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TABLE sample (n INTEGER)')
        connect = sqlite3.connect

        def substitute_at_open(path, *args, **kwargs):
            if not kwargs.get('uri'):
                return connect(path, *args, **kwargs)
            # Simulate the gap after SQLite has resolved its filename but
            # before it actually opens that name. Both later path checks match.
            resolved = source.as_uri() + '?mode=ro'
            source.rename(moved)
            other.rename(source)
            try:
                return connect(resolved, *args, **kwargs)
            finally:
                source.rename(other)
                moved.rename(source)

        with patch.object(backup.sqlite3, 'connect', side_effect=substitute_at_open):
            with self.assertRaisesRegex(RuntimeError, 'Database path changed'):
                backup.snapshot_databases(self.home, self.state / 'sqlite')
        self.assertFalse((self.state / 'sqlite' / source.name).exists())

    def test_configure_rejects_a_linked_home_before_asking_for_credentials(self):
        alias = self.base / 'alias'
        alias.symlink_to(self.home, target_is_directory=True)
        config = alias / '.config/restic-offsite/config.json'
        with (patch.dict(os.environ, HOME=str(alias)), patch.object(backup, 'CONFIG', config),
              patch('builtins.input', side_effect=AssertionError('unexpected prompt'))):
            with self.assertRaisesRegex(ValueError, 'Unsafe backup paths'):
                backup.configure()
        self.assertFalse(config.exists())

    def test_bad_config_cannot_clean_an_unrelated_state_directory(self):
        unrelated = self.home / 'project'
        for name in ('sqlite', 'verify-cache-data'):
            (unrelated / name).mkdir(parents=True)
            (unrelated / name / 'keep').write_text('important')
        self.config.update(state=str(unrelated), restic='/bin/false')
        process = self.run_cli('backup')
        _, error = process.communicate()
        self.assertNotEqual(process.returncode, 0)
        self.assertTrue((unrelated / 'sqlite' / 'keep').is_file())
        self.assertTrue((unrelated / 'verify-cache-data' / 'keep').is_file())
        self.assertEqual(sorted(p.name for p in unrelated.iterdir()), ['sqlite', 'verify-cache-data'])
        self.assertIn(b'Unsafe backup paths', error)

    def test_config_pins_both_paths_to_the_account_home(self):
        path = self.home / '.config/restic-offsite/config.json'
        path.parent.mkdir(parents=True, mode=0o700)
        other = self.base / 'other'
        other.mkdir()
        values = dict(self.config, machine_id=Path('/etc/machine-id').read_text().strip())
        for home, state in ((other, other / '.local/state/restic-offsite'),
                            (self.home, self.state.parent / 'other/../restic-offsite'),
                            (self.home, '.local/state/restic-offsite'), (self.home, '/'),
                            (self.home, ''), ('/', self.state)):
            with self.subTest(home=home, state=state), patch.object(backup, 'CONFIG', path):
                path.write_text(json.dumps(dict(values, home=str(home), state=str(state))))
                path.chmod(0o600)
                with self.assertRaisesRegex(ValueError, 'Unsafe backup paths'):
                    backup.load_config()

    def test_linked_state_parent_is_refused_before_any_cleanup(self):
        (self.state / 'sqlite').mkdir()
        sentinel = self.state / 'sqlite' / 'keep'
        sentinel.write_text('preserve')
        parent = self.home / '.local'
        moved = parent.rename(self.base / 'elsewhere')
        parent.symlink_to(moved, target_is_directory=True)
        with patch.object(backup, 'restic', side_effect=AssertionError('unexpected command')):
            with self.assertRaisesRegex(ValueError, 'Unsafe backup paths'):
                backup.run_backup(self.config)
        self.assertEqual(sentinel.read_text(), 'preserve')
        self.assertFalse((self.state / 'run.lock').exists())

    def test_linked_staging_is_refused_before_any_command(self):
        outside = self.base / 'outside'
        outside.mkdir()
        (outside / 'keep').write_text('preserve')
        (self.state / 'sqlite').symlink_to(outside, target_is_directory=True)
        with patch.object(backup, 'restic') as run:
            with self.assertRaisesRegex(ValueError, 'Unsafe backup paths'):
                backup.run_backup(self.config)
        run.assert_not_called()
        self.assertEqual((outside / 'keep').read_text(), 'preserve')

    def test_cleanup_cannot_follow_a_state_swap_during_a_run(self):
        other = self.base / 'other'
        for name in ('sqlite', 'verify-cache-test'):
            (other / name).mkdir(parents=True)
            (other / name / 'keep').write_text('preserve')
        original = self.base / 'original'

        def redirect(config, args, capture=False):
            if args == ['unlock']:
                self.state.rename(original)
                self.state.symlink_to(other, target_is_directory=True)
                return
            raise RuntimeError('unexpected command')

        with patch.object(backup, 'restic', side_effect=redirect):
            with self.assertRaisesRegex((OSError, ValueError), 'state|Unsafe backup paths'):
                backup.run_backup(self.config)
        self.assertEqual(sorted(p.name for p in other.iterdir()), ['sqlite', 'verify-cache-test'])
        for name in ('sqlite', 'verify-cache-test'):
            self.assertEqual((other / name / 'keep').read_text(), 'preserve')
        self.assertEqual(json.loads((original / 'status.json').read_text())['status'], 'failed')

    def test_disappearing_transient_file_does_not_drop_database(self):
        self.make_db()
        transient = self.home / 'temporary.json'
        transient.write_text('temporary')
        original_open = os.open
        def raced_open(path, *args, **kwargs):
            if Path(path).name == transient.name:
                transient.unlink()
            return original_open(path, *args, **kwargs)
        with patch.object(os, 'open', raced_open):
            manifest = backup.snapshot_databases(self.home, self.state / 'sqlite')
        self.assertFalse(transient.exists())
        self.assertEqual(manifest, [r'projects/app/state[work]?*\data.sqlite'])
        with sqlite3.connect(self.state / r'sqlite/projects/app/state[work]?*\data.sqlite') as conn:
            self.assertEqual(conn.execute('SELECT text FROM notes').fetchone()[0], 'survives live WAL')

    # Ignoring live WAL size would overcommit disk space despite a small main DB.
    def test_disk_reserve_includes_wal(self):
        self.make_db()
        with patch.object(backup.shutil, 'disk_usage', return_value=SimpleNamespace(free=536879104)):
            with self.assertRaisesRegex(RuntimeError, 'Insufficient disk space'):
                backup.snapshot_databases(self.home, self.state / 'sqlite')
        self.assertFalse((self.state / 'sqlite').exists())

    # Live databases can grow after the one-time estimate; copying must stop before the disk fills.
    def test_disk_reserve_rechecked_during_copy(self):
        self.make_db()
        free = iter([10 ** 12])
        def usage(path):
            return SimpleNamespace(free=next(free, backup.DISK_RESERVE - 1))
        with patch.object(backup.shutil, 'disk_usage', side_effect=usage):
            with self.assertRaisesRegex(RuntimeError, 'fell below the reserve'):
                backup.snapshot_databases(self.home, self.state / 'sqlite')

    # Excluding all hidden files or .git would lose secrets and unpushed work.
    def test_real_encrypted_backup_and_restore_preserves_work_excludes_dependencies(self):
        self.make_db()
        for name, data in {'.env': 'private setting', 'projects/app/.git/unpushed': 'local commit',
                           'projects/app/node_modules/lib/index.js': 'rebuild me',
                           'projects/app/asset.png': 'valuable image',
                           'projects/ultimate-portugal/dist/index.html': 'rebuild me',
                           'projects/ultimate-portugal/src/page.md': 'site source',
                           'projects/app/dist/kept.html': 'another project keeps its build',
                           '.config/restic-offsite/config.json': 'machine-bound credentials'}.items():
            p = self.home / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(data)
        backup.restic(self.config, ['init'])
        backup.run_backup(self.config)
        verified = backup.verify(self.config)
        target = self.base / 'restore'
        backup.restic(self.config, ['restore', verified['snapshot_id'], '--target', str(target)])
        restored = target / str(self.home).lstrip('/')
        self.assertEqual((restored / '.env').read_text(), 'private setting')
        self.assertEqual((restored / 'projects/app/.git/unpushed').read_text(), 'local commit')
        self.assertEqual((restored / 'projects/app/asset.png').read_text(), 'valuable image')
        self.assertFalse((restored / 'projects/app/node_modules').exists())
        self.assertFalse((restored / 'projects/ultimate-portugal/dist').exists())
        self.assertEqual((restored / 'projects/ultimate-portugal/src/page.md').read_text(), 'site source')
        self.assertTrue((restored / 'projects/app/dist/kept.html').exists())
        self.assertFalse((restored / '.config/restic-offsite').exists())
        self.assertFalse((restored / r'projects/app/state[work]?*\data.sqlite').exists())
        self.assertFalse((restored / r'projects/app/state[work]?*\data.sqlite-wal').exists())
        with sqlite3.connect(restored / r'.local/state/restic-offsite/sqlite/projects/app/state[work]?*\data.sqlite') as conn:
            self.assertEqual(conn.execute('SELECT text FROM notes').fetchone()[0], 'survives live WAL')
        self.assertTrue(json.loads((self.state / 'status.json').read_text())['verified'])

    # Exit 3 is a partial backup; it must never trigger retention or record success.
    def leave_stale_lock(self):
        """Kill a restic command while it holds an exclusive lock, as a restart does."""
        env = dict(os.environ, RESTIC_REPOSITORY=self.config['repository'],
                   RESTIC_PASSWORD=self.config['password'])
        locks = Path(self.config['repository']) / 'locks'
        for _ in range(5):
            proc = subprocess.Popen(['/usr/bin/restic', '--no-cache', 'repair', 'index', '--read-all-packs'],
                                    env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            deadline = time.monotonic() + 20
            while proc.poll() is None and not any(locks.iterdir()) and time.monotonic() < deadline:
                time.sleep(0.005)
            proc.kill()
            proc.wait()
            for lock in list(locks.iterdir()):
                # A kill during the write leaves a half-written lock. restic cannot read
                # it, so it blocks nothing; only a whole lock makes the test's point.
                whole = subprocess.run(['/usr/bin/restic', '--no-cache', '--no-lock', 'cat', 'lock',
                                        lock.name], env=env, capture_output=True).returncode == 0
                if whole:
                    return
                lock.chmod(0o600)
                lock.unlink()
        self.fail('could not leave a stale lock')

    def test_stale_lock_from_killed_run_is_cleared_before_backup(self):
        backup.restic(self.config, ['init'])
        self.leave_stale_lock()
        # Without the cleanup the repository refuses the backup.
        with self.assertRaises(subprocess.CalledProcessError):
            backup.restic(self.config, ['backup', str(self.home), '--host', 'x'], capture=True)
        (self.state / 'last-error.json').unlink()
        backup.run_backup(self.config)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'ok')
        self.assertFalse(any((Path(self.config['repository']) / 'locks').iterdir()))

    def test_failed_lock_cleanup_does_not_stop_the_backup(self):
        backup.restic(self.config, ['init'])
        calls = self.base / 'calls'
        executable = self.base / 'no-unlock-restic'
        executable.write_text(f'#!/bin/sh\necho "$*" >> {calls}\n'
                              'case "$*" in *unlock*) exit 1;; *) exec /usr/bin/restic "$@";; esac\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        backup.run_backup(self.config)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'ok')
        self.assertFalse((self.state / 'last-error.json').exists())
        # Plain unlock only: never --remove-all, which would also drop a live lock.
        self.assertEqual(calls.read_text().splitlines()[0], '--no-cache unlock')

    def test_restore_uses_the_last_verified_snapshot_after_a_failed_check(self):
        source = self.home / 'version.txt'
        source.write_text('verified')
        backup.restic(self.config, ['init'])
        backup.run_backup(self.config)
        previous = (self.state / 'last-success.json').read_bytes()
        source.write_text('unverified later upload')
        with (patch.object(backup, '_verify_locked', side_effect=RuntimeError('check failed')),
              patch.object(backup, 'restic', wraps=backup.restic) as run):
            with self.assertRaisesRegex(RuntimeError, 'check failed'):
                backup.run_backup(self.config)
        self.assertNotIn('forget', [call.args[1][0] for call in run.call_args_list])
        failed = (self.state / 'status.json').read_bytes()
        self.assertEqual(json.loads(failed)['failed_stage'], 'verification')
        self.assertEqual((self.state / 'last-success.json').read_bytes(), previous)
        latest = backup.restic(self.config, ['dump', 'latest', str(source)], capture=True)
        self.assertEqual(latest.stdout, b'unverified later upload')
        # A replacement machine can recover the previous record from the newer upload.
        record = backup.restic(self.config, ['dump', json.loads(failed)['snapshot_id'],
                                            str(self.state / 'last-success.json')], capture=True)
        self.assertEqual(record.stdout, previous)
        verified = backup.verify(self.config)
        self.assertEqual(verified['snapshot_id'], json.loads(previous)['snapshot_id'])
        self.assertNotEqual(verified['snapshot_id'], json.loads(failed)['snapshot_id'])
        self.assertEqual((self.state / 'status.json').read_bytes(), failed)
        target = self.base / 'restore'
        backup.restic(self.config, ['restore', verified['snapshot_id'], '--target', str(target)])
        self.assertEqual((target / str(source).lstrip('/')).read_text(), 'verified')

    def make_t3_repo(self):
        """A Git repository with a commit, a branch named t3/work and a T3 undo point."""
        repo = self.home / 'projects/app'
        repo.mkdir(parents=True, exist_ok=True)
        (repo / 'work.txt').write_text('committed work')
        git = ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', '-c', 'gc.auto=0']
        checkpoint = 'refs/t3/orchestration-v2/checkpoints/c2NvcGU/ordinal/1'
        def run(*args):
            return subprocess.run(['git', '-C', str(repo), *git, *args], check=True,
                                  capture_output=True, text=True).stdout.strip()
        run('init', '-q', '-b', 'main')
        run('add', 'work.txt')
        run('commit', '-q', '-m', 'work')
        run('branch', 't3/work')
        undo = run('commit-tree', 'HEAD^{tree}', '-p', 'HEAD', '-m', f't3 checkpoint ref={checkpoint}')
        run('update-ref', checkpoint, undo)
        return repo, checkpoint, undo

    def vanishing_restic(self, item, unless=''):
        """A restic that loses `item` during the backup, as recorded on 2026-12-27.
        With `unless`, it loses it only when that --exclude is absent."""
        line = json.dumps({'message_type': 'error', 'error': {'Op': 'lstat', 'Path': str(item), 'Err': 2},
                           'during': 'archival', 'item': str(item)})
        executable = self.base / 'vanishing-restic'
        executable.write_text(
            '#!/usr/bin/python3\nimport os,sys\nargs=sys.argv[1:]\n'
            f'covered={unless!r} and any(a=="--exclude" and b=={unless!r} for a,b in zip(args,args[1:]))\n'
            'if "backup" in args and not covered:\n'
            f' print({line!r},file=sys.stderr);sys.exit(3)\n'
            'os.execv("/usr/bin/restic",["restic",*args])\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)

    # git gc packed T3's undo points while restic read them, and the run failed (2026-12-27).
    def test_vanished_t3_refs_do_not_fail_the_backup(self):
        repo, checkpoint, _ = self.make_t3_repo()
        backup.restic(self.config, ['init'])
        self.vanishing_restic(repo / '.git' / checkpoint, unless='.git/refs/t3')
        backup.run_backup(self.config)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['status'], status['verified']), ('ok', True))

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_real_restic_never_reads_t3_refs(self):
        repo, checkpoint, _ = self.make_t3_repo()
        (repo / '.git' / checkpoint).chmod(0)
        backup.restic(self.config, ['init'])
        backup.run_backup(self.config)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'ok')

    # Any other lost ref can be a branch: that is a gap in the snapshot, not noise.
    def test_other_vanished_ref_still_fails_the_backup(self):
        repo, _, _ = self.make_t3_repo()
        backup.restic(self.config, ['init'])
        self.vanishing_restic(repo / '.git/refs/heads/main')
        with self.assertRaises(subprocess.CalledProcessError):
            backup.run_backup(self.config)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['status'], status['restic_exit_code']), ('failed', 3))
        self.assertFalse((self.state / 'last-success.json').exists())

    @unittest.skipIf(os.geteuid() == 0, 'root can read everything')
    def test_other_unreadable_file_still_fails_the_backup(self):
        repo, _, _ = self.make_t3_repo()
        (repo / '.git/refs/heads/main').chmod(0)
        backup.restic(self.config, ['init'])
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            backup.run_backup(self.config)
        self.assertEqual(caught.exception.returncode, 3)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'failed')
        self.assertFalse((self.state / 'last-success.json').exists())

    def test_repository_restored_without_t3_refs_is_whole_and_undo_points_can_be_rebuilt(self):
        repo, checkpoint, undo = self.make_t3_repo()
        # A second one was packed, then moved on: the backup keeps only its old value.
        moved = checkpoint[:-1] + '2'
        def commit(date):
            env = dict(os.environ, GIT_COMMITTER_DATE=date, GIT_AUTHOR_DATE=date, GIT_AUTHOR_NAME='t',
                       GIT_COMMITTER_NAME='t', GIT_AUTHOR_EMAIL='t@example.invalid',
                       GIT_COMMITTER_EMAIL='t@example.invalid')
            sha = subprocess.run(['git', '-C', str(repo), 'commit-tree', 'HEAD^{tree}', '-m',
                                  f't3 checkpoint ref={moved}'], env=env, check=True,
                                 capture_output=True, text=True).stdout.strip()
            subprocess.run(['git', '-C', str(repo), 'update-ref', moved, sha], check=True)
            return sha
        old = commit('2026-12-26T10:00:00Z')
        subprocess.run(['git', '-C', str(repo), 'pack-refs', '--include', moved, '--no-all'], check=True)
        new = commit('2026-12-27T10:00:00Z')
        backup.restic(self.config, ['init'])
        backup.run_backup(self.config)
        snapshot = json.loads((self.state / 'last-success.json').read_text())['snapshot_id']
        target = self.base / 'restore'
        backup.restic(self.config, ['restore', snapshot, '--target', str(target)])
        restored = target / str(repo).lstrip('/')
        def git(*args, **kw):
            return subprocess.run(['git', '-C', str(restored), *args], check=True,
                                  capture_output=True, text=True, **kw).stdout.strip()
        self.assertEqual(git('for-each-ref', '--format=%(refname)'),
                         f'refs/heads/main\nrefs/heads/t3/work\n{moved}')
        self.assertEqual(git('rev-parse', moved), old)
        git('fsck', '--full', '--strict')
        self.assertEqual(git('status', '--porcelain'), '')
        self.assertEqual(git('log', '-1', '--format=%s', 't3/work'), 'work')
        # The undo point's commit is in the backup and names its own ref (README recipe).
        recipe = Path(__file__).with_name('README.md').read_text()
        recipe = recipe.split('<!-- rebuild-t3-refs -->')[1].split('```sh\n')[1].split('```')[0]
        subprocess.run(['sh', '-eu', '-c', recipe], cwd=restored, check=True, capture_output=True)
        self.assertEqual(git('rev-parse', checkpoint), undo)
        self.assertEqual(git('rev-parse', moved), new)

    def test_partial_backup_fails_without_retention_or_success(self):
        backup.restic(self.config, ['init'])
        backup.run_backup(self.config)
        previous = (self.state / 'last-success.json').read_bytes()
        executable = self.base / 'partial-restic'
        executable.write_text('#!/bin/sh\ncase "$*" in *backup*) exit 3;; *) exit 99;; esac\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        with self.assertRaises(subprocess.CalledProcessError) as error:
            backup.run_backup(self.config)
        self.assertEqual(error.exception.returncode, 3)
        self.assertEqual((self.state / 'last-success.json').read_bytes(), previous)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'failed')
        self.assertFalse((self.state / 'sqlite').exists())
        # Manual verification still checks the last verified snapshot and keeps the failed state.
        self.config['restic'] = '/usr/bin/restic'
        verified = backup.verify(self.config)
        self.assertEqual(verified['snapshot_id'], json.loads(previous)['snapshot_id'])
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'failed')
        (self.state / 'last-success.json').unlink()
        with self.assertRaisesRegex(RuntimeError, 'No complete backup'):
            backup.verify(self.config)

    def test_cleanup_failure_preserves_original_backup_error(self):
        executable = self.base / 'backup-error'
        executable.write_text('#!/bin/sh\nexit 3\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        with patch.object(backup.shutil, 'rmtree', side_effect=PermissionError('cleanup blocked')):
            with self.assertRaises(subprocess.CalledProcessError) as caught:
                backup.run_backup(self.config)
        self.assertEqual(caught.exception.returncode, 3)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['restic_exit_code'], 3)

    def test_verification_metadata_cache_is_removed_after_success_or_failure(self):
        executable = self.base / 'cache-observer'
        record = self.base / 'observed-cache'
        fail = self.base / 'fail-check'
        executable.write_text('#!/usr/bin/python3\nimport os,sys\nfrom pathlib import Path\nargs=sys.argv[1:]\n'
            + f"record=Path({str(record)!r});fail=Path({str(fail)!r})\n"
            + "if 'check' in args:\n"
            + " if '--cache-dir' not in args:sys.exit(82)\n"
            + " flags=[a for a in args if a=='--no-cache' or a.startswith('--no-cache=')]\n"
            + " if flags[-1]!='--no-cache=false' or '--with-cache' not in args:sys.exit(82)\n"
            + " cache=Path(args[args.index('--cache-dir')+1]);record.write_text(str(cache))\n"
            + " (cache/'scratch-metadata').write_text('temporary')\n"
            + " if fail.exists():sys.exit(19)\n"
            + "os.execv('/usr/bin/restic',['restic',*args])\n")
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        backup.restic(self.config, ['init'])
        backup.run_backup(self.config)
        self.assertFalse(Path(record.read_text()).exists())
        fail.touch()
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            backup.run_backup(self.config)
        self.assertEqual(caught.exception.returncode, 19)
        self.assertFalse(Path(record.read_text()).exists())

    def test_retention_failure_preserves_verified_backup(self):
        backup.restic(self.config, ['init'])
        executable = self.base / 'retention-failure'
        executable.write_text('#!/bin/sh\ncase \"$*\" in *forget*) exit 19;; *) exec /usr/bin/restic \"$@\";; esac\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        with self.assertRaises(subprocess.CalledProcessError):
            backup.run_backup(self.config)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertTrue(status['verified'])
        previous = json.loads((self.state / 'last-success.json').read_text())
        self.assertEqual(previous['snapshot_id'], status['snapshot_id'])
        self.assertEqual(status['failed_stage'], 'retention')
        self.assertEqual(status['restic_exit_code'], 19)

    # Buffered per-second status lines from a multi-hour upload can exhaust memory.
    def test_backup_requests_summary_only_json(self):
        executable = self.base / 'quiet-observer'
        executable.write_text('#!/bin/sh\ncase "$*" in *" backup "*) case " $* " in *" --quiet "*) ;; *) exit 82;; esac;; esac\n'
                              'exec /usr/bin/restic "$@"\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        backup.restic(self.config, ['init'])
        backup.run_backup(self.config)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual(status['status'], 'ok')
        self.assertTrue(status['snapshot_id'])

    # A run that cannot remove its staging must not report itself healthy.
    def test_post_success_cleanup_failure_is_reported_failed(self):
        backup.restic(self.config, ['init'])
        stage = self.state / 'sqlite'
        real_rmtree = backup.shutil.rmtree
        def blocked(path, *args, **kwargs):
            if Path(path).resolve() == stage:
                raise PermissionError('cleanup blocked')
            return real_rmtree(path, *args, **kwargs)
        with patch.object(backup.shutil, 'rmtree', side_effect=blocked):
            with self.assertRaises(PermissionError):
                backup.run_backup(self.config)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(status['failed_stage'], 'cleanup')
        self.assertTrue(status['verified'])
        self.assertEqual(json.loads((self.state / 'last-success.json').read_text())['snapshot_id'],
                         status['snapshot_id'])

    # Per-file error lines on a large tree must not be held whole in memory or leak a cut credential.
    def test_stderr_flood_keeps_bounded_redacted_tail(self):
        executable = self.base / 'stderr-flood'
        executable.write_text('#!/usr/bin/python3\nimport os,sys\nkey=os.environ["AWS_SECRET_ACCESS_KEY"]\n'
                              'for i in range(200000):sys.stderr.write(f"error {i} {key} unreadable\\n")\n'
                              'sys.stderr.write("final cause\\n");sys.exit(1)\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        self.config['secret_key'] = 'test-cloud-secret'
        with self.assertRaises(subprocess.CalledProcessError) as caught:
            backup.restic(self.config, ['backup', str(self.home)], capture=True)
        self.assertLessEqual(len(caught.exception.stderr), backup.STDERR_TAIL)
        error = json.loads((self.state / 'last-error.json').read_text())
        self.assertTrue(error['stderr_truncated'])
        self.assertLessEqual(len(error['stderr']), backup.STDERR_TAIL)
        self.assertTrue(error['stderr'].endswith('final cause\n'))
        self.assertTrue(error['stderr'].startswith('error '))
        self.assertNotIn('secret', error['stderr'])
        self.assertNotIn(b'secret', caught.exception.stderr)
        self.assertEqual(list(self.state.glob('tmp*')), [])

    def run_cli(self, *args, wait=True):
        config_dir = self.home / '.config/restic-offsite'
        config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        config = dict(self.config, machine_id=Path('/etc/machine-id').read_text().strip())
        (config_dir / 'config.json').write_text(json.dumps(config))
        (config_dir / 'config.json').chmod(0o600)
        process = subprocess.Popen([sys.executable, str(Path(backup.__file__)), *args],
                                   env=dict(os.environ, HOME=str(self.home)),
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        if wait:
            process.wait(timeout=120)
        return process

    # systemd's TimeoutStartSec or a stop sends SIGTERM; status must not stay "running".
    def test_stop_signal_records_failure_and_removes_staging(self):
        self.make_db()
        marker = self.base / 'backup-started'
        executable = self.base / 'slow-restic'
        executable.write_text(f'#!/bin/sh\ncase "$*" in *" backup "*) touch {marker}; exec sleep 60;; esac\n'
                              'exec /usr/bin/restic "$@"\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        process = self.run_cli('backup', wait=False)
        deadline = time.monotonic() + 60
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertTrue(marker.exists())
        process.send_signal(signal.SIGTERM)
        _, stderr = process.communicate(timeout=30)
        self.assertEqual(process.returncode, 1)
        self.assertIn(b'stopped by SIGTERM', stderr)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['status'], status['failed_stage'], status['error_type']),
                         ('failed', 'backup', 'Terminated'))
        self.assertFalse((self.state / 'sqlite').exists())

    # A kill after verification must not leave a healthy-looking status for an unfinished run.
    def test_kill_during_retention_leaves_unfinished_status(self):
        backup.restic(self.config, ['init'])
        executable = self.base / 'kill-in-retention'
        executable.write_text('#!/bin/sh\ncase "$*" in *forget*) kill -9 $PPID; exit 0;; esac\n'
                              'exec /usr/bin/restic "$@"\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        process = self.run_cli('backup')
        self.assertEqual(process.returncode, -signal.SIGKILL)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['status'], status['stage'], status['verified']), ('running', 'retention', True))
        self.assertEqual(json.loads((self.state / 'last-success.json').read_text())['snapshot_id'],
                         status['snapshot_id'])
        # status persists "interrupted"; the next run must still record the interruption.
        self.assertEqual(json.loads(self.run_cli('status').stdout.read())['status'], 'interrupted')
        self.config['restic'] = '/usr/bin/restic'
        backup.run_backup(self.config)
        rerun = json.loads((self.state / 'status.json').read_text())
        self.assertEqual(rerun['status'], 'ok')
        self.assertEqual(rerun['previous_run_interrupted'],
                         {'started_at': status['started_at'], 'stage': 'retention'})

    # A slow late stage must time out inside the run budget, before systemd kills the service.
    def test_run_budget_covers_late_stages(self):
        backup.restic(self.config, ['init'])
        executable = self.base / 'slow-retention'
        executable.write_text('#!/bin/sh\ncase "$*" in *forget*) exec sleep 60;; esac\n'
                              'exec /usr/bin/restic "$@"\n')
        executable.chmod(0o700)
        self.config.update(restic=str(executable), run_timeout=15)
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            backup.run_backup(self.config)
        self.assertLess(time.monotonic() - started, 40)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['status'], status['failed_stage'], status['error_type']),
                         ('failed', 'retention', 'TimeoutExpired'))

    def test_run_budget_covers_database_staging(self):
        self.make_db()
        self.config['run_timeout'] = 0
        with self.assertRaisesRegex(TimeoutError, 'run budget'):
            backup.run_backup(self.config)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['status'], status['failed_stage'], status['error_type']),
                         ('failed', 'sqlite', 'TimeoutError'))
        self.assertFalse((self.state / 'sqlite').exists())

    def test_database_removed_after_discovery_is_skipped(self):
        db = self.make_db()
        original = backup.shutil.disk_usage
        def remove_then_measure(path):
            for suffix in ('', '-wal', '-shm'):
                Path(str(db) + suffix).unlink(missing_ok=True)
            return original(path)
        with patch.object(backup.shutil, 'disk_usage', side_effect=remove_then_measure):
            self.assertEqual(backup.snapshot_databases(self.home, self.state / 'sqlite'), [])

    def remove_at_copy(self, db):
        original, usage = backup.snapshot_databases, backup.shutil.disk_usage
        def remove_after_discovery(path):
            for suffix in ('', '-wal', '-shm'):
                Path(str(db) + suffix).unlink(missing_ok=True)
            return usage(path)
        def copy(home, stage, timeout=600, discovered=None, run_deadline=None):
            with patch.object(backup.shutil, 'disk_usage', side_effect=remove_after_discovery):
                manifest = original(home, stage, timeout, discovered, run_deadline)
            self.assertIn(db.relative_to(home), discovered)
            self.assertNotIn(str(db.relative_to(home)), manifest)
            return manifest
        return copy

    def test_transient_database_during_upload_cannot_be_verified(self):
        db = self.make_db()
        backup.restic(self.config, ['init'])
        previous = self.state / 'last-success.json'
        previous.write_text('{"verified": true}')
        restic = backup.restic
        commands = []
        def transient(config, args, capture=False):
            commands.append(args[0])
            if args[0] != 'backup':
                return restic(config, args, capture)
            db.write_bytes(b'SQLite format 3\x00 transient')
            try:
                return restic(config, args, capture)
            finally:
                db.unlink()
        with (patch.object(backup, 'snapshot_databases', side_effect=self.remove_at_copy(db)),
              patch.object(backup, 'restic', side_effect=transient)):
            with self.assertRaisesRegex(RuntimeError, 'disappeared'):
                backup.run_backup(self.config)
        self.assertEqual(commands, ['unlock'])
        self.assertEqual(previous.read_text(), '{"verified": true}')
        self.assertFalse(json.loads((self.state / 'status.json').read_text())['verified'])
        self.assertFalse(json.loads(restic(self.config, ['snapshots', '--json'], capture=True).stdout))

    def test_permanent_deletion_stops_the_run_before_upload(self):
        db = self.make_db()
        backup.restic(self.config, ['init'])
        with (patch.object(backup, 'snapshot_databases', side_effect=self.remove_at_copy(db)),
              patch.object(backup, 'restic', wraps=backup.restic) as run):
            with self.assertRaisesRegex(RuntimeError, 'disappeared'):
                backup.run_backup(self.config)
        self.assertEqual([call.args[1][0] for call in run.call_args_list], ['unlock'])
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['database_count'], status['skipped_database_count']), (0, 1))
        self.assertEqual((status['status'], status['failed_stage'], status['verified']),
                         ('failed', 'sqlite', False))
        self.assertFalse((self.state / 'sqlite').exists())
        # New discovery on the next run sees the deletion and can proceed.
        backup.run_backup(self.config)
        after = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((after['status'], after['verified'], after['skipped_database_count']),
                         ('ok', True, 0))

    def test_recreated_database_before_upload_stops_the_run(self):
        db = self.make_db()
        backup.restic(self.config, ['init'])
        copy = self.remove_at_copy(db)
        def recreate(*args, **kwargs):
            manifest = copy(*args, **kwargs)
            db.write_bytes(b'SQLite format 3\x00 raw live copy')
            return manifest
        with (patch.object(backup, 'snapshot_databases', side_effect=recreate),
              patch.object(backup, 'restic', wraps=backup.restic) as run):
            with self.assertRaisesRegex(RuntimeError, 'disappeared'):
                backup.run_backup(self.config)
        self.assertEqual([call.args[1][0] for call in run.call_args_list], ['unlock'])
        self.assertFalse((self.state / 'last-success.json').exists())
        self.assertFalse((self.state / 'sqlite').exists())

    def test_one_missing_database_blocks_a_partial_manifest(self):
        db = self.make_db()
        with contextlib.closing(sqlite3.connect(self.home / 'also.sqlite')) as other:
            other.execute('CREATE TABLE other (id INT)')
        with (patch.object(backup, 'snapshot_databases', side_effect=self.remove_at_copy(db)),
              patch.object(backup, 'restic') as run):
            with self.assertRaisesRegex(RuntimeError, 'disappeared'):
                backup.run_backup(self.config)
        self.assertEqual([call.args[1][0] for call in run.call_args_list], ['unlock'])
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual((status['database_count'], status['skipped_database_count']), (1, 1))
        self.assertFalse((self.state / 'last-success.json').exists())
        self.assertFalse((self.state / 'sqlite').exists())

    # A cache left by SIGKILL must not be uploaded or left to accumulate.
    def test_stale_verify_cache_is_removed_and_excluded(self):
        backup.restic(self.config, ['init'])
        stale = self.state / 'verify-cache-killed'
        stale.mkdir()
        (stale / 'pack').write_text('stale metadata')
        executable = self.base / 'observe-backup'
        record = self.base / 'stale-seen'
        executable.write_text(f'#!/bin/sh\ncase "$*" in *" backup "*) [ -e {stale} ] && touch {record};; esac\n'
                              'exec /usr/bin/restic "$@"\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        backup.run_backup(self.config)
        self.assertFalse(stale.exists())
        self.assertFalse(record.exists())
        args = []
        original = backup.restic
        def capture(config, command, capture=False):
            args.append(command)
            return original(config, command, capture)
        with patch.object(backup, 'restic', side_effect=capture):
            backup.run_backup(self.config)
        upload = next(a for a in args if a[0] == 'backup')
        self.assertEqual(upload[1], str(self.home))
        self.assertIn(str(self.state) + '/verify-cache-*', upload)
        self.assertIn(str(self.state / 'sqlite/recovery-probe.txt'), next(a for a in args if a[0] == 'dump'))
        self.assertFalse(any('/proc/self/fd/' in arg for command in args for arg in command))

    # Without a kept cache every unchanged folder needs a cloud round trip (2027-01-01).
    def test_backup_step_keeps_a_private_cache_that_is_reused_and_not_uploaded(self):
        backup.restic(self.config, ['init'])
        (self.home / 'notes.txt').write_text('kept')
        calls = self.base / 'calls'
        executable = self.base / 'cache-args'
        executable.write_text(f'#!/bin/sh\necho "$*" >> {calls}\nexec /usr/bin/restic "$@"\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        cache = self.state / backup.BACKUP_CACHE
        backup.run_backup(self.config)
        self.assertTrue(cache.is_dir())
        self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
        cached = sorted(p for p in cache.rglob('*') if p.is_file() and '/index/' in str(p))
        self.assertTrue(cached, 'restic wrote no index into the kept cache')
        first = {p: p.stat().st_ino for p in cached}
        backup.run_backup(self.config)
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'ok')
        # The second run finds the first run's cached index files untouched.
        self.assertEqual({p: p.stat().st_ino for p in first if p.exists()}, first)
        lines = calls.read_text().splitlines()
        uploads = [line for line in lines if ' backup ' in f' {line} ']
        self.assertEqual(len(uploads), 2)
        for line in uploads:
            self.assertTrue(line.startswith(f'--cache-dir {cache} backup '), line)
            self.assertNotIn('--no-cache', line.split())
        # Every other command keeps running without a kept cache.
        for line in lines:
            if line not in uploads:
                self.assertTrue(line.startswith('--no-cache '), line)
                self.assertNotIn(str(cache), line)
        listing = subprocess.run(['/usr/bin/restic', '--no-cache', '--no-lock', 'ls', 'latest'],
                                 env=dict(os.environ, RESTIC_REPOSITORY=self.config['repository'],
                                          RESTIC_PASSWORD=self.config['password']),
                                 capture_output=True, text=True, check=True).stdout
        self.assertIn(str(self.home / 'notes.txt'), listing)
        self.assertNotIn(backup.BACKUP_CACHE, listing)

    def test_backup_cache_never_follows_a_link_or_deletes_a_file(self):
        outside = self.base / 'outside'
        outside.mkdir()
        cache = self.state / backup.BACKUP_CACHE
        cache.symlink_to(outside)
        with self.assertRaises(ValueError):
            backup._backup_cache(self.state, self.state)
        self.assertTrue(cache.is_symlink())
        self.assertEqual(list(outside.iterdir()), [])
        cache.unlink()
        cache.write_text('not a cache')
        with self.assertRaises(ValueError):
            backup._backup_cache(self.state, self.state)
        self.assertEqual(cache.read_text(), 'not a cache')
        cache.unlink()
        self.assertEqual(backup._backup_cache(self.state, self.state), str(cache))
        self.assertTrue(cache.is_dir() and not cache.is_symlink())

    def test_failed_backup_keeps_the_cache(self):
        backup.restic(self.config, ['init'])
        cache = self.state / backup.BACKUP_CACHE
        cache.mkdir(mode=0o700)
        (cache / 'kept').write_text('metadata')
        (self.state / 'verify-cache-old').mkdir()
        executable = self.base / 'backup-fails'
        executable.write_text('#!/bin/sh\ncase " $* " in *" backup "*) exit 1;; esac\nexec /usr/bin/restic "$@"\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        with self.assertRaises(subprocess.CalledProcessError):
            backup.run_backup(self.config)
        self.assertEqual((cache / 'kept').read_text(), 'metadata')
        self.assertFalse((self.state / 'verify-cache-old').exists())
        self.assertFalse((self.state / 'sqlite').exists())

    def test_database_removed_before_open_is_skipped(self):
        db = self.make_db()
        real_connect = sqlite3.connect
        def vanish(target, *args, **kwargs):
            if str(target).startswith('file:'):
                for suffix in ('', '-wal', '-shm'):
                    Path(str(db) + suffix).unlink(missing_ok=True)
            return real_connect(target, *args, **kwargs)
        with patch.object(backup.sqlite3, 'connect', side_effect=vanish):
            self.assertEqual(backup.snapshot_databases(self.home, self.state / 'sqlite'), [])

    def test_malformed_previous_status_is_recorded_and_replaced(self):
        backup.restic(self.config, ['init'])
        (self.state / 'status.json').write_text('[]')
        (self.state / 'verify-cache-file').write_text('stray file')
        backup.run_backup(self.config)
        status = json.loads((self.state / 'status.json').read_text())
        self.assertEqual(status['status'], 'ok')
        self.assertIn('previous_run_interrupted', status)
        self.assertFalse((self.state / 'verify-cache-file').exists())

    def test_config_directory_must_be_private(self):
        config_dir = self.home / '.config/restic-offsite'
        config_dir.mkdir(parents=True, mode=0o700)
        (config_dir / 'config.json').write_text('{}')
        (config_dir / 'config.json').chmod(0o600)
        config_dir.chmod(0o755)
        with patch.object(backup, 'CONFIG', config_dir / 'config.json'):
            with self.assertRaisesRegex(RuntimeError, 'chmod 700'):
                backup.load_config()

    # SIGKILL or OOM cannot be caught; status must still show the run did not finish.
    def test_status_reports_killed_run_as_interrupted(self):
        backup.atomic_json(self.state / 'status.json', {'status': 'running', 'stage': 'backup'})
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            backup.show_status(self.config)
        self.assertEqual(json.loads(out.getvalue())['status'], 'interrupted')
        self.assertEqual(json.loads((self.state / 'status.json').read_text())['status'], 'interrupted')
        backup.atomic_json(self.state / 'status.json', {'status': 'running', 'stage': 'backup'})
        import fcntl
        with (self.state / 'run.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                backup.show_status(self.config)
        self.assertEqual(json.loads(out.getvalue())['status'], 'running')

    # Unexpected bulk stdout (for example, lost --quiet) must fail rather than fill memory.
    def test_oversized_stdout_fails(self):
        executable = self.base / 'stdout-flood'
        executable.write_text('#!/usr/bin/python3\nimport sys\nsys.stdout.write("x" * (3 * 1024 * 1024))\n')
        executable.chmod(0o700)
        self.config['restic'] = str(executable)
        with self.assertRaisesRegex(RuntimeError, 'more output than expected'):
            backup.restic(self.config, ['backup'], capture=True)

    def test_status_reports_missing_or_corrupt_file(self):
        for content in (None, '{not json', '[]'):
            with self.subTest(content=content):
                path = self.state / 'status.json'
                path.unlink(missing_ok=True)
                if content is not None:
                    path.write_text(content)
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    backup.show_status(self.config)
                self.assertEqual(json.loads(out.getvalue())['status'], 'unknown')

    # Two runs sharing staging would overwrite the only consistent DB copy.
    def test_overlap_refused(self):
        import fcntl
        with (self.state / 'run.lock').open('w') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with self.assertRaises(BlockingIOError):
                backup.run_backup(self.config)
            with self.assertRaises(BlockingIOError):
                backup.verify(self.config)

    def test_private_lock_excludes_a_second_holder_and_releases_on_exit(self):
        lock = self.runtime / 'restic-offsite.lock'
        # A local user outside the runner account can reserve an abstract socket name.
        with (patch.object(backup.socket, 'socket', side_effect=AssertionError('public lock')),
              backup.run_lock(self.state)):
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)
            with lock.open('a') as other, self.assertRaises(BlockingIOError):
                backup.fcntl.flock(other, backup.fcntl.LOCK_EX | backup.fcntl.LOCK_NB)
        with lock.open('a') as other:
            backup.fcntl.flock(other, backup.fcntl.LOCK_EX | backup.fcntl.LOCK_NB)

    def test_shared_runtime_directory_refused_before_state_changes(self):
        self.runtime.chmod(0o755)
        with self.assertRaisesRegex(ValueError, 'private'), backup.run_lock(self.state):
            pass
        self.assertFalse((self.state / 'run.lock').exists())

    def test_runtime_lock_rejects_a_symlink(self):
        target = self.base / 'other'
        target.write_text('preserve')
        (self.runtime / 'restic-offsite.lock').symlink_to(target)
        with self.assertRaises(OSError), backup.run_lock(self.state):
            pass
        self.assertEqual(target.read_text(), 'preserve')
        self.assertFalse((self.state / 'run.lock').exists())

    def test_runtime_lock_requires_a_private_single_link_file(self):
        lock = self.runtime / 'restic-offsite.lock'
        lock.write_text('preserve')
        lock.chmod(0o644)
        with self.assertRaises(ValueError), backup.run_lock(self.state):
            pass
        lock.chmod(0o600)
        (self.base / 'alias').hardlink_to(lock)
        with self.assertRaises(ValueError), backup.run_lock(self.state):
            pass
        self.assertEqual(lock.read_text(), 'preserve')
        self.assertFalse((self.state / 'run.lock').exists())

    def test_replacing_the_lock_name_does_not_allow_overlapping_cleanup(self):
        with backup.run_lock(self.state):
            (self.state / 'run.lock').unlink()
            with self.assertRaises(BlockingIOError), backup.run_lock(self.state):
                pass

    def test_replacing_the_state_directory_does_not_allow_a_second_run(self):
        with backup.run_lock(self.state):
            self.state.rename(self.base / 'prior')
            self.state.mkdir()
            with self.assertRaises(BlockingIOError), backup.run_lock(self.state):
                pass

    def test_replacing_the_state_parent_does_not_allow_a_second_process(self):
        self.config['restic'] = '/bin/false'
        with backup.run_lock(self.state):
            self.state.parent.rename(self.base / 'prior')
            sentinel = self.state / 'sqlite/keep'
            sentinel.parent.mkdir(parents=True)
            sentinel.write_text('preserve')
            child = self.run_cli('backup')
            _, error = child.communicate()
            self.assertNotEqual(child.returncode, 0)
            self.assertIn(b'already running', error)
            self.assertEqual(sentinel.read_text(), 'preserve')
            self.assertFalse((self.state / 'status.json').exists())
        with backup.run_lock(self.state):
            self.assertEqual(sentinel.read_text(), 'preserve')

    def test_status_rechecks_a_finished_run_under_the_lock(self):
        status = self.state / 'status.json'
        backup.atomic_json(status, {'status': 'running'})
        finished = {'status': 'ok', 'verified': True}
        lock = backup.run_lock

        def finish_then_lock(state):
            backup.atomic_json(status, finished)
            return lock(state)

        out = io.StringIO()
        with patch.object(backup, 'run_lock', finish_then_lock), contextlib.redirect_stdout(out):
            backup.show_status(self.config)
        self.assertEqual(json.loads(out.getvalue()), finished)
        self.assertEqual(json.loads(status.read_text()), finished)


if __name__ == '__main__':
    unittest.main()
