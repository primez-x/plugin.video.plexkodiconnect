import importlib
import sqlite3
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from threading import Event, RLock, Thread
from types import SimpleNamespace


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


class DummyLock(object):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False


def load_kodimonitor():
    for module_name in (
        'xbmc',
        'resources.lib.kodimonitor',
        'resources.lib.plex_api',
        'resources.lib.plex_db',
        'resources.lib.kodi_db',
        'resources.lib.downloadutils',
        'resources.lib.utils',
        'resources.lib.timing',
        'resources.lib.plex_functions',
        'resources.lib.json_rpc',
        'resources.lib.playlist_func',
        'resources.lib.backgroundthread',
        'resources.lib.app',
        'resources.lib.variables',
        'resources.lib.exceptions',
        'resources.lib.skip_plex_markers',
        'resources.lib.skip_marker_state',
        'resources.lib.upnext',
        'resources.lib.gui_refresh',
        'resources.lib.listing_timer',
        'resources.lib.playstate',
    ):
        sys.modules.pop(module_name, None)
    lib_package = sys.modules.get('resources.lib')
    if lib_package is not None:
        for attribute in ('gui_refresh', 'skip_plex_markers', 'timing',
                          'listing_timer', 'playstate'):
            lib_package.__dict__.pop(attribute, None)

    xbmc = types.ModuleType('xbmc')
    xbmc.commands = []
    xbmc.executebuiltin = lambda command: xbmc.commands.append(command)

    class Monitor(object):
        def __init__(self):
            pass

        def waitForAbort(self, timeout):
            return False

    class Player(object):
        def __init__(self):
            pass

    xbmc.Monitor = Monitor
    xbmc.Player = Player
    sys.modules['xbmc'] = xbmc

    plex_api = types.ModuleType('resources.lib.plex_api')
    plex_api.API = object

    class SiblingPlexDB(object):
        """Plex DB of the shared playstate lookups: siblings per Kodi file"""
        siblings = {}

        def __init__(self, lock=True):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def episode_ids_by_file(self, file_id):
            return list(self.siblings.get(file_id, []))

    plex_db = types.ModuleType('resources.lib.plex_db')
    plex_db.PlexDB = SiblingPlexDB

    kodi_db = types.ModuleType('resources.lib.kodi_db')
    kodi_db.KodiVideoDB = object

    downloadutils = types.ModuleType('resources.lib.downloadutils')
    downloadutils.DownloadUtils = object

    utils = types.ModuleType('resources.lib.utils')
    utils.setGlobalProperty = lambda *args, **kwargs: None
    utils.delete_temporary_subtitles = lambda: None
    utils.OperationalError = sqlite3.OperationalError
    utils.settings_invalidations = []
    utils.invalidate_cached_settings = \
        lambda: utils.settings_invalidations.append(True)

    timing = types.ModuleType('resources.lib.timing')
    timing.kodi_time_to_millis = lambda value: (
        (value['hours'] * 3600 +
         value['minutes'] * 60 +
         value['seconds']) * 1000 +
        value['milliseconds'])
    timing.kodi_now = lambda: '2026-08-02 09:00:00'

    json_rpc = types.ModuleType('resources.lib.json_rpc')
    json_rpc.players = {}
    json_rpc.current_window = {'id': 10000, 'label': 'Home'}
    json_rpc.get_players = lambda: json_rpc.players

    def get_item(playerid):
        # Like Kodi without a playing item
        raise KeyError('No item')
    json_rpc.get_item = get_item

    class FakeJsonRPC(object):
        def __init__(self, method):
            self.method = method

        def execute(self, params=None):
            if self.method == 'GUI.GetProperties':
                return {'result': {'currentwindow': json_rpc.current_window}}
            raise AssertionError('Unexpected JSON-RPC method: %s' % self.method)

    json_rpc.JsonRPC = FakeJsonRPC

    playlist_func = types.ModuleType('resources.lib.playlist_func')

    backgroundthread = types.ModuleType('resources.lib.backgroundthread')

    class Task(object):
        def __init__(self, priority=None):
            self.priority = priority
            self.finished = False

    class BGThreader(object):
        tasks = []

        @classmethod
        def addTask(cls, task):
            cls.tasks.append(task)

        @classmethod
        def addTasksToFront(cls, tasks):
            cls.tasks.extend(tasks)

    class FunctionAsTask(Task):
        def __init__(self, function, callback, *args, **kwargs):
            super(FunctionAsTask, self).__init__()
            self.function = function
            self.callback = callback
            self.args = args
            self.kwargs = kwargs

    backgroundthread.Task = Task
    backgroundthread.BGThreader = BGThreader
    backgroundthread.FunctionAsTask = FunctionAsTask

    app = types.ModuleType('resources.lib.app')
    app.PLAYSTATE = SimpleNamespace(
        active_players={2},
        player_states={2: {'playmethod': None}},
        template={'playmethod': None},
        item='playing item',
    )
    app.APP = SimpleNamespace(
        skip_markers_dialog=None,
        lock_playqueues=DummyLock(),
        discover_refresh_event=Event(),
        discover_maintenance_event=Event(),
        command_event=Event(),
        monitor=SimpleNamespace(
            abortRequested=lambda: False,
            waitForAbort=lambda timeout: False,
        ),
    )
    app.CONN = SimpleNamespace(plex_transient_token='token')

    variables = types.ModuleType('resources.lib.variables')
    variables.PLAYBACK_METHOD_TRANSCODE = 3
    variables.PLEX_VIDEOTYPES = ('movie', 'episode', 'clip')
    variables.PLEX_TYPE_EPISODE = 'episode'
    variables.LIBRARY_VIDEO_PLAYED_AT_BEHAVIOUR = 0
    variables.MARK_PLAYED_AT = 0.90
    variables.KODI_PLAYCOUNTMINIMUMPERCENT = 0.80
    variables.KODI_IGNORESECONDSATSTART = 10
    variables.KODI_IGNOREPERCENTATEND = 8
    variables.IGNORE_SECONDS_AT_START = 5

    exceptions = types.ModuleType('resources.lib.exceptions')

    skip_marker_state = types.ModuleType('resources.lib.skip_marker_state')
    skip_marker_state.clear_properties = lambda: {}

    skip_plex_markers = types.ModuleType('resources.lib.skip_plex_markers')
    skip_plex_markers.reset_calls = []
    skip_plex_markers.reset_runtime = lambda clear_properties=False: \
        skip_plex_markers.reset_calls.append(clear_properties)
    skip_plex_markers.reset_schedule = lambda: \
        skip_plex_markers.reset_calls.append('schedule')

    upnext = types.ModuleType('resources.lib.upnext')

    gui_refresh = types.ModuleType('resources.lib.gui_refresh')
    gui_refresh.calls = []
    gui_refresh.refresh_sidepanel_containers = \
        lambda items: gui_refresh.calls.append(tuple(items))

    listing_timer = types.ModuleType('resources.lib.listing_timer')
    listing_timer.sync_calls = []
    listing_timer.sync_window_property = \
        lambda: listing_timer.sync_calls.append(True)

    for module_name, module in {
        'resources.lib.plex_api': plex_api,
        'resources.lib.plex_db': plex_db,
        'resources.lib.kodi_db': kodi_db,
        'resources.lib.downloadutils': downloadutils,
        'resources.lib.utils': utils,
        'resources.lib.timing': timing,
        'resources.lib.plex_functions': types.ModuleType('resources.lib.plex_functions'),
        'resources.lib.json_rpc': json_rpc,
        'resources.lib.playlist_func': playlist_func,
        'resources.lib.backgroundthread': backgroundthread,
        'resources.lib.app': app,
        'resources.lib.variables': variables,
        'resources.lib.exceptions': exceptions,
        'resources.lib.skip_marker_state': skip_marker_state,
        'resources.lib.skip_plex_markers': skip_plex_markers,
        'resources.lib.upnext': upnext,
        'resources.lib.gui_refresh': gui_refresh,
        'resources.lib.listing_timer': listing_timer,
    }.items():
        sys.modules[module_name] = module

    return importlib.import_module('resources.lib.kodimonitor'), xbmc, json_rpc, backgroundthread


def kodi_time(seconds):
    milliseconds = int(seconds * 1000)
    return {
        'hours': milliseconds // 3600000,
        'minutes': milliseconds // 60000 % 60,
        'seconds': milliseconds // 1000 % 60,
        'milliseconds': milliseconds % 1000,
    }


def playback_status(plex_type='episode', position_seconds=1020,
                    total_seconds=1200):
    return {
        'plex_id': '16388',
        'plex_type': plex_type,
        'playcount': 0,
        'external_player': False,
        'time': kodi_time(position_seconds),
        'totaltime': kodi_time(total_seconds),
        'first_credits_marker': None,
        'final_credits_marker': None,
    }


def install_playstate_databases(kodimonitor):
    writes = []

    class FakePlexDB(object):
        def __init__(self, lock=False):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def item_by_id(self, plex_id, plex_type):
            return {'plex_id': plex_id, 'plex_type': plex_type,
                    'kodi_fileid': 42}

    class FakeKodiVideoDB(object):
        def __init__(self, lock=True):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def set_resume(self, *args):
            writes.append(args)

    kodimonitor.PlexDB = FakePlexDB
    kodimonitor.kodi_db.KodiVideoDB = FakeKodiVideoDB
    return writes


def install_onupdate_databases(kodimonitor, playcount=0, state=None,
                               resume=None, plex_id='16390'):
    writes = []

    class FakePlexDB(object):
        def __init__(self, lock=False):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def item_by_kodi_id(self, kodi_id, kodi_type):
            return {
                'plex_id': plex_id,
                'plex_type': 'episode',
                'kodi_fileid': 42,
                'kodi_fileid_2': 43,
            }

    class FakeKodiVideoDB(object):
        def __init__(self, lock=False):
            pass

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def file_id_from_id(self, kodi_id, kodi_type):
            return 42

        def get_resume(self, file_id):
            return resume

        def get_playcount(self, file_id):
            return state.get(file_id, playcount) if state is not None else playcount

        def set_resume(self, *args):
            writes.append(args)
            if state is not None:
                state[args[0]] = args[3] or None

        def set_watched(self, file_id, dateplayed):
            writes.append((file_id, 0.0, 0.0, 1, dateplayed))
            if state is not None:
                state[file_id] = max(1, state.get(file_id, 0) or 0)

    kodimonitor.PlexDB = FakePlexDB
    kodimonitor.KodiVideoDB = FakeKodiVideoDB
    kodimonitor.kodi_db.KodiVideoDB = FakeKodiVideoDB
    return writes


class KodiMonitorTests(unittest.TestCase):
    def test_upnext_marker_timing_replaces_credit_skip(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        item = SimpleNamespace(
            playerid=2,
            api='api',
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        kodimonitor.app.PLAYSTATE.item = item
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        kodimonitor.upnext.get_notification_time_from_markers = \
            lambda status: 88.205
        kodimonitor.upnext.prepare_upnext_signal = \
            lambda api, notification_time: {
                'token': 'token',
                'next_plex_id': '16391',
                'data': {},
            }
        emitted = []
        kodimonitor.upnext.emit_upnext_signal = \
            lambda prepared: emitted.append(prepared) or {
                'token': prepared['token'],
                'next_plex_id': prepared['next_plex_id'],
            }

        kodimonitor.SendUpNextSignal(item, {'totaltime': {}}).run()

        state = kodimonitor.app.PLAYSTATE.player_states[2]
        self.assertEqual(len(emitted), 1)
        self.assertTrue(state['upnext_signal_sent'])
        self.assertTrue(state['upnext_replaces_credit_skip'])
        self.assertEqual(
            kodimonitor.app.PLAYSTATE.expected_upnext_handoff['token'],
            'token')

    def test_native_upnext_fallback_does_not_replace_credit_skip(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        item = SimpleNamespace(
            playerid=2,
            api='api',
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        kodimonitor.app.PLAYSTATE.item = item
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        kodimonitor.upnext.get_notification_time_from_markers = \
            lambda status: None
        kodimonitor.upnext.prepare_upnext_signal = \
            lambda api, notification_time: {
                'token': 'token',
                'next_plex_id': '16391',
                'data': {},
            }
        kodimonitor.upnext.emit_upnext_signal = lambda prepared: prepared

        kodimonitor.SendUpNextSignal(item, {'totaltime': {}}).run()

        state = kodimonitor.app.PLAYSTATE.player_states[2]
        self.assertTrue(state['upnext_signal_sent'])
        self.assertFalse(state['upnext_replaces_credit_skip'])

    def test_stale_upnext_task_after_wait_does_not_prepare_or_mutate_state(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        item = SimpleNamespace(
            playerid=2,
            api='old-api',
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        replacement = SimpleNamespace(pkc_playback_generation=5)
        kodimonitor.app.PLAYSTATE.item = item
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        state = kodimonitor.app.PLAYSTATE.player_states[2]
        state['upnext_signal_sent'] = False
        state['upnext_replaces_credit_skip'] = True
        prepared = []
        emitted = []
        kodimonitor.upnext.prepare_upnext_signal = \
            lambda *args: prepared.append(args) or {}
        kodimonitor.upnext.emit_upnext_signal = \
            lambda data: emitted.append(data)

        def transition_during_wait(timeout):
            kodimonitor.app.PLAYSTATE.item = replacement
            kodimonitor.app.PLAYSTATE.playback_generation = 5
            return False

        kodimonitor.app.APP.monitor.waitForAbort = transition_during_wait

        kodimonitor.SendUpNextSignal(item, {'totaltime': {}}).run()

        self.assertEqual(prepared, [])
        self.assertEqual(emitted, [])
        self.assertFalse(hasattr(
            kodimonitor.app.PLAYSTATE, 'expected_upnext_handoff'))
        self.assertFalse(state['upnext_signal_sent'])
        self.assertTrue(state['upnext_replaces_credit_skip'])

    def test_stale_upnext_task_after_preparation_does_not_emit_or_mutate_state(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        item = SimpleNamespace(
            playerid=2,
            api='old-api',
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        replacement = SimpleNamespace(pkc_playback_generation=5)
        kodimonitor.app.PLAYSTATE.item = item
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        state = kodimonitor.app.PLAYSTATE.player_states[2]
        state['upnext_signal_sent'] = False
        state['upnext_replaces_credit_skip'] = True
        emitted = []
        kodimonitor.upnext.get_notification_time_from_markers = \
            lambda status: 88.205

        def transition_during_preparation(api, notification_time):
            kodimonitor.app.PLAYSTATE.item = replacement
            kodimonitor.app.PLAYSTATE.playback_generation = 5
            return {
                'token': 'stale-token',
                'next_plex_id': '16391',
                'data': {},
            }

        kodimonitor.upnext.prepare_upnext_signal = transition_during_preparation
        kodimonitor.upnext.emit_upnext_signal = \
            lambda data: emitted.append(data)

        kodimonitor.SendUpNextSignal(item, {'totaltime': {}}).run()

        self.assertEqual(emitted, [])
        self.assertFalse(hasattr(
            kodimonitor.app.PLAYSTATE, 'expected_upnext_handoff'))
        self.assertFalse(state['upnext_signal_sent'])
        self.assertTrue(state['upnext_replaces_credit_skip'])

    def test_discover_notifications_wake_the_matching_service_event(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        monitor = kodimonitor.KodiMonitor()

        monitor.onNotification(
            'plugin.video.plexkodiconnect.SIGNAL',
            'discover_cache_refresh',
            '')
        self.assertTrue(kodimonitor.app.APP.discover_refresh_event.is_set())
        self.assertFalse(kodimonitor.app.APP.discover_maintenance_event.is_set())

        kodimonitor.app.APP.discover_refresh_event.clear()
        monitor.onNotification(
            'plugin.video.plexkodiconnect.SIGNAL',
            'discover_cache_maintenance',
            '')
        self.assertTrue(kodimonitor.app.APP.discover_maintenance_event.is_set())

    def test_kodi_notifyall_method_prefix_still_wakes_discover(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        monitor = kodimonitor.KodiMonitor()

        # Kodi delivers JSONRPC.NotifyAll messages as "Other.<message>"
        monitor.onNotification(
            'plugin.video.plexkodiconnect.SIGNAL',
            'Other.discover_cache_refresh',
            '[]')

        self.assertTrue(kodimonitor.app.APP.discover_refresh_event.is_set())
        self.assertFalse(kodimonitor.app.APP.command_event.is_set())

    def test_shuffle_and_repeat_changes_signal_a_playlist_change(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        kodimonitor.app.APP.kodi_playlists_changed = Event()
        monitor = kodimonitor.KodiMonitor()

        monitor.onNotification('xbmc', 'Player.OnSeek', '{}')
        self.assertFalse(kodimonitor.app.APP.kodi_playlists_changed.is_set())
        monitor.onNotification(
            'xbmc', 'Player.OnPropertyChanged',
            '{"player": {"playerid": 1}, "property": {"shuffled": true}}')
        self.assertTrue(kodimonitor.app.APP.kodi_playlists_changed.is_set())

    def test_command_notification_wakes_the_service_loop(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        monitor = kodimonitor.KodiMonitor()

        monitor.onNotification('another.addon', 'Other.pkc_command', '[]')
        self.assertFalse(kodimonitor.app.APP.command_event.is_set())

        monitor.onNotification(
            'plugin.video.plexkodiconnect.SIGNAL', 'Other.pkc_command', '[]')
        self.assertTrue(kodimonitor.app.APP.command_event.is_set())
        self.assertFalse(kodimonitor.app.APP.discover_refresh_event.is_set())

    def test_library_changes_invalidate_native_membership_ids(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        invalidations = []
        kodimonitor.plex_membership = SimpleNamespace(invalidate_library=lambda: invalidations.append(True))
        monitor = kodimonitor.KodiMonitor()
        for method in ('VideoLibrary.OnRemove', 'VideoLibrary.OnScanFinished', 'VideoLibrary.OnCleanFinished'):
            monitor.onNotification('xbmc', method, '')
        self.assertEqual(invalidations, [True, True, True])

    def playing_item_monitor(self, answers):
        """KodiMonitor whose Player.GetItem answers come from answers"""
        kodimonitor, _, json_rpc, _ = load_kodimonitor()
        monitor = kodimonitor.KodiMonitor()
        waits = []
        monitor.waitForAbort = lambda timeout: waits.append(timeout) or False
        queries = []

        def get_item(playerid):
            queries.append(playerid)
            answer = answers[min(len(queries), len(answers)) - 1]
            if answer is None:
                raise KeyError('No item')
            return answer
        json_rpc.get_item = get_item
        return monitor, waits, queries

    def test_playing_item_is_read_without_waiting(self):
        item = {'id': 7, 'type': 'movie', 'file': '/movies/a.mkv'}
        monitor, waits, queries = self.playing_item_monitor([item])

        self.assertEqual(monitor._json_item(1), (7, 'movie', '/movies/a.mkv'))
        self.assertEqual(waits, [])
        self.assertEqual(queries, [1])

    def test_playing_item_is_asked_again_while_kodi_reports_none(self):
        item = {'id': 7, 'type': 'movie', 'file': '/movies/a.mkv'}
        monitor, waits, queries = self.playing_item_monitor(
            [None, {}, item])

        self.assertEqual(monitor._json_item(1), (7, 'movie', '/movies/a.mkv'))
        self.assertEqual(len(queries), 3)
        self.assertTrue(waits)
        self.assertTrue(all(wait <= 0.1 for wait in waits))

    def test_previous_playing_item_is_not_taken_for_the_new_one(self):
        old = {'id': 7, 'type': 'movie', 'file': '/movies/a.mkv'}
        new = {'id': 8, 'type': 'movie', 'file': '/movies/b.mkv'}
        monitor, waits, queries = self.playing_item_monitor([old])
        monitor._json_item(1)
        # Next playback: Kodi still reports the old item twice
        monitor._json_item_settled = False
        answers = [old, old, new]
        monitor_answers = iter(answers)
        sys.modules['resources.lib.json_rpc'].get_item = \
            lambda playerid: next(monitor_answers)

        self.assertEqual(monitor._json_item(1), (8, 'movie', '/movies/b.mkv'))
        # Bounded: Kodi never reporting the new item costs at most 1 second
        monitor._json_item_settled = False
        sys.modules['resources.lib.json_rpc'].get_item = lambda playerid: new
        waits.clear()
        self.assertEqual(monitor._json_item(1), (8, 'movie', '/movies/b.mkv'))
        self.assertLessEqual(sum(waits), 1.0)

    def test_playing_library_item_is_not_taken_for_the_next_one(self):
        # Kodi names the library episode in the notification: PKC does not
        # need to ask Kodi for the playing item. Kodi plays the add-on path,
        # PKC's playqueue item holds the PMS file the add-on resolved
        reported = {'id': 8951, 'type': 'episode',
                    'file': 'plugin://plugin.video.plexkodiconnect/'
                            '?plex_id=16391'}
        monitor, waits, queries = self.playing_item_monitor([reported])
        kodimonitor = sys.modules['resources.lib.kodimonitor']
        kodimonitor.utils.cached_setting = lambda setting_id: 'false'
        sys.modules['xbmc'].getCondVisibility = lambda condition: False
        kodimonitor.v.KODI_VIDEO_PLAYER_ID = 99
        kodimonitor.app.APP.player = SimpleNamespace(
            isExternalPlayer=lambda: 0)
        item = SimpleNamespace(
            kodi_id=8951, kodi_type='episode', plex_id='16391',
            plex_type='episode', playmethod=1, playcount=0, playerid=None,
            file='http://pms:32400/library/parts/7/file.mkv')
        kodimonitor.app.PLAYSTATE.active_players = set()
        kodimonitor.app.PLAYSTATE.player_states = {1: {'playmethod': None}}
        kodimonitor.app.PLAYQUEUES = {1: SimpleNamespace(
            items=[item], kodi_playlist_playback=False, id=None)}
        sys.modules['resources.lib.json_rpc'].get_player_props = \
            lambda playerid: {'position': 0, 'playlistid': -1}

        monitor.PlayBackStart({
            'item': {'id': 8951, 'type': 'episode'},
            'player': {'playerid': 1, 'speed': 1},
        })
        self.assertEqual(kodimonitor.app.PLAYSTATE.item, item)
        # Never the PMS file PKC resolved
        self.assertNotEqual(monitor._previous_json_item,
                            (8951, 'episode', item.file))
        # At the next playback start, Kodi still reports this episode first
        new = {'id': 8952, 'type': 'episode', 'file': '/tv/e2.mkv'}
        answers = iter([reported, new])
        sys.modules['resources.lib.json_rpc'].get_item = \
            lambda playerid: next(answers)
        monitor._json_item_settled = False
        monitor._expected_json_type = None
        self.assertEqual(monitor._json_item(1), (8952, 'episode', '/tv/e2.mkv'))

    def test_playing_item_of_another_type_is_not_taken_for_the_new_one(self):
        channel = {'id': 3, 'type': 'channel', 'file': 'pvr://channels/3'}
        movie = {'id': 8, 'type': 'movie', 'file': '/movies/b.mkv'}
        monitor, waits, queries = self.playing_item_monitor([channel, movie])
        monitor._expected_json_type = 'movie'

        self.assertEqual(monitor._json_item(1), (8, 'movie', '/movies/b.mkv'))
        self.assertEqual(len(queries), 2)

    def test_wake_does_not_block_notifications(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        monitor = kodimonitor.KodiMonitor()
        monitor.waitForAbort = lambda timeout: self.fail('Blocking wait')
        kodimonitor.app.CONN.online = True
        kodimonitor.monotonic = lambda: 100.0

        monitor.onNotification('xbmc', 'System.OnWake', '')
        monitor.run_due_tasks()
        self.assertTrue(kodimonitor.app.CONN.online)
        kodimonitor.monotonic = lambda: 110.0
        monitor.run_due_tasks()
        self.assertFalse(kodimonitor.app.CONN.online)

    def test_settings_change_invalidates_cached_service_settings(self):
        kodimonitor, _, _, _ = load_kodimonitor()

        kodimonitor.KodiMonitor().onSettingsChanged()

        self.assertEqual(kodimonitor.utils.settings_invalidations, [True])

    def test_playback_and_settings_transitions_invalidate_marker_schedule(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        monitor = kodimonitor.KodiMonitor()

        monitor.onSettingsChanged()
        monitor.onNotification('sender', 'Player.OnSeek', '')
        monitor.onNotification('sender', 'Player.OnPause', '')
        monitor.onNotification('sender', 'Player.OnResume', '')

        # Seek, pause and resume keep the skip marker settings
        self.assertEqual(
            kodimonitor.skip_plex_markers.reset_calls,
            [False, 'schedule', 'schedule', 'schedule'])

    def test_playback_cleanup_schedules_stranded_window_recovery(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()

        kodimonitor._playback_cleanup()

        self.assertEqual(len(backgroundthread.BGThreader.tasks), 1)
        self.assertEqual(
            backgroundthread.BGThreader.tasks[0].__class__.__name__,
            'RecoverStrandedPlaybackWindow',
        )

    def test_playback_cleanup_keeps_the_pending_upnext_outgoing_item(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        outgoing = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        kodimonitor.app.PLAYSTATE.item = outgoing
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
        }
        kodimonitor.monotonic = lambda: 50.0

        kodimonitor._playback_cleanup(ended=True)

        self.assertIsNone(kodimonitor.app.PLAYSTATE.item)
        self.assertEqual(kodimonitor.app.PLAYSTATE.ended_upnext_outgoing,
                         (outgoing, 50.0))
        self.assertIs(
            kodimonitor._upnext_outgoing_item(
                60.0, kodimonitor.UPNEXT_HANDOFF_ENDED_SECONDS),
            outgoing)
        self.assertIsNone(
            kodimonitor._upnext_outgoing_item(
                200.0, kodimonitor.UPNEXT_HANDOFF_ENDED_SECONDS))

    def test_playback_cleanup_forgets_items_without_a_pending_handoff(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        kodimonitor.app.PLAYSTATE.item = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = None

        kodimonitor._playback_cleanup(ended=True)

        self.assertIsNone(kodimonitor.app.PLAYSTATE.ended_upnext_outgoing)

    def test_manual_watch_update_propagates_during_unrelated_transition(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        new_item = SimpleNamespace(
            kodi_id=8951,
            kodi_type='episode',
            plex_id='16391',
        )
        self.assertFalse(kodimonitor._activate_upnext_handoff(
            new_item, now=100.0))
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))

    def test_verified_up_next_ignores_delayed_update_beyond_five_seconds(self):
        kodimonitor, xbmc, json_rpc, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.PF.GetPlexMetadata = lambda plex_id: [ET.Element(
            'Video',
            viewCount='1',
            viewOffset='0',
            duration='1434000',
            lastViewedAt='1785892781',
        )]
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 1,
            lastplayed=lambda: '2026-08-04 19:19:41',
        )
        kodimonitor.utils.settings = lambda setting_id: 'false'
        kodimonitor.utils.cached_setting = lambda setting_id: 'false'
        xbmc.getCondVisibility = lambda condition: False
        kodimonitor.v.KODI_VIDEO_PLAYER_ID = 99
        kodimonitor.app.APP.player = SimpleNamespace(
            isExternalPlayer=lambda: 0)
        new_item = SimpleNamespace(
            kodi_id=8951,
            kodi_type='episode',
            plex_id='16391',
            plex_type='episode',
            file='plugin://plugin.video.plexkodiconnect/?plex_id=16391',
            playmethod=1,
            playcount=0,
            playerid=None,
        )
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.app.PLAYSTATE.started_upnext_handoff = {
            'token': 'verified-token',
            'plex_id': '16391',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 100.0
        # playback.py's resolver stores the incoming item before OnPlay.
        kodimonitor.app.PLAYSTATE.item = new_item
        kodimonitor.app.PLAYSTATE.active_players = set()
        kodimonitor.app.PLAYSTATE.template = {'playmethod': None}
        kodimonitor.app.PLAYSTATE.player_states = {
            1: dict(kodimonitor.app.PLAYSTATE.template),
        }
        kodimonitor.app.PLAYQUEUES = {
            1: SimpleNamespace(
                items=[new_item],
                kodi_playlist_playback=False,
                id=None,
            ),
        }
        json_rpc.get_player_props = lambda playerid: {
            'position': 0,
            'playlistid': -1,
        }

        monitor = kodimonitor.KodiMonitor()
        monitor.PlayBackStart({
            'item': {
                'id': 8951,
                'type': 'episode',
                'file': new_item.file,
            },
            'player': {'playerid': 1, 'speed': 1},
        })
        kodimonitor.monotonic = lambda: 106.0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 0,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'unwatched'))
        self.assertEqual([write[3] for write in writes], [0, 0])
        self.assertIsNone(kodimonitor._ACTIVE_UPNEXT_HANDOFF)

    def test_upnext_completed_update_scrobbles_watched_episode(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'previous_item': (8950, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))

    def test_upnext_completion_before_handoff_activation_scrobbles_once(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor, playcount=1)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 100.0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        self.assertEqual([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ][0].args, ('16390', 'watched'))
        kodimonitor.app.PLAYSTATE.started_upnext_handoff = {
            'token': 'verified-token',
            'plex_id': '16391',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'created_at': 100.0,
        }
        next_item = SimpleNamespace(
            kodi_id=8951,
            kodi_type='episode',
            plex_id='16391',
        )
        self.assertTrue(kodimonitor._activate_upnext_handoff(
            next_item, now=100.0))
        kodimonitor._videolibrary_onupdate({
            'id': 8950,
            'type': 'episode',
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))

    def test_expected_completion_reset_repairs_kodi_after_activation(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        previous = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        next_item = SimpleNamespace(
            kodi_id=8951,
            kodi_type='episode',
            plex_id='16391',
        )
        kodimonitor.app.PLAYSTATE.item = previous
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 100.0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        state[42] = 0
        state[43] = 0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })
        kodimonitor.app.PLAYSTATE.started_upnext_handoff = {
            'token': 'verified-token',
            'plex_id': '16391',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'created_at': 100.0,
        }
        self.assertTrue(kodimonitor._activate_upnext_handoff(
            next_item, now=100.0))

        self.assertEqual(state, {42: 1, 43: 1})
        self.assertEqual([write[3] for write in writes], [1, 1, 1, 1])
        self.assertEqual(len([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]), 1)

    def test_expected_completion_repairs_kodi_without_activation(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 100.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        self.assertEqual(state, {42: 1, 43: 1})

        state[42] = 0
        state[43] = 0
        kodimonitor._videolibrary_onupdate({
            'id': 8950,
            'type': 'episode',
        })

        self.assertEqual(state, {42: 1, 43: 1})
        self.assertEqual(len([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]), 1)
        self.assertEqual(len(writes), 4)

    def test_completed_handoff_repairs_after_restore_writes_stale_state(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.PF.GetPlexMetadata = lambda plex_id: [ET.Element('Video')]
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 0,
            lastplayed=lambda: None,
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })
        restore = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, kodimonitor.RestorePlexPlaystate)
        ][0]
        restore.run()
        self.assertEqual(state, {42: None, 43: None})

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        self.assertEqual(state, {42: 1, 43: 1})
        self.assertEqual([write[3] for write in writes[-2:]], [1, 1])
        self.assertEqual([write[3] for write in writes[:-2]], [0, 0])
        self.assertEqual(len([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]), 1)

    def test_completed_handoff_repairs_resume_bearing_reset(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(
            kodimonitor, state=state, resume=45.0)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
            'completion_seen': True,
            'watched_queued': True,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'id': 8950,
            'type': 'episode',
        })

        self.assertEqual(state, {42: 1, 43: 1})
        self.assertEqual([write[3] for write in writes], [1, 1])

    def test_completed_handoff_repairs_every_reset_callback(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        for index in range(3):
            update = {'item': {'id': 8950, 'type': 'episode'}}
            if index == 0:
                update['playcount'] = 1
            kodimonitor._videolibrary_onupdate(update)
            state[42] = 0
            state[43] = 0

        self.assertEqual([write[3] for write in writes], [1, 1, 1, 1, 1, 1])

    def test_completed_handoff_fence_survives_timeout_and_new_playback(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = None
        state[42] = 0
        state[43] = 0
        kodimonitor.monotonic = lambda: 250.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(state, {42: 1, 43: 1})
        self.assertEqual([write[3] for write in writes], [1, 1, 1, 1])
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))

    def _complete_handoff_and_expire_active(self, kodimonitor, state):
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = None
        state[42] = 0
        state[43] = 0

    def test_completed_handoff_fence_cleared_when_same_item_replays(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(
            kodimonitor, state=state, resume=1200.0)
        self._complete_handoff_and_expire_active(kodimonitor, state)
        self.assertIn((8950, 'episode'), kodimonitor._COMPLETED_UPNEXT_HANDOFFS)
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = None
        kodimonitor.app.PLAYSTATE.started_upnext_handoff = None
        replay = SimpleNamespace(
            kodi_id=8950, kodi_type='episode', plex_id='16390')

        self.assertFalse(kodimonitor._activate_upnext_handoff(
            replay, now=200.0))
        kodimonitor.app.PLAYSTATE.item = None
        writes_before = len(writes)
        kodimonitor.monotonic = lambda: 1400.0
        # Stopping the rewatch at 20 minutes leaves a resume point that must
        # survive (no forced watched write).
        kodimonitor._videolibrary_onupdate({'id': 8950, 'type': 'episode'})

        self.assertNotIn(
            (8950, 'episode'), kodimonitor._COMPLETED_UPNEXT_HANDOFFS)
        self.assertEqual(writes[writes_before:], [])
        self.assertEqual(state, {42: 0, 43: 0})

    def test_completed_handoff_fence_expires_after_token_lifetime(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(
            kodimonitor, state=state, resume=45.0)
        self._complete_handoff_and_expire_active(kodimonitor, state)
        writes_before = len(writes)
        kodimonitor.monotonic = lambda: (
            101.0 + kodimonitor.UPNEXT_COMPLETED_HANDOFF_SECONDS + 1)

        kodimonitor._videolibrary_onupdate({'id': 8950, 'type': 'episode'})

        self.assertEqual(writes[writes_before:], [])
        self.assertEqual(kodimonitor._COMPLETED_UPNEXT_HANDOFFS, {})

    def test_completed_handoff_fence_forwards_manual_mark_watched(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        install_onupdate_databases(kodimonitor, state=state)
        self._complete_handoff_and_expire_active(kodimonitor, state)
        kodimonitor.monotonic = lambda: 500.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        scrobbles = [
            task.args for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(scrobbles, [('16390', 'watched')] * 2)

    def test_completed_handoff_records_are_bounded(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        limit = kodimonitor.UPNEXT_COMPLETED_HANDOFF_LIMIT
        for index in range(limit + 5):
            kodimonitor._remember_upnext_completion({
                'previous_item': (index, 'episode'),
                'previous_plex_id': str(index),
            }, now=float(index))

        self.assertEqual(len(kodimonitor._COMPLETED_UPNEXT_HANDOFFS), limit)
        self.assertNotIn((0, 'episode'), kodimonitor._COMPLETED_UPNEXT_HANDOFFS)
        self.assertIn((limit + 4, 'episode'),
                      kodimonitor._COMPLETED_UPNEXT_HANDOFFS)

    def test_explicit_unwatched_update_is_not_swallowed_by_completed_handoff(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor, playcount=1)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
            'completion_seen': True,
            'watched_queued': True,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 0,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual([write[3] for write in writes], [0, 0])
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'unwatched'))
        self.assertIsNone(kodimonitor._ACTIVE_UPNEXT_HANDOFF)

    def test_explicit_unwatched_update_clears_expected_handoff_before_start(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 1, 43: 1}
        writes = install_onupdate_databases(
            kodimonitor, state=state, resume=45.0)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        previous = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        kodimonitor.app.PLAYSTATE.item = previous
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 0,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(state, {42: None, 43: None})
        self.assertEqual([write[3] for write in writes], [0, 0])
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'unwatched'))
        self.assertIsNone(kodimonitor.app.PLAYSTATE.expected_upnext_handoff)
        self.assertIsNone(kodimonitor.app.PLAYSTATE.started_upnext_handoff)

    def test_explicit_unwatched_update_clears_active_handoff_before_start(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 1, 43: 1}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 0,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(state, {42: None, 43: None})
        self.assertEqual([write[3] for write in writes], [0, 0])
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'unwatched'))
        self.assertIsNone(kodimonitor._ACTIVE_UPNEXT_HANDOFF)

    def test_handoff_watched_repair_requires_matching_plex_mapping(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(
            kodimonitor, plex_id='different-plex-item')
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        self.assertEqual(writes, [])
        self.assertEqual(len([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]), 1)

    def test_restore_request_rejects_terminal_handoff(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        handoff = {
            'completion_seen': True,
            'watched_queued': True,
        }

        self.assertFalse(kodimonitor._request_playback_restore(
            8950, 'episode', 'verified-token', handoff))
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

    def test_upnext_completion_supersedes_restore_and_duplicate_callbacks(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.PF.GetPlexMetadata = lambda plex_id: [ET.Element('Video')]
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 0,
            lastplayed=lambda: None,
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        kodimonitor._videolibrary_onupdate({
            'id': 8950,
            'type': 'episode',
        })

        restores = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, kodimonitor.RestorePlexPlaystate)
        ]
        restores[0].run()
        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))
        self.assertEqual([write[3] for write in writes], [1, 1, 1, 1])
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

    def test_upnext_completion_cancels_restore_before_inflight_write(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 0,
            lastplayed=lambda: None,
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })

        def metadata(_plex_id):
            kodimonitor._videolibrary_onupdate({
                'item': {'id': 8950, 'type': 'episode'},
                'playcount': 1,
            })
            return [ET.Element('Video')]

        kodimonitor.PF.GetPlexMetadata = metadata
        restore = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, kodimonitor.RestorePlexPlaystate)
        ][0]
        restore.run()

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual([write[3] for write in writes], [1, 1])
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

    def test_old_restore_cannot_write_new_handoff_state(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.GetPlexMetadata = lambda plex_id: [ET.Element('Video')]
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 0,
            lastplayed=lambda: None,
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor.monotonic = lambda: 101.0
        self.assertTrue(kodimonitor._request_playback_restore(
            8950, 'episode', 'new-handoff'))

        kodimonitor.RestorePlexPlaystate(
            8950, 'episode', 'old-handoff').run()

        self.assertEqual(writes, [])
        self.assertEqual(
            kodimonitor._PENDING_PLAYBACK_RESTORES[(8950, 'episode')],
            {'revision': 1, 'handoff_key': 'new-handoff'})

    def test_invalidated_handoff_cancels_old_restore_before_manual_completion(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'old-handoff',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        self.assertTrue(kodimonitor._request_playback_restore(
            8950, 'episode', 'old-handoff'))

        unrelated = SimpleNamespace(
            kodi_id=8999,
            kodi_type='episode',
            plex_id='16999',
        )
        self.assertFalse(kodimonitor._activate_upnext_handoff(
            unrelated, now=101.0))
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

        self.assertTrue(kodimonitor._request_playback_restore(
            8950, 'episode', 'orphaned-handoff'))
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        kodimonitor.RestorePlexPlaystate(
            8950, 'episode', 'orphaned-handoff').run()

        self.assertEqual([write[3] for write in writes], [1, 1])
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})
        self.assertEqual(len([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]), 1)

    def test_upnext_watched_completion_blocks_late_reset_callback(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })

        restores = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, kodimonitor.RestorePlexPlaystate)
        ]
        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(restores, [])
        self.assertEqual(len(scrobbles), 1)

    def test_upnext_completion_repairs_late_reset_locally(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        state[42] = 0
        state[43] = 0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })

        self.assertEqual(state, {42: 1, 43: 1})
        self.assertEqual([write[3] for write in writes], [1, 1, 1, 1])
        self.assertEqual([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
            and task.args[1] == 'unwatched'
        ], [])

    def test_stale_expected_handoff_does_not_swallow_manual_completion(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'stale-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))

    def test_duplicate_next_play_keeps_completed_handoff_protection(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        state = {42: 0, 43: 0}
        writes = install_onupdate_databases(kodimonitor, state=state)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        previous = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        next_item = SimpleNamespace(
            kodi_id=8951,
            kodi_type='episode',
            plex_id='16391',
        )
        kodimonitor.app.PLAYSTATE.item = previous
        kodimonitor.app.PLAYSTATE.playback_generation = 4
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.app.PLAYSTATE.started_upnext_handoff = {
            'token': 'verified-token',
            'plex_id': '16391',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 100.0
        self.assertTrue(kodimonitor._activate_upnext_handoff(
            next_item, now=100.0))
        kodimonitor.app.PLAYSTATE.item = next_item
        kodimonitor.app.PLAYSTATE.playback_generation = 5
        self.assertTrue(kodimonitor._activate_upnext_handoff(
            next_item, now=101.0))

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })
        state[42] = 0
        state[43] = 0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))
        self.assertEqual(writes[-2][3], 1)
        self.assertEqual(writes[-1][3], 1)

    def test_restore_retry_requeue_is_atomic_with_completion(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'token': 'verified-token',
            'previous_item': (8950, 'episode'),
            'previous_plex_id': '16390',
            'next_item': (8951, 'episode'),
            'expires_at': 130.0,
        }
        self.assertTrue(kodimonitor._request_playback_restore(
            8950, 'episode', 'verified-token'))
        self.assertFalse(kodimonitor._request_playback_restore(
            8950, 'episode', 'verified-token'))
        self.assertTrue(kodimonitor._requeue_playback_restore_if_changed(
            (8950, 'episode'), 'verified-token', 1))

        kodimonitor.monotonic = lambda: 101.0
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})
        self.assertEqual([
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ][0].args, ('16390', 'watched'))

    def test_unverified_active_completion_remains_suppressed(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.app.PLAYSTATE.item = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
        )
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'expected-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.app.PLAYSTATE.started_upnext_handoff = {
            'token': 'started-token',
            'plex_id': '16391',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'created_at': 100.0,
        }
        kodimonitor.monotonic = lambda: 100.0

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
            'playcount': 1,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(scrobbles, [])

    def test_rapid_return_does_not_reuse_stale_handoff(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        first = SimpleNamespace(
            kodi_id=8950,
            kodi_type='episode',
            plex_id='16390',
            pkc_playback_generation=4,
        )
        second = SimpleNamespace(
            kodi_id=8951,
            kodi_type='episode',
            plex_id='16391',
            pkc_playback_generation=5,
        )
        kodimonitor.app.PLAYSTATE.expected_upnext_handoff = {
            'token': 'verified-token',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'next_plex_id': '16391',
            'created_at': 100.0,
        }
        kodimonitor.app.PLAYSTATE.started_upnext_handoff = {
            'token': 'verified-token',
            'plex_id': '16391',
            'previous_kodi_id': 8950,
            'previous_kodi_type': 'episode',
            'previous_plex_id': '16390',
            'previous_generation': 4,
            'created_at': 100.0,
        }
        self.assertTrue(kodimonitor._activate_upnext_handoff(
            second, now=100.0))

        kodimonitor.app.PLAYSTATE.started_upnext_handoff = None
        self.assertFalse(kodimonitor._activate_upnext_handoff(
            first, now=101.0))
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8951, 'type': 'episode'},
            'playcount': 1,
        })

        scrobbles = [
            task for task in backgroundthread.BGThreader.tasks
            if isinstance(task, backgroundthread.FunctionAsTask)
            and task.function is kodimonitor.PF.scrobble
        ]
        self.assertEqual(len(scrobbles), 1)
        self.assertEqual(scrobbles[0].args, ('16390', 'watched'))

    def test_update_after_completed_restore_queues_final_repair(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.PF.GetPlexMetadata = lambda plex_id: [ET.Element('Video')]
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 1,
            lastplayed=lambda: '2026-08-04 19:19:41',
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'previous_item': (8950, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0

        update = {
            'item': {'id': 8950, 'type': 'episode'},
        }
        kodimonitor._videolibrary_onupdate(update)
        first = backgroundthread.BGThreader.tasks[-1]
        first.run()
        kodimonitor._videolibrary_onupdate(update)
        second = backgroundthread.BGThreader.tasks[-1]
        self.assertIsNot(first, second)
        second.run()

        self.assertEqual(len(writes), 4)
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

    def test_update_while_restore_is_in_flight_gets_final_repair(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 1,
            lastplayed=lambda: '2026-08-04 19:19:41',
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'previous_item': (8950, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0
        metadata_calls = []

        def metadata(plex_id):
            metadata_calls.append(plex_id)
            if len(metadata_calls) == 1:
                kodimonitor._videolibrary_onupdate({
                    'item': {'id': 8950, 'type': 'episode'},
                })
            return [ET.Element('Video')]

        kodimonitor.PF.GetPlexMetadata = metadata
        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })
        backgroundthread.BGThreader.tasks[-1].run()

        self.assertEqual(len(metadata_calls), 2)
        self.assertEqual(len(writes), 2)
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

    def test_restore_final_write_is_fenced_by_completion_or_unwatch(self):
        for callback, expected_playcount in ((1, 1), (0, 0)):
            with self.subTest(callback=callback):
                kodimonitor, _, _, backgroundthread = load_kodimonitor()
                writes = install_onupdate_databases(kodimonitor)
                kodimonitor.PF.scrobble = lambda plex_id, state: None
                kodimonitor.API = lambda xml: SimpleNamespace(
                    resume_point=lambda: 45.0,
                    runtime=lambda: 1434.0,
                    viewcount=lambda: 0,
                    lastplayed=lambda: None,
                )
                kodimonitor.app.PLAYSTATE.item = None
                kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
                    'token': 'verified-token',
                    'previous_item': (8950, 'episode'),
                    'previous_plex_id': '16390',
                    'next_item': (8951, 'episode'),
                    'expires_at': 130.0,
                }
                kodimonitor.monotonic = lambda: 101.0
                kodimonitor._videolibrary_onupdate({
                    'item': {'id': 8950, 'type': 'episode'},
                })
                restore = [
                    task for task in backgroundthread.BGThreader.tasks
                    if isinstance(task, kodimonitor.RestorePlexPlaystate)
                ][0]
                metadata_started = Event()
                release_metadata = Event()
                errors = []

                def metadata(_plex_id):
                    metadata_started.set()
                    release_metadata.wait(2.0)
                    return [ET.Element('Video')]

                def run_restore():
                    try:
                        restore.run()
                    except BaseException as exc:
                        errors.append(exc)

                kodimonitor.PF.GetPlexMetadata = metadata
                restore_thread = Thread(target=run_restore)
                restore_thread.start()
                self.assertTrue(metadata_started.wait(2.0))
                try:
                    kodimonitor._videolibrary_onupdate({
                        'item': {'id': 8950, 'type': 'episode'},
                        'playcount': callback,
                    })
                finally:
                    release_metadata.set()
                    restore_thread.join(2.0)

                self.assertFalse(restore_thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(
                    [write[3] for write in writes],
                    [expected_playcount, expected_playcount])
                self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

    def test_cancelled_restore_revision_is_not_reused(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        self.assertTrue(kodimonitor._request_playback_restore(
            8950, 'episode', 'same-handoff'))
        first_revision = kodimonitor._playback_restore_revision(
            (8950, 'episode'), 'same-handoff')
        restore = kodimonitor.RestorePlexPlaystate(
            8950, 'episode', 'same-handoff')
        kodimonitor._cancel_playback_restore(
            (8950, 'episode'), 'same-handoff')
        self.assertTrue(kodimonitor._request_playback_restore(
            8950, 'episode', 'same-handoff'))
        second_revision = kodimonitor._playback_restore_revision(
            (8950, 'episode'), 'same-handoff')

        self.assertGreater(second_revision, first_revision)
        self.assertFalse(restore._restore_once(first_revision))
        self.assertEqual(writes, [])

    def test_pms_playstate_tasks_send_latest_state_last(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        calls = []
        watched_started = Event()
        release_watched = Event()

        def scrobble(plex_id, state):
            calls.append(state)
            if state == 'watched':
                watched_started.set()
                release_watched.wait(2.0)

        kodimonitor.PF.scrobble = scrobble
        watched = kodimonitor._queue_pms_playstate('16390', 'watched')
        watched_thread = Thread(target=watched.run)
        watched_thread.start()
        self.assertTrue(watched_started.wait(2.0))

        unwatched = kodimonitor._queue_pms_playstate('16390', 'unwatched')
        unwatched_thread = Thread(target=unwatched.run)
        unwatched_thread.start()
        release_watched.set()
        watched_thread.join(2.0)
        unwatched_thread.join(2.0)

        self.assertFalse(watched_thread.is_alive())
        self.assertFalse(unwatched_thread.is_alive())
        self.assertEqual(calls, ['watched', 'unwatched'])

    def test_pms_playstate_bookkeeping_is_dropped_after_latest_send(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        calls = []
        kodimonitor.PF.scrobble = lambda plex_id, state: calls.append(state)

        stale = kodimonitor._queue_pms_playstate('16390', 'watched')
        latest = kodimonitor._queue_pms_playstate('16390', 'unwatched')
        latest.run()
        self.assertEqual(kodimonitor._PMS_PLAYSTATE_REVISIONS, {})
        self.assertEqual(kodimonitor._PMS_PLAYSTATE_ITEM_LOCKS, {})
        requeued = kodimonitor._queue_pms_playstate('16390', 'watched')
        # The superseded task must never match the requeued revision.
        stale.run()
        requeued.run()

        self.assertEqual(calls, ['unwatched', 'watched'])
        self.assertEqual(kodimonitor._PMS_PLAYSTATE_REVISIONS, {})

    def test_failed_pms_playstate_is_retried_with_backoff(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        kodimonitor.app.APP.stop_pkc = False
        waits = []
        kodimonitor.app.APP.monitor.waitForAbort = \
            lambda timeout: waits.append(timeout) or False
        results = [False, False, True]
        calls = []

        def scrobble(plex_id, state):
            calls.append(state)
            return results.pop(0)

        kodimonitor.PF.scrobble = scrobble
        kodimonitor._queue_pms_playstate('16390', 'watched').run()

        self.assertEqual(calls, ['watched'] * 3)
        self.assertEqual(waits, list(kodimonitor.PMS_PLAYSTATE_RETRY_DELAYS))
        self.assertEqual(kodimonitor._PMS_PLAYSTATE_REVISIONS, {})

    def test_failed_pms_playstate_retry_stops_when_superseded(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        kodimonitor.app.APP.stop_pkc = False
        calls = []

        def wait(timeout):
            # A newer playstate is queued while we wait for the retry
            kodimonitor._queue_pms_playstate('16390', 'unwatched')
            return False

        kodimonitor.app.APP.monitor.waitForAbort = wait
        kodimonitor.PF.scrobble = \
            lambda plex_id, state: calls.append(state) or False
        kodimonitor._queue_pms_playstate('16390', 'watched').run()

        self.assertEqual(calls, ['watched'])

    def test_transient_restore_metadata_failure_retries(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 0.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 1,
            lastplayed=lambda: '2026-08-04 19:19:41',
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'previous_item': (8950, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0
        responses = [None, [ET.Element('Video')]]
        kodimonitor.PF.GetPlexMetadata = lambda plex_id: responses.pop(0)

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })
        backgroundthread.BGThreader.tasks[-1].run()

        self.assertEqual(responses, [])
        self.assertEqual(len(writes), 2)
        self.assertEqual(kodimonitor._PENDING_PLAYBACK_RESTORES, {})

    def test_recovery_closes_playback_window_when_no_players_remain(self):
        kodimonitor, xbmc, json_rpc, _ = load_kodimonitor()
        json_rpc.players = {}
        json_rpc.current_window = {'id': 12901, 'label': 'Fullscreen OSD'}
        kodimonitor.LOG.warning = lambda *args, **kwargs: None

        kodimonitor.RecoverStrandedPlaybackWindow(delay=0).run()

        self.assertEqual(xbmc.commands, [
            'Dialog.Close(busydialog, true)',
            'Dialog.Close(videoosd, true)',
            'Dialog.Close(fullscreeninfo, true)',
            'ActivateWindow(Home)',
        ])

    def test_recovery_skips_when_a_player_is_still_active(self):
        kodimonitor, xbmc, json_rpc, _ = load_kodimonitor()
        json_rpc.players = {'video': {'playerid': 1, 'type': 'video'}}
        json_rpc.current_window = {'id': 12901, 'label': 'Fullscreen OSD'}

        kodimonitor.RecoverStrandedPlaybackWindow(delay=0).run()

        self.assertEqual(xbmc.commands, [])

    def test_recovery_skips_non_playback_windows(self):
        kodimonitor, xbmc, json_rpc, _ = load_kodimonitor()
        json_rpc.players = {}
        json_rpc.current_window = {'id': 10000, 'label': 'Home'}

        kodimonitor.RecoverStrandedPlaybackWindow(delay=0).run()

        self.assertEqual(xbmc.commands, [])

    def test_completed_episode_write_refreshes_outer_and_nested_containers(self):
        kodimonitor, xbmc, _, _ = load_kodimonitor()
        writes = install_playstate_databases(kodimonitor)
        kodimonitor._playback_progress = lambda status, ended, db_item: (
            0.0, 1434.96, 1, '2026-08-02 08:53:51')

        kodimonitor._record_playstate(playback_status(), ended=True)

        self.assertEqual(writes, [
            (42, 0.0, 1434.96, 1, '2026-08-02 08:53:51'),
        ])
        self.assertEqual(xbmc.commands, ['Container.Refresh'])
        self.assertEqual(kodimonitor.gui_refresh.calls,
                         [(('16388', 'episode'),)])

    def test_file_table_is_cleaned_only_after_add_on_path_playback(self):
        for kodi_direct_path, cleaned in ((False, True), (True, False)):
            with self.subTest(kodi_direct_path=kodi_direct_path):
                kodimonitor, _, _, backgroundthread = load_kodimonitor()
                install_playstate_databases(kodimonitor)
                backgroundthread.BGThreader.tasks = []
                kodimonitor._playback_progress = lambda *args: (
                    0.0, 1434.96, 1, '2026-08-02 08:53:51')
                status = dict(playback_status(),
                              kodi_direct_path=kodi_direct_path)

                kodimonitor._record_playstate(status, ended=True)

                functions = [getattr(task, 'function', None)
                             for task in backgroundthread.BGThreader.tasks]
                self.assertEqual(
                    kodimonitor._clean_file_table in functions, cleaned)

    def test_failed_file_table_cleanup_is_retried_after_direct_path_playback(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        install_playstate_databases(kodimonitor)
        kodimonitor._playback_progress = lambda *args: (
            0.0, 1434.96, 1, '2026-08-02 08:53:51')
        locked = [True]

        class FileTableDB(object):
            def __enter__(self):
                if locked[0]:
                    raise sqlite3.OperationalError('database is locked')
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def obsolete_file_ids(self):
                return []

        def clean():
            playstate_db = kodimonitor.kodi_db.KodiVideoDB
            kodimonitor.kodi_db.KodiVideoDB = FileTableDB
            try:
                kodimonitor._clean_file_table()
            finally:
                kodimonitor.kodi_db.KodiVideoDB = playstate_db

        def cleaned_after_stop(**status):
            backgroundthread.BGThreader.tasks = []
            kodimonitor._record_playstate(
                dict(playback_status(), **status), ended=True)
            return kodimonitor._clean_file_table in [
                getattr(task, 'function', None)
                for task in backgroundthread.BGThreader.tasks]

        direct = {'kodi_direct_path': True}
        self.assertFalse(cleaned_after_stop(**direct))
        # An add-on path playback cleans up, but the database is locked
        self.assertTrue(cleaned_after_stop(kodi_direct_path=False))
        clean()
        # The orphan row is still there: the next stop retries the cleanup
        self.assertTrue(cleaned_after_stop(**direct))
        locked[0] = False
        clean()
        self.assertFalse(cleaned_after_stop(**direct))

    def watched_sibling(self, file_ids, own=16388):
        """Episode 99 shares the Kodi files file_ids and was watched on Plex"""
        shared = sys.modules['resources.lib.playstate']
        shared.clear()
        shared.PlexDB.siblings = {file_id: [own, 99] for file_id in file_ids}
        shared.PF.playstate_metadata = lambda plex_ids: list(plex_ids)
        shared.API = lambda plex_id: SimpleNamespace(
            plex_id=plex_id,
            resume_point=lambda: 0.0, runtime=lambda: 1434.0,
            viewcount=lambda: 2, lastplayed=lambda: '2026-08-01 08:00:00')
        self.assertTrue(shared.fetch_states([99]))
        shared.PF.playstate_metadata = lambda plex_ids: self.fail(
            'PMS request')

    def test_playback_of_an_episode_keeps_the_playcount_of_its_sibling(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        writes = install_playstate_databases(kodimonitor)
        self.watched_sibling([42])
        kodimonitor._playback_progress = lambda status, ended, db_item: (
            600.0, 1434.96, 0, '2026-08-02 08:53:51')

        kodimonitor._record_playstate(playback_status(), ended=False)

        self.assertEqual(writes, [
            (42, 600.0, 1434.96, 2, '2026-08-02 08:53:51'),
        ])

    def test_restored_pms_playstate_keeps_the_playcount_of_a_sibling(self):
        kodimonitor, _, _, backgroundthread = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor)
        kodimonitor.PF.scrobble = lambda plex_id, state: None
        self.watched_sibling([42, 43], own=16390)
        kodimonitor.API = lambda xml: SimpleNamespace(
            resume_point=lambda: 45.0,
            runtime=lambda: 1434.0,
            viewcount=lambda: 0,
            lastplayed=lambda: '2026-08-04 19:19:41',
        )
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor._ACTIVE_UPNEXT_HANDOFF = {
            'previous_item': (8950, 'episode'),
            'expires_at': 130.0,
        }
        kodimonitor.monotonic = lambda: 101.0
        kodimonitor.PF.GetPlexMetadata = lambda plex_id: [ET.Element('Video')]

        kodimonitor._videolibrary_onupdate({
            'item': {'id': 8950, 'type': 'episode'},
        })
        backgroundthread.BGThreader.tasks[-1].run()

        self.assertEqual(writes, [
            (42, 45.0, 1434.0, 2, '2026-08-04 19:19:41'),
            (43, 45.0, 1434.0, 2, '2026-08-04 19:19:41'),
        ])

    def test_explicit_unwatch_of_an_episode_keeps_its_watched_sibling(self):
        kodimonitor, _, _, _ = load_kodimonitor()
        writes = install_onupdate_databases(kodimonitor, plex_id=16388)
        self.watched_sibling([42, 43])

        self.assertTrue(kodimonitor._force_kodi_unwatched(8950, 'episode'))

        self.assertEqual(writes, [
            (42, 0.0, 1434.0, 2, '2026-08-01 08:00:00'),
            (43, 0.0, 1434.0, 2, '2026-08-01 08:00:00'),
        ])

    def test_partial_episode_threshold_mismatch_uses_scoped_refresh(self):
        kodimonitor, xbmc, _, _ = load_kodimonitor()
        writes = install_playstate_databases(kodimonitor)

        kodimonitor._record_playstate(
            playback_status(position_seconds=1020, total_seconds=1200),
            ended=False)

        self.assertEqual(writes, [
            (42, 1020.0, 1200.0, 0, '2026-08-02 09:00:00'),
        ])
        self.assertEqual(xbmc.commands, ['Container.Refresh'])
        self.assertEqual(kodimonitor.gui_refresh.calls,
                         [(('16388', 'episode'),)])

    def test_movie_write_refreshes_only_outer_container(self):
        kodimonitor, xbmc, _, _ = load_kodimonitor()
        install_playstate_databases(kodimonitor)
        kodimonitor._playback_progress = lambda status, ended, db_item: (
            300.0, 7200.0, 0, '2026-08-02 09:00:00')

        kodimonitor._record_playstate(
            playback_status(plex_type='movie'), ended=False)

        self.assertEqual(xbmc.commands, ['Container.Refresh'])
        self.assertEqual(kodimonitor.gui_refresh.calls, [])


class PlaybackEventThreadTests(unittest.TestCase):
    """
    Kodi calls onNotification on the service thread. Playback notifications
    must not wait there for the PMS or the databases, and must still be
    handled in the order Kodi sent them.
    """
    def setUp(self):
        kodimonitor, xbmc, json_rpc, _ = load_kodimonitor()
        self.kodimonitor = kodimonitor
        xbmc.getCondVisibility = lambda condition: False
        kodimonitor.utils.cached_setting = lambda setting_id: 'false'
        kodimonitor.v.KODI_VIDEO_PLAYER_ID = 99
        kodimonitor.v.PLAYBACK_METHOD_DIRECT_PATH = 0
        kodimonitor.app.APP.player = SimpleNamespace(
            isExternalPlayer=lambda: 0)
        kodimonitor.app.APP.lock_playqueues = RLock()
        kodimonitor.app.PLAYSTATE.item = None
        kodimonitor.app.PLAYSTATE.active_players = set()
        kodimonitor.app.PLAYSTATE.player_states = {1: {'playmethod': None}}
        kodimonitor.app.PLAYQUEUES = {1: SimpleNamespace(
            items=[], kodi_playlist_playback=False, id=None)}
        json_rpc.get_player_props = \
            lambda playerid: {'position': 0, 'playlistid': -1}
        # Kodi names no library id for a widget direct path playback
        json_rpc.get_item = lambda playerid: {
            'id': 8951, 'type': 'episode', 'file': '/tv/e1.mkv'}
        self.events = []
        events = self.events

        class FakePlexDB(object):
            def __init__(self, lock=True):
                pass

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc_value, traceback):
                return False

            def item_by_kodi_id(self, kodi_id, kodi_type):
                events.append(('plex db', kodi_id, kodi_type))
                return {'plex_id': 16391, 'plex_type': 'episode',
                        'kodi_id': kodi_id, 'kodi_type': kodi_type}

        kodimonitor.PlexDB = FakePlexDB
        # A slow PMS: POST /playQueues answers once the test allows the answer
        self.pms_answers = Event()
        self.pms_asked = Event()

        def init_plex_playqueue(playqueue, plex_id=None, kodi_item=None,
                                plex_type=None):
            events.append(('pms', plex_id, plex_type, kodi_item))
            self.pms_asked.set()
            self.assertTrue(self.pms_answers.wait(5))
            return SimpleNamespace(
                kodi_id=kodi_item['id'], kodi_type=kodi_item['type'],
                plex_id=plex_id, plex_type=plex_type, playmethod=None,
                playcount=0, playerid=None, file=kodi_item['file'])
        kodimonitor.PL.init_plex_playqueue = init_plex_playqueue
        kodimonitor.PL.PlaylistError = Exception
        kodimonitor.exceptions.PlaylistError = Exception
        kodimonitor._record_playstate = lambda status, ended: events.append(
            ('record', status['plex_id'], status['plex_type'], ended))
        kodimonitor._videolibrary_onupdate = lambda data: events.append(
            ('update', data['id'], kodimonitor.app.PLAYSTATE.item))
        self.monitor = kodimonitor.KodiMonitor()

    def tearDown(self):
        self.pms_answers.set()
        self.monitor.playback_events.shutdown(timeout=5)

    def notify(self, method, data):
        """Calls onNotification like Kodi; fails if the call blocks"""
        caller = Thread(target=self.monitor.onNotification,
                        args=('xbmc', method, data))
        caller.start()
        caller.join(1.0)
        self.assertFalse(caller.is_alive(),
                         '%s blocked the notification callback' % method)

    def test_slow_pms_does_not_block_the_notification_callback(self):
        self.notify('Player.OnPlay', '{"item": {"type": "episode"}, '
                                     '"player": {"playerid": 1, "speed": 1}}')
        self.notify('VideoLibrary.OnUpdate', '{"id": 8951, "type": "episode"}')
        self.notify('Player.OnStop', '{"end": true, '
                                     '"item": {"type": "episode"}}')
        # Nothing after the playback start ran while the PMS was busy
        self.assertTrue(self.pms_asked.wait(5))
        self.assertEqual(self.events[-1][0], 'pms')

        self.pms_answers.set()
        self.monitor.playback_events.join()

        playing = self.events[2][2]
        self.assertEqual(self.events, [
            ('plex db', 8951, 'episode'),
            # Only the one Plex DB lookup: the PMS request gets the type
            ('pms', 16391, 'episode',
             {'id': 8951, 'type': 'episode', 'file': '/tv/e1.mkv'}),
            # The library update after the start still sees the playing item
            ('update', 8951, playing),
            # The stop after the start records the playstate of the item
            ('record', 16391, 'episode', True),
        ])
        self.assertEqual(playing.plex_id, 16391)
        self.assertIsNone(self.kodimonitor.app.PLAYSTATE.item)
        self.assertEqual(self.kodimonitor.app.PLAYSTATE.active_players, set())

    def test_notifications_are_handled_in_arrival_order(self):
        handled = []
        self.monitor.playback_events = self.kodimonitor.PlaybackEvents(
            lambda method, data: handled.append((method, data['n'])))
        methods = ['Player.OnPlay', 'Player.OnAVChange', 'Player.OnStop',
                   'VideoLibrary.OnUpdate', 'Playlist.OnClear',
                   'Playlist.OnAdd'] * 50
        for number, method in enumerate(methods):
            self.monitor.onNotification('xbmc', method, '{"n": %s}' % number)
        self.monitor.playback_events.join()

        self.assertEqual(handled, list(zip(methods, range(len(methods)))))

    def test_failed_notification_does_not_stop_the_later_ones(self):
        handled = []

        def handle(method, data):
            if method == 'Player.OnPlay':
                raise KeyError('broken')
            handled.append(method)
        self.monitor.playback_events = self.kodimonitor.PlaybackEvents(handle)
        with self.assertLogs('PLEX.kodimonitor', level='ERROR'):
            self.monitor.onNotification('xbmc', 'Player.OnPlay', '{}')
            self.monitor.onNotification('xbmc', 'Player.OnStop', '{}')
            self.monitor.playback_events.join()

        self.assertEqual(handled, ['Player.OnStop'])

    def test_shutdown_skips_to_the_queued_stops_within_kodis_limit(self):
        # Kodi kills a script that does not stop within 5 s of the abort
        # request (PythonInvoker.cpp PYTHON_SCRIPT_TIMEOUT)
        self.assertLessEqual(
            self.kodimonitor.PLAYBACK_EVENTS_SHUTDOWN_SECONDS, 3)
        handled = []
        busy = Event()
        release = Event()

        def handle(method, data):
            if method == 'Player.OnAVChange':
                busy.set()
                release.wait(5)
            handled.append((method, data))
        events = self.kodimonitor.PlaybackEvents(handle)
        events.put('Player.OnAVChange', {})
        self.assertTrue(busy.wait(5))
        events.put('Player.OnStop', {'end': False, 'n': 1})
        events.put('VideoLibrary.OnUpdate', {'id': 5})
        events.put('Player.OnPlay', {'n': 2})
        events.put('Player.OnStop', {'end': True, 'n': 3})
        stopper = Thread(target=events.shutdown, kwargs={'timeout': 5})
        stopper.start()
        release.set()
        stopper.join(5)

        self.assertEqual([method for method, _ in handled], [
            'Player.OnAVChange', 'Player.OnStop', 'Player.OnStop'])
        # The first stop belongs to the playback PKC knows: recorded
        self.assertNotIn('pkc_stale', handled[1][1])
        # The playback of the dropped start is unknown to PKC: never record
        # the previous playback's state for the second stop
        self.assertTrue(handled[2][1]['pkc_stale'])

    def test_stop_after_a_dropped_start_does_not_record(self):
        recorded = []
        self.kodimonitor._record_playstate = \
            lambda status, ended: recorded.append(status)
        self.kodimonitor.app.PLAYSTATE.active_players = {1}
        self.kodimonitor.app.PLAYSTATE.player_states = {
            1: {'playmethod': None, 'plex_id': 16390}}
        self.kodimonitor.app.PLAYSTATE.template = {'playmethod': None}

        self.monitor._process_playback_event(
            'Player.OnStop', {'end': True, 'pkc_stale': True})

        self.assertEqual(recorded, [])
        self.assertEqual(self.kodimonitor.app.PLAYSTATE.active_players, set())

    def test_shutdown_handles_the_queued_stop_first(self):
        self.notify('Player.OnPlay', '{"item": {"type": "episode"}, '
                                     '"player": {"playerid": 1, "speed": 1}}')
        self.notify('Player.OnStop', '{"end": false}')
        # The playback start is in progress, not queued
        self.assertTrue(self.pms_asked.wait(5))
        self.pms_answers.set()
        self.monitor.playback_events.shutdown(timeout=5)

        self.assertEqual(self.events[-1], ('record', 16391, 'episode', False))
        # Notifications after the shutdown are dropped
        self.monitor.onNotification('xbmc', 'Player.OnStop', '{}')
        self.assertEqual(self.events[-1], ('record', 16391, 'episode', False))


if __name__ == '__main__':
    unittest.main()
