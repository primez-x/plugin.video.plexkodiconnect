import importlib.util
from http.server import BaseHTTPRequestHandler, HTTPServer
import socket
import sys
import threading
import types
import unittest
import xml.etree.ElementTree as etree
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
COMPANION_DIR = REPO_ROOT / 'resources' / 'lib' / 'plex_companion'
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def _stopped_timeline():
    xml = etree.Element('MediaContainer')
    for typus in ('music', 'video', 'photo'):
        etree.SubElement(xml, 'Timeline', attrib={'type': typus,
                                                  'state': 'stopped'})
    return xml


def load_playstate(sent):
    def stub(name, **attributes):
        module = types.ModuleType(name)
        module.__dict__.update(attributes)
        sys.modules[name] = module
        return module

    class KillableThread(object):
        def __init__(self, *args, **kwargs):
            pass

    def communicate(method, url, **kwargs):
        sent.append(dict(kwargs['params']))
        return SimpleNamespace(ok=True)

    package = stub('resources.lib.plex_companion')
    package.__path__ = [str(COMPANION_DIR)]
    stub('resources.lib.plex_companion.common',
         communicate=communicate, log_error=None, UUIDStr=str,
         Subscriber=object, timeline=None,
         stopped_timeline=_stopped_timeline,
         create_requests_session=lambda: SimpleNamespace(get=None),
         proxy_params=lambda: {'X-Plex-Client-Identifier': 'pkc'})
    stub('resources.lib.plex_companion.playqueue', compare_playqueues=None)
    stub('resources.lib.plex_companion.webserver',
         ThreadedHTTPServer=None, CompanionHandlerClassFactory=None)
    stub('resources.lib.plex_companion.plexgdm', plexgdm=lambda: None)
    for name in ('json_rpc', 'variables', 'timing'):
        stub('resources.lib.%s' % name)
    stub('resources.lib.backgroundthread', KillableThread=KillableThread)
    stub('resources.lib.app',
         CONN=SimpleNamespace(server='http://pms:32400'),
         APP=SimpleNamespace(lock_subscriber=threading.RLock()))
    stub('resources.lib.utils', cached_setting=lambda key: 'true')
    package_lib = sys.modules['resources.lib']
    for name in ('json_rpc', 'variables', 'timing', 'backgroundthread',
                 'app', 'utils', 'plex_companion'):
        package_lib.__dict__.pop(name, None)

    spec = importlib.util.spec_from_file_location(
        'resources.lib.plex_companion.playstate', COMPANION_DIR / 'playstate.py')
    module = importlib.util.module_from_spec(spec)
    sys.modules['resources.lib.plex_companion.playstate'] = module
    spec.loader.exec_module(module)
    return module


PLAYER_TYPES = {0: 'audio', 1: 'video', 2: 'picture'}


def players(*playerids):
    """Active players in the shape json_rpc.get_players() returns"""
    return {PLAYER_TYPES[playerid]: {'playerid': playerid,
                                     'type': PLAYER_TYPES[playerid]}
            for playerid in playerids}


def message(state, time_ms, rating_key='100'):
    xml = etree.Element('MediaContainer')
    etree.SubElement(xml, 'Timeline', attrib={'type': 'music',
                                              'state': 'stopped'})
    etree.SubElement(xml, 'Timeline', attrib={
        'type': 'video', 'state': state, 'time': str(time_ms),
        'ratingKey': rating_key, 'key': '/library/metadata/%s' % rating_key})
    etree.SubElement(xml, 'Timeline', attrib={'type': 'photo',
                                              'state': 'stopped'})
    return xml


class CompanionPlaystateTimelineTests(unittest.TestCase):
    def setUp(self):
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        import resources.lib as package
        saved = dict(vars(package))

        def restore():
            for name in list(vars(package)):
                if name not in saved:
                    delattr(package, name)
            for name, value in saved.items():
                setattr(package, name, value)
        self.addCleanup(restore)
        self.sent = []
        self.playstate = load_playstate(self.sent)
        self.clock = [1000.0]
        self.playstate.monotonic = lambda: self.clock[0]
        self.mgr = self.playstate.PlaystateMgr(companion_enabled=False)

    def _tick(self, state, time_ms, rating_key='100'):
        self.mgr.pms_timeline(players(1),
                              message(state, time_ms, rating_key))
        self.clock[0] += 1

    def _sent(self, key='time'):
        return [(params['state'], params.get(key)) for params in self.sent]

    def test_steady_playback_reports_every_ten_seconds_without_subscribers(self):
        for second in range(12):
            self._tick('playing', 60000 + second * 1000)

        self.assertEqual(self._sent(), [('playing', '60000'),
                                        ('playing', '70000')])

    def test_stop_reports_the_latest_position_not_the_last_sent_one(self):
        for second in range(5):
            self._tick('playing', 60000 + second * 1000)
        self.mgr.send_stop()

        # Only 60000 was sent while playing; the stop must not rewind the
        # PMS resume point to it
        video_stops = [params for params in self.sent
                       if params['state'] == 'stopped' and 'ratingKey' in params]
        self.assertEqual(len(video_stops), 1)
        self.assertEqual(video_stops[0]['time'], '64000')
        self.assertEqual(video_stops[0]['ratingKey'], '100')

    def test_shutdown_does_not_repeat_a_completed_session_stop(self):
        for playerid in (0, 1, 2):
            with self.subTest(playerid=playerid):
                self.sent.clear()
                self.mgr = self.playstate.PlaystateMgr(companion_enabled=False)
                playing = _stopped_timeline()
                playing[playerid].attrib.update(
                    state='playing', time='3865970', ratingKey='100')
                self.mgr.pms_timeline(players(playerid),
                                      playing)
                self.mgr.send_stop()
                first_stop = list(self.sent)

                # Another device can finish the movie before this shutdown.
                self.mgr.send_stop()

                self.assertEqual(self.sent, first_stop)
                self.assertEqual(first_stop[-1]['state'], 'stopped')
                self.assertEqual(first_stop[-1]['time'], '3865970')

    def test_stop_without_a_playback_session_sends_no_timeline(self):
        self.mgr.send_stop()

        self.assertEqual(self.sent, [])

    def test_failed_stop_keeps_the_latest_position_for_the_next_attempt(self):
        self._tick('playing', 60000)
        self._tick('playing', 61000)
        failure = self.playstate.requests.ConnectionError('offline')
        with patch.object(self.playstate, 'communicate', side_effect=failure):
            self.mgr.send_stop()
        self.mgr.send_stop()

        self.assertEqual(self._sent(), [('playing', '60000'),
                                        ('stopped', '61000')])
        self.mgr.send_stop()
        self.assertEqual(len(self.sent), 2)

    def test_rejected_stop_keeps_the_latest_position_for_the_next_attempt(self):
        self._tick('playing', 60000)
        self._tick('playing', 61000)
        with patch.object(self.playstate, 'communicate',
                          return_value=SimpleNamespace(ok=False)), \
                patch.object(self.playstate, 'log_error'):
            self.mgr.send_stop()
        self.mgr.send_stop()

        self.assertEqual(self._sent(), [('playing', '60000'),
                                        ('stopped', '61000')])

    def test_failed_stop_cannot_replay_at_a_later_shutdown(self):
        self._tick('playing', 60000)
        failure = self.playstate.requests.ConnectionError('offline')
        with patch.object(self.playstate, 'communicate', side_effect=failure):
            self.mgr.send_stop()
        self.clock[0] += 60
        self.mgr.send_stop()

        self.assertEqual(self._sent(), [('playing', '60000')])
        self.assertEqual(self.mgr.last_observed_pms_msg, {})

    def test_new_session_gets_a_new_stop_report_window(self):
        self._tick('playing', 60000)
        failure = self.playstate.requests.ConnectionError('offline')
        with patch.object(self.playstate, 'communicate', side_effect=failure):
            self.mgr.send_stop()
        self.clock[0] += 60
        self._tick('playing', 90000)
        self.mgr.send_stop()

        self.assertEqual(self._sent(), [('playing', '60000'),
                                        ('playing', '90000'),
                                        ('stopped', '90000')])

    def test_idle_loop_retries_a_failed_stop_without_waiting_for_shutdown(self):
        self.playstate.app.PLAYSTATE = SimpleNamespace(item=object())
        self.playstate.timing.unix_timestamp = lambda: self.clock[0]
        self.playstate.update_player_info = lambda players: None
        self.playstate.timeline = lambda players: message('playing', 60000)
        self.playstate.js.get_players = lambda: (
            players(1) if self.clock[0] == 1000 else {})
        self.mgr.gdm = SimpleNamespace(start=lambda: None)
        self.mgr._should_poll_playlists = lambda: False
        self.mgr.should_suspend = lambda: False
        self.mgr.should_cancel = lambda: self.clock[0] >= 1005
        self.mgr.sleep = lambda seconds: self.clock.__setitem__(
            0, self.clock[0] + seconds)
        communicate = self.playstate.communicate
        failed = []

        def fail_first_stop(method, url, **kwargs):
            if kwargs['params']['state'] == 'stopped' and not failed:
                failed.append(True)
                raise self.playstate.requests.ConnectionError('offline')
            return communicate(method, url, **kwargs)

        self.playstate.communicate = fail_first_stop
        self.mgr._run()

        self.assertEqual(self._sent(), [('playing', '60000'),
                                        ('stopped', '60000')])

    def test_idle_loop_waits_for_a_kodi_notification(self):
        import time
        changed = threading.Event()
        self.playstate.app.APP.kodi_playlists_changed = changed
        self.playstate.app.PLAYSTATE = SimpleNamespace(item=None)
        self.playstate.timing.unix_timestamp = time.monotonic
        asked = []
        self.playstate.js.get_players = lambda: asked.append(True) or {}
        self.mgr.gdm = SimpleNamespace(start=lambda: None)
        self.mgr._should_poll_playlists = lambda: changed.clear()
        self.mgr.should_suspend = lambda: False
        stop = threading.Event()
        self.mgr.should_cancel = stop.is_set
        self.mgr.sleep = time.sleep
        loop = threading.Thread(target=self.mgr._run, daemon=True)
        loop.start()
        try:
            time.sleep(1.5)
            # Not once a second while nothing plays
            self.assertEqual(len(asked), 1)
            changed.set()
            for _ in range(100):
                if len(asked) == 2:
                    break
                time.sleep(0.01)
            # Kodi reported a player change: ask at once
            self.assertEqual(len(asked), 2)
        finally:
            stop.set()
            changed.set()
            loop.join(5)
        self.assertFalse(loop.is_alive())

    def test_video_stop_is_sent_when_audio_starts_without_an_idle_tick(self):
        self._tick('playing', 60000)
        audio = _stopped_timeline()
        audio[0].attrib.update(state='playing', time='1000', ratingKey='200')
        self.mgr.pms_timeline(players(0), audio)
        self.clock[0] += 3600
        self.mgr.send_stop()

        self.assertEqual(self._sent('ratingKey'), [('playing', '100'),
                                                  ('stopped', '100'),
                                                  ('playing', '200'),
                                                  ('stopped', '200')])

    def test_non_plex_playback_retires_the_previous_plex_session(self):
        self.playstate.app.PLAYSTATE = SimpleNamespace(item=object())
        self.playstate.timing.unix_timestamp = lambda: self.clock[0]
        self.playstate.update_player_info = lambda players: None
        self.playstate.timeline = lambda players: message('playing', 60000)

        def active_players():
            if self.clock[0] > 1000:
                self.playstate.app.PLAYSTATE.item = None
            return players(1)

        self.playstate.js.get_players = active_players
        self.mgr.gdm = SimpleNamespace(start=lambda: None)
        self.mgr._should_poll_playlists = lambda: False
        self.mgr.should_suspend = lambda: False
        self.mgr.should_cancel = lambda: self.clock[0] >= 1005
        self.mgr.sleep = lambda seconds: self.clock.__setitem__(
            0, self.clock[0] + seconds)
        self.mgr._run()

        self.assertEqual(self._sent(), [('playing', '60000'),
                                        ('stopped', '60000')])

    def test_pause_resume_and_seek_are_reported_immediately(self):
        self._tick('playing', 60000)
        self._tick('paused', 61000)
        self._tick('paused', 61000)
        self._tick('playing', 61000)
        self._tick('playing', 900000)

        self.assertEqual(self._sent(), [('playing', '60000'),
                                        ('paused', '61000'),
                                        ('playing', '61000'),
                                        ('playing', '900000')])

    def test_companion_subscribers_get_the_one_second_cadence(self):
        self.mgr.subscribers = {'controller': object()}
        for second in range(3):
            self._tick('playing', 60000 + second * 1000)

        self.assertEqual(len(self.sent), 3)

    def test_stopping_listener_closes_port_for_rebind(self):
        with socket.socket() as reservation:
            reservation.bind(('127.0.0.1', 0))
            port = reservation.getsockname()[1]
        manager = self.playstate.PlaystateMgr(companion_enabled=True)
        first_server = None
        second_server = None

        with patch.object(self.playstate, 'ThreadedHTTPServer', HTTPServer), \
                patch.object(self.playstate, 'CompanionHandlerClassFactory',
                             return_value=BaseHTTPRequestHandler), \
                patch.object(self.playstate.v, 'COMPANION_PORT', port,
                             create=True):
            try:
                manager._start_webserver()
                first_server = manager.httpd
                with socket.create_connection(('127.0.0.1', port),
                                              timeout=1):
                    pass

                manager._stop_webserver()
                try:
                    manager._start_webserver()
                except OSError as error:
                    self.fail('Stopped listener blocked rebind: %s' % error)
                second_server = manager.httpd
                with socket.create_connection(('127.0.0.1', port),
                                              timeout=1):
                    pass
            finally:
                manager._stop_webserver()
                for server in (first_server, second_server):
                    if server is not None and server.socket.fileno() >= 0:
                        server.server_close()

    def test_busy_port_is_retried_instead_of_ending_the_thread(self):
        holder = socket.socket()
        holder.bind(('127.0.0.1', 0))
        holder.listen()
        port = holder.getsockname()[1]
        manager = self.playstate.PlaystateMgr(companion_enabled=True)

        with patch.object(self.playstate, 'ThreadedHTTPServer', HTTPServer), \
                patch.object(self.playstate, 'CompanionHandlerClassFactory',
                             return_value=BaseHTTPRequestHandler), \
                patch.object(self.playstate.v, 'COMPANION_PORT', port,
                             create=True):
            try:
                manager._start_webserver()
                self.assertIsNone(manager.httpd)

                holder.close()
                manager._start_webserver()
                self.assertIsNone(manager.httpd, 'retried before the delay')

                self.clock[0] += self.playstate.WEBSERVER_RETRY_DELAY
                manager._start_webserver()
                self.assertIsNotNone(manager.httpd)
                with socket.create_connection(('127.0.0.1', port),
                                              timeout=1):
                    pass
            finally:
                holder.close()
                server = manager.httpd
                manager._stop_webserver()
                if server is not None and server.socket.fileno() >= 0:
                    server.server_close()

    def test_failed_stop_report_still_closes_the_webserver(self):
        self.playstate.app.APP.register_thread = lambda thread: None
        self.playstate.app.APP.deregister_thread = lambda thread: None
        closed = []
        self.mgr._run = lambda: None
        self.mgr.close_connections = lambda: closed.append(True)

        def failing_stop():
            raise RuntimeError("Unknown addon id 'plugin.video.plexkodiconnect'.")
        self.mgr.send_stop = failing_stop

        with self.assertRaises(RuntimeError):
            self.mgr.run()
        self.assertEqual(closed, [True])


if __name__ == '__main__':
    unittest.main()
