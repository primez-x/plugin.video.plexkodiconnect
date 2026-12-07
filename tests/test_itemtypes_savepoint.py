"""One failing item undoes only the writes of that item in a shared DB context"""
import importlib
import importlib.util
import os
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_itemtypes_userdata import load_itemtypes, restore_attributes


def connection():
    """A DB connection set up like db.connect(): an open transaction"""
    conn = sqlite3.connect(':memory:', isolation_level=None)
    conn.execute('CREATE TABLE item (plex_id INTEGER)')
    conn.execute('BEGIN')
    return conn


def rows(conn):
    return [row[0] for row in conn.execute('SELECT plex_id FROM item')]


class ItemSavepointTests(unittest.TestCase):
    def setUp(self):
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        package = importlib.import_module('resources.lib')
        self.addCleanup(restore_attributes, package, dict(vars(package)))
        load_itemtypes()
        common = importlib.import_module('resources.lib.itemtypes.common')
        self.plexconn = connection()
        self.kodiconn = connection()
        self.artconn = connection()
        self.kodidb = SimpleNamespace(kodiconn=self.kodiconn,
                                      cursor=self.kodiconn.cursor(),
                                      artconn=self.artconn,
                                      _artwork_to_delete={'kept.jpg'})
        plexdb = SimpleNamespace(plexconn=self.plexconn,
                                 cursor=self.plexconn.cursor())
        self.item = common.ItemBase(0, plexdb=plexdb, kodidb=self.kodidb)

    def write(self, plex_id):
        for conn in (self.plexconn, self.kodiconn, self.artconn):
            conn.execute('INSERT INTO item VALUES (?)', (plex_id, ))

    def test_failing_item_undoes_only_its_own_writes(self):
        with self.item.item_savepoint():
            self.write(1)
        with self.assertRaises(ValueError):
            with self.item.item_savepoint():
                self.write(2)
                self.kodidb._artwork_to_delete.add('dropped.jpg')
                raise ValueError('Bad metadata')
        with self.item.item_savepoint():
            self.write(3)
        for conn in (self.plexconn, self.kodiconn, self.artconn):
            conn.commit()

        for conn in (self.plexconn, self.kodiconn, self.artconn):
            self.assertEqual(rows(conn), [1, 3])
        # Cached artwork of the undone item is not deleted
        self.assertEqual(self.kodidb._artwork_to_delete, {'kept.jpg'})

    def test_texture_db_opened_by_the_failing_item_is_undone(self):
        # Textures.db opens on first use only, e.g. within the failing item
        self.kodidb.artconn = None
        with self.assertRaises(ValueError):
            with self.item.item_savepoint():
                self.kodidb.artconn = self.artconn
                self.artconn.execute('INSERT INTO item VALUES (2)')
                raise ValueError('Bad metadata')
        self.artconn.execute('INSERT INTO item VALUES (3)')
        self.artconn.commit()

        self.assertEqual(rows(self.artconn), [3])


def load_db_module():
    """resources/lib/db.py for the real catch_operationalerrors"""
    import resources.lib as package
    stubs = {name: types.ModuleType('resources.lib.' + name)
             for name in ('variables', 'app', 'exceptions')}
    stubs['exceptions'].LockedDatabase = RuntimeError
    stubs['app'].APP = SimpleNamespace(monitor=SimpleNamespace(
        waitForAbort=lambda timeout: False))
    for name, stub in stubs.items():
        sys.modules['resources.lib.' + name] = stub
        setattr(package, name, stub)
    path = Path(__file__).resolve().parents[1] / 'resources/lib/db.py'
    spec = importlib.util.spec_from_file_location('resources.lib.db_under_test', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.DB_WRITE_ATTEMPTS_TIMEOUT = 0
    return module


class KodiCommitsMeanwhileTests(unittest.TestCase):
    """
    Kodi commits to the Kodi video DB between PKC's first read and first write of
    an item: SQLite answers "database is locked" and catch_operationalerrors
    commits PKC's Kodi DB transaction, which drops the item savepoint
    """
    def setUp(self):
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        package = importlib.import_module('resources.lib')
        self.addCleanup(restore_attributes, package, dict(vars(package)))
        load_itemtypes()
        self.common = importlib.import_module('resources.lib.itemtypes.common')
        db = load_db_module()
        directory = tempfile.mkdtemp()
        self.addCleanup(lambda: [os.remove(os.path.join(directory, name))
                                 for name in os.listdir(directory)])
        self.paths = {}
        for name in ('plex', 'kodi'):
            path = self.paths[name] = os.path.join(directory, name + '.db')
            conn = sqlite3.connect(path)
            conn.execute('PRAGMA journal_mode = WAL')
            conn.execute('CREATE TABLE item (plex_id INTEGER)')
            conn.commit()
            conn.close()
        # Kodi itself
        self.kodi = sqlite3.connect(self.paths['kodi'], timeout=10)
        self.addCleanup(self.kodi.close)

        class KodiDB(object):
            artconn = None

            def __init__(self, conn):
                self.kodiconn = conn
                self.cursor = conn.cursor()
                self._artwork_to_delete = set()

            @db.catch_operationalerrors
            def add(self, plex_id):
                self.cursor.execute('INSERT INTO item VALUES (?)', (plex_id, ))
        self.KodiDB = KodiDB

    def connect(self, name):
        conn = sqlite3.connect(self.paths[name], timeout=10,
                               isolation_level=None)
        conn.execute('BEGIN')
        return conn

    def write_item(self, plex_id, kodi_writes_meanwhile, fail):
        """One DB context writing one item; returns the item's exception"""
        plexconn, kodiconn = self.connect('plex'), self.connect('kodi')
        kodidb = self.KodiDB(kodiconn)
        item = self.common.ItemBase(
            0, plexdb=SimpleNamespace(plexconn=plexconn,
                                      cursor=plexconn.cursor()),
            kodidb=kodidb)
        error = None
        try:
            with item.item_savepoint():
                plexconn.execute('INSERT INTO item VALUES (?)', (plex_id, ))
                # Read snapshot, e.g. the lookup of the item's Kodi file
                kodiconn.execute('SELECT max(plex_id) FROM item').fetchall()
                if kodi_writes_meanwhile:
                    self.kodi.execute('INSERT INTO item VALUES (100)')
                    self.kodi.commit()
                kodidb.add(plex_id)
                if fail:
                    kodidb.add(plex_id)
                    raise ValueError('Bad metadata')
        except ValueError as err:
            # The caller (e.g. the websocket) records the item as failed
            error = err
        # The context commits the other items
        plexconn.commit()
        kodiconn.commit()
        plexconn.close()
        kodiconn.close()
        return error

    def rows(self, name):
        conn = sqlite3.connect(self.paths[name])
        try:
            return sorted(row[0] for row in conn.execute(
                'SELECT plex_id FROM item WHERE plex_id != 100'))
        finally:
            conn.close()

    def test_item_written_after_the_retry_is_kept(self):
        self.assertIsNone(self.write_item(1, True, fail=False))

        self.assertEqual(self.rows('plex'), [1])
        self.assertEqual(self.rows('kodi'), [1])

    def test_failed_item_after_the_retry_leaves_no_kodi_rows(self):
        self.assertIsInstance(self.write_item(1, True, fail=True), ValueError)
        self.assertEqual(self.rows('plex'), [])
        self.assertEqual(self.rows('kodi'), [])

        # The next websocket pass adds the item once, without a duplicate
        self.assertIsNone(self.write_item(1, False, fail=False))
        self.assertEqual(self.rows('plex'), [1])
        self.assertEqual(self.rows('kodi'), [1])

    def test_failed_undo_ends_the_whole_context(self):
        class BrokenConnection(object):
            def execute(self, statement):
                if statement.startswith('ROLLBACK TO'):
                    raise sqlite3.OperationalError('disk I/O error')
        item = self.common.ItemBase(
            0, plexdb=SimpleNamespace(plexconn=BrokenConnection(),
                                      cursor=None),
            kodidb=SimpleNamespace(kodiconn=None, cursor=None, artconn=None,
                                   _artwork_to_delete=set()))

        with self.assertRaises(self.common.ItemRollbackError):
            with item.item_savepoint():
                raise ValueError('Bad metadata')
        # Not swallowed by callers that handle a failed item
        self.assertFalse(issubclass(self.common.ItemRollbackError, ValueError))


if __name__ == '__main__':
    unittest.main()
