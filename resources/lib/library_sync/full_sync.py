#!/usr/bin/env python
# -*- coding: utf-8 -*-
from logging import getLogger
import os
import queue
from time import monotonic

import xbmcgui

from .get_metadata import GetMetadataThread
from .fill_metadata_queue import FillMetadataQueue
from .process_metadata import ProcessMetadataThread
from . import common, sections
from .. import utils, timing, backgroundthread as bg, variables as v, app
from .. import plex_functions as PF, itemtypes, playstate

if common.PLAYLIST_SYNC_ENABLED:
    from .. import playlists


LOG = getLogger('PLEX.sync.full_sync')
DELETION_BATCH_SIZE = 250
PLAYSTATE_BATCH_SIZE = 5000
# Seconds a playstate batch may keep the Plex and Kodi DB locks. Then the
# batch is committed and the locks are released. Other writers (e.g. the
# playstate of a playback Kodi just stopped) wait at most about this long
DB_LOCK_HOLD_SECONDS = 0.25
# Seconds to pause after releasing the DB locks between batches so threads
# waiting for them (e.g. Kodi playstate callbacks) can get a turn
DB_LOCK_YIELD_SECONDS = 0.01

# Max. number of plex_ids held in memory for later processing
BACKLOG_QUEUE_SIZE = 10000
# Max number of xmls held in memory
XML_QUEUE_SIZE = 500
# Safety margin to filter PMS items - how many seconds to look into the past?
UPDATED_AT_SAFETY = 60 * 5
LAST_VIEWED_AT_SAFETY = 60 * 5
# {plex_type: ((XML attribute, plex_type), ...)}: the parents a PMS item names
PARENT_KEYS = {
    v.PLEX_TYPE_SEASON: (('parentRatingKey', v.PLEX_TYPE_SHOW), ),
    v.PLEX_TYPE_EPISODE: (('parentRatingKey', v.PLEX_TYPE_SEASON),
                          ('grandparentRatingKey', v.PLEX_TYPE_SHOW)),
    v.PLEX_TYPE_ALBUM: (('parentRatingKey', v.PLEX_TYPE_ARTIST), ),
    v.PLEX_TYPE_SONG: (('parentRatingKey', v.PLEX_TYPE_ALBUM),
                       ('grandparentRatingKey', v.PLEX_TYPE_ARTIST)),
}


class FullSync(common.LibrarySyncMixin, bg.KillableThread):
    def __init__(self, repair, callback, show_dialog):
        """
        repair=True: force sync EVERY item
        """
        self.successful = True
        # True once this sync added, updated or removed something in the Kodi
        # DB (including playstates and user ratings). Decides whether Kodi's views and widgets
        # need to be reloaded at the end
        self.changed = False
        # {plex_type: set of ratingKeys} whose playstate this sync handled.
        # Lets the pass for every item skip what the watched pass did. After
        # that pass, every item on the PMS is in here: the others are deleted
        self._playstates_seen = {}
        # {plex_type: set of ratingKeys} of the parents (e.g. TV show and
        # season) of the items in _playstates_seen. The PMS might list an
        # item only after the listing of the parents, and adding the item
        # also adds the parents to the Plex DB: these are not deleted either
        self._parents_seen = {}
        self._last_progress = None
        self.repair = repair
        self.callback = callback
        # For progress dialog
        self.show_dialog = show_dialog
        self.show_dialog_userdata = utils.settings('playstate_sync_indicator') == 'true'
        if self.show_dialog:
            self.dialog = xbmcgui.DialogProgressBG()
            self.dialog.create(utils.lang(39714))
        else:
            self.dialog = None
        self.current_time = timing.plex_now()
        self.last_section = sections.Section()
        self.install_sync_done = utils.settings('SyncInstallRunDone') == 'true'
        super(FullSync, self).__init__()

    def mark_changed(self):
        self.changed = True

    def update_progressbar(self, section, title, current):
        if not self.dialog:
            return
        current += 1
        try:
            progress = int(float(current) / float(section.number_of_items) * 100.0)
        except ZeroDivisionError:
            progress = 0
        # Throttle: only talk to the GUI when the displayed percent changes
        if (progress, title) == getattr(self, '_last_progress', None):
            return
        self._last_progress = (progress, title)
        self.dialog.update(progress,
                           '%s (%s)' % (section.name, section.section_type_text),
                           '%s %s/%s'
                           % (title, current, section.number_of_items))
        if app.APP.is_playing_video:
            self.dialog.close()
            self.dialog = None

    @utils.log_time
    def process_new_and_changed_items(self, section_queue, processing_queue):
        LOG.debug('Start working')
        get_metadata_queue = queue.Queue(maxsize=BACKLOG_QUEUE_SIZE)
        scanner_thread = FillMetadataQueue(self.repair,
                                           section_queue,
                                           get_metadata_queue,
                                           processing_queue)
        scanner_thread.start()
        metadata_threads = [
            GetMetadataThread(get_metadata_queue, processing_queue)
            for _ in range(int(utils.settings('syncThreadNumber')))
        ]
        for t in metadata_threads:
            t.start()
        process_thread = ProcessMetadataThread(self.current_time,
                                               processing_queue,
                                               self.update_progressbar)
        process_thread.start()
        LOG.debug('Waiting for scanner thread to finish up')
        scanner_thread.join()
        LOG.debug('Waiting for metadata download threads to finish up')
        for t in metadata_threads:
            t.join()
        LOG.debug('Download metadata threads finished')
        process_thread.join()
        if not process_thread.successful:
            self.successful = False
        if getattr(process_thread, 'changed', True):
            self.changed = True
        LOG.debug('threads finished work. successful: %s', self.successful)

    @utils.log_time
    def processing_loop_playstates(self, section_queue, skip_seen=False):
        while not self.should_cancel():
            section = section_queue.get()
            section_queue.task_done()
            if section is None:
                break
            self.playstate_per_section(section, skip_seen=skip_seen)

    @property
    def _seen_playstates(self):
        # Lazily created so partially constructed instances (tests) work
        seen = self.__dict__.get('_playstates_seen')
        if seen is None:
            seen = self.__dict__['_playstates_seen'] = {}
        return seen

    @property
    def _seen_parents(self):
        # Lazily created so partially constructed instances (tests) work
        return self.__dict__.setdefault('_parents_seen', {})

    def _next_playstate_batch(self, section):
        """
        Downloads the next PLAYSTATE_BATCH_SIZE items of section from the PMS,
        without holding any DB lock. Returns (items, finished)
        """
        batch = []
        try:
            for xml in section.iterator:
                batch.append(xml)
                if len(batch) == PLAYSTATE_BATCH_SIZE:
                    return batch, False
        except RuntimeError:
            LOG.error('Could not entirely process section %s', section)
            self.successful = False
        return batch, True

    def playstate_per_section(self, section, skip_seen=False):
        LOG.debug('Processing %s playstates for library section %s',
                  section.number_of_items, section)
        seen = self._seen_playstates.setdefault(section.plex_type, set())
        parents = [(attribute, self._seen_parents.setdefault(plex_type, set()))
                   for attribute, plex_type
                   in PARENT_KEYS.get(section.plex_type, ())]
        finished = False
        while not finished and not self.should_cancel():
            # Download first: the Plex and Kodi DB locks are only held to
            # write a batch, then committed and released
            batch, finished = self._next_playstate_batch(section)
            if not batch:
                break
            written = self._write_playstates(section, batch, 0, skip_seen,
                                             seen, parents)
            while written < len(batch):
                self.sleep(DB_LOCK_YIELD_SECONDS)
                written = self._write_playstates(section, batch, written,
                                                 skip_seen, seen, parents)
            if not finished:
                self.sleep(DB_LOCK_YIELD_SECONDS)

    def _write_playstates(self, section, batch, start, skip_seen, seen,
                          parents):
        """
        Writes the playstates of the xmls batch[start:] while holding the DB
        locks for at most about DB_LOCK_HOLD_SECONDS. Returns the index of the
        first xml not written yet
        """
        with section.context(self.current_time) as context:
            locked_at = monotonic()
            if section.plex_type == v.PLEX_TYPE_EPISODE:
                # Episodes not sharing their Kodi file need no lookup of
                # the others, see playstate.merged()
                context.shared_file_ids = context.plexdb.shared_file_ids()
            for index in range(start, len(batch)):
                xml = batch[index]
                section.count += 1
                plex_id = int(xml.attrib['ratingKey'])
                if skip_seen and plex_id in seen:
                    # Already handled by the fast "watched" pass in
                    # this same sync
                    pass
                elif not context.update_userdata(xml, section.plex_type):
                    # Somehow did not sync this item yet
                    self.changed = True
                    # The new item might share a Kodi file with another
                    # item of this batch: look the files up from now on
                    context.shared_file_ids = None
                    context.add_update(xml,
                                       section_name=section.name,
                                       section_id=section.section_id)
                elif getattr(context, 'userdata_changed', True):
                    # A playstate or user rating in the Kodi DB changed
                    self.changed = True
                seen.add(plex_id)
                for attribute, parent_ids in parents:
                    parent_id = xml.get(attribute)
                    if parent_id:
                        parent_ids.add(int(parent_id))
                self.update_progressbar(section, '', section.count - 1)
                if monotonic() - locked_at >= DB_LOCK_HOLD_SECONDS:
                    return index + 1
        return len(batch)

    def threaded_get_generators(self, kinds, section_queue, items):
        """
        Getting iterators is costly, so let's do it in a dedicated thread
        """
        LOG.debug('Start threaded_get_generators')
        try:
            for kind in kinds:
                for section in (x for x in app.SYNC.sections
                                if x.section_type == kind[1]):
                    if self.should_cancel():
                        LOG.debug('Need to exit now')
                        return
                    if not section.sync_to_kodi:
                        LOG.info('User chose to not sync section %s', section)
                        continue
                    section = sections.get_sync_section(section,
                                                        plex_type=kind[0])
                    timestamp = section.last_sync - UPDATED_AT_SAFETY \
                        if section.last_sync else None
                    if items == 'all':
                        updated_at = None
                        last_viewed_at = None
                    elif items == 'watched':
                        if not timestamp:
                            # No need to sync playstate updates since section
                            # has not yet been synched
                            continue
                        else:
                            updated_at = None
                            last_viewed_at = timestamp
                    elif items == 'updated':
                        updated_at = timestamp
                        last_viewed_at = None
                    try:
                        section.iterator = PF.get_section_iterator(
                            section.section_id,
                            plex_type=section.plex_type,
                            updated_at=updated_at,
                            last_viewed_at=last_viewed_at)
                    except RuntimeError:
                        self.successful = False
                        LOG.error('Sync at least partially unsuccessful!')
                        LOG.error('Error getting section iterator %s', section)
                    else:
                        section.number_of_items = section.iterator.total
                        if section.number_of_items > 0:
                            section_queue.put(section)
                            LOG.debug('Put section in queue with %s items: %s',
                                      section.number_of_items, section)
        except Exception:
            self.successful = False
            utils.ERROR(notify=True)
        finally:
            # Sentinel for the section queue
            section_queue.put(None)
            LOG.debug('Exiting threaded_get_generators')

    def full_library_sync(self):
        """
        Returns True only if every step ran to its end
        """
        section_queue = queue.Queue()
        processing_queue = bg.ProcessingQueue(maxsize=XML_QUEUE_SIZE)
        kinds = [
            (v.PLEX_TYPE_MOVIE, v.PLEX_TYPE_MOVIE),
            (v.PLEX_TYPE_SHOW, v.PLEX_TYPE_SHOW),
            (v.PLEX_TYPE_SEASON, v.PLEX_TYPE_SHOW),
            (v.PLEX_TYPE_EPISODE, v.PLEX_TYPE_SHOW)
        ]
        if app.SYNC.enable_music:
            kinds.extend([
                (v.PLEX_TYPE_ARTIST, v.PLEX_TYPE_ARTIST),
                (v.PLEX_TYPE_ALBUM, v.PLEX_TYPE_ARTIST),
            ])

        # Episodes sharing a Kodi file: get their current Plex playstates
        # before DB locks are taken. The later passes reuse them
        playstate.prefetch_all_shared(max_age=0)

        # ADD NEW ITEMS
        # We need to enforce syncing e.g. show before season before episode
        bg.FunctionAsTask(self.threaded_get_generators,
                          None,
                          kinds,
                          section_queue,
                          items='all' if self.repair else 'updated').start()
        # Do the heavy lifting
        self.process_new_and_changed_items(section_queue, processing_queue)
        if self.should_cancel() or not self.successful:
            return

        # In order to not delete all your songs again for playstate synch
        if app.SYNC.enable_music:
            kinds.extend([
                (v.PLEX_TYPE_SONG, v.PLEX_TYPE_ARTIST),
            ])

        # Update playstate progress since last sync - especially useful for
        # users of very large libraries since this step is very fast
        # These playstates will be synched twice
        LOG.debug('Start synching playstate for last watched items')
        playstate.prefetch_all_shared()
        bg.FunctionAsTask(self.threaded_get_generators,
                          None,
                          kinds,
                          section_queue,
                          items='watched').start()
        self.processing_loop_playstates(section_queue)
        if self.should_cancel() or not self.successful:
            return

        # Sync Plex playlists to Kodi and vice-versa
        if common.PLAYLIST_SYNC_ENABLED:
            LOG.debug('Start playlist sync')
            if self.dialog and app.APP.is_playing_video:
                self.dialog.close()
                self.dialog = None
            if self.show_dialog and not app.APP.is_playing_video:
                if self.dialog:
                    self.dialog.close()
                self.dialog = xbmcgui.DialogProgressBG()
                # "Synching playlists"
                self.dialog.create(utils.lang(39715))
            before = playlist_snapshot()
            if not playlists.full_sync() or self.should_cancel():
                return
            if before is None or playlist_snapshot() != before:
                # Plex playlists were written to Kodi
                self.changed = True

        # SYNC PLAYSTATE of ALL items (otherwise we won't pick up on items that
        # were set to unwatched or changed user ratings). Also mark all items on
        # the PMS to be able to delete the ones still in Kodi
        LOG.debug('Start synching playstate and userdata for every item')
        playstate.prefetch_all_shared()
        # Make sure we're not showing an item's title in the sync dialog
        if not self.show_dialog_userdata and self.dialog:
            # Close the progress indicator dialog
            self.dialog.close()
            self.dialog = None
        bg.FunctionAsTask(self.threaded_get_generators,
                          None,
                          kinds,
                          section_queue,
                          items='all').start()
        self.processing_loop_playstates(section_queue, skip_seen=True)
        if self.should_cancel() or not self.successful:
            return

        # Delete movies that are not on Plex anymore
        LOG.debug('Looking for items to delete')
        if self.show_dialog and not self.dialog and not app.APP.is_playing_video:
            self.dialog = xbmcgui.DialogProgressBG()
            self.dialog.create(utils.lang(30052))
        kinds = [
            (v.PLEX_TYPE_MOVIE, itemtypes.Movie),
            (v.PLEX_TYPE_SHOW, itemtypes.Show),
            (v.PLEX_TYPE_SEASON, itemtypes.Season),
            (v.PLEX_TYPE_EPISODE, itemtypes.Episode)
        ]
        if app.SYNC.enable_music:
            kinds.extend([
                (v.PLEX_TYPE_ARTIST, itemtypes.Artist),
                (v.PLEX_TYPE_ALBUM, itemtypes.Album),
                (v.PLEX_TYPE_SONG, itemtypes.Song)
            ])
        for plex_type, context in kinds:
            # Every item on the PMS was seen by the pass for every item
            seen = (self._seen_playstates.get(plex_type, set()) |
                    self._seen_parents.get(plex_type, set()))
            deleted = 0
            self.update_deletion_progress(plex_type, deleted)
            stale = None
            while stale is None or stale:
                with context(self.current_time) as ctx:
                    locked_at = monotonic()
                    if stale is None:
                        stale = [plex_id for plex_id
                                 in ctx.plexdb.plex_ids(plex_type)
                                 if plex_id not in seen]
                    batch = stale[:DELETION_BATCH_SIZE]
                    del stale[:DELETION_BATCH_SIZE]
                    for index, plex_id in enumerate(batch):
                        if self.should_cancel():
                            return
                        if not ctx.plexdb.is_recorded(plex_id, plex_type):
                            # Removed meanwhile, e.g. with its TV show
                            continue
                        self.changed = True
                        ctx.remove(plex_id, plex_type)
                        deleted += 1
                        self.update_deletion_progress(plex_type, deleted)
                        if monotonic() - locked_at >= DB_LOCK_HOLD_SECONDS:
                            # Commit and let other writers in first
                            stale[:0] = batch[index + 1:]
                            break
                if stale:
                    self.sleep(DB_LOCK_YIELD_SECONDS)
        LOG.debug('Done looking for items to delete')
        return True

    def update_deletion_progress(self, plex_type, deleted):
        if not self.dialog:
            return
        if app.APP.is_playing_video:
            self.dialog.close()
            self.dialog = None
            return
        now = monotonic()
        if deleted and now - getattr(self, '_last_deletion_progress', 0) < 1:
            return
        self._last_deletion_progress = now
        self.dialog.update(0, utils.lang(30052), '%s: %s' % (plex_type, deleted))

    def needs_library_refresh(self, finished):
        """
        Kodi reloads all views and widgets on update_kodi_library(). Skip that
        only if this sync ran to its end and changed nothing in the Kodi DB
        """
        return (self.changed or not finished or not self.successful or
                self.should_cancel())

    @utils.log_time
    def _run(self):
        finished = False
        try:
            # Get latest Plex libraries and build playlist and video node files
            if self.should_cancel() or not sections.sync_from_pms(
                    self, on_change=self.mark_changed):
                return
            finished = self.full_library_sync() is True
        finally:
            if self.needs_library_refresh(finished):
                common.update_kodi_library(video=True,
                                           music=app.SYNC.enable_music)
            else:
                LOG.info('Full sync changed nothing in the Kodi DB, not '
                         'reloading the Kodi library views and widgets')
            if self.dialog:
                self.dialog.close()
            if not self.successful and not self.should_cancel():
                # "ERROR in library sync"
                utils.dialog('notification',
                             heading='{plex}',
                             message=utils.lang(39410),
                             icon='{error}')
            self.callback(self.successful)


def playlist_snapshot():
    """
    Returns a set of (path, size, mtime) of all files in Kodi's playlist
    folder, or None if that could not be read
    """
    snapshot = set()
    try:
        for root, _, files in os.walk(v.PLAYLIST_PATH):
            for filename in files:
                path = os.path.join(root, filename)
                stat = os.stat(path)
                snapshot.add((path, stat.st_size, stat.st_mtime_ns))
    except (OSError, TypeError, ValueError):
        return None
    return snapshot


def start(show_dialog, repair=False, callback=None):
    # Call run() and NOT start in order to not spawn another thread
    FullSync(repair, callback, show_dialog).run()
