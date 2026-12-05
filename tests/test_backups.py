import hashlib
import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'app'))
import backups
import server
import storage
import test_critical_fixes


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.source = self.directory / 'workbench.sqlite3'
        self.destination = self.directory / 'backups'
        self.now = datetime(2026, 10, 31, 4, tzinfo=timezone.utc)
        with closing(sqlite3.connect(self.source)) as db:
            db.executescript(storage.SCHEMA)
            db.execute('CREATE TABLE research_cards(symbol TEXT PRIMARY KEY, thesis TEXT)')
            db.execute('INSERT INTO research_cards VALUES (?,?)', ('TEST.US', 'must survive restore'))
            db.commit()
        self.service = backups.DailyBackups(self.directory)
        self.clock = patch.object(backups, 'now_utc', return_value=self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def test_live_wal_copy_restores_all_tables_and_preserves_source(self):
        with closing(sqlite3.connect(self.source)) as writer:
            writer.execute("INSERT INTO refresh_runs(started_at,status) VALUES ('now','complete')")
            writer.commit()
            self.assertTrue(Path(str(self.source) + '-wal').exists())
            before = hashlib.sha256(self.source.read_bytes()).hexdigest()
            target = storage.backup_database(self.destination, self.source)
            self.assertEqual(hashlib.sha256(self.source.read_bytes()).hexdigest(), before)
        manifest = json.loads(target.with_suffix('.json').read_text())
        self.assertEqual(manifest['restore_check'], 'ok')
        self.assertEqual(manifest['table_rows']['refresh_runs'], 1)
        self.assertEqual(manifest['table_rows']['research_cards'], 1)
        self.assertEqual(manifest['sha256'], hashlib.sha256(target.read_bytes()).hexdigest())
        with closing(sqlite3.connect(target.as_uri() + '?mode=ro', uri=True)) as restored:
            self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone()[0], 'ok')
            self.assertEqual(restored.execute('SELECT thesis FROM research_cards').fetchone()[0], 'must survive restore')
            self.assertEqual(restored.execute('PRAGMA journal_mode').fetchone()[0], 'delete')
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        self.assertEqual(target.with_suffix('.json').stat().st_mode & 0o777, 0o600)
        self.assertFalse(list(self.destination.glob('*.partial')))
        self.assertFalse(list(self.destination.glob('*-wal')))

    def test_startup_same_day_restart_and_next_day(self):
        first = self.service.run_if_due()
        second = backups.DailyBackups(self.directory).run_if_due()
        self.assertEqual(first['status'], 'ok')
        self.assertEqual(first['last_success']['file'], second['last_success']['file'])
        self.assertEqual(len(list(self.destination.glob('*.sqlite3'))), 1)
        with patch.object(backups, 'now_utc', return_value=self.now + timedelta(days=2)):
            next_day = self.service.run_if_due()
        self.assertEqual(next_day['status'], 'ok')
        self.assertNotEqual(next_day['last_success']['file'], first['last_success']['file'])
        self.assertEqual(len(list(self.destination.glob('*.sqlite3'))), 2)

    def test_failure_retains_previous_backup_and_retries_after_cooldown(self):
        first = self.service.run_if_due()
        later = self.now + timedelta(days=1)
        with patch.object(backups, 'now_utc', return_value=later), patch.object(backups, 'backup_database', side_effect=OSError('disk full')) as copy:
            failed = self.service.run_if_due()
            self.service.run_if_due()
        self.assertEqual(copy.call_count, 1)
        self.assertEqual(failed['status'], 'error')
        self.assertIn('disk full', failed['error'])
        self.assertEqual(first['last_success'], failed['last_success'])
        with patch.object(backups, 'now_utc', return_value=later + timedelta(minutes=16)):
            recovered = self.service.run_if_due()
        self.assertEqual(recovered['status'], 'ok')
        self.assertIsNone(recovered['error'])
        self.assertEqual(len(list(self.destination.glob('*.sqlite3'))), 2)

    def test_missing_or_truncated_latest_backup_is_not_healthy(self):
        first = self.service.run_if_due()
        target = self.destination / first['last_success']['file']
        target.write_bytes(b'broken fixture')
        self.assertEqual(self.service.status()['status'], 'stale')
        recovered = self.service.run_if_due()
        self.assertEqual(recovered['status'], 'ok')
        self.assertEqual(target.read_bytes(), b'broken fixture')

    def test_missing_database_is_not_silently_created(self):
        with self.assertRaises(sqlite3.OperationalError):
            storage.backup_database(self.destination, self.directory / 'missing.sqlite3')
        self.assertFalse((self.directory / 'missing.sqlite3').exists())
        self.assertFalse(list(self.destination.glob('*.sqlite3')))

    def test_failed_restore_is_not_published(self):
        old = self.service.run_if_due()['last_success']['file']
        with patch.object(storage.shutil, 'copyfile', side_effect=lambda _src, dst: Path(dst).write_bytes(b'corrupt')):
            state = self.service.run_if_due(force=True)
        self.assertEqual(state['status'], 'error')
        self.assertEqual([p.name for p in self.destination.glob('*.sqlite3')], [old])
        self.assertFalse(list(self.destination.glob('*.partial')))

    def test_manual_and_automatic_cannot_overlap(self):
        started, release = threading.Event(), threading.Event()
        actual = storage.backup_database
        def delayed(*args):
            started.set()
            if not release.wait(5):
                raise TimeoutError('test did not release backup')
            return actual(*args)
        with patch.object(backups, 'backup_database', side_effect=delayed) as copy:
            thread = threading.Thread(target=self.service.run_if_due)
            thread.start()
            try:
                self.assertTrue(started.wait(5))
                other = backups.DailyBackups(self.directory)
                self.assertEqual(other.run_if_due(force=True)['status'], 'running')
                self.assertEqual(copy.call_count, 1)
            finally:
                release.set()
                thread.join(5)
        self.assertEqual(self.service.status()['status'], 'ok')

    def test_state_write_failure_remains_observable(self):
        with patch.object(backups, 'write_json_atomic', side_effect=OSError('read only')):
            result = self.service.run_if_due()
        self.assertEqual(result['status'], 'error')
        self.assertIn('read only', result['error'])
        self.assertFalse(self.destination.exists())

    def test_interrupted_run_retries_immediately_on_restart(self):
        self.service._save({'status': 'running', 'last_attempt_at': (self.now - timedelta(minutes=5)).isoformat()})
        self.assertEqual(self.service.status()['status'], 'interrupted')
        self.assertEqual(backups.DailyBackups(self.directory).run_if_due()['status'], 'ok')

    def test_status_and_health_use_live_backup_state(self):
        request = test_critical_fixes.HTTPBoundaryTest().request
        with patch.object(server, 'DAILY_BACKUPS', self.service), patch.object(server, 'DATA_DIR', self.directory), patch.object(server, 'notification_status', return_value={'status': 'disabled'}):
            missing = json.loads(request('/api/backup-status').split('\r\n\r\n', 1)[1])
            self.assertEqual(missing['status'], 'missing')
            self.service.run_if_due()
            health = json.loads(request('/api/health').split('\r\n\r\n', 1)[1])
            self.assertEqual(health['backup']['status'], 'ok')
            self.assertEqual(health['service']['status'], 'ok')


if __name__ == '__main__':
    unittest.main()
