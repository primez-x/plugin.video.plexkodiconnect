"""Plex Companion polling stops at once on cancel() and suspend()"""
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

import requests


REPO_ROOT = Path(__file__).resolve().parents[1]
COMPANION_PATH = REPO_ROOT / 'resources' / 'lib' / 'plex_companion'
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Seconds a request may take after abort(); a request that is not aborted
# takes READ_TIMEOUT
ABORT_SECONDS = 2
READ_TIMEOUT = 10


def stub(name, **attributes):
    module = types.ModuleType(name)
    for key, value in attributes.items():
        setattr(module, key, value)
    sys.modules[name] = module
    return module


def plain_session():
    session = requests.Session()
    # Ignore proxies of the test environment
    session.trust_env = False
    return session


class SilentServer(object):
    """
    TCP server that accepts connections and reads, but never answers: a TLS
    handshake or an HTTP request to the server waits forever
    """
    def __init__(self, test):
        self.listener = socket.socket()
        self.listener.bind(('127.0.0.1', 0))
        self.listener.listen(5)
        self.port = self.listener.getsockname()[1]
        self.received = threading.Event()
        self.connections = []
        test.addCleanup(self.close)
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.connections.append(conn)
            threading.Thread(target=self.read, args=(conn, ),
                             daemon=True).start()

    def read(self, conn):
        try:
            while conn.recv(4096):
                self.received.set()
        except OSError:
            pass

    def close(self):
        self.listener.close()
        for conn in self.connections:
            conn.close()


class AbortTests(unittest.TestCase):
    def setUp(self):
        modules = patch.dict(sys.modules)
        modules.start()
        self.addCleanup(modules.stop)
        for name in list(sys.modules):
            if name.startswith('resources.lib.plex_companion'):
                sys.modules.pop(name)
        package = importlib.import_module('resources.lib')
        attributes = dict(vars(package))
        self.addCleanup(self.restore, package, attributes)
        self.app = SimpleNamespace(
            APP=SimpleNamespace(stop_pkc=False),
            CONN=SimpleNamespace(server='http://127.0.0.1:1'))
        stub('resources.lib.app', **vars(self.app))
        stub('resources.lib.utils')
        stub('resources.lib.variables')
        companion = types.ModuleType('resources.lib.plex_companion')
        companion.__path__ = [str(COMPANION_PATH)]
        sys.modules['resources.lib.plex_companion'] = companion
        stub('resources.lib.plex_companion.processing',
             process_command=lambda cmd: None)
        stub('resources.lib.plex_companion.common',
             communicate=lambda method, url, **kwargs: method(url, **kwargs),
             log_error=lambda *args: None,
             create_requests_session=plain_session,
             b_ok_message=lambda: b'')
        self.polling = importlib.import_module(
            'resources.lib.plex_companion.polling')
        self.aborted = False

    @staticmethod
    def restore(module, attributes):
        for name in list(vars(module)):
            if name not in attributes:
                delattr(module, name)
        for name, value in attributes.items():
            setattr(module, name, value)

    def session(self, proxy=None):
        session = plain_session()
        if proxy:
            session.proxies = {'http': proxy, 'https': proxy}
        self.adapter = self.polling.AbortableAdapter(lambda: self.aborted)
        session.mount('http://', self.adapter)
        session.mount('https://', self.adapter)
        self.addCleanup(session.close)
        return session

    def request(self, session, url, abort_when):
        """
        Starts a GET request of url, aborts the request once abort_when is set
        and returns the seconds the request then still took
        """
        result = {}

        def get():
            try:
                session.get(url, timeout=(5, READ_TIMEOUT), verify=False)
            except requests.RequestException as error:
                result['error'] = error
            result['end'] = monotonic()
        thread = threading.Thread(target=get, daemon=True)
        thread.start()
        self.assertTrue(abort_when.wait(5))
        aborted = monotonic()
        self.aborted = True
        self.adapter.abort()
        thread.join(READ_TIMEOUT + 5)
        self.assertIn('error', result)
        return result['end'] - aborted

    def test_abort_ends_a_tls_handshake(self):
        server = SilentServer(self)
        # The server received the TLS ClientHello and never answers
        took = self.request(self.session(),
                            'https://127.0.0.1:%s/' % server.port,
                            server.received)
        self.assertLess(took, ABORT_SECONDS)

    def test_abort_ends_a_request_waiting_for_the_answer(self):
        server = SilentServer(self)
        took = self.request(self.session(),
                            'http://127.0.0.1:%s/' % server.port,
                            server.received)
        self.assertLess(took, ABORT_SECONDS)

    def test_abort_ends_a_request_through_a_proxy(self):
        proxy = SilentServer(self)
        took = self.request(self.session('http://127.0.0.1:%s' % proxy.port),
                            'http://pms.invalid:32400/', proxy.received)
        self.assertLess(took, ABORT_SECONDS)

    def test_request_after_abort_ends_at_once(self):
        server = SilentServer(self)
        session = self.session()
        self.aborted = True
        start = monotonic()
        with self.assertRaises(requests.RequestException):
            session.get('http://127.0.0.1:%s/' % server.port,
                        timeout=(5, READ_TIMEOUT))
        self.assertLess(monotonic() - start, ABORT_SECONDS)

    def test_connection_error_does_not_sleep_after_cancel(self):
        for stop in ('cancel', 'suspend'):
            with self.subTest(stop):
                polling = self.polling.Polling(None)
                # The next retry would wait 128 seconds
                polling._sleep_timer = self.polling.MAX_TIMEOUT
                getattr(polling, stop)()
                polling._is_not_asleep.wait = lambda timeout: self.fail(
                    'Sleeps %s seconds after %s()' % (timeout, stop))
                polling._on_connection_error()

    def test_cancel_during_the_poll_loop_ends_the_next_poll(self):
        # cancel() after the loop checked should_cancel(), before the poll
        # request starts
        polling = self.polling.Polling(None)
        server = SilentServer(self)
        self.app.CONN.server = 'http://127.0.0.1:%s' % server.port
        checks = []
        should_cancel = polling.should_cancel

        def cancel_after_the_check():
            result = should_cancel()
            checks.append(result)
            if len(checks) == 1:
                polling.cancel()
            return result
        polling.should_cancel = cancel_after_the_check
        self.addCleanup(polling.close_requests_session)
        start = monotonic()
        polling._run()
        self.assertLess(monotonic() - start, ABORT_SECONDS)


if __name__ == '__main__':
    unittest.main()
