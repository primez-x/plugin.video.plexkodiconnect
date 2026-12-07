#!/usr/bin/env python
# -*- coding: utf-8 -*-
import time
from logging import getLogger

import xbmc

from .windows.skip_marker import SkipMarkerDialog
from . import app, skip_marker_state, utils, variables as v

LOG = getLogger('PLEX.skipmarkers')


# How many seconds before the (adjusted) marker start to begin the auto-skip
# countdown. During this window the dialog shows a live countdown; if the
# user does nothing the skip fires when it reaches zero. Clicking cancels.
AUTO_SKIP_COUNTDOWN_SECONDS = 10.0
COUNTDOWN_CHECK_INTERVAL_SECONDS = 0.033
UNKNOWN_PLAYBACK_SPEED_RECHECK_SECONDS = 5.0

# Supported types of markers that can be skipped; values here will be
# displayed to the user when skipping is available
MARKERS = {
    'intro': (utils.lang(30525), 'enableSkipIntro', 'enableAutoSkipIntro'),  # Skip intro
    'credits': (utils.lang(30526), 'enableSkipCredits', 'enableAutoSkipCredits'),  # Skip credits
    'commercial': (utils.lang(30530), 'enableSkipCommercials', 'enableAutoSkipCommercials'),  # Skip commercial
}

_MISSING = object()
_RUNTIME = {
    'next_check_at': 0.0,
    'last_result': False,
    'countdown_visible': False,
    'settings': None,
    'marker_signature': None,
    'prepared_markers': None,
    'credit_popup_suppressed': None,
    'published_properties': {},
}


def _safe_setting(key, default=''):
    # Read in the service only: cached until the PKC settings change
    try:
        return utils.cached_setting(key)
    except Exception:
        return default


def _safe_float(value, default):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _load_runtime_settings():
    settings = _RUNTIME['settings']
    if settings is not None:
        return settings

    settings = {
        'start_offset': _safe_float(
            _safe_setting('skipIntroStartOffset'), 5.0),
        'end_offset': _safe_float(
            _safe_setting('skipIntroEndOffset'), 8.0),
        'auto_hide_seconds': 0,
        'markers': {},
    }
    if _safe_setting('enableAutoHideSkip') == 'true':
        settings['auto_hide_seconds'] = max(
            0, _safe_int(_safe_setting('enableAutoHideSkipTime'), 0))
    for typus, definition in MARKERS.items():
        settings['markers'][typus] = {
            'enabled': _safe_setting(definition[1]) == 'true',
            'auto_skip': _safe_setting(definition[2]) == 'true',
        }
    _RUNTIME['settings'] = settings
    return settings


def _markers_signature(markers):
    try:
        return tuple(tuple(marker) for marker in markers)
    except (TypeError, ValueError):
        return None


def _countdown_start(marker_start):
    """Wall-clock playback position at which the auto-skip countdown begins."""
    return max(0.0, marker_start - AUTO_SKIP_COUNTDOWN_SECONDS)


def _prepared_markers(markers):
    signature = _markers_signature(markers)
    if signature == _RUNTIME['marker_signature']:
        return _RUNTIME['prepared_markers'] or ()

    settings = _load_runtime_settings()
    prepared = []
    for start, end, typus, _ in markers:
        definition = MARKERS.get(typus)
        marker_settings = settings['markers'].get(typus)
        if definition is None or not marker_settings or not marker_settings['enabled']:
            continue
        adjusted_start = start + settings['start_offset']
        adjusted_end = end + settings['end_offset']
        prepared.append({
            'type': typus,
            'definition': definition,
            'start': adjusted_start,
            'end': adjusted_end,
            'trigger_start': (
                _countdown_start(adjusted_start)
                if marker_settings['auto_skip'] else adjusted_start),
            'auto_skip': marker_settings['auto_skip'],
        })
    _RUNTIME['marker_signature'] = signature
    _RUNTIME['prepared_markers'] = prepared
    _RUNTIME['credit_popup_suppressed'] = None
    return prepared


def _set_marker_properties(properties, force=False):
    published = _RUNTIME['published_properties']
    for key, value in properties.items():
        if not force and published.get(key, _MISSING) == value:
            continue
        utils.setGlobalProperty('skip_marker.%s' % key, value)
        published[key] = value


def _clear_marker_properties(force=False):
    _set_marker_properties(skip_marker_state.clear_properties(), force=force)


def reset_schedule():
    """
    Invalidate marker scheduling after a seek, pause or resume. Keeps the
    skip marker settings: they did not change
    """
    _RUNTIME['next_check_at'] = 0.0
    _RUNTIME['last_result'] = False
    _RUNTIME['countdown_visible'] = False
    _RUNTIME['marker_signature'] = None
    _RUNTIME['prepared_markers'] = None
    _RUNTIME['credit_popup_suppressed'] = None


def reset_runtime(clear_properties=False):
    """
    Invalidate marker scheduling and the skip marker settings after a
    playback or settings transition
    """
    if clear_properties:
        clear_properties_map = skip_marker_state.clear_properties()
        _set_marker_properties(clear_properties_map, force=True)
        _RUNTIME['published_properties'] = dict(clear_properties_map)
    reset_schedule()
    _RUNTIME['settings'] = None


def _marker_start_offset():
    """User-tunable trigger offset (setting skipIntroStartOffset)."""
    return _load_runtime_settings()['start_offset']


def _marker_end_offset():
    """User-tunable landing offset (setting skipIntroEndOffset)."""
    return _load_runtime_settings()['end_offset']


def _auto_hide_seconds():
    return _load_runtime_settings()['auto_hide_seconds']


def _publish_marker_state(marker_type, marker_message, marker_end, creation_time, progress,
                          toast_visible=True, auto_hide_seconds=None, auto_skip=False):
    _set_marker_properties(skip_marker_state.build_properties(
        marker_type=marker_type,
        marker_message=marker_message,
        marker_end=marker_end,
        creation_time=creation_time,
        progress=progress,
        auto_hide_seconds=auto_hide_seconds if auto_hide_seconds is not None else _auto_hide_seconds(),
        toast_visible=toast_visible,
        auto_skip=auto_skip))


def _creation_walltime(dialog, playback_progress, current_walltime):
    creation_walltime = getattr(dialog, 'creation_walltime', None)
    if creation_walltime is not None:
        return creation_walltime

    creation_progress = getattr(dialog, 'creation_time', None)
    if creation_progress is None:
        return current_walltime
    elapsed_playback = max(0.0, float(playback_progress) - float(creation_progress))
    return current_walltime - elapsed_playback


def _should_skip_credits_popup():
    """
    Returns True if we should suppress the PKC credits popup.
    This happens when Up Next is enabled AND found a next episode.
    If there's no next episode (last episode), we still show PKC credits popup.
    """
    if not xbmc.getCondVisibility('System.AddonIsEnabled(service.upnext)'):
        return False

    # Suppress this control only when Up Next has a next episode and is using
    # the Plex marker as its trigger. A normal time-from-end Up Next signal is
    # independent and must not hide PKC's credits control.
    with app.APP.lock_playqueues:
        if len(app.PLAYSTATE.active_players) != 1:
            return False
        playerid = list(app.PLAYSTATE.active_players)[0]
        player_state = app.PLAYSTATE.player_states.get(playerid, {})
        return player_state.get('upnext_replaces_credit_skip', False)


def skip_markers(markers, markers_hidden, progress=None):
    if progress is None:
        try:
            progress = app.APP.player.getTime()
        except RuntimeError:
            # XBMC is not playing any media file yet
            return False

    within_marker = None
    marker_definition = None
    marker_start = None
    marker_end = None
    is_auto_skip = False
    prepared_markers = _prepared_markers(markers)
    if (
        _RUNTIME['credit_popup_suppressed'] is None
        and any(marker['type'] == 'credits' for marker in prepared_markers)
    ):
        _RUNTIME['credit_popup_suppressed'] = _should_skip_credits_popup()

    for marker in prepared_markers:
        typus = marker['type']
        if typus == 'credits' and _RUNTIME['credit_popup_suppressed']:
            continue
        start = marker['start']
        end = marker['end']
        marker_definition = marker['definition']
        auto_skip = marker['auto_skip']
        trigger_start = marker['trigger_start']
        # The "-1" is important since timestamps/seeks are not exact and
        # we could end up in an endless loop within start & end
        # see https://github.com/croneter/PlexKodiConnect/issues/2002
        if trigger_start <= progress < end - 1:
            within_marker = typus
            marker_start = start
            marker_end = end
            is_auto_skip = auto_skip
            break
        elif typus in markers_hidden:
            # reset the marker when escaping its time window
            # this allows the skip button to show again if you rewind
            del markers_hidden[typus]

    if within_marker is None:
        if app.APP.skip_markers_dialog is not None:
            app.APP.skip_markers_dialog.close()
            app.APP.skip_markers_dialog = None
        _clear_marker_properties()
        return False

    # ---- We are within a marker window ----
    current_walltime = time.monotonic()

    if within_marker in markers_hidden:
        # The user dismissed or cancelled this marker; keep it available to
        # skins that expose skip controls in the OSD, but don't show toast.
        _publish_marker_state(within_marker, marker_definition[0], marker_end,
                              marker_start, progress, toast_visible=False,
                              auto_skip=is_auto_skip)
        return False

    # ------------------------------------------------------------------
    # Auto-skip mode: countdown dialog, label "Skipping in...", then skip
    # ------------------------------------------------------------------
    if is_auto_skip:
        cd_start = _countdown_start(marker_start)
        auto_skip_label = utils.lang(39729)  # "Skipping in..."

        if progress >= marker_start:
            # Countdown has expired - fire the skip now.
            # marker_end is already offset. Mark as hidden to prevent
            # re-trigger loop: seeks are imprecise and may land inside the
            # marker window.
            LOG.info('Auto-skipping %s marker, seeking to %s',
                     within_marker, marker_end)
            markers_hidden[within_marker] = True
            app.APP.player.seekTime(marker_end)
            if app.APP.skip_markers_dialog is not None:
                app.APP.skip_markers_dialog.close()
                app.APP.skip_markers_dialog = None
            _clear_marker_properties()
            return True

        # Countdown phase - show/manage the dialog
        if app.APP.skip_markers_dialog is None:
            app.APP.skip_markers_dialog = SkipMarkerDialog(
                'script-plex-skip_marker.xml',
                v.ADDON_PATH,
                'default',
                '1080i',
                marker_message=auto_skip_label,
                marker_end=marker_end,
                creation_time=cd_start,
                creation_walltime=current_walltime,
                auto_skip=True)
            app.APP.skip_markers_dialog.show()

        # Check if user cancelled by clicking the dialog
        if getattr(app.APP.skip_markers_dialog, 'on_hold', False):
            markers_hidden[within_marker] = True
            app.APP.skip_markers_dialog.close()
            app.APP.skip_markers_dialog = None
            _publish_marker_state(within_marker, marker_definition[0], marker_end,
                                  marker_start, progress, toast_visible=False,
                                  auto_skip=True)
            return False

        # Publish live countdown properties (remaining seconds, progress bar)
        _publish_marker_state(within_marker, marker_definition[0], marker_end,
                              cd_start, progress,
                              auto_hide_seconds=AUTO_SKIP_COUNTDOWN_SECONDS,
                              toast_visible=True, auto_skip=True)
        return True

    # ------------------------------------------------------------------
    # Manual skip mode: persistent "Skip intro" button for the entire
    # marker window. No countdown, no auto-hide.
    # ------------------------------------------------------------------
    if app.APP.skip_markers_dialog is None:
        # WARNING: This Dialog only seems to work if called from the main
        # thread. Otherwise, onClick and onAction won't work
        app.APP.skip_markers_dialog = SkipMarkerDialog(
            'script-plex-skip_marker.xml',
            v.ADDON_PATH,
            'default',
            '1080i',
            marker_message=marker_definition[0],
            marker_end=marker_end,
            creation_time=progress,
            creation_walltime=current_walltime)
        app.APP.skip_markers_dialog.show()

    # Publish state without countdown (auto_hide_seconds=0 -> empty countdown
    # properties -> skin hides badge and progress fill).
    _publish_marker_state(within_marker, marker_definition[0], marker_end,
                          marker_start, progress,
                          auto_hide_seconds=0,
                          toast_visible=True, auto_skip=False)
    # The dialog is persistent, but no fast countdown repaint is needed.
    return False


def skip_active_marker():
    try:
        marker_end = float(utils.getGlobalProperty('skip_marker.end'))
    except (TypeError, ValueError):
        return False
    LOG.info('Manual skip marker, seeking to %s', marker_end)
    app.APP.player.seekTime(marker_end)
    if app.APP.skip_markers_dialog is not None:
        app.APP.skip_markers_dialog.close()
        app.APP.skip_markers_dialog = None
    _clear_marker_properties()
    reset_schedule()
    return True


def _playback_speed():
    with app.APP.lock_playqueues:
        if len(app.PLAYSTATE.active_players) != 1:
            return 0.0
        playerid = list(app.PLAYSTATE.active_players)[0]
        state = app.PLAYSTATE.player_states.get(playerid, {})
        try:
            return float(state.get('speed', 1.0))
        except (TypeError, ValueError):
            return 1.0


def _schedule_next_check(progress, prepared_markers, active_marker):
    now = time.monotonic()
    if _RUNTIME['countdown_visible']:
        _RUNTIME['next_check_at'] = now + COUNTDOWN_CHECK_INTERVAL_SECONDS
        return
    if active_marker is not None:
        next_progress = max(progress, active_marker['end'] - 1.0)
    else:
        future_starts = [
            marker['trigger_start']
            for marker in prepared_markers
            if marker['trigger_start'] > progress
        ]
        if not future_starts:
            _RUNTIME['next_check_at'] = float('inf')
            return
        next_progress = min(future_starts)

    delta = max(0.0, next_progress - progress)
    speed = _playback_speed()
    if speed <= 0.0:
        _RUNTIME['next_check_at'] = now + UNKNOWN_PLAYBACK_SPEED_RECHECK_SECONDS
    else:
        _RUNTIME['next_check_at'] = now + max(
            COUNTDOWN_CHECK_INTERVAL_SECONDS, delta / speed)


def check():
    """
    Called by the service main loop, which also receives Kodi's
    notifications: never waits for the playqueue lock. The playback event
    thread holds the lock while a playback starts or stops, and possibly
    while the thread waits for the PMS. Then the next call checks again.
    """
    now = time.monotonic()
    if now < _RUNTIME['next_check_at']:
        return _RUNTIME['last_result']
    if not app.APP.lock_playqueues.acquire(False):
        return _RUNTIME['last_result']
    try:
        # Keep the lock: a playback start or stop must not reset the marker
        # state while this check writes the state
        return _check(now)
    finally:
        app.APP.lock_playqueues.release()


def _check(now):
    if len(app.PLAYSTATE.active_players) != 1:
        _RUNTIME['last_result'] = False
        _RUNTIME['countdown_visible'] = False
        _RUNTIME['next_check_at'] = float('inf')
        return False
    playerid = list(app.PLAYSTATE.active_players)[0]
    markers = app.PLAYSTATE.player_states[playerid]['markers']
    markers_hidden = app.PLAYSTATE.player_states[playerid]['markers_hidden']
    if not markers:
        _RUNTIME['last_result'] = False
        _RUNTIME['countdown_visible'] = False
        _RUNTIME['next_check_at'] = float('inf')
        return False

    try:
        progress = app.APP.player.getTime()
    except RuntimeError:
        _RUNTIME['last_result'] = False
        _RUNTIME['countdown_visible'] = False
        _RUNTIME['next_check_at'] = now + UNKNOWN_PLAYBACK_SPEED_RECHECK_SECONDS
        return False

    prepared_markers = _prepared_markers(markers)
    result = skip_markers(markers, markers_hidden, progress=progress)
    active_marker = None
    for marker in prepared_markers:
        if marker['trigger_start'] <= progress < marker['end'] - 1.0:
            active_marker = marker
            break
    _RUNTIME['last_result'] = bool(result)
    _RUNTIME['countdown_visible'] = bool(result)
    _schedule_next_check(progress, prepared_markers, active_marker)
    return bool(result)
