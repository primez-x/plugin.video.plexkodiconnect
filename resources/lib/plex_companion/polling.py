#!/usr/bin/env python
# -*- coding: utf-8 -*-
import logging
import socket
from threading import Lock

import requests
import requests.adapters

from .processing import process_command
from .common import communicate, log_error, create_requests_session, \
    b_ok_message

from .. import utils
from .. import backgroundthread
from .. import app

# Timeout (connection timeout, read timeout). The PMS holds a poll for about
# 20 seconds if it has nothing to tell us: wait longer than that. cancel() and
# suspend() shut down the socket of a running poll, so PKC still stops at once.
# Only the TCP connect (at most the connection timeout) cannot be interrupted
TIMEOUT = (5.0, 25.0)

# Max. timeout for the Polling: 2 ^ MAX_TIMEOUT
# Corresponds to 2 ^ 7 = 128 seconds
MAX_TIMEOUT = 7

log = logging.getLogger('PLEX.companion.polling')


def _shutdown(sock):
    if sock is None:
        return
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        # Already closed
        pass


class AbortableAdapter(requests.adapters.HTTPAdapter):
    """
    Lets another thread end the request of this adapter that waits for the
    PMS, also through a proxy: abort() shuts down the socket of the request.
    While should_abort() returns True, every socket this adapter connects or
    reuses is shut down at once, e.g. if abort() came before the socket
    existed
    """
    def __init__(self, should_abort):
        self.should_abort = should_abort
        self._lock = Lock()
        # The connection of the latest request
        self.connection = None
        # A duplicate of the socket of a connection still in the TLS
        # handshake. The TLS socket replaces the original socket only once the
        # handshake is done; a shutdown of the duplicate also ends the
        # handshake
        self._connecting = None
        super().__init__()

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self._make_abortable(self.poolmanager)

    def proxy_manager_for(self, proxy, **proxy_kwargs):
        new = proxy not in self.proxy_manager
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        if new:
            self._make_abortable(manager)
        return manager

    def _make_abortable(self, manager):
        adapter = self

        def abortable(pool_class):
            class Connection(pool_class.ConnectionCls):
                def _new_conn(self):
                    sock = super()._new_conn()
                    adapter._watch_connecting(sock)
                    return sock

                def connect(self):
                    try:
                        super().connect()
                    finally:
                        adapter._use(self, connected=True)

            class Pool(pool_class):
                ConnectionCls = Connection

                def _get_conn(self, *args, **kwargs):
                    conn = super()._get_conn(*args, **kwargs)
                    adapter._use(conn)
                    return conn
            return Pool

        manager.pool_classes_by_scheme = {
            scheme: abortable(pool_class)
            for scheme, pool_class in manager.pool_classes_by_scheme.items()}

    def _watch_connecting(self, sock):
        with self._lock:
            self._connecting = sock.dup()
            if self.should_abort():
                _shutdown(self._connecting)

    def _use(self, conn, connected=False):
        with self._lock:
            if connected and self._connecting is not None:
                self._connecting.close()
                self._connecting = None
            self.connection = conn
            if self.should_abort():
                _shutdown(conn.sock)

    def abort(self):
        """
        Shuts down the socket of the latest request, if still open. Make
        should_abort() return True before the call
        """
        with self._lock:
            _shutdown(self._connecting)
            _shutdown(getattr(self.connection, 'sock', None))


class Polling(backgroundthread.KillableThread):
    """
    Opens a GET HTTP connection to the current PMS (that will time-out PMS-wise
    after ~20 seconds) and listens for any commands by the PMS. Listening
    will cause this PKC client to be registered as a Plex Companien client.
    """
    daemon = True

    def __init__(self, playstate_mgr):
        self.s = None
        self._adapter = None
        # True from cancel() or suspend() on until the poll loop checks
        # should_cancel() and should_suspend() again: ends the poll
        self._aborted = False
        self.playstate_mgr = playstate_mgr
        self._sleep_timer = 0
        self.ok_msg = b_ok_message()
        super().__init__()

    def _get_requests_session(self):
        if self.s is None:
            log.debug('Creating new requests session')
            session = create_requests_session()
            self._adapter = AbortableAdapter(lambda: self._aborted)
            session.mount('http://', self._adapter)
            session.mount('https://', self._adapter)
            self.s = session
        return self.s

    def _abort_request(self):
        self._aborted = True
        adapter = self._adapter
        if adapter is not None:
            adapter.abort()

    def cancel(self):
        super().cancel()
        # End a poll waiting for the PMS right away
        self._abort_request()

    def suspend(self, block=False, timeout=None):
        super().suspend(timeout=timeout)
        # Do not keep the caller waiting for a poll to end
        self._abort_request()
        if block:
            super().suspend(block=True, timeout=timeout)

    def sleep(self, timeout):
        """
        Like KillableThread.sleep(), but does not sleep after cancel() or
        suspend() even if they came just before the sleep started
        """
        self._is_not_asleep.clear()
        if not (self.should_cancel() or self.should_suspend()):
            self._is_not_asleep.wait(timeout)
        self._is_not_asleep.set()

    def close_requests_session(self):
        try:
            self.s.close()
        except AttributeError:
            # "thread-safety" - Just in case s was set to None in the
            # meantime
            pass
        self.s = None

    def _unauthorized(self):
        """Puts this thread to sleep until e.g. a PMS changes wakes it up"""
        log.warn('We are not authorized to poll the PMS (http error 401). '
                 'Plex Companion will not work.')
        self.suspend()

    def _on_connection_error(self, req=None, error=None):
        if req:
            log_error(log.error, 'Error while contacting the PMS', req)
        if error:
            log.error('Error encountered: %s', type(error).__name__)
        self.sleep(2 ** self._sleep_timer)
        if self._sleep_timer < MAX_TIMEOUT:
            self._sleep_timer += 1

    def ok_message(self, command_id):
        url = f'{app.CONN.server}/player/proxy/response?commandID={command_id}'
        try:
            req = communicate(self.s.post, url, data=self.ok_msg,
                              timeout=TIMEOUT)
        except (requests.RequestException, SystemExit) as error:
            log.debug('Error replying with an OK message (%s)',
                      type(error).__name__)
            return
        if not req.ok:
            log_error(log.error, 'Error replying with OK message', req)

    def run(self):
        """
        Ensure that sockets will be closed no matter what
        """
        app.APP.register_thread(self)
        log.info("----===## Starting PollCompanion ##===----")
        try:
            self._run()
        finally:
            self.close_requests_session()
            app.APP.deregister_thread(self)
            log.info("----===## PollCompanion stopped ##===----")

    def _run(self):
        while True:
            # A cancel() or suspend() from now on ends the next poll
            self._aborted = False
            if self.should_cancel():
                break
            if self.should_suspend():
                self.close_requests_session()
                if self.wait_while_suspended():
                    break
            # See if there's anything we need to process
            # timeout=1 will cause the PMS to "hold" the connection for approx
            # 20 seconds. This will BLOCK requests - not something we can
            # circumvent.
            url = app.CONN.server + '/player/proxy/poll?timeout=1'
            self._get_requests_session()
            try:
                req = communicate(self.s.get, url, timeout=TIMEOUT)
            except (requests.exceptions.ProxyError,
                    requests.exceptions.SSLError) as error:
                self._on_connection_error(req=None, error=error)
                continue
            except (requests.ConnectionError,
                    requests.Timeout,
                    requests.exceptions.ChunkedEncodingError):
                # Expected due to timeout and the PMS not having to reply
                # No command received from the PMS - try again immediately
                continue
            except requests.RequestException as error:
                self._on_connection_error(req=None, error=error)
                continue
            except SystemExit:
                # We need to quit PKC entirely
                break

            # Sanity checks
            if req.status_code == 401:
                # We can't reach a PMS that is not in the local LAN
                # This might even lead to e.g. cloudflare blocking us, thinking
                # we're staging a DOS attach
                self._unauthorized()
                continue
            elif not req.ok:
                self._on_connection_error(req=req, error=None)
                continue
            elif not ('content-type' in req.headers
                    and 'xml' in req.headers['content-type']):
                self._on_connection_error(req=req, error=None)
                continue

            if not req.text:
                # Means the connection timed-out (usually after 20 seconds),
                # because there was no command from the PMS or a client to
                # remote-control anything no the PKC-side
                # Received an empty body, but still header Content-Type: xml
                continue

            # Parsing
            try:
                xml = utils.etree.fromstring(req.content)
                cmd = xml[0]
                if len(xml) > 1:
                    # We should always just get ONE command per message
                    raise IndexError()
            except (utils.ParseError, IndexError):
                log.error('Could not parse the PMS xml:')
                self._on_connection_error(req=req, error=None)
                continue

            # Do the work
            log.debug('Received a Plex Companion command from the PMS:')
            self.playstate_mgr.check_subscriber(cmd)
            if process_command(cmd):
                self.ok_message(cmd.get('commandID'))
            self._sleep_timer = 0
