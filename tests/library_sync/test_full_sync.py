import unittest
import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import patch

from . import fakes, isolate_modules, load_library_sync_module


def videos(titles):
    for number, title in enumerate(titles):
        yield ET.Element('Video', title=title, ratingKey=str(number))


def failing_videos():
    yield from videos('ab')
    raise RuntimeError('Could not download everything')


class FullSyncPlaystateLockTests(unittest.TestCase):
    def setUp(self):
        isolate_modules(self)
        self.module = load_library_sync_module('full_sync', {
            'xbmcgui': {},
            'resources.lib.library_sync.get_metadata': {
                'GetMetadataThread': object},
            'resources.lib.library_sync.fill_metadata_queue': {
                'FillMetadataQueue': object},
            'resources.lib.library_sync.process_metadata': {
                'ProcessMetadataThread': object},
            'resources.lib.library_sync.common': {
                'LibrarySyncMixin': fakes.LibrarySyncMixin,
                'PLAYLIST_SYNC_ENABLED': False},
            'resources.lib.library_sync.sections': {
                'Section': fakes.empty_section},
            'resources.lib.utils': {'log_time': lambda func: func},
            'resources.lib.timing': {},
            'resources.lib.backgroundthread': {
                'KillableThread': fakes.KillableThread},
            'resources.lib.variables': {
                'PLEX_TYPE_SHOW': 'show',
                'PLEX_TYPE_SEASON': 'season',
                'PLEX_TYPE_EPISODE': 'episode',
                'PLEX_TYPE_ARTIST': 'artist',
                'PLEX_TYPE_ALBUM': 'album',
                'PLEX_TYPE_SONG': 'song'},
            'resources.lib.app': {'SYNC': SimpleNamespace()},
            'resources.lib.plex_functions': {},
            'resources.lib.itemtypes': {},
            'resources.lib.playstate': {},
        })
        self.module.PLAYSTATE_BATCH_SIZE = 2
        self.sync = self.module.FullSync.__new__(self.module.FullSync)
        fakes.KillableThread.__init__(self.sync)
        self.sync.current_time = 0
        self.sync.successful = True
        self.sync.update_progressbar = lambda *args: None
        self.section = fakes.FakeSection()
        self.section.number_of_items = 5

    def test_playstate_sync_releases_db_locks_between_batches(self):
        self.section.iterator = videos('abcde')
        self.sync.playstate_per_section(self.section)

        self.assertEqual(self.section.events, [
            'enter', 'a', 'b', 'exit',
            'enter', 'c', 'd', 'exit',
            'enter', 'e', 'exit',
        ])
        self.assertEqual(self.section.count, 5)
        self.assertEqual(len(self.sync.sleeps), 2)
        self.assertTrue(self.sync.successful)

    def test_failed_playstate_download_releases_db_locks(self):
        self.section.iterator = failing_videos()
        self.sync.playstate_per_section(self.section)

        # No DB lock is taken while waiting for the PMS
        self.assertEqual(self.section.events, [
            'enter', 'a', 'b', 'exit',
        ])
        self.assertFalse(self.section.locked)
        self.assertFalse(self.sync.successful)



    def test_playstate_sync_releases_db_locks_within_the_time_budget(self):
        # Each playstate takes 0.1 s to write on a slow box. A writer waiting
        # for the DB locks must get them within about DB_LOCK_HOLD_SECONDS,
        # not after a whole download batch
        self.module.PLAYSTATE_BATCH_SIZE = 5000
        clock = [0.0]

        def monotonic():
            clock[0] += 0.1
            return clock[0]
        self.section.iterator = videos('abcde')
        with patch.object(self.module, 'monotonic', monotonic):
            self.sync.playstate_per_section(self.section)

        self.assertEqual(self.section.events, [
            'enter', 'a', 'b', 'c', 'exit',
            'enter', 'd', 'e', 'exit',
        ])
        self.assertEqual(self.section.count, 5)
        self.assertEqual(len(self.sync.sleeps), 1)
        self.assertFalse(self.section.locked)


class FakeSyncSection(object):
    """A library section as threaded_get_generators() sees it"""
    def __init__(self, section_type):
        self.section_type = section_type
        self.sync_to_kodi = True
        self.section_id = 1
        self.name = 'Movies'
        self.last_sync = 1000
        self.count = 0
        self.number_of_items = 0
        self.iterator = None
        self.plex_type = None


class FakeIterator(object):
    def __init__(self, xmls):
        self.xmls = list(xmls)
        self.total = len(self.xmls)

    def __iter__(self):
        return iter(self.xmls)


class FullSyncLibraryRefreshTests(unittest.TestCase):
    """
    Runs FullSync._run() with all PMS, thread and DB access faked and counts
    how often Kodi is asked to reload its library views and widgets
    """
    def setUp(self):
        isolate_modules(self)
        self.refreshes = []
        self.events = []
        # What the fake PMS / Kodi DB report for this test
        self.items_processed = False
        self.process_successful = True
        self.playstate_xmls = []
        # {(pass, plex_type): xmls} to report instead of playstate_xmls
        self.section_xmls = {}
        self.playstate_changed = False
        self.unsynced_playstate_items = False
        self.playstate_error = None
        self.iterator_error_pass = None
        # plex_ids in the Plex DB that the PMS did not report
        self.stale_plex_ids = {}
        self.removed = []
        self.deletion_events = []
        self.cancel_after_processing = False
        self.cancelled = False
        test = self

        class ProcessMetadataThread(object):
            def __init__(self, *args):
                self.successful = test.process_successful
                self.changed = test.items_processed

            def start(self):
                pass

            def join(self):
                test.cancelled = test.cancel_after_processing

        class Worker(object):
            def __init__(self, *args):
                pass

            def start(self):
                pass

            def join(self):
                pass

        class FillMetadataQueue(Worker):
            def __init__(self, repair, section_queue, *args):
                self.section_queue = section_queue

            def join(self):
                # Takes the sections of the pass for new and changed items
                while self.section_queue.get() is not None:
                    pass

        class FunctionAsTask(object):
            def __init__(self, function, callback, *args, **kwargs):
                self.run = lambda: function(*args, **kwargs)

            def start(self):
                # Fill the section queue right away instead of in a thread
                self.run()

        class PlaystateContext(object):
            def __init__(self, current_time):
                self.userdata_changed = False
                self.plexdb = SimpleNamespace(shared_file_ids=lambda: set())

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def update_userdata(self, xml, plex_type):
                if test.playstate_error:
                    raise test.playstate_error
                if test.unsynced_playstate_items:
                    return False
                if test.playstate_changed:
                    self.userdata_changed = True
                return True

            def add_update(self, xml, **kwargs):
                pass

        def get_sync_section(section, plex_type):
            section.plex_type = plex_type
            section.context = PlaystateContext
            return section

        def get_section_iterator(section_id, plex_type, updated_at,
                                 last_viewed_at):
            phase = ('updated' if updated_at is not None else
                     'watched' if last_viewed_at is not None else 'all')
            if test.iterator_error_pass == phase:
                raise RuntimeError('First PMS page failed')
            # New and changed items are reported via ProcessMetadataThread
            if last_viewed_at is None and updated_at is not None:
                return FakeIterator([])
            return FakeIterator(test.section_xmls.get(
                (phase, plex_type), test.playstate_xmls))

        def deletion_context(plex_type):
            class Context(object):
                def __init__(self, current_time):
                    self.plexdb = SimpleNamespace(
                        plex_ids=lambda plex_type: list(
                            test.stale_plex_ids.pop(plex_type, [])),
                        is_recorded=lambda plex_id, plex_type: True)

                def __enter__(self):
                    test.deletion_events.append('enter')
                    return self

                def __exit__(self, exc_type, exc_value, traceback):
                    test.deletion_events.append('exit')
                    return False

                def remove(self, plex_id, plex_type):
                    test.removed.append((plex_id, plex_type))
                    test.deletion_events.append(plex_id)
            return Context

        self.app = SimpleNamespace(
            SYNC=SimpleNamespace(enable_music=False,
                                 sections=[FakeSyncSection('movie'),
                                           FakeSyncSection('show')]),
            APP=SimpleNamespace(is_playing_video=False))
        self.module = load_library_sync_module('full_sync', {
            'xbmcgui': {},
            'resources.lib.library_sync.get_metadata': {
                'GetMetadataThread': Worker},
            'resources.lib.library_sync.fill_metadata_queue': {
                'FillMetadataQueue': FillMetadataQueue},
            'resources.lib.library_sync.process_metadata': {
                'ProcessMetadataThread': ProcessMetadataThread},
            'resources.lib.library_sync.common': {
                'LibrarySyncMixin': fakes.LibrarySyncMixin,
                'PLAYLIST_SYNC_ENABLED': False,
                'update_kodi_library': (
                    lambda **kwargs: test.refreshes.append(kwargs))},
            'resources.lib.library_sync.sections': {
                'Section': fakes.empty_section,
                'sync_from_pms': lambda parent_self, **kwargs: True,
                'get_sync_section': get_sync_section},
            'resources.lib.utils': {
                'log_time': lambda func: func,
                'settings': lambda key: '1' if key == 'syncThreadNumber'
                else 'false',
                'ERROR': lambda **kwargs: None,
                'dialog': lambda *args, **kwargs: None,
                'lang': lambda string_id: str(string_id)},
            'resources.lib.timing': {'plex_now': lambda: 2000},
            'resources.lib.backgroundthread': {
                'KillableThread': fakes.KillableThread,
                'FunctionAsTask': FunctionAsTask,
                'ProcessingQueue': lambda maxsize: None},
            'resources.lib.variables': {
                'PLEX_TYPE_MOVIE': 'movie',
                'PLEX_TYPE_SHOW': 'show',
                'PLEX_TYPE_SEASON': 'season',
                'PLEX_TYPE_EPISODE': 'episode',
                'PLEX_TYPE_ARTIST': 'artist',
                'PLEX_TYPE_ALBUM': 'album',
                'PLEX_TYPE_SONG': 'song',
                'DB_PLEX_PATH': 'plex.db'},
            'resources.lib.app': {'SYNC': self.app.SYNC,
                                  'APP': self.app.APP},
            'resources.lib.plex_functions': {
                'get_section_iterator': get_section_iterator},
            'resources.lib.itemtypes': {
                name: deletion_context(plex_type) for name, plex_type in (
                    ('Movie', 'movie'), ('Show', 'show'),
                    ('Season', 'season'), ('Episode', 'episode'),
                    ('Artist', 'artist'), ('Album', 'album'),
                    ('Song', 'song'))},
            'resources.lib.playstate': {
                'prefetch_all_shared': lambda max_age=None: test.events.append(
                    ('prefetch', max_age))},
        })
        self.results = []
        self.sync = self.module.FullSync(repair=False,
                                         callback=self.results.append,
                                         show_dialog=False)
        self.sync.should_cancel = lambda: test.cancelled

    def run_sync(self):
        self.sync._run()
        return self.refreshes

    def test_iterator_creation_failure_prevents_deletion_in_every_pass(self):
        for phase in ('updated', 'watched', 'all'):
            with self.subTest(phase=phase):
                self.iterator_error_pass = phase
                self.sync.successful = True
                self.stale_plex_ids = {'movie': [7], 'episode': [8]}
                self.results.clear()
                self.run_sync()
                self.assertFalse(self.sync.successful)
                self.assertEqual(self.results, [False])
                self.assertEqual(self.removed, [])

    def test_unexpected_iterator_creation_error_prevents_deletion(self):
        self.stale_plex_ids = {'movie': [7]}
        with patch.object(self.module.PF, 'get_section_iterator',
                          side_effect=ValueError('Malformed PMS page')):
            self.run_sync()
        self.assertEqual(self.removed, [])
        self.assertEqual(self.results, [False])

    def test_deletion_reports_phase_and_count_between_batches(self):
        updates = []
        self.sync.show_dialog_userdata = True
        self.sync.dialog = SimpleNamespace(
            update=lambda *args: updates.append(args), close=lambda: None)
        self.stale_plex_ids = {'movie': [7, 8]}
        with patch.object(self.module, 'monotonic', create=True,
                          side_effect=range(100)):
            self.run_sync()
        deletion_updates = [args for args in updates if args[1] == '30052']
        self.assertTrue(deletion_updates)
        self.assertTrue(any('2' in args[2] for args in deletion_updates))
        self.assertEqual(self.removed, [(7, 'movie'), (8, 'movie')])

    def test_deletions_release_the_db_locks_within_the_time_budget(self):
        # Each deletion takes 0.1 s on a slow box: not 250 of them at once
        self.stale_plex_ids = {'movie': [1, 2, 3, 4, 5]}
        clock = [0.0]

        def monotonic():
            clock[0] += 0.1
            return clock[0]
        with patch.object(self.module, 'monotonic', monotonic):
            self.run_sync()

        movie_events = self.deletion_events[:self.deletion_events.index(5) + 2]
        self.assertEqual(movie_events, [
            'enter', 1, 2, 3, 'exit', 'enter', 4, 5, 'exit'])
        self.assertEqual(self.removed, [(plex_id, 'movie')
                                        for plex_id in (1, 2, 3, 4, 5)])

    def test_playlist_phase_does_not_open_dialog_over_video(self):
        self.module.common.PLAYLIST_SYNC_ENABLED = True
        self.module.playlists = SimpleNamespace(full_sync=lambda: True)
        self.module.playlist_snapshot = lambda: {}
        self.app.APP.is_playing_video = True
        self.sync.show_dialog = True
        with patch.object(self.module.xbmcgui, 'DialogProgressBG', create=True,
                          side_effect=AssertionError('Dialog over video')):
            self.run_sync()
        self.assertEqual(self.results, [True])

    def test_shared_episode_playstates_are_fetched_before_each_playstate_pass(self):
        # Before the DB locks are taken: before adding items, before the
        # playstate pass for recently watched items and before the pass for
        # every item
        # Only the first one forces fresh playstates, the others reuse them
        self.run_sync()
        self.assertEqual(self.events, [('prefetch', 0), ('prefetch', None),
                                       ('prefetch', None)])

    def test_sync_without_changes_does_not_reload_the_library(self):
        # Every item's playstate is checked, none differs from Kodi's
        self.playstate_xmls = list(videos('abc'))

        self.assertEqual(self.run_sync(), [])
        self.assertEqual(self.results, [True])

    def test_changed_item_reloads_the_library_once_at_the_end(self):
        self.items_processed = True
        self.playstate_xmls = list(videos('abc'))

        self.assertEqual(self.run_sync(), [{'video': True, 'music': False}])
        self.assertEqual(self.results, [True])

    def test_deleted_item_alone_reloads_the_library(self):
        self.stale_plex_ids = {'episode': [7]}

        self.assertEqual(self.run_sync(), [{'video': True, 'music': False}])
        self.assertEqual(self.removed, [(7, 'episode')])

    def test_changed_playstate_alone_reloads_the_library(self):
        self.playstate_xmls = list(videos('abc'))
        self.playstate_changed = True

        self.assertEqual(self.run_sync(), [{'video': True, 'music': False}])

    def test_playstate_of_unsynced_item_reloads_the_library(self):
        self.playstate_xmls = list(videos('a'))
        self.unsynced_playstate_items = True

        self.assertEqual(self.run_sync(), [{'video': True, 'music': False}])

    def test_exception_mid_sync_reloads_the_library_once(self):
        self.playstate_xmls = list(videos('abc'))
        self.playstate_error = ValueError('Unexpected PMS answer')

        with self.assertRaises(ValueError):
            self.run_sync()
        self.assertEqual(self.refreshes, [{'video': True, 'music': False}])

    def test_failed_item_processing_reloads_the_library_once(self):
        self.process_successful = False

        self.assertEqual(self.run_sync(), [{'video': True, 'music': False}])
        self.assertEqual(self.results, [False])

    def test_sync_cancelled_mid_way_reloads_the_library_once(self):
        # Kodi might have been told to shut down while items were written
        self.cancel_after_processing = True

        self.assertEqual(self.run_sync(), [{'video': True, 'music': False}])

    def test_parents_added_with_a_new_item_in_the_last_pass_are_kept(self):
        # The PMS lists a new episode (song) only after the listings of the
        # TV shows and seasons (artists and albums). Adding the item also
        # adds the parents to the Plex DB
        self.app.SYNC.enable_music = True
        self.app.SYNC.sections.append(FakeSyncSection('artist'))
        self.unsynced_playstate_items = True
        self.section_xmls = {
            ('all', 'episode'): [ET.Element(
                'Video', ratingKey='30', parentRatingKey='20',
                grandparentRatingKey='10')],
            ('all', 'song'): [ET.Element(
                'Track', ratingKey='60', parentRatingKey='50',
                grandparentRatingKey='40')],
        }
        self.stale_plex_ids = {'show': [10, 11], 'season': [20, 21],
                               'artist': [40, 41], 'album': [50, 51]}

        self.run_sync()
        # Only the items no longer on the PMS are deleted
        self.assertEqual(sorted(self.removed), [
            (11, 'show'), (21, 'season'), (41, 'artist'), (51, 'album')])
        self.assertEqual(self.results, [True])

    def test_music_library_is_reloaded_only_with_music_sync(self):
        self.app.SYNC.enable_music = True
        self.items_processed = True

        self.assertEqual(self.run_sync(), [{'video': True, 'music': True}])


if __name__ == '__main__':
    unittest.main()
