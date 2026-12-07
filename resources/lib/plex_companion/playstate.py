#!/usr/bin/env python
# -*- coding: utf-8 -*-
from logging import getLogger
import requests
from threading import Thread
from time import monotonic

from .common import communicate, log_error, UUIDStr, Subscriber, timeline, \
    stopped_timeline, create_requests_session, proxy_params
from .playqueue import compare_playqueues
from .webserver import ThreadedHTTPServer, CompanionHandlerClassFactory
from .plexgdm import plexgdm

from .. import json_rpc as js
from .. import variables as v
from .. import backgroundthread
from .. import app
from .. import timing
from .. import utils
from .timeline_policy import PauseTimelineState, PlayingTimelineThrottle, \
    playlist_poll_due


# Disable annoying requests warnings
import requests.packages.urllib3
requests.packages.urllib3.disable_warnings()

log = getLogger('PLEX.companion.playstate')

TIMEOUT = (5, 5)
# Final reports belong to the stop event, never to a later idle shutdown.
STOP_REPORT_RETRY_WINDOW = 10

# How many seconds do we wait until we check again whether we are registered
# as a GDM Plex Companion Client?
GDM_COMPANION_CHECK = 120
# Seconds between attempts to bind the Companion port while another process
# (e.g. the previous PKC instance during an add-on update) still holds it
WEBSERVER_RETRY_DELAY = 10
# Seconds an idle PlaystateMgr waits for a Kodi player or playlist
# notification before the thread asks Kodi for the active players again
IDLE_WAIT_SECONDS = 5


def update_player_info(players):
    """
    Update the playstate info for other PKC "consumers"
    """
    for player in players.values():
        playerid = player['playerid']
        app.PLAYSTATE.player_states[playerid].update(js.get_player_props(playerid))
        app.PLAYSTATE.player_states[playerid].update(js.get_volume_and_muted())


class PlaystateMgr(backgroundthread.KillableThread):
    """
    If Kodi plays something, tell the PMS about it and - if a Companion client
    is connected - tell the PMS Plex Companion piece of the PMS about it.
    Also checks whether an intro is currently playing, enabling the user to
    skip it.
    """
    daemon = True

    def __init__(self, companion_enabled):
        self.companion_enabled = companion_enabled
        self.subscribers = dict()
        self.s = None
        self.httpd = None
        self.httpd_thread = None
        self.stopped_timeline = stopped_timeline()
        self.gdm = plexgdm()
        # Keep pause suppression independent from the last successful
        # timeline. A resumed request may fail after a long pause, but the
        # next pause must still reach Plex with its newer position.
        self.pause_timeline_state = {
            0: PauseTimelineState(),
            1: PauseTimelineState(),
            2: PauseTimelineState(),
        }
        # Steady playback is reported to the PMS every few seconds only,
        # unless Companion subscribers need the 1s cadence
        self.playing_timeline_throttle = {
            0: PlayingTimelineThrottle(),
            1: PlayingTimelineThrottle(),
            2: PlayingTimelineThrottle(),
        }
        # Latest timeline params per player, sent or held back. The final
        # 'stopped' report carries this position so the PMS resume point
        # stays as accurate as with 1s reporting.
        self.last_observed_pms_msg = {}
        self.stop_report_deadlines = {}
        self.last_playlist_poll = None
        self.webserver_retry_at = None
        super().__init__()

    def _start_webserver(self):
        if self.httpd is None and self.companion_enabled:
            if self.webserver_retry_at is not None and \
                    monotonic() < self.webserver_retry_at:
                return
            log.debug('Starting PKC Companion webserver on port %s', v.COMPANION_PORT)
            server_address = ('', v.COMPANION_PORT)
            HandlerClass = CompanionHandlerClassFactory(self)
            try:
                self.httpd = ThreadedHTTPServer(server_address, HandlerClass)
            except OSError as err:
                log.warning('Companion port %s is busy (%s), retrying in %ss',
                            v.COMPANION_PORT, err, WEBSERVER_RETRY_DELAY)
                self.webserver_retry_at = monotonic() + WEBSERVER_RETRY_DELAY
                return
            self.webserver_retry_at = None
            self.httpd.timeout = 10.0
            self.httpd_thread = Thread(target=self.httpd.serve_forever)
            self.httpd_thread.start()

    def _stop_webserver(self):
        server = self.httpd
        server_thread = self.httpd_thread
        if server is not None:
            log.debug('Shutting down PKC Companion webserver')
            try:
                server.shutdown()
            except AttributeError:
                # Ensure thread-safety
                pass
            if server_thread is not None:
                server_thread.join()
            server.server_close()
            self.httpd = None
            self.httpd_thread = None

    def _get_requests_session(self):
        if self.s is None:
            self.s = create_requests_session()
        return self.s

    def _close_requests_session(self):
        if self.s is not None:
            try:
                self.s.close()
            except AttributeError:
                # "thread-safety" - Just in case s was set to None in the
                # meantime
                pass
            self.s = None

    def close_connections(self):
        """May also be called from another thread"""
        with app.APP.lock_subscriber:
            self._stop_webserver()
            self._close_requests_session()
            self.subscribers = dict()

    def send_stop(self):
        """
        If we're still connected to a PMS, tells the PMS that playback stopped
        """
        self.pms_timeline(None, self.stopped_timeline)
        self.companion_timeline(self.stopped_timeline)

    def check_subscriber(self, cmd):
        if not cmd.get('clientIdentifier'):
            return
        uuid = UUIDStr(cmd.get('clientIdentifier'))
        with app.APP.lock_subscriber:
            if cmd.get('path') == '/player/timeline/unsubscribe':
                if uuid in self.subscribers:
                    log.debug('Stop Plex Companion subscription')
                    del self.subscribers[uuid]
            elif uuid not in self.subscribers:
                log.debug('Start new Plex Companion subscription')
                self.subscribers[uuid] = Subscriber(self, cmd=cmd)
            else:
                try:
                    self.subscribers[uuid].command_id = int(cmd.get('commandID'))
                except TypeError:
                    pass

    def subscribe(self, uuid, command_id, url):
        log.debug('New Plex Companion subscriber')
        with app.APP.lock_subscriber:
            self.subscribers[UUIDStr(uuid)] = Subscriber(self,
                                                         cmd=None,
                                                         uuid=uuid,
                                                         command_id=command_id,
                                                         url=url)

    def unsubscribe(self, uuid):
        log.debug('Unsubscribing Plex Companion client')
        with app.APP.lock_subscriber:
            try:
                del self.subscribers[UUIDStr(uuid)]
            except KeyError:
                pass

    def update_command_id(self, uuid, command_id):
        with app.APP.lock_subscriber:
            if uuid not in self.subscribers:
                return False
            self.subscribers[uuid].command_id = command_id
        return True

    def companion_timeline(self, message):
        state = 'stopped'
        for entry in message:
            if entry.get('state') != 'stopped':
                state = entry.get('state')
        with app.APP.lock_subscriber:
            for subscriber in self.subscribers.values():
                subscriber.send_timeline(message, state)

    def pms_timeline_per_player(self, playerid, message):
        """
        Sending the "normal", non-Companion playstate to the PMS works a bit
        differently
        """
        url = f'{app.CONN.server}/:/timeline'
        self._get_requests_session()
        current = message[playerid].attrib
        current_state = current.get('state')
        rearmed_paused_item = None
        pause_state = self.pause_timeline_state.setdefault(
            playerid, PauseTimelineState()
        )
        if current_state == 'paused':
            if pause_state.suppresses(current):
                return
        else:
            # Observing a resume re-arms the next pause before making network
            # I/O. If the resumed request fails, a later pause still reports
            # its new position instead of being suppressed by stale state.
            rearmed_paused_item = pause_state.observe(current)
            if rearmed_paused_item is not None:
                log.info('Observed %s timeline; re-armed pause reporting',
                         current_state)
        throttle = self.playing_timeline_throttle.setdefault(
            playerid, PlayingTimelineThrottle()
        )
        now = monotonic()
        if current_state != 'stopped':
            params = proxy_params()
            params.update(current)
            self.last_observed_pms_msg[playerid] = params
            self.stop_report_deadlines.pop(playerid, None)
            if (rearmed_paused_item is None and
                    not throttle.due(params, now,
                                     frequent=bool(self.subscribers))):
                return
        else:
            observed = self.last_observed_pms_msg.get(playerid)
            if observed is None:
                return
            deadline = self.stop_report_deadlines.setdefault(
                playerid, now + STOP_REPORT_RETRY_WINDOW)
            if now >= deadline:
                self.last_observed_pms_msg.pop(playerid, None)
                self.stop_report_deadlines.pop(playerid, None)
                log.warning('Discarding expired final playback report for '
                            'player %s', playerid)
                return
            params = dict(observed)
            params['state'] = 'stopped'
            throttle.reset()
        # Tell the PMS about our playstate progress
        try:
            req = communicate(self.s.get,
                              url,
                              timeout=TIMEOUT,
                              params=params)
        except requests.RequestException as error:
            log.error('Could not send the PMS timeline (%s)',
                      type(error).__name__)
            return
        except SystemExit:
            return
        if not req.ok:
            log_error(log.error, 'Failed reporting playback progress', req)
            return
        if current_state == 'stopped':
            # Retire the session after Plex accepts the final position.
            # A later shutdown must not overwrite another device's progress.
            self.last_observed_pms_msg.pop(playerid, None)
            self.stop_report_deadlines.pop(playerid, None)
        else:
            throttle.record_success(params, now)
        if current_state == 'paused':
            pause_state.record_success(current)
            log.info('Reported paused playback once; suppressing repeats '
                     'until playback state changes')
        elif current_state == 'playing' and rearmed_paused_item is not None:
            log.info('Reported resumed playback to PMS')

    def pms_timeline(self, players, message):
        if utils.cached_setting('enablePMSTimeline') == 'false':
            return
        if players:
            # players is keyed by Kodi player type; sessions by player id
            active = {player['playerid'] for player in players.values()}
            for playerid in set(self.last_observed_pms_msg).difference(active):
                self.pms_timeline_per_player(playerid, self.stopped_timeline)
        players = players if players else \
            {0: {'playerid': 0}, 1: {'playerid': 1}, 2: {'playerid': 2}}
        for player in players.values():
            self.pms_timeline_per_player(player['playerid'], message)

    def wait_while_suspended(self):
        should_shutdown = super().wait_while_suspended()
        if not should_shutdown:
            self._start_webserver()
        return should_shutdown

    def run(self):
        app.APP.register_thread(self)
        log.info("----===## Starting PlaystateMgr ##===----")
        try:
            self._run()
        finally:
            try:
                # Make sure we're telling the PMS that playback will stop
                self.send_stop()
            finally:
                # Close the webserver even if the report failed (e.g. during
                # an add-on update), or the port stays taken for the new PKC
                self.close_connections()
                app.APP.deregister_thread(self)
                log.info("----===## PlaystateMgr stopped ##===----")

    def _wait_for_kodi(self):
        """
        Waits while nothing plays until KodiMonitor reports a player or
        playlist change, instead of asking Kodi for the players every second
        """
        changed = getattr(app.APP, 'kodi_playlists_changed', None)
        if changed is None:
            self.sleep(1)
        else:
            changed.wait(IDLE_WAIT_SECONDS)

    def _wake(self):
        changed = getattr(app.APP, 'kodi_playlists_changed', None)
        if changed is not None:
            # Costs one extra comparison of the Kodi playlists
            changed.set()

    def cancel(self):
        super().cancel()
        self._wake()

    def suspend(self, block=False, timeout=None):
        super().suspend(timeout=timeout)
        self._wake()
        if block:
            super().suspend(block=True, timeout=timeout)

    def _should_poll_playlists(self):
        return playlist_poll_due(getattr(app.APP, 'kodi_playlists_changed', None),
                                 self.last_playlist_poll,
                                 monotonic())

    def _poll_playlists(self):
        self.last_playlist_poll = monotonic()
        with app.APP.lock_playqueues:
            for playqueue in app.PLAYQUEUES:
                kodi_pl = js.playlist_get_items(playqueue.playlistid)
                if playqueue.old_kodi_pl != kodi_pl:
                    if playqueue.id is None and (not app.SYNC.direct_paths or
                                                 app.PLAYSTATE.context_menu_play):
                        # Only initialize if directly fired up using
                        # direct paths. Otherwise let default.py do its
                        # magic
                        log.debug('Not yet initiating playback')
                    else:
                        # compare old and new playqueue
                        compare_playqueues(playqueue, kodi_pl)
                    playqueue.old_kodi_pl = list(kodi_pl)

    def _run(self):
        signaled_playback_stop = True
        self._start_webserver()
        self.gdm.start()
        last_check = timing.unix_timestamp()
        last_error, last_error_logged = None, 0
        while not self.should_cancel():
            try:
                if self.should_suspend():
                    self.close_connections()
                    if self.wait_while_suspended():
                        break
                # Bind the Companion port if an earlier attempt found it busy
                self._start_webserver()
                # Check for Kodi playlist changes first
                if self._should_poll_playlists():
                    self._poll_playlists()
                # Make sure we are registered as a player
                now = timing.unix_timestamp()
                if now - last_check > GDM_COMPANION_CHECK:
                    self.gdm.check_client_registration()
                    last_check = now
                # Then check for Kodi playback
                players = js.get_players()
                if not players and signaled_playback_stop:
                    self._wait_for_kodi()
                    continue
                elif not players:
                    # Playback has just stopped, need to tell Plex
                    self.send_stop()
                    signaled_playback_stop = not self.last_observed_pms_msg
                    self.sleep(1)
                    continue
                elif not app.PLAYSTATE.item:
                    # Not a Plex item currently playing
                    self.send_stop()
                    signaled_playback_stop = not self.last_observed_pms_msg
                    self.sleep(1)
                    continue
                else:
                    # Update the playstate info, such as playback progress
                    update_player_info(players)
                    try:
                        message = timeline(players)
                    except (TypeError, IndexError):
                        # We haven't had a chance to set the
                        # kodi_stream_index for the currently playing item.
                        # Just skip for now
                        self.sleep(1)
                        continue
                    else:
                        # Kodi will started with 'stopped' - make sure we're
                        # waiting here until we got something playing or on
                        # pause.
                        for entry in message:
                            if entry.get('state') != 'stopped':
                                break
                        else:
                            # Don't busy-spin JSON-RPC while Kodi is starting
                            # up
                            self.sleep(1)
                            continue
                        signaled_playback_stop = False
                # Send the playback progress info to the PMS
                self.pms_timeline(players, message)
                # Send the info to all Companion devices via the PMS
                self.companion_timeline(message)
                self.sleep(1)
            except Exception as err:
                # E.g. the Kodi player vanished between JSON-RPC calls.
                # Keep this thread alive; log identical errors at most
                # once per minute
                error = (type(err), str(err))
                now = timing.unix_timestamp()
                if error != last_error or now - last_error_logged > 60:
                    log.error('Error in playstate loop (%s), continuing',
                              type(err).__name__)
                    last_error, last_error_logged = error, now
                self.sleep(1)
