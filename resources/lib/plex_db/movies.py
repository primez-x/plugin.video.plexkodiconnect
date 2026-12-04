#!/usr/bin/env python
# -*- coding: utf-8 -*-
from .. import variables as v

# The columns entry_to_movie() reads, in this order. Never SELECT * from the
# movie table: the migration to PKC 3.0.4 added trailer_synced after last_sync
MOVIE_COLUMNS = ('plex_id, plex_guid, checksum, section_id, kodi_id, '
                 'kodi_fileid, kodi_pathid, fanart_synced, trailer_synced, '
                 'last_sync')


class Movies(object):
    def add_movie(self, plex_id, plex_guid, checksum, section_id, kodi_id, kodi_fileid,
                  kodi_pathid, trailer_synced, last_sync):
        """
        Appends or replaces an entry into the plex table for movies
        """
        query = '''
            INSERT OR REPLACE INTO movie(
                plex_id,
                plex_guid,
                checksum,
                section_id,
                kodi_id,
                kodi_fileid,
                kodi_pathid,
                fanart_synced,
                trailer_synced,
                last_sync)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            '''
        self.cursor.execute(
            query,
            (plex_id,
             plex_guid,
             checksum,
             section_id,
             kodi_id,
             kodi_fileid,
             kodi_pathid,
             0,
             trailer_synced,
             last_sync))

    def movie(self, plex_id):
        """
        Returns the show info as a tuple for the TV show with plex_id:
            plex_id INTEGER PRIMARY KEY ASC,
            plex_guid TEXT,
            checksum INTEGER UNIQUE,
            section_id INTEGER,
            kodi_id INTEGER,
            kodi_fileid INTEGER,
            kodi_pathid INTEGER,
            fanart_synced INTEGER,
            trailer_synced BOOLEAN,
            last_sync INTEGER
        """
        if plex_id is None:
            return
        self.cursor.execute('SELECT %s FROM movie WHERE plex_id = ? LIMIT 1'
                            % MOVIE_COLUMNS,
                            (plex_id, ))
        return self.entry_to_movie(self.cursor.fetchone())

    def movies_by_guid(self, plex_guid):
        """
        Returns a list of movies or an empty list, each list element looking
        like this:
            plex_id INTEGER PRIMARY KEY ASC,
            plex_guid TEXT,
            checksum INTEGER UNIQUE,
            section_id INTEGER,
            kodi_id INTEGER,
            kodi_fileid INTEGER,
            kodi_pathid INTEGER,
            fanart_synced INTEGER,
            trailer_synced BOOLEAN,
            last_sync INTEGER
        """
        if plex_guid is None:
            return list()
        self.cursor.execute('SELECT %s FROM movie WHERE plex_guid = ?'
                            % MOVIE_COLUMNS,
                            (plex_guid, ))
        return list(self.entry_to_movie(x) for x in self.cursor.fetchall())

    @staticmethod
    def entry_to_movie(entry):
        if not entry:
            return
        return {
            'plex_type': v.PLEX_TYPE_MOVIE,
            'kodi_type': v.KODI_TYPE_MOVIE,
            'plex_id': entry[0],
            'plex_guid': entry[1],
            'checksum': entry[2],
            'section_id': entry[3],
            'kodi_id': entry[4],
            'kodi_fileid': entry[5],
            'kodi_pathid': entry[6],
            'fanart_synced': entry[7],
            'trailer_synced': entry[8],
            'last_sync': entry[9]
        }
