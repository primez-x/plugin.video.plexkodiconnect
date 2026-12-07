"""Plex Companion GDM discovery: no polling, answers at once, stops at once"""
import importlib
import socket
import sys
import threading
import types
import unittest
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import patch


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def stub(name, **attributes):
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    sys.modules[name] = module
    return module


class KillableThread(threading.Thread):
    """The parts of backgroundthread.KillableThread plexgdm uses"""
    def __init__(self):
        super().__init__(daemon=True)
        self._canceled = False
        self._suspended = False
        self.sleeps = []

    def should_cancel(self):
        return self._canceled

    def cancel(self):
        self._canceled = True

    def should_suspend(self):
        return self._suspended

    def suspend(self, block=False, timeout=None):
        self._suspended = True

    def wait_while_suspended(self):
        return self.should_cancel()

    def sleep(self, timeout):
        self.sleeps.append(timeout)


def load_plexgdm():
    patcher = patch.dict(sys.modules)
    patcher.start()
    stub('resources.lib.downloadutils', DownloadUtils=object)
    stub('resources.lib.backgroundthread', KillableThread=KillableThread)
    settings = {'companionUpdatePort': '0', 'plexCompanion': 'true'}
    stub('resources.lib.utils', settings=lambda key: settings[key])
    stub('resources.lib.app', APP=SimpleNamespace(
        register_thread=lambda thread: None,
        deregister_thread=lambda thread: None))
    stub('resources.lib.variables', PKC_MACHINE_IDENTIFIER='id',
         DEVICENAME='Kodi', COMPANION_PORT=3005, ADDON_NAME='PKC',
         ADDON_VERSION='4')
    package = types.ModuleType('resources.lib.plex_companion')
    package.__path__ = [str(REPO_ROOT / 'resources' / 'lib' /
                            'plex_companion')]
    sys.modules['resources.lib.plex_companion'] = package
    module = importlib.import_module('resources.lib.plex_companion.plexgdm')
    return module, patcher


class PlexGDMTests(unittest.TestCase):
    def setUp(self):
        self.module, patcher = load_plexgdm()
        self.addCleanup(patcher.stop)
        gdm = self.module.plexgdm()
        # Keep the registration messages off the network
        gdm.client_register_group = ('127.0.0.1', 9)
        self.gdm = gdm
        self.bound = threading.Event()
        setup_socket = gdm.setup_socket

        def setup():
            bound = setup_socket()
            self.bound.set()
            return bound
        gdm.setup_socket = setup
        gdm.start()
        self.assertTrue(self.bound.wait(5))
        self.addCleanup(self.stop)

    def stop(self):
        self.gdm.cancel()
        self.gdm.join(5)

    def test_discovery_request_is_answered_without_polling(self):
        client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(client.close)
        client.settimeout(5)
        port = self.gdm.socket.getsockname()[1]
        started = monotonic()
        client.sendto(b'M-SEARCH * HTTP/1.0\n', ('127.0.0.1', port))

        answer, _ = client.recvfrom(1024)

        self.assertTrue(answer.startswith(b'HTTP/1.0 200 OK'))
        self.assertLess(monotonic() - started, 0.4)
        # The thread blocks on the socket instead of sleeping between reads
        self.assertEqual(self.gdm.sleeps, [])

    def test_cancel_stops_the_waiting_thread_at_once(self):
        started = monotonic()
        self.gdm.cancel()
        self.gdm.join(5)

        self.assertFalse(self.gdm.is_alive())
        self.assertLess(monotonic() - started, 1)



class PlexGDMSocketErrorTests(unittest.TestCase):
    def setUp(self):
        self.module, patcher = load_plexgdm()
        self.addCleanup(patcher.stop)

    def run_with_errors(self, errors):
        """Runs the GDM loop while recvfrom() raises errors, one each"""
        gdm = self.module.plexgdm()
        pending = list(errors)

        class FailingSocket(object):
            def sendto(self, data, address):
                pass

            def getsockname(self):
                return ('0.0.0.0', 32412)

            def recvfrom(self, size):
                error = pending.pop(0)
                if not pending:
                    gdm.cancel()
                raise error

        def setup_socket():
            gdm.socket = FailingSocket()
            return True
        gdm.setup_socket = setup_socket
        gdm.teardown_socket = lambda: None
        gdm._run()
        return gdm.sleeps

    def test_socket_error_does_not_spin(self):
        # E.g. the network went down: do not busy-loop on the socket
        self.assertEqual(
            self.run_with_errors([OSError('Network is unreachable')] * 3),
            [0.5] * 3)

    def test_timeout_waits_again_at_once(self):
        self.assertEqual(self.run_with_errors([socket.timeout()] * 3), [])


if __name__ == '__main__':
    unittest.main()
