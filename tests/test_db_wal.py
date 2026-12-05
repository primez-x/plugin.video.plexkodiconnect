"""The journal mode PRAGMA is remembered only if SQLite switched to WAL"""
import importlib.util
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class WalSetupTests(unittest.TestCase):
    def setUp(self):
        import resources.lib as package
        stubs = {name: types.ModuleType('resources.lib.' + name)
                 for name in ('variables', 'app', 'exceptions')}
        stubs['exceptions'].LockedDatabase = Exception
        modules = patch.dict(sys.modules, {
            'resources.lib.' + name: stub for name, stub in stubs.items()})
        modules.start()
        self.addCleanup(modules.stop)
        for name, stub in stubs.items():
            patcher = patch.object(package, name, stub, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        spec = importlib.util.spec_from_file_location(
            'resources.lib.db_wal_contract', ROOT / 'resources/lib/db.py')
        self.db = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.db)

    def test_database_that_stays_in_another_journal_mode_is_retried(self):
        conn = sqlite3.connect(':memory:', isolation_level=None)
        # An in-memory database cannot switch to WAL and answers "memory"
        self.db._initial_db_connection_setup(conn, 'video.db')
        self.assertNotIn('video.db', self.db._WAL_DB_PATHS)

    def test_database_in_wal_mode_is_remembered(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / 'video.db')
            conn = sqlite3.connect(path, isolation_level=None)
            self.addCleanup(conn.close)
            self.db._initial_db_connection_setup(conn, path)
            self.assertIn(path, self.db._WAL_DB_PATHS)
            # Remembered: the PRAGMA is not sent again
            statements = []
            conn.set_trace_callback(statements.append)
            conn.execute('ROLLBACK')
            self.db._initial_db_connection_setup(conn, path)
            self.assertFalse([x for x in statements if 'journal_mode' in x])


if __name__ == '__main__':
    unittest.main()
