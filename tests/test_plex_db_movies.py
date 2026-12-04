"""Plex DB movie rows on a table that a PKC update altered"""
import importlib
import sqlite3
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def stub(name, **attributes):
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


class MigratedMovieTableTests(unittest.TestCase):
    def setUp(self):
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        for name in list(sys.modules):
            if name.startswith('resources.lib.plex_db'):
                sys.modules.pop(name)
        package = importlib.import_module('resources.lib')
        attributes = dict(vars(package))
        self.addCleanup(self.restore, package, attributes)
        stub('resources.lib.db')
        stub('resources.lib.variables',
             PLEX_TYPE_MOVIE='movie', KODI_TYPE_MOVIE='movie',
             KODI_TYPE_SHOW='tvshow', KODI_TYPE_SEASON='season',
             KODI_TYPE_EPISODE='episode', KODI_TYPE_ARTIST='artist',
             KODI_TYPE_ALBUM='album', KODI_TYPE_SONG='song',
             PLEX_TYPE_FROM_KODI_TYPE={'movie': 'movie'})
        plex_db = importlib.import_module('resources.lib.plex_db')
        conn = sqlite3.connect(':memory:')
        self.addCleanup(conn.close)
        # The movie table of PKC before 3.0.4. The migration to 3.0.4 adds
        # trailer_synced as the last column, after last_sync
        conn.execute('''
            CREATE TABLE movie(
                plex_id INTEGER PRIMARY KEY,
                plex_guid TEXT,
                checksum INTEGER UNIQUE,
                section_id INTEGER,
                kodi_id INTEGER,
                kodi_fileid INTEGER,
                kodi_pathid INTEGER,
                fanart_synced INTEGER,
                last_sync INTEGER)''')
        conn.execute('ALTER TABLE movie ADD trailer_synced BOOLEAN')
        self.plexdb = plex_db.PlexDB(plexconn=conn)
        self.plexdb.add_movie(plex_id=5, plex_guid='plex://movie/5',
                              checksum=51, section_id=2, kodi_id=3,
                              kodi_fileid=4, kodi_pathid=6,
                              trailer_synced=1, last_sync=1700000000)

    @staticmethod
    def restore(module, attributes):
        for name in list(vars(module)):
            if name not in attributes:
                delattr(module, name)
        for name, value in attributes.items():
            setattr(module, name, value)

    def assert_movie(self, movie):
        self.assertEqual(movie['plex_id'], 5)
        self.assertEqual(movie['kodi_id'], 3)
        self.assertEqual(movie['kodi_fileid'], 4)
        self.assertEqual(movie['trailer_synced'], 1)
        self.assertEqual(movie['last_sync'], 1700000000)

    def test_movie_by_plex_id(self):
        self.assert_movie(self.plexdb.movie(5))

    def test_movies_by_guid(self):
        movies = self.plexdb.movies_by_guid('plex://movie/5')
        self.assertEqual(len(movies), 1)
        self.assert_movie(movies[0])

    def test_movie_by_kodi_id(self):
        self.assert_movie(self.plexdb.item_by_kodi_id(3, 'movie'))


if __name__ == '__main__':
    unittest.main()
