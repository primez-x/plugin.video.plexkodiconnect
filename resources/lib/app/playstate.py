#!/usr/bin/env python
# -*- coding: utf-8 -*-
class PlayState(object):
    # "empty" dict for the PLAYER_STATES above. Use copy.deepcopy to duplicate!
    template = {
        'type': None,
        'time': {
            'hours': 0,
            'minutes': 0,
            'seconds': 0,
            'milliseconds': 0},
        'totaltime': {
            'hours': 0,
            'minutes': 0,
            'seconds': 0,
            'milliseconds': 0},
        'speed': 0,
        'shuffled': False,
        'repeat': 'off',
        'position': None,
        'playlistid': None,
        'currentvideostream': -1,
        'currentaudiostream': -1,
        'subtitleenabled': False,
        'currentsubtitle': -1,
        'file': None,
        'kodi_id': None,
        'kodi_type': None,
        'plex_id': None,
        'plex_type': None,
        'container_key': None,
        'volume': 100,
        'muted': False,
        'playmethod': None,
        # True if Kodi played the file of its library item itself, without
        # PKC's add-on paths (plugin://)
        'kodi_direct_path': False,
        'playcount': None,
        'external_player': False,  # bool - xbmc.Player().isExternalPlayer()
        'markers': [],
        'markers_hidden': {},
        'first_credits_marker': None,
        'final_credits_marker': None,
        'upnext_signal_sent': False,  # Track if Up Next has a next episode
        'upnext_replaces_credit_skip': False
    }

    def __init__(self):
        # Kodi player states - here, initial values are set
        self.player_states = {
            0: {},
            1: {},
            2: {}
        }
        self.played_info = {}

        # Currently playing PKC item, a PlaylistItem()
        self.item = None
        # (PlaylistItem, monotonic time) of the item whose playback just ended
        # while an Up Next handoff for it was pending. Up Next may only invoke
        # the next episode after Kodi stopped (e.g. rewatching a watched
        # episode), when self.item has already been reset
        self.ended_upnext_outgoing = None

        # Was the playback initiated by the user using the Kodi context menu?
        self.context_menu_play = False
        # Set by context menu - shall we force-transcode the next playing item?
        self.force_transcode = False
        # Which Kodi player is/has been active? (either int 1, 2 or 3)
        self.active_players = set()
