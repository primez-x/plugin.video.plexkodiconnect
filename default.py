# -*- coding: utf-8 -*-
from time import perf_counter

STARTED_AT = perf_counter()

import logging  # noqa: E402
from contextlib import nullcontext  # noqa: E402
from sys import argv  # noqa: E402
from urllib.parse import parse_qsl, urlencode  # noqa: E402

import xbmc  # noqa: E402
import xbmcgui  # noqa: E402
import xbmcplugin  # noqa: E402

if __name__ == "__main__":
    import os
    import sys
    import xbmcaddon

    current_version = xbmcaddon.Addon("plugin.video.plexkodiconnect").getAddonInfo("version")
    if getattr(sys, "_pkc_invoker_version", None) != current_version:
        # Kodi can retain imported modules in a reused invoker after an add-on update.
        source_prefix = os.path.dirname(os.path.abspath(__file__)) + os.sep
        for module_name, module in tuple(sys.modules.items()):
            module_file = getattr(module, "__file__", None)
            if module_name != "__main__" and isinstance(module_file, str) and module_file.startswith(source_prefix):
                sys.modules.pop(module_name, None)
        sys._pkc_invoker_version = current_version

from resources.lib import utils, transfer, variables as v, loghandler  # noqa: E402
from resources.lib import listing_timer  # noqa: E402

loghandler.config()
LOG = logging.getLogger("PLEX.default")


WATCHLIST_ACTION_MODES = frozenset(
    (
        "watchlist_add_key",
        "watchlist_remove_key",
        "watchlist_add_tmdb",
        "watchlist_remove_tmdb",
        "watchlist_status_key",
        "watchlist_status_tmdb",
        "watchlist_status_search",
        "watchlist_add_search",
        "watchlist_remove_search",
    )
)


def _watchlist():
    """Imported per mode - most modes (e.g. play, widgets) never need it."""
    from resources.lib import watchlist

    return watchlist


def _enqueue_watchlist_detail(command, request):
    if request is not None:
        transfer.plex_command("%s?%s" % (command, urlencode(request)))


def triage(mode, params, path, arguments, itemid):
    if mode in ("watchlist_status_key", "watchlist_add_key", "watchlist_remove_key") and params.get("guid"):
        from resources.lib import plex_discover

        kind = "show" if params.get("plex_type") == "tvshow" else params.get("plex_type")
        key = plex_discover._rating_key_from_guid(params["guid"], kind)
        if not key:
            return
        if mode == "watchlist_status_key":
            identity = _watchlist().DETAIL_IDENTITY
            if utils.window(identity) != "guid." + params["guid"]:
                return
            utils.window(identity, value="plex." + key)
        params["rating_key"] = key
    if path.startswith('plugin://plugin.video.plexkodiconnect/starlight/'):
        from resources.lib import starlight

        starlight.dispatch(path, params)
        return
    if mode in ("discover_reviews", "discover_lists", "discover_list",
                "discover_review_show", "discover_favourites_select"):
        from resources.lib import app

        app.init(entrypoint=True)
    if mode in ("discover_review_show", "discover_favourites_select"):
        from resources.lib import entrypoint

        if mode == "discover_review_show":
            entrypoint.discover_review_show(params)
        else:
            entrypoint.discover_favourites_select()
        return
    elif mode == "play":
        play()
        return
    elif mode == "plex_node":
        play()
        return
    elif mode == "route_to_extras":
        # Hack so we can store this path in the Kodi DB
        handle = "plugin://%s?mode=extras&plex_id=%s" % (
            v.ADDON_ID,
            params.get("plex_id"),
        )
        xbmc.executebuiltin('ActivateWindow(videos,"%s",return)' % handle)
        return
    elif mode == "settings":
        xbmc.executebuiltin("Addon.OpenSettings(%s)" % v.ADDON_ID)
        return
    elif mode == "skip_marker":
        transfer.plex_command("skip-marker")
        return
    elif mode == "enterPMS":
        LOG.info("Request to manually enter new PMS address")
        transfer.plex_command("enter_new_pms_address")
        return
    elif mode == "reset":
        transfer.plex_command("RESET-PKC")
        return
    elif mode == "togglePlexTV":
        LOG.info("Toggle of Plex.tv sign-in requested")
        transfer.plex_command("toggle_plex_tv_sign_in")
        return
    elif mode == "passwords":
        from resources.lib.windows import direct_path_sources

        direct_path_sources.start()
        return
    elif mode == "switchuser":
        LOG.info("Plex home user switch requested")
        transfer.plex_command("switch_plex_user")
        return
    elif mode in ("manualsync", "repair"):
        if mode == "repair":
            LOG.info("Requesting repair lib sync")
            transfer.plex_command("repair-scan")
        elif mode == "manualsync":
            LOG.info("Requesting full library scan")
            transfer.plex_command("full-scan")
        return
    elif mode == "texturecache":
        LOG.info("Requesting texture caching of all textures")
        transfer.plex_command("textures-scan")
        return
    elif mode == "chooseServer":
        LOG.info("Choosing PMS server requested, starting")
        transfer.plex_command("choose_pms_server")
        return
    elif mode == "deviceid":
        LOG.info("New PKC UUID / unique device id requested")
        transfer.plex_command("generate_new_uuid")
        return
    elif mode == "fanart":
        LOG.info("User requested fanarttv refresh")
        transfer.plex_command("fanart-scan")
        return
    elif mode == "watchlist_add_key":
        _enqueue_watchlist_detail(
            "WATCHLIST_DETAIL_KEY", _watchlist().begin_key(params, "present")
        )
        return
    elif mode == "watchlist_remove_key":
        _enqueue_watchlist_detail(
            "WATCHLIST_DETAIL_KEY", _watchlist().begin_key(params, "absent")
        )
        return
    elif mode == "watchlist_add_tmdb":
        _enqueue_watchlist_detail(
            "WATCHLIST_DETAIL_TMDB", _watchlist().begin_tmdb(params, "present")
        )
        return
    elif mode == "watchlist_remove_tmdb":
        _enqueue_watchlist_detail(
            "WATCHLIST_DETAIL_TMDB", _watchlist().begin_tmdb(params, "absent")
        )
        return
    elif mode == "watchlist_status_key":
        _watchlist().bootstrap_status_key(params)
        transfer.plex_command("WATCHLIST_STATUS_KEY?%s" % urlencode(params))
        return
    elif mode == "watchlist_status_tmdb":
        _watchlist().bootstrap_status_tmdb(params)
        transfer.plex_command("WATCHLIST_STATUS_TMDB?%s" % urlencode(params))
        return
    elif mode == "watchlist_status_search":
        _watchlist().bootstrap_status_search(params)
        transfer.plex_command("WATCHLIST_STATUS_SEARCH?%s" % urlencode(params))
        return
    elif mode == "discover_detail":
        from resources.lib import entrypoint

        entrypoint.discover_detail(
            params.get("rating_key"), params.get("library_only") == "1")
        return
    elif mode == "watchlist_add_search":
        if params.get("tmdb_id"):
            # Legacy callers pass an exact TMDb ID
            transfer.plex_command("WATCHLIST_ADD_SEARCH?%s" % urlencode(params))
        else:
            _enqueue_watchlist_detail(
                "WATCHLIST_DETAIL_SEARCH", _watchlist().begin_search(params, "present")
            )
        return
    elif mode == "watchlist_remove_search":
        if params.get("tmdb_id"):
            # Legacy callers pass an exact TMDb ID
            transfer.plex_command("WATCHLIST_REMOVE_SEARCH?%s" % urlencode(params))
        else:
            _enqueue_watchlist_detail(
                "WATCHLIST_DETAIL_SEARCH", _watchlist().begin_search(params, "absent")
            )
        return

    listing_timer.start(STARTED_AT)
    from resources.lib import entrypoint

    listing_timer.mark("import")
    # Listings: we list ListItems and need to tell Kodi when we're done.
    # Read all settings of a listing from one settings.xml load, unless
    # it waits for the user to enter a search
    if mode == "search" or params.get("prompt"):
        settings = nullcontext()
    else:
        settings = utils.settings_batch()
    try:
        with settings:
            if mode == "browseplex":
                entrypoint.browse_plex(
                    key=params.get("key"),
                    plex_type=params.get("plex_type"),
                    section_id=params.get("section_id"),
                    synched=params.get("synched") != "false",
                    prompt=params.get("prompt"),
                    query=params.get("query"),
                )
            elif mode == "show_section":
                entrypoint.show_section(params.get("section_index"))
            elif mode == "watchlater":
                entrypoint.watchlater()
            elif mode == "watchlist":
                entrypoint.watchlist(section_id=params.get("section_id"))
            elif mode == "discover_hubs":
                entrypoint.discover_hubs()
            elif mode == "discover_hub":
                entrypoint.discover_hub(params.get("hub_id"))
            elif mode == "discover_search":
                # "text" is the last parameter and holds the unencoded text of a
                # search field: a skin cannot encode the text without a script
                entrypoint.discover_search(
                    argv[2].partition("&text=")[2] or params.get("query"),
                    params.get("plex_type"))
            elif mode == "discover_children":
                entrypoint.discover_children(params.get("rating_key"))
            elif mode == "downloads":
                entrypoint.downloads(params.get("keys"))
            elif mode == "discover_reviews":
                entrypoint.discover_reviews(params)
            elif mode == "discover_lists":
                entrypoint.discover_lists(params.get("after"))
            elif mode == "discover_list":
                entrypoint.discover_list(params.get("slug"), params.get("username"), params.get("after"))
            elif mode == "channels":
                entrypoint.browse_plex(key="/channels/all")
            elif mode == "search":
                # "Search"
                entrypoint.browse_plex(
                    key="/hubs/search",
                    args={"includeCollections": 1, "includeExternalMedia": 1},
                    prompt=utils.lang(137),
                    query=params.get("query"),
                )
            elif mode == "route_to_extras":
                # Hack so we can store this path in the Kodi DB
                handle = "plugin://%s?mode=extras&plex_id=%s" % (
                    v.ADDON_ID,
                    params.get("plex_id"),
                )
                xbmc.executebuiltin('ActivateWindow(videos,"%s",return)' % handle)

            elif mode == "extras":
                entrypoint.extras(plex_id=params.get("plex_id"))
            # Called by e.g. 3rd party plugin video extras
            elif "/Extras" in path or "/VideoFiles" in path or "/Extras" in arguments:
                plexId = itemid or None
                entrypoint.get_video_files(plexId, params)
            elif mode == "playlists":
                entrypoint.playlists(params.get("content_type"))
            elif mode == "hub":
                entrypoint.hub(params.get("content_type"))
            elif mode == "select-libraries":
                LOG.info("User requested to select Plex libraries")
                transfer.plex_command("select-libraries")
            elif mode == "refreshplaylist":
                LOG.info("User requested to refresh Kodi playlists and nodes")
                transfer.plex_command("refreshplaylist")
            elif "/extrafanart" in path:
                plexpath = arguments[1:]
                plexid = itemid
                entrypoint.extra_fanart(plexid, plexpath)
                entrypoint.get_video_files(plexid, plexpath)
            else:
                entrypoint.show_main_menu(content_type=params.get("content_type"))
    except entrypoint.ListingException:
        # Tell Kodi listing is done and we failed
        xbmcplugin.endOfDirectory(int(argv[1]), False)
        listing_timer.report("%s failed" % listing_timer.label(params))
    else:
        # Tell Kodi listing is done and we were successful
        xbmcplugin.endOfDirectory(int(argv[1]))
        listing_timer.report(listing_timer.label(params))


def play():
    """
    Start up playback_starter in main Python thread
    """
    request = "%s&handle=%s" % (argv[2], int(argv[1]))
    # Put the request into the 'queue'
    posted = transfer.plex_command("PLAY-%s" % request)
    if int(argv[1]) == -1:
        # Handle -1 received, not waiting for main thread
        return
    if not posted:
        xbmcplugin.setResolvedUrl(int(argv[1]), False, xbmcgui.ListItem())
        return
    # Wait for the result from the main PKC thread
    result = transfer.wait_for_transfer(source="main")
    if result is True:
        xbmcplugin.setResolvedUrl(int(argv[1]), False, xbmcgui.ListItem())
        # Tell main thread that we're done
        transfer.send(True, target="main")
    elif result is None:
        # Main thread never answered (timeout/shutdown) - fail gracefully
        xbmcplugin.setResolvedUrl(int(argv[1]), False, xbmcgui.ListItem())
    else:
        # Received a xbmcgui.ListItem()
        xbmcplugin.setResolvedUrl(int(argv[1]), True, result)


def main():
    LOG.debug("Full sys.argv received: %s", argv)
    # Parse parameters that were passed
    params = dict(parse_qsl(argv[2][1:]))
    mode = params.get("mode", "")
    path = argv[0]
    arguments = argv[2]
    itemid = params.get("id", "")
    if mode not in WATCHLIST_ACTION_MODES:
        v.database_paths()
    triage(mode, params, path, arguments, itemid)


if __name__ == "__main__":
    LOG.info("%s started" % v.ADDON_ID)
    try:
        main()
    except RuntimeError as err:
        # Database does not exists
        LOG.error("The current Kodi version is incompatible")
        LOG.error("Error: %s", err)
    LOG.info("%s stopped" % v.ADDON_ID)
