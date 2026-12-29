#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Loads of different functions called in SEPARATE Python instances through
e.g. plugin://... calls. Hence be careful to only rely on window variables.
"""

from logging import getLogger
from hashlib import sha256
import json
import re
import sys
import copy
import xml.etree.ElementTree as etree
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlencode

import xbmc
import xbmcgui
import xbmcplugin
from xbmcgui import ListItem

from . import utils
from . import clientinfo
from . import path_ops
from . import plex_discover
from . import discover_cache
from . import plex_membership
from . import watchlist as watchlist_state
from .downloadutils import DownloadUtils as DU
from .plex_api import API, mass_api
from . import plex_functions as PF
from . import variables as v

# Be careful - your using app in another Python instance!
from . import app, widgets
from . import listing_timer

LOG = getLogger("PLEX.entrypoint")

WATCHLIST_PAGE_SIZE = 100
WATCHLIST_URL = plex_discover.WATCHLIST_URL
DISCOVER_REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)
DISCOVER_DETAIL_TYPES = frozenset(("movie", "show"))
# One metadata request, see starlight.HYDRATE_BATCH_SIZE
DISCOVER_SEARCH_LIMIT = 20
# Parts of the Plex metadata a search tile never shows, two thirds of the answer
DISCOVER_SEARCH_OPTIONS = (
    "&excludeElements=Role,Director,Writer,Producer,Media,Review,Related,"
    "Extras,Similar,AwardNominee,MoodTag,CommonSenseMedia"
)
# Hubs of a genre, decade or year page that open as one list of titles
DISCOVER_PAGE_HUBS = 4
DISCOVER_PAGE_SKIPPED_HUBS = frozenset(("on-plex", "random", "coming-soon"))
LIST_DETAIL_TYPES = DISCOVER_DETAIL_TYPES | {"season", "episode"}
DISCOVER_HTTP_TIMEOUT = (3.0, 10.0)
# browse_plex keys backing "latest/next" style widgets (On Deck, Recently
# Added, Plex home hubs); their PMS answers are capped for widgets
WIDGET_KEY_SUFFIXES = ("/onDeck", "/recentlyAdded", "/recentlyViewed")


class ListingException(Exception):
    """
    Exception raised if something went wrong and we need to fail gracefully on
    the Kodi side of things when trying to list add-on content.
    I.e.: make sure to call xbmcplugin.endOfDirectory(int(sys.argv[1]), False)
    """

    pass


def _provider_headers():
    return clientinfo.getXArgsDeviceInfo(
        {"X-Plex-Token": utils.window("plex_token")}, include_token=False
    )


def _community():
    from . import plex_community

    return plex_community


def _community_path(mode, **params):
    return utils.extend_url("plugin://%s/" % v.ADDON_ID, dict(params, mode=mode))


def _add_community_cards(cards):
    handle = int(sys.argv[1])
    xbmcplugin.addDirectoryItems(handle, cards, len(cards))
    xbmcplugin.addSortMethod(handle, xbmcplugin.SORT_METHOD_UNSORTED)


def _community_more(cards, mode, page, **params):
    page_info = page.get("pageInfo", {})
    cursor = page_info.get("endCursor")
    if page_info.get("hasNextPage") and cursor:
        path = _community_path(mode, after=cursor, **params)
        card = ListItem("More…", path=path)
        card.setProperty("PlexReviewMore", "true")
        card.setProperty("PlexReviewPath", path)
        cards.append((path, card, True))


def _review_rating_key(params):
    key = plex_discover.normalize_rating_key(params.get("rating_key"))
    if key and not key.isdecimal():
        return key
    media_type = plex_discover.normalize_tmdb_type(params.get("plex_type"))
    if params.get("guid") and media_type:
        kind = "show" if media_type == "tv" else media_type
        key = plex_discover._rating_key_from_guid(params["guid"], kind)
        if key:
            return key
    if params.get("dbid") and media_type:
        from .plex_db import PlexDB

        kodi_type = "movie" if media_type == "movie" else "tvshow"
        try:
            dbid = int(params["dbid"])
        except (TypeError, ValueError):
            return None
        with PlexDB(lock=False) as plexdb:
            item = plexdb.item_by_kodi_id(dbid, kodi_type)
        if item:
            plex_type = "movie" if media_type == "movie" else "show"
            key = plex_discover._rating_key_from_guid(item.get("plex_guid"), plex_type)
            if key:
                return key
    tmdb_type = params.get("tmdb_type") or media_type
    identity = plex_discover.tmdb_watchlist_identity(params.get("tmdb_id"), tmdb_type)
    if identity:
        return watchlist_state._rating_key_for_tmdb(
            {"tmdb_id": params["tmdb_id"], "tmdb_type": tmdb_type}, identity
        )
    return None


def _critic_reviews(rating_key):
    url = plex_discover.METADATA_ITEM_URL % rating_key + "&includeReviews=1"
    xmls = _provider_xmls(url, (plex_discover.METADATA_PROVIDER_HOST,), "detail")
    if not xmls:
        return None
    records = []
    for xml in xmls:
        for metadata in xml:
            if metadata.get("ratingKey") != rating_key:
                continue
            for review in metadata.findall("Review"):
                text = review.get("text", "")
                if not text:
                    continue
                source = review.get("source", "")
                author = review.get("tag", "")
                key = sha256((source + "\0" + author + "\0" + text).encode("utf-8")).hexdigest()
                records.append({"id": key, "message": text, "hasSpoilers": False,
                                "userV2": {"displayName": author}, "source": source})
    return records


def _review_card(record, rating_key, after=None, critic=False):
    author = record.get("userV2", {}).get("displayName") or "Plex user"
    card = ListItem(author)
    spoiler = record.get("hasSpoilers") is True
    plot = "Spoiler — select to reveal." if spoiler else record.get("message", "")
    card.setInfo("video", {"plot": plot})
    rating = record.get("reviewRating")
    subtitle = record.get("source", "")
    if isinstance(rating, (int, float)) and not isinstance(rating, bool) and 0 < rating <= 10:
        subtitle = "%g/10" % rating
    card.setLabel2(subtitle)
    card.setProperty("sublabel", subtitle)
    card.setProperty("PlexReviewSpoiler", "true" if spoiler else "false")
    path = _community_path("discover_review_show", rating_key=rating_key,
                           review_id=record["id"], after=after or "", critic="true" if critic else "false")
    card.setProperty("PlexReviewPath", path)
    card.setProperty("IsPlayable", "false")
    avatar = record.get("userV2", {}).get("avatar", "")
    if isinstance(avatar, str) and avatar.startswith("https://"):
        card.setArt({"thumb": avatar})
    return path, card, False


def discover_reviews(params):
    """List Plex user and critic reviews under the account's visibility choice."""
    account_hash = discover_cache.active_account_hash()
    if not discover_cache.account_matches(account_hash):
        return
    preference = _community().review_preference()
    if not discover_cache.account_matches(account_hash):
        return
    if preference == 3:
        return
    if preference not in (0, 1, 2):
        raise ListingException
    rating_key = _review_rating_key(params)
    if not rating_key or not discover_cache.account_matches(account_hash):
        raise ListingException
    after = params.get("after") or None
    cards = []
    if preference in (0, 1):
        page = _community().reviews(rating_key, after)
        if page is None or not discover_cache.account_matches(account_hash):
            raise ListingException
        cards.extend(_review_card(record, rating_key, after) for record in page["nodes"])
        _community_more(cards, "discover_reviews", page, rating_key=rating_key)
    if preference in (0, 2) and after is None:
        if not discover_cache.account_matches(account_hash):
            raise ListingException
        critics = _critic_reviews(rating_key)
        if critics is None or not discover_cache.account_matches(account_hash):
            raise ListingException
        cards.extend(_review_card(record, rating_key, critic=True) for record in critics)
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    xbmcplugin.setPluginCategory(int(sys.argv[1]), "Plex reviews")
    xbmcplugin.setContent(int(sys.argv[1]), "files")
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    _add_community_cards(cards)


def discover_review_show(params):
    """Open one review, with explicit consent before a spoiler becomes visible."""
    account_hash = discover_cache.active_account_hash()
    if not discover_cache.account_matches(account_hash):
        return
    preference = _community().review_preference()
    if not discover_cache.account_matches(account_hash):
        return
    critic = params.get("critic") == "true"
    if preference not in ((0, 2) if critic else (0, 1)):
        return
    rating_key = _review_rating_key(params)
    if not rating_key or not discover_cache.account_matches(account_hash):
        return
    if critic:
        records = _critic_reviews(rating_key)
    else:
        page = _community().reviews(rating_key, params.get("after") or None)
        records = page["nodes"] if page else None
    record = next((record for record in records or [] if record["id"] == params.get("review_id")), None)
    if record is None or not discover_cache.account_matches(account_hash):
        return
    dialog = xbmcgui.Dialog()
    if record.get("hasSpoilers") and not dialog.yesno("Plex review", "Show the spoiler in this review?"):
        return
    if not discover_cache.account_matches(account_hash):
        return
    author = record.get("userV2", {}).get("displayName") or "Plex review"
    dialog.textviewer(author, record.get("message", ""))


def discover_lists(after=None):
    """Browse the current Plex account's custom Lists."""
    account_hash = discover_cache.active_account_hash()
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    page = _community().lists(after)
    if page is None or not discover_cache.account_matches(account_hash):
        raise ListingException
    cards = []
    for node in page["nodes"]:
        path = _community_path("discover_list", slug=node["slug"], username=node["username"])
        card = ListItem(node["name"], path=path)
        card.setLabel2(str(node.get("itemCount", 0)))
        cards.append((path, card, True))
    _community_more(cards, "discover_lists", page)
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    xbmcplugin.setPluginCategory(int(sys.argv[1]), "My Plex Lists")
    xbmcplugin.setContent(int(sys.argv[1]), "files")
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    _add_community_cards(cards)


def discover_list(slug, username, after=None):
    """Keep custom List order while matching cloud metadata to local playback."""
    account_hash = discover_cache.active_account_hash()
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    page = _community().list_items(slug, username, after)
    if page is None or not discover_cache.account_matches(account_hash):
        raise ListingException
    nodes = page["nodes"]
    metadata = []
    if nodes:
        keys = [plex_discover.normalize_rating_key(node.get("id")) for node in nodes]
        if not all(keys):
            raise ListingException
        url = plex_discover.METADATA_ITEM_URL % ",".join(keys)
        xmls = _provider_xmls(url, (plex_discover.METADATA_PROVIDER_HOST,), "detail")
        if not xmls or not discover_cache.account_matches(account_hash):
            raise ListingException
        by_key = {child.get("ratingKey"): child for xml in xmls for child in xml}
        metadata = [by_key[key] for key in keys if key in by_key]
    else:
        url = ""
    cards = _discover_cards(metadata, url, account_hash=account_hash)
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    by_key = {item[1].get("extraproperties", {}).get("ratingKey"): item for item in cards}
    ordered = []
    for node in nodes:
        item = by_key.get(node["id"])
        if item is not None:
            item = widgets.create_listitem(widgets.prepare_listitem(item[1]))
        if item is None:
            card = ListItem(node.get("title") or "Unavailable title")
            card.setLabel2("Unavailable in Plex")
            card.setProperty("IsPlayable", "false")
            card.setProperty("ratingKey", node["id"])
            plex_type = node["type"].lower()
            if plex_type in LIST_DETAIL_TYPES:
                card.getVideoInfoTag().setUniqueID("plex://%s/%s" % (plex_type, node["id"]), "plex")
            item = ("", card, False)
        ordered.append(item)
    _community_more(ordered, "discover_list", page, slug=slug, username=username)
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    xbmcplugin.setPluginCategory(int(sys.argv[1]), page["name"])
    xbmcplugin.setContent(int(sys.argv[1]), "files")
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    _add_community_cards(ordered)


def discover_favourites_select():
    """Select an existing Plex List for favourite badges without a cloud mutation."""
    account_hash = discover_cache.active_account_hash()
    if not discover_cache.account_matches(account_hash):
        return
    nodes, after = [], None
    for _ in range(20):
        if not discover_cache.account_matches(account_hash):
            return
        page = _community().lists(after)
        if not discover_cache.account_matches(account_hash):
            return
        if page is None:
            xbmcgui.Dialog().notification("My Plex Lists", "Plex Lists are unavailable.")
            return
        nodes.extend(page["nodes"])
        if not page["pageInfo"]["hasNextPage"]:
            break
        after = page["pageInfo"]["endCursor"]
    else:
        xbmcgui.Dialog().notification("My Plex Lists", "The List selection could not load every page.")
        return
    if not discover_cache.account_matches(account_hash):
        return
    choice = xbmcgui.Dialog().select("Favourite Plex List", ["None"] + [node["name"] for node in nodes])
    if choice < 0 or not discover_cache.account_matches(account_hash):
        return
    selection = nodes[choice - 1] if choice else None
    if (_community().save_selected_list(selection, account_hash)
            and discover_cache.account_matches(account_hash)):
        plex_membership.publish_keys("favourites", None, account_hash=account_hash)
        if not discover_cache.account_matches(account_hash):
            return
        utils.window("PKC.Favourites.ListName", value=selection["name"] if selection else "")
        if not discover_cache.account_matches(account_hash):
            return
        if selection:
            discover_cache.enqueue_refresh("https://community.plex.tv/api/favourites", "community_membership")
        if discover_cache.account_matches(account_hash):
            xbmc.executebuiltin("Container.Refresh")


def _download_provider_xmls(url, allowed_redirect_hosts):
    """Download trusted provider XML, safely following bounded redirects."""
    downloader = DU()
    response = downloader.downloadUrl(
        url,
        authenticate=False,
        headerOptions=_provider_headers(),
        return_response=True,
        allow_redirects=False,
        timeout=DISCOVER_HTTP_TIMEOUT,
    )
    if response is None:
        return []
    responses = [response]
    if response.status_code in DISCOVER_REDIRECT_STATUS_CODES:
        locations = plex_discover.provider_redirect_urls(
            response.headers.get("Location"), allowed_redirect_hosts
        )
        if not locations:
            LOG.warning("Rejected unsafe Plex provider redirect for %s", url)
            return []
        if len(locations) > 1:
            # A provider redirect can contain every streaming service from an
            # account.  Following every request-safe batch serially makes a
            # small Kodi widget noticeably slower.  One bounded batch keeps
            # the redirect usable without turning a 20-tile hub into several
            # network loads.
            LOG.warning(
                "Plex provider redirect contained %d preferred-service batches; "
                "using the first bounded batch for %s",
                len(locations),
                url,
            )
            locations = locations[:1]
        responses = []
        for location in locations:
            redirected = downloader.downloadUrl(
                location,
                authenticate=False,
                headerOptions=_provider_headers(),
                return_response=True,
                allow_redirects=False,
                timeout=DISCOVER_HTTP_TIMEOUT,
            )
            if redirected is None or redirected.status_code not in (200, 201):
                LOG.warning(
                    "Plex provider redirect failed for %s with HTTP %s",
                    url,
                    getattr(redirected, "status_code", "unknown"),
                )
                return []
            responses.append(redirected)
    xmls = []
    for provider_response in responses:
        if provider_response.status_code not in (200, 201):
            LOG.warning(
                "Plex provider request failed for %s with HTTP %s",
                url,
                provider_response.status_code,
            )
            return []
        try:
            xmls.append(etree.fromstring(provider_response.content))
        except (TypeError, etree.ParseError):
            LOG.warning("Plex provider returned invalid XML for %s", url)
            return []
    return xmls


def _provider_xmls(url, allowed_redirect_hosts, cache_kind=None, item_key=None,
                   cached=None):
    """Serve cached Discover XML first, then refresh stale snapshots in PKC.

    cached: (account_hash, freshness, xmls) if the caller already read the
    cache for url
    """
    account_hash = discover_cache.active_account_hash()
    if cache_kind:
        if cached is not None and cached[0] == account_hash:
            freshness, cached_xmls = cached[1:]
        else:
            freshness, cached_xmls = discover_cache.read_xml(
                url, cache_kind, item_key=item_key
            )
        if cached_xmls is not None:
            if freshness == discover_cache.CACHE_STALE:
                discover_cache.enqueue_refresh(url, cache_kind)
                LOG.debug("Using stale Plex Discover %s cache for %s", cache_kind, url)
            else:
                LOG.debug("Using fresh Plex Discover %s cache for %s", cache_kind, url)
            return cached_xmls

    xmls = _download_provider_xmls(url, allowed_redirect_hosts)
    if not discover_cache.account_matches(account_hash):
        return []
    if xmls and cache_kind:
        discover_cache.put_xml(url, xmls, cache_kind, account_hash=account_hash)
    return xmls if discover_cache.account_matches(account_hash) else []


def _discover_hub_url(hub_id):
    """hub_id: slug of a Discover home hub or a plex_discover.BROWSE_PATH"""
    if plex_discover.BROWSE_PATH.fullmatch(hub_id or ""):
        path = hub_id
    elif plex_discover.normalize_rating_key(hub_id):
        path = "/hubs/sections/home/%s" % hub_id
    else:
        LOG.error("Invalid Plex Discover hub %s", hub_id)
        raise ListingException
    # includeGuids adds each card's TMDb/IMDb/TVDB ids to match the library
    return "https://%s%s?includeMetadata=1&includeGuids=1&limit=20" % (
        plex_discover.DISCOVER_PROVIDER_HOST, path)


def _prefetch_discover_hubs(hub_ids):
    """Offer the catalog's likely next hubs to the idle PKC service worker."""
    request_prefetch = getattr(discover_cache, "request_hub_prefetch", None)
    if not callable(request_prefetch):
        return False
    return request_prefetch([_discover_hub_url(hub_id) for hub_id in hub_ids if hub_id])


def guess_video_or_audio():
    """
    Returns either 'video', 'audio' or 'image', based how the user navigated to
    the current view.
    Returns None if this failed, e.g. when the user picks widgets
    """
    content_type = None
    if xbmc.getCondVisibility("Window.IsActive(Videos)"):
        content_type = "video"
    elif xbmc.getCondVisibility("Window.IsActive(Music)"):
        content_type = "audio"
    elif xbmc.getCondVisibility("Window.IsActive(Pictures)"):
        content_type = "image"
    elif xbmc.getCondVisibility("Container.Content(movies)"):
        content_type = "video"
    elif xbmc.getCondVisibility("Container.Content(episodes)"):
        content_type = "video"
    elif xbmc.getCondVisibility("Container.Content(seasons)"):
        content_type = "video"
    elif xbmc.getCondVisibility("Container.Content(tvshows)"):
        content_type = "video"
    elif xbmc.getCondVisibility("Container.Content(albums)"):
        content_type = "audio"
    elif xbmc.getCondVisibility("Container.Content(artists)"):
        content_type = "audio"
    elif xbmc.getCondVisibility("Container.Content(songs)"):
        content_type = "audio"
    elif xbmc.getCondVisibility("Container.Content(pictures)"):
        content_type = "image"
    return content_type


def _wait_for_auth():
    """
    Call to be sure that PKC is authenticated, e.g. for widgets on Kodi startup
    Will wait for at most 30s, then raise a ListingException if not authorized.

    WARNING - this will potentially stall the shutdown of Kodi since we cannot
    poll xbmc.Monitor().abortRequested() or waitForAbort()
    """
    counter = 0
    startupdelay = int(utils.settings("startupDelay") or 0)
    # Wait for <startupdelay in seconds> + 10 seconds at most
    startupdelay = 10 * startupdelay + 100
    while utils.window("plex_authenticated") != "true":
        counter += 1
        if counter == startupdelay:
            LOG.error("Aborting view, we were not authenticated for PMS")
            raise ListingException
        xbmc.sleep(100)
    if counter:
        # The PKC service wrote settings while signing in
        utils.refresh_settings_batch()


def directory_item(label, path, folder=True, thumb=None, fanart=None):
    """
    Adds a xbmcplugin.addDirectoryItem() directory itemlistitem
    """
    listitem = ListItem(label, path=path)
    fanart = fanart or "special://home/addons/plugin.video.plexkodiconnect/fanart.jpg"
    listitem.setArt(
        {
            "landscape": fanart,
            "fanart": fanart,
            "thumb": thumb or "special://home/addons/plugin.video.plexkodiconnect/icon.png",
        }
    )
    xbmcplugin.addDirectoryItem(
        handle=int(sys.argv[1]), url=path, listitem=listitem, isFolder=folder
    )


def show_main_menu(content_type=None):
    """
    Shows the main PKC menu listing with all libraries, Channel, settings, etc.
    """
    content_type = content_type or guess_video_or_audio()
    LOG.debug("Do main listing for content_type %s", content_type)
    xbmcplugin.setContent(int(sys.argv[1]), v.CONTENT_TYPE_FILE)
    # Get nodes from the window props
    totalnodes = int(utils.window("Plex.nodes.total") or 0)
    # Plex Hub
    path = "plugin://%s?mode=hub" % v.ADDON_ID
    if content_type:
        path += "&content_type=%s" % content_type
    directory_item("Plex Hub", path)
    # Entries for sections, if the content type matches
    for i in range(totalnodes):
        path = utils.window("Plex.nodes.%s.index" % i)
        if not path:
            continue
        label = utils.window("Plex.nodes.%s.title" % i)
        node_type = utils.window("Plex.nodes.%s.type" % i)
        # because we do not use seperate entrypoints for each content type,
        # we need to figure out which items to show in each listing. for
        # now we just only show picture nodes in the picture library video
        # nodes in the video library and all nodes in any other window
        if node_type == v.CONTENT_TYPE_PHOTO and content_type == "image":
            directory_item(label, path)
        elif (
            node_type
            in (v.CONTENT_TYPE_ARTIST, v.CONTENT_TYPE_ALBUM, v.CONTENT_TYPE_SONG)
            and content_type == "audio"
        ):
            directory_item(label, path)
        elif (
            node_type
            in (v.CONTENT_TYPE_MOVIE, v.CONTENT_TYPE_SHOW, v.CONTENT_TYPE_MUSICVIDEO)
            and content_type == "video"
        ):
            directory_item(label, path)
        elif content_type is None:
            # To let the user pick this node as a WIDGET (content_type is None)
            # Should only be called if the user selects widgets
            LOG.info("Detected user selecting widgets")
            directory_item(label, path)
    # Playlists
    if content_type != "image":
        path = "plugin://%s?mode=playlists" % v.ADDON_ID
        if content_type:
            path += "&content_type=%s" % content_type
        directory_item(utils.lang(136), path)
    # Plex Search "Search"
    directory_item(utils.lang(137), "plugin://%s?mode=search" % v.ADDON_ID)
    # Plex Watch later and Watchlist
    if content_type not in ("image", "audio"):
        directory_item("Plex Discover", "plugin://%s?mode=discover_hubs" % v.ADDON_ID)
        directory_item("My Plex Lists", "plugin://%s?mode=discover_lists" % v.ADDON_ID)
        directory_item(utils.lang(39211), "plugin://%s?mode=watchlater" % v.ADDON_ID)
        directory_item(utils.lang(39212), "plugin://%s?mode=watchlist" % v.ADDON_ID)
    # Plex Channels
    directory_item(utils.lang(30173), "plugin://%s?mode=channels" % v.ADDON_ID)
    # Plex user switch
    directory_item(
        "%s%s" % (utils.lang(39200), utils.settings("username")),
        "plugin://%s?mode=switchuser" % v.ADDON_ID,
    )

    # some extra entries for settings and stuff
    directory_item(utils.lang(39201), "plugin://%s?mode=settings" % v.ADDON_ID)
    directory_item(utils.lang(39204), "plugin://%s?mode=manualsync" % v.ADDON_ID)


def show_section(section_index):
    """
    Displays menu for an entire Plex section. We're using add-on paths instead
    of Kodi video library xmls to be able to use type="filter" library xmls
    and thus set the "content"

    Only used for synched Plex sections - otherwise, PMS xml for the section
    is used directly
    """
    LOG.debug("Do section listing for section index %s", section_index)
    xbmcplugin.setContent(int(sys.argv[1]), v.CONTENT_TYPE_FILE)
    # Get nodes from the window props
    node = "Plex.nodes.%s" % section_index
    content = utils.window("%s.type" % node)
    plex_type = (
        v.PLEX_TYPE_MOVIE if content == v.CONTENT_TYPE_MOVIE else v.PLEX_TYPE_SHOW
    )
    # Imported here: importing the library_sync package pulls in the whole
    # sync machinery (full sync, websocket, playlists, TMDb scraper add-on)
    from .library_sync.nodes import NODE_TYPES

    for node_type, *_ in NODE_TYPES[plex_type]:
        label = utils.window("%s.%s.title" % (node, node_type))
        path = utils.window("%s.%s.index" % (node, node_type))
        directory_item(label, path)


def _set_provider_props(item, child, provider_state_is_current, listing=None):
    """
    Publish a provider (Plex Discover) item's identity on a list item: its
    opaque provider ratingKey, plex:// guid and Watchlist hint. Shared by
    Discover hub tiles and library-matched Watchlist tiles so the skin's
    Watchlist state and add/remove action work on both.
    Returns the normalized provider rating key, or None if it is invalid
    (then nothing is set). Pass the listing's discover_cache.listing_hints()
    when building many tiles.
    """
    rating_key = plex_discover.normalize_rating_key(child.get("ratingKey"))
    if rating_key is None:
        return None
    props = item.setdefault("extraproperties", {})
    props["ratingKey"] = rating_key
    props["PlexKey"] = rating_key
    props["PlexType"] = "tv" if child.get("type") == "show" else child.get("type", "")
    provider_hint = None
    if provider_state_is_current:
        provider_hint = watchlist_state.provider_state_hint(child.get("userState"))
    watchlist_hint = discover_cache.watchlist_hint(rating_key, provider_hint, listing)
    if watchlist_hint:
        props[watchlist_state.DISCOVER_HINT_PROPERTY] = watchlist_hint
    guid = child.get("guid")
    if guid:
        props["plexguid"] = guid
        item.setdefault("uniqueid", {})["plex"] = guid
    if listing is not None:
        account_hash = listing.account_hash
    else:
        account_hash = getattr(discover_cache, "active_account_hash", lambda: None)()
    if account_hash:
        props["PlexMembershipAccount"] = account_hash
    try:
        rating = float(child.get("audienceRating", child.get("rating")) or 0)
    except (TypeError, ValueError):
        rating = 0
    if 0 < rating <= 10:
        props["PlexRating"] = "%g" % rating
        source = API(child).ratingtype()
        if source != "default":
            props["PlexRatingSource"] = source
    return rating_key


def _watchlist_apis(xml):
    """
    Keep every provider Watchlist item, substituting library matches (one
    entry per local match, e.g. movie editions) for items synced to Kodi.
    Like the Discover hub, a library item matched by a legacy agent has no
    plex:// guid and is matched by its TMDb, IMDb or TVDB id instead (one
    batched DB read). Provider-only items keep their opaque provider
    ratingKey.
    """
    return [api for api, _ in _watchlist_entries(xml)]


def _watchlist_entries(xml):
    """
    Like _watchlist_apis(), but yields (api, provider_xml) pairs.
    provider_xml is the provider Watchlist element a library match was
    substituted for, or None for a provider-only item.
    """
    provider_items = list(xml)
    local_apis_by_guid = {}
    for local_api in mass_api(
        copy.deepcopy(provider_items), check_by_guid=True, match_external_ids=True
    ):
        guid = local_api.xml.get("guid")
        if guid:
            local_apis_by_guid.setdefault(guid, []).append(local_api)
    entries = []
    seen_guids = set()
    for provider_api in mass_api(provider_items):
        guid = provider_api.xml.get("guid")
        if guid:
            if guid in seen_guids:
                continue
            seen_guids.add(guid)
        local_apis = local_apis_by_guid.get(guid) if guid else None
        if local_apis:
            entries.extend((api, provider_api.xml) for api in local_apis)
        else:
            entries.append((provider_api, None))
    return entries


def show_listing(xml, plex_type=None, section_id=None, synched=True, key=None):
    """
    Pass synched=False if the items have not been synched to the Kodi DB

    Kodi content type will be set using the very first item returned by the PMS
    """
    try:
        xml[0]
    except IndexError:
        LOG.info("xml received from the PMS is empty: %s, %s", xml.tag, xml.attrib)
        return
    api = API(xml[0])
    # Determine content type for Kodi's Container.content
    if key == "/hubs/home/continueWatching" or key == "watchlist":
        # Mix of movies and episodes
        plex_type = v.PLEX_TYPE_VIDEO
    elif key == "/hubs/home/recentlyAdded?type=2":
        # "Recently Added TV", potentially a mix of Seasons and Episodes
        plex_type = v.PLEX_TYPE_VIDEO
    elif api.plex_type is None and api.fast_key and "?collection=" in api.fast_key:
        # Collections/Kodi sets
        plex_type = v.PLEX_TYPE_SET
    elif api.plex_type is None and plex_type:
        # e.g. browse by folder - folders will be listed first
        # Retain plex_type
        pass
    else:
        plex_type = api.plex_type
    content_type = v.CONTENT_FROM_PLEX_TYPE[plex_type]
    LOG.debug(
        "show_listing: section_id %s, synched %s, key %s, plex_type %s, "
        "content type %s",
        section_id,
        synched,
        key,
        plex_type,
        content_type,
    )
    xbmcplugin.setContent(int(sys.argv[1]), content_type)
    # Initialization
    widgets.PLEX_TYPE = plex_type
    widgets.SYNCHED = synched
    if plex_type == v.PLEX_TYPE_EPISODE and key and "onDeck" in key:
        widgets.APPEND_SHOW_TITLE = utils.settings("OnDeckTvAppendShow") == "true"
        widgets.APPEND_SXXEXX = utils.settings("OnDeckTvAppendSeason") == "true"
    if plex_type == v.PLEX_TYPE_EPISODE and key and "recentlyAdded" in key:
        widgets.APPEND_SHOW_TITLE = utils.settings("RecentTvAppendShow") == "true"
        widgets.APPEND_SXXEXX = utils.settings("RecentTvAppendSeason") == "true"
    if api.tag == "Playlist":
        # Only show video playlists if navigation started for videos
        # and vice-versa for audio playlists
        content = guess_video_or_audio()
        if content:
            for entry in reversed(xml):
                tmp_api = API(entry)
                if tmp_api.playlist_type() != content:
                    xml.remove(entry)
    if xml.get("librarySectionID"):
        widgets.SECTION_ID = utils.cast(int, xml.get("librarySectionID"))
    elif section_id:
        widgets.SECTION_ID = utils.cast(int, section_id)
    if xml.get("viewGroup") == "secondary":
        # Need to chain keys for navigation
        widgets.KEY = key
    # Process all items to show
    provider_state_is_current = False
    if key == "watchlist":
        all_entries = _watchlist_entries(xml)
        # filter out items in the wrong section id when it's specified
        if section_id is not None:
            all_entries = [
                (api, provider_xml)
                for api, provider_xml in all_entries
                if api.section_id == utils.cast(int, section_id)
            ]
        if any(provider_xml is not None for _, provider_xml in all_entries):
            # One shared provider timestamp; check it once, like the hub
            provider_state_is_current = discover_cache.source_is_current(
                WATCHLIST_URL
            )
    else:
        all_entries = [(api, None) for api in mass_api(xml)]
    listing_timer.mark("match")
    widgets.prefetch_kodi_details(api for api, _ in all_entries)
    listing_timer.mark("details")

    all_items = []
    listing = None
    # Read once for all items
    membership_account = utils.window("PKC.Account.Hash")
    for api, provider_xml in all_entries:
        item = widgets.generate_item(api, membership_account)
        if item is None:
            continue
        if provider_xml is not None:
            # A library match keeps its DBID and native PKC playback path but,
            # like a library-matched Discover hub tile, also carries the
            # provider identity and Watchlist hint for the skin's Watchlist
            # state and add/remove action.
            if listing is None:
                listing = discover_cache.listing_hints()
            _set_provider_props(
                item, provider_xml, provider_state_is_current, listing
            )
        # For non-DB watchlist items, inject ratingKey so the context menu
        # remove-from-watchlist action works for discover/non-library items
        elif key == "watchlist" and not api.kodi_id:
            rk = api.xml.get("ratingKey")
            if rk:
                item.setdefault("extraproperties", {})["ratingKey"] = rk
            rating_key = plex_discover.normalize_rating_key(rk)
            if rating_key is not None:
                # Provider-only items cannot play through PKC; open their
                # native details exactly like provider-only Discover tiles.
                item["file"] = utils.extend_url(
                    "plugin://%s" % v.ADDON_ID,
                    {
                        "mode": "discover_detail",
                        "rating_key": rating_key,
                        "plex_type": api.plex_type,
                    },
                )
                item["isFolder"] = False
                item["IsPlayable"] = "false"
        all_items.append(item)
    all_items = [widgets.prepare_listitem(item, key) for item in all_items]
    # fill that listing...
    all_items = [widgets.create_listitem(item) for item in all_items
                 if item is not None]
    all_items = [item for item in all_items if item is not None]
    listing_timer.mark("build")
    listing_timer.items(len(all_items))
    xbmcplugin.addDirectoryItems(int(sys.argv[1]), all_items, len(all_items))
    listing_timer.mark("add")
    # end directory listing
    xbmcplugin.addSortMethod(int(sys.argv[1]), xbmcplugin.SORT_METHOD_UNSORTED)


def get_video_files(plex_id, params):
    """
    GET VIDEO EXTRAS FOR LISTITEM

    returns the video files for the item as plugin listing, can be used for
    browsing the actual files or videoextras etc.
    """
    if plex_id is None:
        filename = params.get("filename")
        if filename is not None:
            filename = filename[0]
            import re

            regex = re.compile(r"""library/metadata/(\d+)""")
            filename = regex.findall(filename)
            try:
                plex_id = filename[0]
            except IndexError:
                pass

    if plex_id is None:
        LOG.info("No Plex ID found, abort getting Extras")
        raise ListingException
    _wait_for_auth()
    app.init(entrypoint=True)
    item = PF.GetPlexMetadata(plex_id)
    try:
        path = item[0][0][0].attrib["file"]
    except (TypeError, IndexError, AttributeError, KeyError):
        LOG.error("Could not get file path for item %s", plex_id)
        raise ListingException
    # Assign network protocol
    if path.startswith("\\\\"):
        path = path.replace("\\\\", "smb://")
        path = path.replace("\\", "/")
    # Plex returns Windows paths as e.g. 'c:\slfkjelf\slfje\file.mkv'
    elif "\\" in path:
        path = path.replace("\\", "\\\\")
    # Directory only, get rid of filename
    path = path.replace(path_ops.path.basename(path), "")
    if not path_ops.exists(path):
        LOG.error("get_video_files: Kodi cannot access folder %s", path)
        raise ListingException
    for root, dirs, files in path_ops.walk(path):
        for directory in dirs:
            item_path = path_ops.path.join(root, directory)
            listitem = ListItem(item_path, path=item_path)
            xbmcplugin.addDirectoryItem(
                handle=int(sys.argv[1]), url=item_path, listitem=listitem, isFolder=True
            )
        for file in files:
            item_path = path_ops.path.join(root, file)
            listitem = ListItem(item_path, path=item_path)
            xbmcplugin.addDirectoryItem(
                handle=int(sys.argv[1]), url=file, listitem=listitem
            )
        break


def extra_fanart(plex_id, plex_path):
    """
    Get extrafanart for listitem
    will be called by skinhelper script to get the extrafanart
    for tvshows we get the plex_id just from the path
    """
    LOG.debug("extra_fanart alled with plex_id: %s, plex_path: %s", plex_id, plex_path)
    if not plex_id:
        if "plugin.video.plexkodiconnect" in plex_path:
            plex_id = plex_path.split("/")[-2]
    if not plex_id:
        LOG.error("extra_fanart: Could not get a plex_id, aborting")
        raise ListingException

    # We need to store the images locally for this to work
    # because of the caching system in xbmc
    fanart_dir = path_ops.translate_path("special://thumbnails/plex/%s/" % plex_id)
    _wait_for_auth()
    if not path_ops.exists(fanart_dir):
        # Download the images to the cache directory
        path_ops.makedirs(fanart_dir)
        app.init(entrypoint=True)
        xml = PF.GetPlexMetadata(plex_id)
        if xml in (None, 401):
            LOG.error("Could not download metadata for %s", plex_id)
            raise ListingException
        api = API(xml[0])
        backdrops = api.artwork()["Backdrop"]
        for count, backdrop in enumerate(backdrops):
            # Same ordering as in artwork
            art_file = path_ops.path.join(fanart_dir, "fanart%.3d.jpg" % count)
            listitem = ListItem("%.3d" % count, path=art_file)
            xbmcplugin.addDirectoryItem(
                handle=int(sys.argv[1]), url=art_file, listitem=listitem
            )
            path_ops.copyfile(backdrop, art_file)
    else:
        LOG.info("Found cached backdrop.")
        # Use existing cached images
        fanart_dir = fanart_dir
        for root, _, files in path_ops.walk(fanart_dir):
            for file in files:
                art_file = path_ops.path.join(root, file)
                listitem = ListItem(file, path=art_file)
                xbmcplugin.addDirectoryItem(
                    handle=int(sys.argv[1]), url=art_file, listitem=listitem
                )


def playlists(content_type):
    """
    Lists all Plex playlists of the media type plex_playlist_type
    content_type: 'audio', 'video'
    """
    LOG.debug("Listing Plex playlists for content type %s", content_type)
    _wait_for_auth()
    app.init(entrypoint=True)
    from .playlists.pms import all_playlists

    xml = all_playlists()
    if xml is None:
        raise ListingException
    if content_type is not None:
        # This will be skipped if user selects a widget
        # Buggy xml.remove(child) requires reversed()
        for entry in reversed(xml):
            api = API(entry)
            if not api.playlist_type() == content_type:
                xml.remove(entry)
    show_listing(xml)


def hub(content_type):
    """
    Plus hub endpoint pms:port/hubs. Need to separate Kodi types with
    content_type:
        audio, video, image
    """
    content_type = content_type or guess_video_or_audio()
    LOG.debug("Showing Plex Hub entries for %s", content_type)
    _wait_for_auth()
    listing_timer.mark("auth")
    app.init(entrypoint=True)
    listing_timer.mark("init")
    xml = PF.get_plex_hub()
    listing_timer.mark("fetch")
    try:
        xml[0].attrib
    except (TypeError, IndexError, AttributeError):
        LOG.error("Could not get Plex hub listing")
        raise ListingException
    # We need to make sure that only entries that WORK are displayed
    # WARNING: using xml.remove(child) in for-loop requires traversing from
    # the end!
    pkc_cont_watching = None
    for entry in reversed(xml):
        api = API(entry)
        append = False
        if content_type == "video" and api.plex_type in v.PLEX_VIDEOTYPES:
            append = True
        elif content_type == "audio" and api.plex_type in v.PLEX_AUDIOTYPES:
            append = True
        elif content_type == "image" and api.plex_type == v.PLEX_TYPE_PHOTO:
            append = True
        elif content_type != "image" and api.plex_type == v.PLEX_TYPE_PLAYLIST:
            append = True
        elif content_type is None:
            # Needed for widgets, where no content_type is provided
            append = True
        if not append:
            xml.remove(entry)

        # HACK ##################
        # Merge Plex's "Continue watching" with "On deck"
        if entry.get("key") == "/hubs/home/continueWatching":
            pkc_cont_watching = copy.deepcopy(entry)
            pkc_cont_watching.set("key", "/hubs/continueWatching")
            title = pkc_cont_watching.get("title") or "Continue Watching"
            pkc_cont_watching.set("title", "PKC %s" % title)
    if pkc_cont_watching:
        for i, entry in enumerate(xml):
            if entry.get("key") == "/hubs/home/continueWatching":
                xml.insert(i + 1, pkc_cont_watching)
                break
    # END HACK ##################
    show_listing(xml)


def watchlater():
    """
    Listing for plex.tv Watch Later section (if signed in to plex.tv)
    """
    _wait_for_auth()
    if utils.window("plex_token") == "":
        LOG.error("No watch later - not signed in to plex.tv")
        raise ListingException
    if utils.window("plex_restricteduser") == "true":
        LOG.error("No watch later - restricted user")
        raise ListingException
    app.init(entrypoint=True)
    xml = DU().downloadUrl(
        "https://plex.tv/pms/playlists/queue/all",
        authenticate=False,
        headerOptions={"X-Plex-Token": utils.window("plex_token")},
    )
    try:
        xml[0].attrib
    except (TypeError, IndexError, AttributeError):
        LOG.error("Could not download watch later list from plex.tv")
        raise ListingException
    show_listing(xml)


def _download_watchlist():
    """Download every page of the provider Watchlist without using PMS paging."""
    url = WATCHLIST_URL
    account_hash = discover_cache.active_account_hash()
    headers = clientinfo.getXArgsDeviceInfo(
        {"X-Plex-Token": utils.window("plex_token")}, include_token=False
    )
    result = None
    start = 0
    total_size = None

    while total_size is None or start < total_size:
        page = DU().downloadUrl(
            url,
            parameters={
                "X-Plex-Container-Start": start,
                "X-Plex-Container-Size": WATCHLIST_PAGE_SIZE,
            },
            authenticate=False,
            headerOptions=headers,
            timeout=DISCOVER_HTTP_TIMEOUT,
        )
        if not discover_cache.account_matches(account_hash):
            return None
        try:
            page.attrib
        except AttributeError:
            LOG.error("Could not download Watchlist page starting at %s", start)
            return None

        if result is None:
            result = page
        else:
            result.extend(page)

        try:
            total_size = int(page.get("totalSize"))
        except (TypeError, ValueError):
            LOG.error("Plex Watchlist page did not report a valid totalSize")
            return None

        page_size = len(page)
        if page_size == 0:
            if start < total_size:
                LOG.warning("Plex Watchlist ended before the declared total")
                return None
            break
        start += page_size

    return result


def watchlist(section_id=None):
    """
    Listing for plex.tv Watchlist section (if signed in to plex.tv)

    Kodi reloads this widget after every library sync, so serve a recent
    cached Watchlist and revalidate it in the PKC service (stale while
    revalidate). Watchlist mutations drop the cache.
    """
    url = WATCHLIST_URL
    membership_generation = plex_membership.generation()
    account_hash = discover_cache.active_account_hash()
    freshness, cached_xmls = discover_cache.read_xml(url, "watchlist")
    listing_timer.mark("cache")
    if not cached_xmls:
        _wait_for_auth()
    if utils.window("plex_token") == "":
        LOG.error("No watchlist - not signed in to plex.tv")
        raise ListingException
    if utils.window("plex_restricteduser") == "true":
        LOG.error("No watchlist - restricted user")
        raise ListingException
    listing_timer.mark("auth")
    app.init(entrypoint=True)
    listing_timer.mark("init")
    if cached_xmls:
        xml = cached_xmls[0]
        if freshness == discover_cache.CACHE_STALE:
            discover_cache.enqueue_refresh(url, "watchlist")
            LOG.debug("Using stale Plex Watchlist cache")
        else:
            LOG.debug("Using fresh Plex Watchlist cache")
    else:
        generation = discover_cache.watchlist_generation()
        xml = _download_watchlist()
        if xml is not None:
            discover_cache.put_xml(url, [xml], "watchlist", account_hash=account_hash, generation=generation)
        listing_timer.mark("fetch")
    try:
        xml.attrib
    except AttributeError:
        LOG.error("Could not download watch list list from plex.tv")
        raise ListingException
    if not discover_cache.account_matches(account_hash):
        raise ListingException
    if freshness != discover_cache.CACHE_STALE:
        _publish_membership("watchlist", list(xml), account_hash, generation=membership_generation)
    show_listing(xml, None, section_id, False, "watchlist")


def discover_hubs():
    """
    Listing for Plex Discover hub categories (if signed in to plex.tv)
    """
    url = "https://discover.provider.plex.tv/hubs/sections/home?includeMetadata=1"
    # Try the cache first. A cache hit avoids ~850 ms of _wait_for_auth()
    # busy-waiting for the service to authenticate on every cold plugin spawn.
    cached = (discover_cache.active_account_hash(),) + tuple(
        discover_cache.read_xml(url, "catalog"))
    cached_xmls = cached[2]
    listing_timer.mark("cache")
    if cached_xmls is None:
        _wait_for_auth()
        if utils.window("plex_token") == "":
            LOG.error("No discover hubs - not signed in to plex.tv")
            raise ListingException
        if utils.window("plex_restricteduser") == "true":
            LOG.error("No discover hubs - restricted user")
            raise ListingException
    # app.init(entrypoint=True) MUST run on every path (cache hit or miss):
    # it is pure in-memory settings construction (no network I/O in entrypoint
    # mode) and sets app.SYNC/app.CONN/app.ACCOUNT, which listitem generation
    # dereferences via widgets._generate_content -> api.fullpath(). Skipping
    # it on a cache hit leaves app.SYNC=None and crashes with
    # "AttributeError: 'NoneType' object has no attribute 'direct_paths'".
    # Only _wait_for_auth() above is expensive.
    listing_timer.mark("auth")
    app.init(entrypoint=True)
    listing_timer.mark("init")
    xmls = _provider_xmls(
        url,
        (plex_discover.DISCOVER_PROVIDER_HOST,),
        "catalog",
        cached=cached,
    )
    listing_timer.mark("fetch")
    if not xmls:
        LOG.error("Could not download discover hubs from plex.tv")
        raise ListingException
    xbmcplugin.setContent(int(sys.argv[1]), v.CONTENT_TYPE_FILE)
    seen_keys = set()
    prefetch_hub_ids = []
    for xml in xmls:
        for hub in xml:
            title = hub.get("title")
            key = hub.get("key")
            if not title or not key or key in seen_keys:
                continue
            # With includeMetadata Plex supplies the preview cards beneath a
            # hub. Avoid a dead-end category when every card is a trailer/clip
            # rather than an item Plex can add to a Watchlist or play locally.
            child_types = [child.get("type") for child in hub if child.get("type")]
            if child_types and not any(
                item_type in DISCOVER_DETAIL_TYPES for item_type in child_types
            ):
                continue
            seen_keys.add(key)
            # The hub 'key' is the full API path, e.g.
            # /hubs/sections/home/top_watchlisted
            # Use the last path segment as the hub_id so discover_hub()
            # constructs the correct URL. Do not use hubIdentifier (for
            # example, 'home.top_watchlisted') because the API expects the
            # bare slug.
            hub_slug = key.rsplit("/", 1)[-1]
            if not plex_discover.normalize_rating_key(hub_slug):
                continue
            prefetch_hub_ids.append(hub_slug)
            path = "plugin://%s/?mode=discover_hub&hub_id=%s" % (
                v.ADDON_ID,
                hub_slug,
            )
            directory_item(title, path)
    listing_timer.items(len(prefetch_hub_ids))
    listing_timer.mark("add")
    xbmcplugin.addSortMethod(int(sys.argv[1]), xbmcplugin.SORT_METHOD_UNSORTED)
    _prefetch_discover_hubs(prefetch_hub_ids)


def discover_hub(hub_id):
    """
    Listing for a specific Plex Discover hub (if signed in to plex.tv)
    """
    url = _discover_hub_url(hub_id)
    cached = (discover_cache.active_account_hash(),) + tuple(
        discover_cache.read_xml(url, "hub"))
    cached_xmls = cached[2]
    listing_timer.mark("cache")
    if cached_xmls is None:
        _wait_for_auth()
        if utils.window("plex_token") == "":
            LOG.error("No discover hub - not signed in to plex.tv")
            raise ListingException
        if utils.window("plex_restricteduser") == "true":
            LOG.error("No discover hub - restricted user")
            raise ListingException
    # See discover_hubs(): app.init(entrypoint=True) must run on every path
    # or app.SYNC stays None and listitem generation crashes in fullpath().
    listing_timer.mark("auth")
    app.init(entrypoint=True)
    listing_timer.mark("init")
    xmls = _provider_xmls(
        url,
        (plex_discover.DISCOVER_PROVIDER_HOST,),
        "hub",
        cached=cached,
    )
    listing_timer.mark("fetch")
    if not xmls:
        LOG.error("Could not download discover hub %s from plex.tv", hub_id)
        raise ListingException
    xbmcplugin.setPluginCategory(int(sys.argv[1]), xmls[0].get("title") or "")
    browse_hubs = [
        child for xml in xmls for child in xml
        if child.get("type") != "clip"
        and plex_discover.BROWSE_PATH.fullmatch(child.get("key") or "")
    ]
    if not hub_id.startswith("/library/awards/"):
        page_hubs = [
            _discover_hub_url(child.get("key")) for child in browse_hubs
            if child.tag == "Hub" and child.get("type") == "mixed"
            and child.get("hubIdentifier") not in DISCOVER_PAGE_SKIPPED_HUBS
        ][:DISCOVER_PAGE_HUBS]
        if page_hubs:
            browse_hubs = []
            with ThreadPoolExecutor(max_workers=DISCOVER_PAGE_HUBS) as executor:
                xmls = [xml for hub_xmls in executor.map(
                    lambda hub_url: _provider_xmls(
                        hub_url, (plex_discover.DISCOVER_PROVIDER_HOST,), "hub"),
                    page_hubs) for xml in hub_xmls]
            listing_timer.mark("hubs")
    # Filter out placeholder items (spacers)
    metadata = []
    seen_rating_keys = set()
    for xml in xmls:
        for child in xml:
            rating_key = plex_discover.normalize_rating_key(child.get("ratingKey"))
            if child.get("type") not in DISCOVER_DETAIL_TYPES or rating_key is None:
                continue
            if rating_key in seen_rating_keys:
                continue
            seen_rating_keys.add(rating_key)
            metadata.append(child)
    if browse_hubs:
        xbmcplugin.setContent(int(sys.argv[1]), v.CONTENT_TYPE_FILE)
        for child in browse_hubs:
            directory_item(
                child.get("title"),
                "plugin://%s/?%s" % (v.ADDON_ID, urlencode(
                    {"mode": "discover_hub", "hub_id": child.get("key")})),
                thumb=child.get("thumb"),
                fanart=next((image.get("url") for image in child
                             if image.get("type") == "background"), None),
            )
        return
    if not metadata:
        LOG.info("No items in discover hub %s", hub_id)
        return
    _add_discover_cards(metadata, url)


def discover_children(rating_key):
    """
    Seasons of a Plex Discover show, or episodes of a season, also if the
    library does not have them. An episode in the library plays from there.
    """
    rating_key = plex_discover.normalize_rating_key(rating_key)
    if rating_key is None:
        LOG.error("Cannot list a Plex Discover show with an invalid rating key")
        raise ListingException
    _wait_for_auth()
    app.init(entrypoint=True)
    rows, start, total = [], 0, 1
    while start < total:
        url = plex_discover.METADATA_CHILDREN_URL % (rating_key, start)
        xmls = _provider_xmls(url, (plex_discover.METADATA_PROVIDER_HOST,), "detail")
        if not xmls:
            break
        rows.extend(xmls[0])
        total = int(xmls[0].get("totalSize") or 0)
        start += plex_discover.METADATA_CHILDREN_SIZE
    metadata = [
        child
        for child in rows
        if child.get("type") in ("season", "episode")
        and plex_discover.normalize_rating_key(child.get("ratingKey"))
    ]
    listing_timer.mark("fetch")
    if metadata:
        # Specials (season 0) come last
        metadata.sort(key=lambda child: child.get("type") == "season" and child.get("index") == "0")
        _add_discover_cards(metadata, url)


def downloads(keys):
    """
    The movies and shows that Radarr and Sonarr search or download, in the
    order of keys: Plex rating keys with a dot between them. A title in the
    library opens from there.
    """
    keys = [key for key in map(plex_discover.normalize_rating_key, (keys or "").split(".")) if key]
    if not keys:
        return
    _wait_for_auth()
    app.init(entrypoint=True)
    url = plex_discover.METADATA_ITEM_URL % ",".join(keys)
    xmls = _provider_xmls(url, (plex_discover.METADATA_PROVIDER_HOST,), "detail")
    metadata = [child for xml in xmls for child in xml if child.get("ratingKey") in keys]
    if not metadata:
        return
    metadata.sort(key=lambda child: keys.index(child.get("ratingKey")))
    xbmcplugin.setContent(int(sys.argv[1]), v.CONTENT_TYPE_FILE)
    cards = []
    for _, item, _ in _discover_cards(metadata, url):
        # The skin shows the progress on the items with this mark
        item["extraproperties"]["PlexDownload"] = "true"
        item = widgets.prepare_listitem(item)
        card = widgets.create_listitem(item) if item is not None else None
        if card is not None:
            cards.append(card)
    _add_community_cards(cards)


def discover_search(query, plex_type=None):
    """
    Listing of the movies and shows Plex Discover finds for query, in the order
    of Plex. plex_type: "movie" or "show" to list only these
    """
    query = (query or "").strip()[:200]
    if not query:
        return
    from . import starlight

    _wait_for_auth()
    app.init(entrypoint=True)
    listing_timer.mark("init")
    url = "https://%s/library/search?%s" % (
        plex_discover.DISCOVER_PROVIDER_HOST,
        urlencode({
            "query": query,
            "searchProviders": "discover",
            "searchTypes": {"movie": "movies", "show": "tv"}.get(plex_type, "movies,tv"),
            "includeMetadata": 1,
            "limit": DISCOVER_SEARCH_LIMIT,
        }),
    )
    account_hash = discover_cache.active_account_hash()
    cached = discover_cache.read_json(url, "discover_search")
    if cached is None:
        titles, _ = starlight.search_records(starlight._fetch(url))
        listing_timer.mark("search")
        cached = {"Metadata": starlight.hydrate(titles, DISCOVER_SEARCH_OPTIONS)}
        discover_cache.put_json(url, cached, "discover_search", account_hash)
    metadata = starlight.metadata(cached["Metadata"])
    listing_timer.mark("fetch")
    if metadata:
        xbmcplugin.addSortMethod(int(sys.argv[1]), xbmcplugin.SORT_METHOD_UNSORTED)
        _add_discover_cards(metadata, url)


def _add_discover_cards(metadata, url):
    """Add the Plex Discover titles metadata to the listing"""
    content_type = v.CONTENT_FROM_PLEX_TYPE.get(API(metadata[0]).plex_type, v.CONTENT_TYPE_FILE)
    xbmcplugin.setContent(int(sys.argv[1]), content_type)
    cards = _discover_cards(metadata, url)
    cards = [widgets.prepare_listitem(card) for _, card, _ in cards]
    cards = [widgets.create_listitem(card) for card in cards if card is not None]
    cards = [card for card in cards if card is not None]
    listing_timer.mark("build")
    listing_timer.items(len(cards))
    _add_community_cards(cards)
    listing_timer.mark("add")


def _discover_cards(metadata, url, account_hash=None):
    """Build ordered provider cards with exact local playback matches."""
    account_hash = discover_cache.active_account_hash() if account_hash is None else account_hash
    if not metadata or not discover_cache.account_matches(account_hash):
        return []
    first_api = API(metadata[0])
    plex_type = first_api.plex_type
    widgets.PLEX_TYPE = plex_type
    widgets.SYNCHED = False
    widgets.SECTION_ID = None
    widgets.KEY = None
    # Starlight opens native information directly from a hub card.
    # Resolve the provider GUID before emitting the tile so a synced library
    # item carries its normal DBID and playable PKC path into that dialog.
    # A library item matched by a legacy agent has no plex:// guid; it is
    # matched by its TMDb, IMDb or TVDB id instead (one batched DB read).
    # Keep the provider XML untouched: its opaque ratingKey remains the only
    # valid identity for a provider-only Watchlist item.
    local_apis_by_guid = {}
    for local_api in mass_api(
        copy.deepcopy(metadata), check_by_guid=True, match_external_ids=True
    ):
        local_guid = local_api.xml.get("guid")
        if local_guid:
            local_apis_by_guid.setdefault(local_guid, local_api)
    # The provider response has one shared timestamp.  Check it once before
    # building tiles; doing this per tile needlessly reparses the same cache
    # record on the Kodi listing hot path.
    provider_state_is_current = discover_cache.source_is_current(url)
    tiles = [
        (provider_api, local_apis_by_guid.get(provider_api.xml.get("guid")))
        for provider_api in mass_api(metadata)
    ]
    listing_timer.mark("match")
    widgets.prefetch_kodi_details(
        local_api or provider_api for provider_api, local_api in tiles
    )
    listing_timer.mark("details")
    # Read once for all tiles
    listing = discover_cache.listing_hints(account_hash)
    membership_account = utils.window("PKC.Account.Hash")
    favourite_keys, account_hash = _listing_favourites(account_hash)
    all_items = []
    for provider_api, local_api in tiles:
        child = provider_api.xml
        api = local_api or provider_api
        item = widgets.generate_item(api, membership_account)
        if item is None:
            continue
        # Keep the provider identity for direct Watchlist actions. A local
        # match deliberately retains its native PKC playback route; only
        # provider-only items need a detail route and a non-playable state.
        rating_key = _set_provider_props(
            item, child, provider_state_is_current, listing
        )
        if rating_key is None:
            continue
        item["extraproperties"]["PlexDiscoverDetail"] = "true"
        if favourite_keys is not None:
            item["extraproperties"]["PlexFavouriteHint"] = (
                "present" if rating_key in favourite_keys else "absent"
            )
        if local_api is None:
            item["file"] = utils.extend_url(
                "plugin://%s" % v.ADDON_ID,
                {
                    "mode": "discover_detail",
                    "rating_key": rating_key,
                    "plex_type": provider_api.plex_type,
                },
            )
            item["isFolder"] = False
            item["IsPlayable"] = "false"
        if provider_api.plex_type == v.PLEX_TYPE_SEASON:
            # Lists every episode, not only those in the library
            item["file"] = utils.extend_url(
                "plugin://%s/" % v.ADDON_ID,
                {"mode": "discover_children", "rating_key": rating_key},
            )
            item["isFolder"] = True
        all_items.append(item)
    if favourite_keys is not None and not discover_cache.account_matches(account_hash):
        # The Plex account changed while the tiles were built
        for item in all_items:
            item["extraproperties"].pop("PlexFavouriteHint", None)
    return [(item["file"], item, item.get("isFolder", False)) for item in all_items]


def _listing_favourites(account_hash=None):
    """Load one complete favourite membership set before a provider row renders."""
    account_hash = discover_cache.active_account_hash() if account_hash is None else account_hash
    if not discover_cache.account_matches(account_hash):
        return None, None
    try:
        selections = json.loads(utils.settings("plex_favourite_lists") or "{}")
    except (TypeError, ValueError):
        return None, None
    if not isinstance(selections, dict) or not selections:
        return None, None
    generation = plex_membership.generation()
    if not discover_cache.account_matches(account_hash):
        return None, None
    keys = _community().favourite_membership(cached_only=True)
    if not discover_cache.account_matches(account_hash):
        return None, None
    plex_membership.publish_keys("favourites", keys, account_hash=account_hash, generation=generation)
    if (keys is None and discover_cache.account_matches(account_hash)
            and _community().selected_list() is not None
            and discover_cache.account_matches(account_hash)):
        discover_cache.enqueue_refresh("https://community.plex.tv/api/favourites", "community_membership")
    return keys, account_hash


def _publish_membership(kind, metadata, account_hash=None, generation=None, keys=None):
    """Project verified source metadata after the current PKC service starts."""
    if not utils.window("PKC.Account.Hash"):
        return False
    return plex_membership.publish(kind, metadata, account_hash=account_hash, generation=generation, keys=keys)


def _refresh_favourites(account_hash):
    """Refresh selected-List membership in the existing idle cache worker."""
    generation = plex_membership.generation()
    selection = _community().selected_list()
    if selection is None:
        plex_membership.publish_keys("favourites", None, account_hash=account_hash)
        return True
    keys = _community().favourite_membership()
    if keys is None or not discover_cache.account_matches(account_hash):
        return False
    metadata = []
    hydrated = True
    ordered = sorted(keys)
    for start in range(0, len(ordered), 24):
        url = plex_discover.METADATA_ITEM_URL % ",".join(ordered[start:start + 24])
        xmls = _provider_xmls(url, (plex_discover.METADATA_PROVIDER_HOST,), "detail")
        hydrated = hydrated and bool(xmls)
        if not discover_cache.account_matches(account_hash) or _community().selected_list() != selection:
            return False
        metadata.extend(child for xml in xmls for child in xml)
    if _community().selected_list() != selection or not discover_cache.account_matches(account_hash):
        return False
    if not _publish_membership("favourites", metadata if hydrated else None, account_hash,
                               generation=generation, keys=keys):
        return False
    if (plex_membership.generation() != generation
            or _community().selected_list() != selection):
        return False
    utils.window("PKC.Favourites.ListName", value=selection["name"])
    return hydrated


def discover_detail(rating_key, library_only=False):
    """
    Open native details for one provider-only Discover item.
    library_only: replace the open details page, but only if the library has
    the title by now
    """
    rating_key = plex_discover.normalize_rating_key(rating_key)
    if rating_key is None:
        LOG.error("Cannot open Plex Discover details with an invalid rating key")
        return False
    _wait_for_auth()
    if utils.window("plex_token") == "":
        LOG.error("No Plex Discover details - not signed in to plex.tv")
        return False
    if utils.window("plex_restricteduser") == "true":
        LOG.error("No Plex Discover details - restricted user")
        return False
    app.init(entrypoint=True)
    url = plex_discover.METADATA_ITEM_URL % rating_key
    xmls = _provider_xmls(
        url,
        (plex_discover.METADATA_PROVIDER_HOST,),
        "detail",
        item_key=rating_key,
    )
    metadata = [
        child
        for xml in xmls
        for child in xml
        if plex_discover.normalize_rating_key(child.get("ratingKey")) == rating_key
    ]
    if not metadata:
        LOG.error("Could not load Plex Discover metadata for %s", rating_key)
        return False
    if metadata[0].get("type") not in LIST_DETAIL_TYPES:
        LOG.info("Ignoring unsupported Plex Discover type for %s", rating_key)
        return False
    # Provider rating keys are global Plex Discover identities, not local PMS
    # rating keys.  Resolve the exact provider GUID, then its TMDb, IMDb or
    # TVDB id, against the synced PKC database before falling back to the
    # provider-only detail item.  This is the same native GUID path used by
    # the hub tiles and deliberately avoids a title/year match.
    library_apis = mass_api(
        [metadata[0]], check_by_guid=True, match_external_ids=True
    )
    library_match = bool(library_apis)
    if library_only and not library_match:
        return False
    api = library_apis[0] if library_match else mass_api([metadata[0]])[0]
    widgets.PLEX_TYPE = api.plex_type
    widgets.SYNCHED = False
    widgets.SECTION_ID = None
    widgets.KEY = None
    item = widgets.generate_item(api)
    if item is None:
        LOG.error("Could not build Plex Discover details for %s", rating_key)
        return False
    props = item.setdefault("extraproperties", {})
    props["ratingKey"] = rating_key
    props["PlexKey"] = rating_key
    props["PlexType"] = "tv" if metadata[0].get("type") == "show" else metadata[0].get("type", "")
    provider_hint = None
    if discover_cache.source_is_current(url):
        provider_hint = watchlist_state.provider_state_hint(
            metadata[0].get("userState")
        )
    watchlist_hint = discover_cache.watchlist_hint(rating_key, provider_hint)
    if watchlist_hint:
        props[watchlist_state.DISCOVER_HINT_PROPERTY] = watchlist_hint
    guid = metadata[0].get("guid")
    if guid:
        props["plexguid"] = guid
    props["PlexDiscoverDetail"] = "true"
    if not library_match:
        # The provider title has no local PMS playback path.
        # Starlight presents the Watchlist action before playback.
        item["file"] = ""
        item["isFolder"] = False
        item["IsPlayable"] = "false"
    listitem = widgets.create_listitem(widgets.prepare_listitem(item), as_tuple=False)
    if library_only:
        xbmc.executebuiltin("Dialog.Close(movieinformation,true)", True)
    xbmcgui.Dialog().info(listitem)
    return True


def _is_widget_key(key):
    path = (key or "").split("?", 1)[0].split("&", 1)[0]
    if path.startswith("/hubs/"):
        return not path.startswith("/hubs/search")
    return path.endswith(WIDGET_KEY_SUFFIXES)


def _widget_container_size(key):
    """
    Returns the X-Plex-Container-Size to request for key, or None for an
    uncapped listing.

    Only widget-type endpoints are capped, and only when Kodi is not showing
    a media window (i.e. the listing feeds a Home/skin widget). Browsing in
    the Videos/Music windows - where the user pages through everything - is
    never truncated.
    """
    if not _is_widget_key(key) or xbmc.getCondVisibility("Window.IsMedia"):
        return None
    size = utils.cast(int, app.APP.fetch_pms_item_number) or 0
    # Never show fewer items than the user's widget limit for Kodi nodes
    size = max(size, utils.cast(int, utils.settings("widgetLimit")) or 0)
    return size or None


def browse_plex(
    key=None,
    plex_type=None,
    section_id=None,
    synched=True,
    args=None,
    prompt=None,
    query=None,
):
    """
    Lists the content of a Plex folder, e.g. channels. Either pass in key (to
    be used directly for PMS url {server}<key>) or the section_id

    Pass synched=False if the items have NOT been synched to the Kodi DB
    """
    LOG.debug(
        "Browsing to key %s, section %s, plex_type: %s, synched: %s, "
        'prompt "%s", args %s',
        key,
        section_id,
        plex_type,
        synched,
        prompt,
        args,
    )
    _wait_for_auth()
    listing_timer.mark("auth")
    app.init(entrypoint=True)
    listing_timer.mark("init")
    args = args or {}
    if query:
        args["query"] = query
    elif prompt:
        prompt = utils.dialog("input", prompt)
        if prompt is None:
            LOG.debug("User cancelled prompt for browse_plex")
            raise ListingException
        prompt = prompt.strip()
        args["query"] = prompt
    container_size = _widget_container_size(key)
    if container_size:
        args.setdefault("X-Plex-Container-Start", 0)
        args.setdefault("X-Plex-Container-Size", container_size)
    xml = DU().downloadUrl(utils.extend_url("{server}%s" % key, args))
    listing_timer.mark("fetch")
    try:
        xml.attrib
    except AttributeError:
        LOG.error("Could not browse to key %s, section %s", key, section_id)
        raise ListingException
    if len(xml) > 0 and xml[0].tag == "Hub":
        # E.g. when hitting the endpoint '/hubs/search'
        answ = etree.Element(xml.tag, attrib=xml.attrib)
        for hub in xml:
            if key == "/hubs/search" and plex_type == v.PLEX_TYPE_SET:
                if hub.get("type") == "collection":
                    for entry in hub.findall("Directory"):
                        path = entry.get("key", "")
                        if re.fullmatch(r"/library/sections/[0-9]+/all\?collection=[0-9]+", path):
                            entry.attrib.pop("type", None)
                            entry.set("title", entry.get("tag", ""))
                            entry.set("fastKey", path)
                            answ.append(entry)
                continue
            if not utils.cast(int, hub.get("size")):
                # Empty category
                continue
            for entry in hub:
                api = API(entry)
                if api.plex_type == v.PLEX_TYPE_TAG:
                    # Append the type before the actual element for all "tags"
                    # like genres, actors, etc.
                    entry.attrib["tag"] = "%s: %s" % (hub.get("title"), api.tag_label())
                answ.append(entry)
        xml = answ
    show_listing(xml, plex_type, section_id, synched, key)


def extras(plex_id):
    """
    Lists all extras for plex_id
    """
    LOG.debug("Showing extras")
    _wait_for_auth()
    app.init(entrypoint=True)
    xml = PF.GetPlexMetadata(plex_id)
    try:
        xml[0].attrib
    except (TypeError, IndexError, KeyError):
        LOG.error("Could not get extras for Plex id %s", plex_id)
        raise ListingException
    extras = API(xml[0]).extras()
    if extras is None:
        return
    for child in xml:
        xml.remove(child)
    for i, child in enumerate(extras):
        xml.insert(i, child)
    show_listing(xml, synched=False, plex_type=v.PLEX_TYPE_MOVIE)
