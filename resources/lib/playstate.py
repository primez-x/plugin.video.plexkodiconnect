#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Kodi holds a single playstate (playcount, last played, resume point) per file,
but a multi-episode file (e.g. S01E03E04) is one Plex item per episode, each
with its own playstate. Everything writing the playstate of such a file to the
Kodi DB must write the merge of the playstates of all its episodes (see
merged()), or it would overwrite what was done with the other episode.

The playstates of the other episodes come from the PMS. Fetch them with
prefetch() or prefetch_all_shared() BEFORE taking the Plex and Kodi DB locks:
merged() only reads what was fetched, so no network request happens while DB
locks are held.

A playstate is a tuple (resume, runtime, playcount, lastplayed), the arguments
of KodiVideoDB.set_resume()
"""
from logging import getLogger
from threading import Lock
from time import monotonic

from .plex_api import API
from .plex_db import PlexDB
from . import plex_functions as PF, variables as v

LOG = getLogger('PLEX.playstate')

# Seconds a fetched playstate is reused, e.g. for the frequent progress
# messages of a playing session or the later passes of a full sync
CACHE_SECONDS = 60
# Plex items per PMS request
FETCH_BATCH_SIZE = 50
# A failed batch is asked for item by item. Give up after that many failures
# in a row: the PMS is then unreachable, not missing one item
FETCH_SINGLE_FAILURES = 3

_STATES = {}  # {plex_id: (monotonic fetch time, playstate)}
_LOCK = Lock()


def merge_playstates(playstates):
    """
    Merges {plex_id: playstate} of all episodes sharing one Kodi file into the
    playstate Kodi can hold for it: highest playcount, latest lastplayed and
    the resume point of the episode viewed most recently. The result does not
    depend on the order of the episodes
    """
    plex_id = max(playstates,
                  key=lambda x: (playstates[x][3] or '', x))
    resume, runtime, _, lastplayed = playstates[plex_id]
    return (resume,
            runtime,
            max(x[2] or 0 for x in playstates.values()),
            lastplayed)


def clear():
    with _LOCK:
        _STATES.clear()


def _request_states(batch):
    """
    Returns {plex_id: playstate} of the items of batch the PMS answered for.
    If the PMS fails the batch (e.g. 404 as one item is gone), asks for each
    item alone
    """
    xml = PF.playstate_metadata(batch)
    if xml is not None or len(batch) == 1:
        return _parse_states(xml)
    fetched, failures = {}, 0
    for plex_id in batch:
        xml = PF.playstate_metadata([plex_id])
        if xml == 401:
            break
        if xml is None:
            failures += 1
            if failures >= FETCH_SINGLE_FAILURES:
                break
            continue
        failures = 0
        fetched.update(_parse_states(xml))
    return fetched


def _parse_states(xml):
    fetched = {}
    if xml not in (None, 401):
        for child in xml:
            api = API(child)
            fetched[api.plex_id] = (api.resume_point(),
                                    api.runtime(),
                                    api.viewcount(),
                                    api.lastplayed())
    return fetched


def fetch_states(plex_ids, max_age=CACHE_SECONDS):
    """
    Fetches the playstates of the Plex items plex_ids from the PMS unless they
    were fetched less than max_age seconds ago. Returns False if some of them
    could not be fetched. Do not call this while holding DB locks
    """
    now = monotonic()
    with _LOCK:
        wanted = [plex_id for plex_id in dict.fromkeys(plex_ids)
                  if plex_id not in _STATES or max_age <= 0 or
                  now - _STATES[plex_id][0] >= max_age]
    success = True
    for start in range(0, len(wanted), FETCH_BATCH_SIZE):
        batch = wanted[start:start + FETCH_BATCH_SIZE]
        fetched = _request_states(batch)
        with _LOCK:
            for plex_id in batch:
                if plex_id in fetched:
                    _STATES[plex_id] = (monotonic(), fetched[plex_id])
                else:
                    # Never merge with an outdated playstate of this item
                    _STATES.pop(plex_id, None)
        missing = [x for x in batch if x not in fetched]
        if missing:
            LOG.warning('Could not get the playstate of Plex items %s',
                        missing)
            success = False
    return success


def prefetch(plex_id, plex_type, file_ids, max_age=CACHE_SECONDS):
    """
    Fetches the playstates merged() will need to write the Kodi files file_ids
    of the Plex item plex_id. Call it before taking any DB lock
    """
    if plex_type != v.PLEX_TYPE_EPISODE:
        return
    plex_id = int(plex_id)
    with PlexDB(lock=False) as plexdb:
        siblings = {sibling
                    for file_id in file_ids if file_id
                    for sibling in plexdb.episode_ids_by_file(file_id)
                    if sibling != plex_id}
    fetch_states(siblings, max_age)


def prefetch_all_shared(max_age=CACHE_SECONDS):
    """
    Fetches the playstate of all episodes sharing a Kodi file, for a full
    sync. A full sync passes max_age=0 once at its start; its later passes
    reuse these playstates and only fetch episodes added since. Call it before
    taking any DB lock
    """
    with PlexDB(lock=False) as plexdb:
        plex_ids = plexdb.shared_episode_ids()
    fetch_states(plex_ids, max_age)


def merged(plex_id, plex_type, file_id, playstate, plexdb=None,
           shared_file_ids=None, from_pms=False):
    """
    Returns the playstate to write to the Kodi file file_id, given the
    playstate of the Plex item plex_id. For a file shared by several episodes
    that is the merge of all of their playstates. Returns None if the playstate
    of one of them is unknown (not prefetched, or the PMS did not answer): the
    file must then be left alone rather than getting a state that misses what
    was done with that episode. plexdb is optional, e.g. in a sync's context.

    shared_file_ids: optional, current set of the Kodi file ids used by
    several episodes (PlexDB.shared_file_ids()). Pass it only if file_id is
    the kodi_fileid of plex_id: then a file not in the set is the episode's
    own file and needs no DB lookup

    from_pms: True if playstate is the current playstate of plex_id in a PMS
    XML answer. The other episodes of the file are then merged with this
    playstate instead of an older fetched one, e.g. in the later passes of a
    full sync
    """
    if plex_type != v.PLEX_TYPE_EPISODE:
        return playstate
    plex_id = int(plex_id)
    if shared_file_ids is not None and file_id not in shared_file_ids:
        siblings = ()
    elif plexdb is None:
        with PlexDB(lock=False) as plexdb:
            siblings = plexdb.episode_ids_by_file(file_id)
    else:
        siblings = plexdb.episode_ids_by_file(file_id)
    siblings = [sibling for sibling in siblings if sibling != plex_id]
    if from_pms and siblings:
        with _LOCK:
            _STATES[plex_id] = (monotonic(), playstate)
    playstates = {plex_id: playstate}
    for sibling in siblings:
        with _LOCK:
            cached = _STATES.get(sibling)
        if cached is None:
            LOG.warning('Playstate of episode %s unknown, leaving the Kodi '
                        'file %s of episode %s alone',
                        sibling, file_id, plex_id)
            return
        playstates[sibling] = cached[1]
    return merge_playstates(playstates)


def write(kodidb, plex_id, plex_type, file_ids, playstate):
    """
    Writes the playstate of the Plex item plex_id to the Kodi files file_ids,
    merged with the other episodes sharing a file. See prefetch()
    """
    for file_id in file_ids:
        if not file_id:
            continue
        merged_playstate = merged(plex_id, plex_type, file_id, playstate)
        if merged_playstate is not None:
            kodidb.set_resume(file_id, *merged_playstate)
