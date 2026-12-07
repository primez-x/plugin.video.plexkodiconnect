#!/usr/bin/env python
# -*- coding: utf-8 -*-
from logging import getLogger
from time import monotonic, sleep

from .common import update_kodi_library, PLAYLIST_SYNC_ENABLED
from .additional_metadata import ProcessMetadataTask
from ..plex_api import API
from ..plex_db import PlexDB
from .. import backgroundthread, plex_functions as PF, itemtypes
from .. import artwork, utils, timing, variables as v, app, playstate

if PLAYLIST_SYNC_ENABLED:
    from .. import playlists

LOG = getLogger('PLEX.sync.websocket')

CACHING_ENABLED = utils.settings('enableTextureCache') == "true"

# Dict keyed by plex_id to avoid O(n) duplicate scans on every incoming message
WEBSOCKET_MESSAGES = {}
# Dict to save info for Plex items currently being played somewhere. Keyed by
# (sessionKey, plex_id): PMS restarts its sessionKeys after a restart, so a
# reused sessionKey must never inherit the Kodi ids of a different item
PLAYSTATE_SESSIONS = {}
# Sessions are dropped on 'stopped', but a missed stop message must not let
# the dict grow forever. Least recently updated sessions are evicted first
MAX_PLAYSTATE_SESSIONS = 50
# Seconds the processing of new, changed or deleted items may keep the Plex
# and Kodi DB locks. Then the changes are committed and the locks released
DB_LOCK_HOLD_SECONDS = 0.25
# Seconds to pause after releasing the DB locks while items remain, so
# threads waiting for them (e.g. Kodi playstate callbacks) can get a turn
DB_LOCK_YIELD_SECONDS = 0.01
# New or changed items downloaded, then written, at a time: a backlog (e.g.
# built while a video played) never holds the metadata of all items in memory
WEBSOCKET_CHUNK_ITEMS = 20


def store_websocket_message(message):
    """
    processes json.loads() messages from websocket. Triage what we need to
    do with "process_" methods
    """
    if message['type'] == 'playing':
        process_playing(message['PlaySessionStateNotification'])
    elif message['type'] == 'timeline':
        store_timeline_message(message['TimelineEntry'])
    elif message['type'] == 'activity':
        store_activity_message(message['ActivityNotification'])


def process_websocket_messages():
    """
    Periodically called to process new/updated PMS items

    PMS needs a while to download info from internet AFTER it
    showed up under 'timeline' websocket messages

    data['type']:
        1:      movie
        2:      tv show??
        3:      season??
        4:      episode
        8:      artist (band)
        9:      album
        10:     track (song)
        12:     trailer, extras?

    data['state']:
        0: 'created',
        2: 'matching',
        3: 'downloading',
        4: 'loading',
        5: 'finished',
        6: 'analyzing',
        9: 'deleted'
    """
    now = timing.unix_timestamp()
    update_kodi_video_library, update_kodi_music_library = False, False
    keys_to_delete = []
    changed_items = []
    deletions = []
    updates = []
    for message in list(WEBSOCKET_MESSAGES.values()):
        if message['state'] == 9:
            deletions.append(message)
        elif now - message['timestamp'] < app.SYNC.backgroundsync_saftymargin:
            # We haven't waited long enough for the PMS to finish processing the
            # item. Do it later (excepting deletions)
            continue
        else:
            updates.append(message)
    results = process_delete_messages(deletions)
    for result in process_new_item_messages(updates):
        message, successful = result[:2]
        if successful:
            task = ProcessMetadataTask()
            task.setup(message['plex_id'],
                       message['plex_type'],
                       refresh=False)
            backgroundthread.BGThreader.addTask(task)
        results.append(result)
    for message, successful, video, music in results:
        plex_id = message['plex_id']
        if successful is True:
            keys_to_delete.append(plex_id)
            update_kodi_video_library = True if video else update_kodi_video_library
            update_kodi_music_library = True if music else update_kodi_music_library
            changed_items.append((plex_id, message['plex_type']))
        else:
            # Safety net if we can't process an item
            message['attempt'] += 1
            if message['attempt'] > 3:
                LOG.error('Repeatedly could not process message %s, abort',
                          message)
                keys_to_delete.append(plex_id)

    # Get rid of the items we just processed
    for plex_id in keys_to_delete:
        WEBSOCKET_MESSAGES.pop(plex_id, None)
    # Let Kodi know of the change
    if update_kodi_video_library or update_kodi_music_library:
        update_kodi_library(video=update_kodi_video_library,
                            music=update_kodi_music_library,
                            changed_items=changed_items)


def _write_grouped(entries, last_sync, write):
    """
    Calls write(typus, plex_type, *entry) for every (plex_type, *entry) of
    entries. All entries of one Plex type share one DB context (one
    acquisition of the DB locks, one commit), unless writing them takes
    longer than DB_LOCK_HOLD_SECONDS: then the DB locks are released in
    between. Other writers get the DB locks between two contexts.
    """
    by_type = {}
    for entry in entries:
        by_type.setdefault(entry[0], []).append(entry[1:])
    first_context = True
    for plex_type, group in by_type.items():
        pending = iter(group)
        entry = next(pending, None)
        while entry is not None:
            if not first_context:
                sleep(DB_LOCK_YIELD_SECONDS)
            first_context = False
            with itemtypes.ITEMTYPE_FROM_PLEXTYPE[plex_type](last_sync) as typus:
                locked_at = monotonic()
                while entry is not None:
                    write(typus, plex_type, *entry)
                    entry = next(pending, None)
                    if monotonic() - locked_at >= DB_LOCK_HOLD_SECONDS:
                        break


def process_new_item_messages(messages):
    """
    Downloads the PMS metadata of WEBSOCKET_CHUNK_ITEMS messages without
    holding a DB lock, writes these items, then continues with the next
    chunk. A failing item does not hold back the others. Returns a list of
    the tuples
        (message, successful, video, music)
    """
    results = []
    for start in range(0, len(messages), WEBSOCKET_CHUNK_ITEMS):
        results.extend(_process_new_item_chunk(
            messages[start:start + WEBSOCKET_CHUNK_ITEMS]))
    return results


def _process_new_item_chunk(messages):
    results = []
    downloads = []
    for message in messages:
        LOG.debug('Message: %s', message)
        # Per item: movies need their trailers (extras)
        xml = PF.GetPlexMetadata(message['plex_id'])
        try:
            plex_type = xml[0].attrib['type']
        except (IndexError, KeyError, TypeError):
            LOG.error('Could not download metadata for %s', message['plex_id'])
            results.append((message, False, False, False))
            continue
        downloads.append((plex_type, message, xml))
    art_urls = []

    def write(typus, plex_type, message, xml):
        LOG.debug("Processing new/updated PMS item: %s", message['plex_id'])
        urls = []
        try:
            with typus.item_savepoint():
                typus.add_update(
                    xml[0],
                    section_name=xml.get('librarySectionTitle'),
                    section_id=utils.cast(int, xml.get('librarySectionID')))
                if CACHING_ENABLED:
                    item = typus.plexdb.item_by_id(message['plex_id'],
                                                   plex_type)
                    if item:
                        urls = list(typus.kodidb.art_urls(item['kodi_id'],
                                                          item['kodi_type']))
                    else:
                        LOG.error('Could not retrieve Plex db info for %s',
                                  message['plex_id'])
        except itemtypes.ItemRollbackError:
            # Ends the DB context without a commit
            raise
        except Exception:
            # Only this item's writes are undone; retried like a failed
            # download
            LOG.exception('Could not process new/updated PMS item %s',
                          message['plex_id'])
            results.append((message, False, False, False))
            return
        art_urls.extend(urls)
        results.append((message,
                        True,
                        plex_type in v.PLEX_VIDEOTYPES,
                        plex_type in v.PLEX_AUDIOTYPES))
    _write_grouped(downloads, timing.unix_timestamp(), write)
    # Without the DB locks
    for url in art_urls:
        artwork.cache_url(url)
    return results


def process_delete_messages(messages):
    """
    Removes the items of messages from the Kodi DB. A failing item does not
    hold back the others. Returns a list of the tuples
        (message, successful, video, music)
    """
    results = []

    def remove(typus, plex_type, message):
        try:
            with typus.item_savepoint():
                typus.remove(message['plex_id'], plex_type=plex_type)
        except itemtypes.ItemRollbackError:
            # Ends the DB context without a commit
            raise
        except Exception:
            LOG.exception('Could not remove PMS item %s', message['plex_id'])
            results.append((message, False, False, False))
            return
        results.append((message,
                        True,
                        plex_type in v.PLEX_VIDEOTYPES,
                        plex_type in v.PLEX_AUDIOTYPES))
    _write_grouped(((message['plex_type'], message) for message in messages),
                   None,
                   remove)
    return results


def store_timeline_message(data):
    """
    PMS is messing with the library items, e.g. new or changed. Put in our
    "processing queue" for later
    """
    for message in data:
        if 'tv.plex' in message.get('identifier', ''):
            # Ommit Plex DVR messages - the Plex IDs are not corresponding
            # (DVR ratingKeys are not unique and might correspond to a
            # movie or episode)
            continue
        try:
            typus = v.PLEX_TYPE_FROM_WEBSOCKET[int(message['type'])]
        except KeyError:
            # E.g. -1 - thanks Plex!
            LOG.info('Ignoring invalid message %s', data)
            continue
        if typus in (v.PLEX_TYPE_CLIP, v.PLEX_TYPE_SET):
            # No need to process extras or trailers
            continue
        if message.get('sectionID') is not None and \
            not is_section_synced(message.get('sectionID')):
            # The item is in a section that is not being synced to kodi
            continue
        status = int(message['state'])
        if typus == 'playlist' and PLAYLIST_SYNC_ENABLED:
            playlists.websocket(plex_id=str(message['itemID']),
                                status=status)
        elif status == 9:
            # Immediately and always process deletions (as the PMS will
            # send additional message with other codes). Overwrite any
            # pending update for the same plex_id.
            plex_id = utils.cast(int, message['itemID'])
            WEBSOCKET_MESSAGES[plex_id] = {
                'state': status,
                'plex_type': typus,
                'plex_id': plex_id,
                'timestamp': timing.unix_timestamp(),
                'attempt': 0
            }
        elif typus in (v.PLEX_TYPE_MOVIE,
                       v.PLEX_TYPE_EPISODE,
                       v.PLEX_TYPE_SONG) and status == 5:
            plex_id = int(message['itemID'])
            # Only add if not already queued (O(1) dict lookup)
            if plex_id not in WEBSOCKET_MESSAGES:
                WEBSOCKET_MESSAGES[plex_id] = {
                    'state': status,
                    'plex_type': typus,
                    'plex_id': plex_id,
                    'timestamp': timing.unix_timestamp(),
                    'attempt': 0
                }


def store_activity_message(data):
    """
    PMS is re-scanning an item, e.g. after having changed a movie poster.
    WATCH OUT for this if it's triggered by our PKC library scan!
    """
    for message in data:
        if message['event'] != 'ended':
            # Scan still going on, so skip for now
            continue
        elif message['Activity'].get('Context') is None:
            # Not related to any Plex element, but entire library
            continue
        elif message['Activity']['type'] != 'library.refresh.items':
            # Not the type of message relevant for us
            continue
        elif message['Activity']['Context'].get('refreshed') is not None and \
                message['Activity']['Context']['refreshed'] == False:
            # The item was scanned but not actually refreshed
            continue
        elif message['Activity']['Context'].get('librarySectionID') is not None and \
                not is_section_synced(message['Activity']['Context'].get('librarySectionID')):
            # The item is in a section that is not being synced to kodi
            continue
        plex_id = PF.GetPlexKeyNumber(message['Activity']['Context']['key'])[1]
        if not plex_id:
            # Likely a Plex id like /library/metadata/3/children
            continue
        # We're only looking at existing elements - have we synced yet?
        with PlexDB(lock=False) as plexdb:
            typus = plexdb.item_by_id(plex_id, plex_type=None)
        if not typus:
            LOG.debug('plex_id %s not synced yet - skipping', plex_id)
            continue
        # Only add if not already queued (O(1) dict lookup)
        if plex_id not in WEBSOCKET_MESSAGES:
            WEBSOCKET_MESSAGES[plex_id] = {
                'state': None,  # Don't need a state here
                'plex_type': typus['plex_type'],
                'plex_id': plex_id,
                'timestamp': timing.unix_timestamp(),
                'attempt': 0
            }


def _forget_playstate_session(session_key, plex_id=None):
    """
    Drops the cached session(s) for session_key - only the one for plex_id if
    plex_id is given
    """
    for key in [x for x in PLAYSTATE_SESSIONS if x[0] == session_key]:
        if plex_id is None or key[1] == plex_id:
            del PLAYSTATE_SESSIONS[key]


def _store_playstate_session(session_id, session):
    """
    Caches session for session_id = (sessionKey, plex_id). Any other item
    cached for the same sessionKey is stale (PMS reused the key, e.g. after a
    PMS restart) and gets dropped. Evicts the least recently updated sessions
    beyond MAX_PLAYSTATE_SESSIONS
    """
    _forget_playstate_session(session_id[0])
    PLAYSTATE_SESSIONS[session_id] = session
    while len(PLAYSTATE_SESSIONS) > MAX_PLAYSTATE_SESSIONS:
        del PLAYSTATE_SESSIONS[next(iter(PLAYSTATE_SESSIONS))]


def process_playing(data):
    """
    Someone (not necessarily the user signed in) is playing something some-
    where
    """
    for message in data:
        status = message['state']
        if status == 'stopped':
            # The playstate was already applied with the last playing/paused
            # message of this session - only forget the session
            if 'sessionKey' in message:
                _forget_playstate_session(
                    message['sessionKey'],
                    utils.cast(int, message.get('ratingKey')))
            continue
        if status == 'buffering':
            # Drop buffering messages immediately - no value
            continue
        plex_id = utils.cast(int, message['ratingKey'])
        skip = False
        for pid in (0, 1, 2):
            if plex_id == app.PLAYSTATE.player_states[pid]['plex_id']:
                # Kodi is playing this message - no need to set the playstate
                skip = True
        if skip:
            continue
        if 'sessionKey' not in message:
            LOG.warn('Received malformed message from the PMS: %s', message)
            continue
        session_key = message['sessionKey']
        session_id = (session_key, plex_id)
        # Do we already have this session stored for this very item?
        session = PLAYSTATE_SESSIONS.pop(session_id, None)
        if session is not None:
            # Re-insert to mark it as the most recently updated session
            PLAYSTATE_SESSIONS[session_id] = session
        else:
            with PlexDB(lock=False) as plexdb:
                typus = plexdb.item_by_id(plex_id, plex_type=None)
            if not typus or 'kodi_fileid' not in typus:
                # Item not (yet) in Kodi library or not affiliated with a file
                continue
            if utils.cached_setting('plex_serverowned') == 'false':
                # Not our PMS, we are not authorized to get the sessions
                # On the bright side, it must be us playing :-)
                session = {}
            else:
                # PMS is ours - get all current sessions
                pms_sessions = PF.GetPMSStatus(app.ACCOUNT.plex_token)
                if session_key not in pms_sessions:
                    LOG.info('Session key %s still unknown! Skip '
                             'playstate update', session_key)
                    continue
                session = pms_sessions[session_key]
            # Attach Kodi info to the session
            session['kodi_fileid'] = typus['kodi_fileid']
            if typus['plex_type'] == v.PLEX_TYPE_EPISODE:
                session['kodi_fileid_2'] = typus['kodi_fileid_2']
            else:
                session['kodi_fileid_2'] = None
            session['kodi_id'] = typus['kodi_id']
            session['kodi_type'] = typus['kodi_type']
            _store_playstate_session(session_id, session)
            LOG.debug('Updated current sessions. They are: %s',
                      PLAYSTATE_SESSIONS)
        if utils.cached_setting('plex_serverowned') != 'false':
            # Identify the user - same one as signed on with PKC? Skip
            # update if neither session's username nor userid match
            # (Owner sometime's returns id '1', not always)
            if not app.ACCOUNT.plex_token and session['userId'] == '1':
                # PKC not signed in to plex.tv. Plus owner of PMS is
                # playing (the '1').
                # Hence must be us (since several users require plex.tv
                # token for PKC)
                pass
            elif not (session['userId'] == app.ACCOUNT.plex_user_id or
                      session['username'] == app.ACCOUNT.plex_username):
                LOG.debug('Our username %s, userid %s did not match '
                          'the session username %s with userid %s',
                          app.ACCOUNT.plex_username,
                          app.ACCOUNT.plex_user_id,
                          session['username'],
                          session['userId'])
                continue
        # Get an up-to-date XML from the PMS because PMS will NOT directly
        # tell us: duration of item viewCount
        if not session.get('duration'):
            # Without extras, reviews and markers
            xml = PF.playstate_metadata([plex_id])
            if xml in (None, 401) or not len(xml):
                LOG.error('Could not get up-to-date xml for item %s',
                          plex_id)
                continue
            api = API(xml[0])
            session['duration'] = api.runtime()
            session['viewCount'] = api.viewcount()
        # Sometimes, Plex tells us resume points in milliseconds and
        # not in seconds - thank you very much!
        if message['viewOffset'] > session['duration']:
            resume = message['viewOffset'] / 1000
        else:
            resume = message['viewOffset']
        if resume < v.IGNORE_SECONDS_AT_START:
            continue
        try:
            completed = float(resume) / float(session['duration'])
        except (ZeroDivisionError, TypeError):
            LOG.error('Could not mark playstate for %s and session %s',
                      data, session)
            continue
        if completed >= v.MARK_PLAYED_AT:
            # Only mark completely watched ONCE
            if session.get('marked_played') is None:
                session['marked_played'] = True
                mark_played = True
            else:
                # Don't mark it as completely watched again
                continue
        else:
            mark_played = False
            if session.get('written_resume') == resume:
                # E.g. paused elsewhere: the PMS repeats the playstate the
                # Kodi DB already holds. Only its time would change
                continue
        LOG.debug('Update playstate for user %s for %s with plex id %s to '
                  'viewCount %s, resume %s, mark_played %s for item %s',
                  app.ACCOUNT.plex_username, session['kodi_type'], plex_id,
                  session['viewCount'], resume, mark_played, session)
        if session['kodi_type'] == v.KODI_TYPE_EPISODE:
            # Before taking the DB locks: playstates of the other episodes
            # sharing the Kodi file
            playstate.prefetch(plex_id, v.PLEX_TYPE_EPISODE,
                               (session['kodi_fileid'],
                                session['kodi_fileid_2']))
        func = itemtypes.ITEMTYPE_FROM_KODITYPE[session['kodi_type']]
        with func(None) as fkt:
            written = fkt.update_playstate(mark_played,
                                           session['viewCount'],
                                           resume,
                                           session['duration'],
                                           session['kodi_fileid'],
                                           session['kodi_fileid_2'],
                                           timing.unix_timestamp(),
                                           plex_id)
        if written:
            session['written_resume'] = resume


def is_section_synced(section_id):
    """
    Returns true if the specified section is synced to kodi
    """
    return next((section for section in app.SYNC.sections if section.sync_to_kodi and section.section_id == int(section_id)), None) is not None
