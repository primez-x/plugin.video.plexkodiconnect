#!/usr/bin/env python
# -*- coding: utf-8 -*-
from contextlib import contextmanager
from logging import getLogger
from ntpath import dirname
import sqlite3

from ..plex_db import PlexDB, PLEXDB_LOCK
from ..kodi_db import KodiVideoDB, KODIDB_LOCK
from .. import db, timing, app

LOG = getLogger('PLEX.itemtypes.common')


class ItemRollbackError(RuntimeError):
    """
    The writes of a failed item could not be undone: end the whole DB
    context without a commit. Callers that skip a failed item must not
    catch this error
    """


def _savepoint_lost(err):
    return 'no such savepoint' in str(err)


def _release_savepoint(conn):
    try:
        conn.execute('RELEASE pkc_item')
    except sqlite3.OperationalError as err:
        if not _savepoint_lost(err):
            raise
        # db.catch_operationalerrors committed and began a new transaction.
        # The item's writes are in the new transaction


def _rollback_to_savepoint(conn):
    try:
        conn.execute('ROLLBACK TO pkc_item')
    except sqlite3.OperationalError as err:
        if not _savepoint_lost(err):
            raise
        # db.catch_operationalerrors committed and began a new transaction
        # after "database is locked". SQLite raises that error only before
        # the first write of a transaction, so the commit stored no writes,
        # and the new transaction holds only writes of this item
        conn.rollback()
        conn.execute('BEGIN')
        return
    conn.execute('RELEASE pkc_item')

# Note: always use same order of URL arguments, NOT urlencode:
#   plex_id=<plex_id>&plex_type=<plex_type>&mode=play


def process_path(playurl):
    """
    Do NOT use os.path since we have paths that might not apply to the current
    OS!
    """
    if '\\' in playurl:
        # Local path
        path = '%s\\' % playurl
        toplevelpath = '%s\\' % dirname(dirname(path))
    else:
        # Network path
        path = '%s/' % playurl
        toplevelpath = '%s/' % dirname(dirname(path))
    return path, toplevelpath


class ItemBase(object):
    """
    Items to be called with "with Items() as xxx:" to ensure that __enter__
    method is called (opens db connections)

    Input:
        kodiType:       optional argument; e.g. 'video' or 'music'
    """
    # Kodi database kind and class to open in __enter__
    kodi_db_kind = 'video'
    kodi_db_class = KodiVideoDB

    def __init__(self, last_sync, plexdb=None, kodidb=None, lock=True):
        self.last_sync = last_sync
        self.lock = lock
        # Set by update_userdata() once it changed a playstate or user rating
        # in the Kodi DB
        self.userdata_changed = False
        # Optional set of the Kodi file ids shared by several episodes, see
        # playstate.merged(). Set by a full sync for the current DB batch
        self.shared_file_ids = None
        self.plexdb = plexdb
        self.kodidb = kodidb
        self.plexconn = plexdb.plexconn if plexdb else None
        self.plexcursor = plexdb.cursor if plexdb else None
        self.kodiconn = kodidb.kodiconn if kodidb else None
        self.kodicursor = kodidb.cursor if kodidb else None

    def __enter__(self):
        """
        Open DB connections and cursors
        """
        if self.lock:
            PLEXDB_LOCK.acquire()
            KODIDB_LOCK.acquire()
        self.plexconn = None
        self.kodiconn = None
        try:
            self.plexconn = db.connect('plex')
            self.plexcursor = self.plexconn.cursor()
            self.kodiconn = db.connect(self.kodi_db_kind)
            self.kodicursor = self.kodiconn.cursor()
        except BaseException:
            # __exit__ will not run - close connections and release the locks
            for conn in (self.plexconn, self.kodiconn):
                if conn:
                    conn.close()
            if self.lock:
                PLEXDB_LOCK.release()
                KODIDB_LOCK.release()
            raise
        self.plexdb = PlexDB(plexconn=self.plexconn, lock=False)
        # Opens the texture DB only once artwork is deleted
        self.kodidb = self.kodi_db_class(texture_db=True,
                                         kodiconn=self.kodiconn,
                                         lock=False)
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """
        Make sure DB changes are committed and connection to DB is closed.
        """
        committed = False
        try:
            if exc_type:
                # re-raise any exception
                return False
            self.plexconn.commit()
            self.kodiconn.commit()
            if self.kodidb.artconn:
                self.kodidb.artconn.commit()
            committed = True
            return self
        finally:
            self.plexconn.close()
            self.kodiconn.close()
            if self.kodidb.artconn:
                self.kodidb.artconn.close()
            if self.lock:
                PLEXDB_LOCK.release()
                KODIDB_LOCK.release()
            self.kodidb.finish_artwork_deletions(committed)

    @contextmanager
    def item_savepoint(self):
        """
        Use for each item if one context writes several items. If the block
        raises, undoes the writes of the block only and re-raises: the other
        items of the context are still committed
        """
        artconn = self.kodidb.artconn
        conns = [conn for conn in (self.plexconn, self.kodiconn, artconn)
                 if conn]
        # Thumbnails to delete once the context committed
        artwork_to_delete = set(self.kodidb._artwork_to_delete)
        for conn in conns:
            conn.execute('SAVEPOINT pkc_item')
        try:
            yield
        except BaseException as err:
            try:
                # Undo the item in the Plex and the Kodi DBs alike
                for conn in conns:
                    _rollback_to_savepoint(conn)
                if artconn is None and self.kodidb.artconn is not None:
                    # This item opened Textures.db: the transaction holds
                    # only the writes of this item
                    self.kodidb.artconn.rollback()
                    self.kodidb.artconn.execute('BEGIN')
            except Exception as rollback_err:
                raise ItemRollbackError(
                    'Could not undo a failed item: %s' % rollback_err) from err
            self.kodidb._artwork_to_delete = artwork_to_delete
            raise
        for conn in conns:
            _release_savepoint(conn)

    def commit(self):
        self.plexconn.commit()
        self.plexconn.execute('BEGIN')
        self.kodiconn.commit()
        self.kodiconn.execute('BEGIN')
        if self.kodidb.artconn:
            self.kodidb.artconn.commit()
            self.kodidb.artconn.execute('BEGIN')

    def set_fanart(self, artworks, kodi_id, kodi_type):
        """
        Writes artworks [dict containing only set artworks] to the Kodi art DB
        """
        self.kodidb.modify_artwork(artworks,
                                   kodi_id,
                                   kodi_type)

    def merged_playstate(self, plex_id, kodi_fileid, playstate):
        """
        Returns the playstate (resume, runtime, playcount, lastplayed) to write
        for the Kodi file kodi_fileid, given the playstate of the Plex item
        plex_id. Returns None if the file must be left alone. Unchanged unless
        several Plex items share the file (see TvShowMixin)
        """
        return playstate

    def update_playstate(self, mark_played, view_count, resume, duration,
                         kodi_fileid, kodi_fileid_2, lastViewedAt, plex_id):
        """
        Use with websockets, not xml. Returns True only if the playstate was
        written to every Kodi file
        """
        # If the playback was stopped, check whether we need to increment the
        # playcount. PMS won't tell us the playcount via websockets
        if mark_played:
            LOG.info('Marking item as completely watched in Kodi')
            try:
                view_count += 1
            except TypeError:
                view_count = 1
            resume = 0
        # Do the actual update
        playstate = (resume,
                     duration,
                     view_count,
                     timing.plex_date_to_kodi(lastViewedAt))
        # kodi_fileid_2: our dirty hack for episodes
        written = True
        for file_id in (kodi_fileid, kodi_fileid_2):
            if not file_id:
                continue
            merged = self.merged_playstate(plex_id, file_id, playstate)
            if merged is None:
                written = False
            else:
                self.kodidb.set_resume(file_id, *merged)
        return written

    @staticmethod
    def sync_this_item(section_id):
        """
        Returns False if we are NOT synching the corresponding Plex library
        with section_id [int] to Kodi or if this sections has not yet been
        encountered by PKC
        """
        return section_id in app.SYNC.section_ids

    def update_provider_ids(self, api, kodi_id):
        """
        Updates the unique metadata provider ids (such as the IMDB id). Returns
        a dict of the Kodi unique ids
        """
        # We might have an old provider id stored!
        self.kodidb.remove_uniqueid(kodi_id, api.kodi_type)
        return self.add_provider_ids(api, kodi_id)

    def add_provider_ids(self, api, kodi_id):
        """
        Adds the unique ids for all metadata providers to the Kodi database,
        such as IMDB or The Movie Database TMDB.
        Returns a dict of the Kodi ids: {<provider>: <kodi_unique_id>}
        """
        kodi_unique_ids = api.guids.copy()
        for provider, provider_id in api.guids.items():
            kodi_unique_ids[provider] = self.kodidb.add_uniqueid(
                kodi_id,
                api.kodi_type,
                provider_id,
                provider)
        return kodi_unique_ids
