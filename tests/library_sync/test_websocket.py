import unittest
from contextlib import contextmanager
from types import SimpleNamespace

from . import isolate_modules, load_library_sync_module


ITEMS = {
    100: {'plex_type': 'movie', 'kodi_id': 1, 'kodi_type': 'movie',
          'kodi_fileid': 11},
    200: {'plex_type': 'movie', 'kodi_id': 2, 'kodi_type': 'movie',
          'kodi_fileid': 22},
    300: {'plex_type': 'episode', 'kodi_id': 3, 'kodi_type': 'episode',
          'kodi_fileid': 33, 'kodi_fileid_2': 34},
}
DURATIONS = {100: 1000, 200: 4000, 300: 2000}


class FakePlexDB(object):
    def __init__(self, lock=True):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def item_by_id(self, plex_id, plex_type=None):
        item = ITEMS.get(plex_id)
        return dict(item) if item else None


class ItemRollbackError(RuntimeError):
    pass


class FakeAPI(object):
    def __init__(self, xml):
        self.plex_id = xml

    def runtime(self):
        return DURATIONS[self.plex_id]

    def viewcount(self):
        return 0


class WebsocketPlaystateSessionTests(unittest.TestCase):
    def setUp(self):
        isolate_modules(self)
        self.writes = []
        self.metadata_requests = []
        self.settings = {'plex_serverowned': 'false'}
        self.pms_sessions = {}
        writes = self.writes
        events = self.events = []
        self.write_succeeds = True
        test = self

        class FakeItemtype(object):
            def __init__(self, last_sync):
                pass

            def __enter__(self):
                events.append('lock')
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                events.append('unlock')
                return False

            def update_playstate(self, mark_played, view_count, resume,
                                 duration, kodi_fileid, kodi_fileid_2,
                                 lastplayed, plex_id):
                writes.append((kodi_fileid, resume, duration, mark_played))
                return test.write_succeeds

        def playstate_metadata(plex_ids):
            self.metadata_requests.extend(plex_ids)
            return list(plex_ids)

        def get_metadata(plex_id):
            # Extras, reviews and markers: a playing session needs none
            test.fail('Full metadata requested for item %s' % plex_id)

        def cast(func, value):
            return None if value is None else func(value)

        self.app = SimpleNamespace(
            PLAYSTATE=SimpleNamespace(player_states={
                0: {'plex_id': None}, 1: {'plex_id': None},
                2: {'plex_id': None}}),
            ACCOUNT=SimpleNamespace(plex_token='token', plex_user_id='7',
                                    plex_username='me'),
            SYNC=SimpleNamespace(sections=[]))
        self.websocket = load_library_sync_module('websocket', {
            'resources.lib.library_sync.common': {
                'update_kodi_library': lambda **kwargs: None,
                'PLAYLIST_SYNC_ENABLED': False},
            'resources.lib.library_sync.additional_metadata': {
                'ProcessMetadataTask': object},
            'resources.lib.plex_api': {'API': FakeAPI},
            'resources.lib.plex_db': {'PlexDB': FakePlexDB},
            'resources.lib.kodi_db': {},
            'resources.lib.backgroundthread': {},
            'resources.lib.plex_functions': {
                'GetPlexMetadata': get_metadata,
                'playstate_metadata': playstate_metadata,
                'GetPMSStatus': lambda token: dict(self.pms_sessions)},
            'resources.lib.itemtypes': {
                'ITEMTYPE_FROM_KODITYPE': {'movie': FakeItemtype,
                                           'episode': FakeItemtype},
                'ItemRollbackError': ItemRollbackError},
            'resources.lib.artwork': {},
            'resources.lib.utils': {
                'settings': lambda key: self.settings.get(key, ''),
                'cached_setting': lambda key: self.settings.get(key, ''),
                'cast': cast},
            'resources.lib.timing': {'unix_timestamp': lambda: 0},
            'resources.lib.playstate': {
                'prefetch': lambda *args: events.append(('prefetch', args))},
            'resources.lib.variables': {
                'PLEX_TYPE_EPISODE': 'episode',
                'KODI_TYPE_EPISODE': 'episode',
                'IGNORE_SECONDS_AT_START': 60,
                'MARK_PLAYED_AT': 0.9},
            'resources.lib.app': {
                'PLAYSTATE': self.app.PLAYSTATE,
                'ACCOUNT': self.app.ACCOUNT,
                'SYNC': self.app.SYNC},
        })

    def play(self, session_key, plex_id, offset_ms, state='playing'):
        self.websocket.process_playing([{
            'state': state,
            'sessionKey': session_key,
            'ratingKey': str(plex_id),
            'viewOffset': offset_ms,
        }])

    def test_reused_session_key_never_writes_old_items_playstate(self):
        self.play('1', 100, 300000)
        # PMS restarted and handed out session key 1 again for another item
        self.play('1', 200, 600000)

        self.assertEqual(self.writes, [
            (11, 300.0, 1000, False),
            (22, 600.0, 4000, False),
        ])
        self.assertEqual(list(self.websocket.PLAYSTATE_SESSIONS),
                         [('1', 200)])

    def test_updates_for_the_same_session_reuse_cached_metadata(self):
        self.play('1', 100, 300000)
        self.play('1', 100, 400000, state='paused')

        self.assertEqual(self.metadata_requests, [100])
        self.assertEqual([write[1] for write in self.writes], [300.0, 400.0])

    def test_repeated_playstate_of_a_paused_session_is_written_once(self):
        self.play('1', 100, 300000)
        self.play('1', 100, 400000, state='paused')
        self.play('1', 100, 400000, state='paused')
        self.play('1', 100, 400000, state='paused')
        self.play('1', 100, 500000)

        self.assertEqual([write[1] for write in self.writes],
                         [300.0, 400.0, 500.0])

    def test_unwritten_playstate_of_a_paused_session_is_retried(self):
        # The sibling episode of the Kodi file could not be fetched, so
        # nothing was written: the next repeated message must try again
        self.play('1', 100, 300000)
        self.write_succeeds = False
        self.play('1', 100, 400000, state='paused')
        self.play('1', 100, 400000, state='paused')
        self.write_succeeds = True
        self.play('1', 100, 400000, state='paused')
        self.play('1', 100, 400000, state='paused')

        self.assertEqual([write[1] for write in self.writes],
                         [300.0, 400.0, 400.0, 400.0])

    def test_episode_playstates_of_its_file_are_fetched_before_the_db_locks(self):
        self.play('1', 300, 300000)

        self.assertEqual(self.events, [
            ('prefetch', (300, 'episode', (33, 34))), 'lock', 'unlock'])

    def test_movie_playstate_needs_no_prefetch(self):
        self.play('1', 100, 300000)

        self.assertEqual(self.events, ['lock', 'unlock'])

    def test_stopped_drops_session_without_writing(self):
        self.play('1', 100, 300000)
        self.play('1', 100, 900000, state='stopped')

        self.assertEqual(self.websocket.PLAYSTATE_SESSIONS, {})
        # The last playing/paused update already carried the final playstate
        self.assertEqual(self.writes, [(11, 300.0, 1000, False)])

    def test_stopped_for_other_item_keeps_session(self):
        self.play('1', 100, 300000)
        self.play('1', 200, 0, state='stopped')

        self.assertEqual(list(self.websocket.PLAYSTATE_SESSIONS),
                         [('1', 100)])

    def test_session_map_is_bounded_and_evicts_least_recently_updated(self):
        limit = self.websocket.MAX_PLAYSTATE_SESSIONS
        self.play('active', 100, 300000)
        for key in range(limit + 10):
            self.play(str(key), 200, 600000)
            # A session that keeps reporting progress must stay cached
            self.play('active', 100, 300000 + key * 1000)

        sessions = self.websocket.PLAYSTATE_SESSIONS
        self.assertEqual(len(sessions), limit)
        self.assertIn(('active', 100), sessions)
        self.assertNotIn(('0', 200), sessions)
        self.assertIn((str(limit + 9), 200), sessions)
        self.assertEqual(self.metadata_requests.count(100), 1)

    def test_owned_server_session_of_other_user_is_skipped(self):
        self.settings['plex_serverowned'] = 'true'
        self.pms_sessions = {
            '1': {'userId': '8', 'username': 'other', 'ratingKey': '100'},
            '2': {'userId': '7', 'username': 'me', 'ratingKey': '200'},
        }
        self.play('1', 100, 300000)
        self.play('2', 200, 600000)

        self.assertEqual(self.writes, [(22, 600.0, 4000, False)])


    def test_session_of_an_item_unknown_to_the_pms_is_skipped(self):
        self.websocket.PF.playstate_metadata = lambda plex_ids: []
        self.play('1', 100, 300000)

        self.assertEqual(self.writes, [])


class WebsocketItemMessageTests(unittest.TestCase):
    """New, changed and deleted PMS items of the websocket"""
    def setUp(self):
        WebsocketPlaystateSessionTests.setUp(self)
        events = self.events
        self.app.SYNC.backgroundsync_saftymargin = 0
        websocket = self.websocket
        # Plex ids whose add_update() always raises (e.g. bad metadata)
        self.broken = broken = set()

        class FakeItemtype(object):
            """Writes become events once the DB context commits"""
            def __init__(self, last_sync):
                self.pending = []
                self.plexdb = SimpleNamespace(
                    item_by_id=lambda plex_id, plex_type: {
                        'kodi_id': plex_id, 'kodi_type': plex_type})
                self.kodidb = SimpleNamespace(
                    art_urls=lambda kodi_id, kodi_type: iter(
                        ['art/%s' % kodi_id]))

            def __enter__(self):
                events.append('lock')
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                if exc_type is None:
                    events.extend(self.pending)
                events.append('unlock')
                return False

            @contextmanager
            def item_savepoint(self):
                written = len(self.pending)
                try:
                    yield
                except BaseException:
                    del self.pending[written:]
                    raise

            def add_update(self, xml, section_name=None, section_id=None):
                self.pending.append(('write', xml.get('ratingKey')))
                if int(xml.get('ratingKey')) in broken:
                    raise ValueError('Bad metadata')

            def remove(self, plex_id, plex_type=None):
                self.pending.append(('remove', plex_id))

        class FakeTask(object):
            def setup(self, *args, **kwargs):
                pass

        websocket.itemtypes.ITEMTYPE_FROM_PLEXTYPE = {
            'movie': FakeItemtype, 'episode': FakeItemtype}
        websocket.PF.GetPlexMetadata = lambda plex_id: FakeXML(plex_id)
        websocket.ProcessMetadataTask = FakeTask
        websocket.backgroundthread.BGThreader = SimpleNamespace(
            addTask=lambda task: None)
        websocket.artwork.cache_url = lambda url: events.append(('art', url))
        websocket.v.PLEX_VIDEOTYPES = ('movie', 'episode')
        websocket.v.PLEX_AUDIOTYPES = ('song', )
        websocket.CACHING_ENABLED = False

    def queue(self, plex_id, state=5):
        self.websocket.WEBSOCKET_MESSAGES[plex_id] = {
            'state': state, 'plex_type': ITEM_TYPES[plex_id],
            'plex_id': plex_id, 'timestamp': 0, 'attempt': 0}

    def test_items_of_one_type_share_one_db_context(self):
        for plex_id in (100, 300, 200, 201):
            self.queue(plex_id)
        self.websocket.process_websocket_messages()

        # One acquisition of the DB locks and one commit per Plex type
        self.assertEqual(self.events, [
            'lock', ('write', '100'), ('write', '200'), ('write', '201'),
            'unlock',
            'lock', ('write', '300'), 'unlock',
        ])
        self.assertEqual(self.websocket.WEBSOCKET_MESSAGES, {})

    def test_deletions_of_one_type_share_one_db_context(self):
        for plex_id in (100, 200, 300):
            self.queue(plex_id, state=9)
        self.websocket.process_websocket_messages()

        self.assertEqual(self.events, [
            'lock', ('remove', 100), ('remove', 200), 'unlock',
            'lock', ('remove', 300), 'unlock',
        ])
        self.assertEqual(self.websocket.WEBSOCKET_MESSAGES, {})

    def test_artwork_is_cached_without_the_db_locks(self):
        self.websocket.CACHING_ENABLED = True
        for plex_id in (100, 200):
            self.queue(plex_id)
        self.websocket.process_websocket_messages()

        self.assertEqual(self.events, [
            'lock', ('write', '100'), ('write', '200'), 'unlock',
            ('art', 'art/100'), ('art', 'art/200'),
        ])

    def test_db_locks_are_released_within_the_time_budget(self):
        clock = [0.0]

        def monotonic():
            clock[0] += 0.1
            return clock[0]
        self.websocket.monotonic = monotonic
        for plex_id in (100, 200, 201, 202, 203):
            self.queue(plex_id)
        self.websocket.process_websocket_messages()

        self.assertEqual(self.events, [
            'lock', ('write', '100'), ('write', '200'), ('write', '201'),
            'unlock',
            'lock', ('write', '202'), ('write', '203'), 'unlock',
        ])

    def test_failing_item_does_not_hold_back_the_others(self):
        self.websocket.CACHING_ENABLED = True
        self.broken.add(200)
        for plex_id in (100, 200, 201):
            self.queue(plex_id)
        with self.assertLogs('PLEX.sync.websocket', level='ERROR'):
            self.websocket.process_websocket_messages()

        # The healthy items are committed on the first pass, without the
        # writes or the artwork of the failing one
        self.assertEqual(self.events, [
            'lock', ('write', '100'), ('write', '201'), 'unlock',
            ('art', 'art/100'), ('art', 'art/201'),
        ])
        self.assertEqual(list(self.websocket.WEBSOCKET_MESSAGES), [200])
        self.assertEqual(self.websocket.WEBSOCKET_MESSAGES[200]['attempt'], 1)

        # Retried like any item that failed: dropped after 3 more attempts
        del self.events[:]
        for attempt in range(2, 5):
            with self.assertLogs('PLEX.sync.websocket', level='ERROR'):
                self.websocket.process_websocket_messages()
            self.assertEqual(self.events, ['lock', 'unlock'])
            del self.events[:]
            if attempt < 4:
                self.assertEqual(
                    self.websocket.WEBSOCKET_MESSAGES[200]['attempt'], attempt)
        self.assertEqual(self.websocket.WEBSOCKET_MESSAGES, {})

    def test_failing_deletion_does_not_hold_back_the_others(self):
        for plex_id in (100, 200):
            self.queue(plex_id, state=9)

        def remove(typus, plex_id, plex_type=None):
            typus.pending.append(('remove', plex_id))
            if plex_id == 100:
                raise ValueError('Constraint failed')
        itemtype = self.websocket.itemtypes.ITEMTYPE_FROM_PLEXTYPE['movie']
        itemtype.remove = remove
        with self.assertLogs('PLEX.sync.websocket', level='ERROR'):
            self.websocket.process_websocket_messages()

        self.assertEqual(self.events, ['lock', ('remove', 200), 'unlock'])
        self.assertEqual(self.websocket.WEBSOCKET_MESSAGES[100]['attempt'], 1)

    def test_failed_undo_of_an_item_ends_the_context_uncommitted(self):
        itemtype = self.websocket.itemtypes.ITEMTYPE_FROM_PLEXTYPE['movie']

        @contextmanager
        def broken_savepoint(typus):
            try:
                yield
            except ValueError:
                raise ItemRollbackError('disk I/O error')
        itemtype.item_savepoint = broken_savepoint
        self.broken.add(200)
        for plex_id in (100, 200, 201):
            self.queue(plex_id)

        with self.assertRaises(ItemRollbackError):
            self.websocket.process_websocket_messages()
        # Nothing of the context was committed, every item is retried
        self.assertEqual(self.events, ['lock', 'unlock'])
        self.assertEqual(sorted(self.websocket.WEBSOCKET_MESSAGES),
                         [100, 200, 201])

    def test_other_writers_get_the_db_locks_between_contexts(self):
        clock = [0.0]

        def monotonic():
            clock[0] += 0.1
            return clock[0]
        self.websocket.monotonic = monotonic
        self.websocket.sleep = lambda seconds: self.events.append(
            ('yield', seconds))
        for plex_id in (100, 200, 201, 202, 300):
            self.queue(plex_id)
        self.websocket.process_websocket_messages()

        pause = ('yield', self.websocket.DB_LOCK_YIELD_SECONDS)
        self.assertEqual(self.events, [
            'lock', ('write', '100'), ('write', '200'), ('write', '201'),
            'unlock', pause,
            'lock', ('write', '202'), 'unlock', pause,
            'lock', ('write', '300'), 'unlock',
        ])

    def test_backlog_is_downloaded_and_written_in_bounded_chunks(self):
        # E.g. many items added while a video played: never hold all their
        # metadata in memory at once
        self.websocket.WEBSOCKET_CHUNK_ITEMS = 2
        self.websocket.PF.GetPlexMetadata = lambda plex_id: (
            self.events.append(('download', plex_id)) or FakeXML(plex_id))
        for plex_id in (100, 200, 201, 202):
            self.queue(plex_id)
        self.websocket.process_websocket_messages()

        self.assertEqual(self.events, [
            ('download', 100), ('download', 200),
            'lock', ('write', '100'), ('write', '200'), 'unlock',
            ('download', 201), ('download', 202),
            'lock', ('write', '201'), ('write', '202'), 'unlock',
        ])
        self.assertEqual(self.websocket.WEBSOCKET_MESSAGES, {})

    def test_failed_download_is_retried_later(self):
        self.websocket.PF.GetPlexMetadata = lambda plex_id: None
        self.queue(100)
        self.websocket.process_websocket_messages()

        self.assertEqual(self.events, [])
        self.assertEqual(self.websocket.WEBSOCKET_MESSAGES[100]['attempt'], 1)


ITEM_TYPES = {100: 'movie', 200: 'movie', 201: 'movie', 202: 'movie',
              203: 'movie', 300: 'episode'}


class FakeXML(object):
    """PMS metadata container of one item"""
    def __init__(self, plex_id):
        self.item = SimpleNamespace(attrib={'type': ITEM_TYPES[plex_id]},
                                    get=lambda key: str(plex_id))

    def __getitem__(self, index):
        return [self.item][index]

    def get(self, key):
        return None


if __name__ == '__main__':
    unittest.main()
