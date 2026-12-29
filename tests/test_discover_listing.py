import importlib
import sys
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def load_entrypoint():
    module_names = (
        "xbmc",
        "xbmcgui",
        "xbmcplugin",
        "resources.lib.entrypoint",
        "resources.lib.discover_cache",
        "resources.lib.utils",
        "resources.lib.clientinfo",
        "resources.lib.path_ops",
        "resources.lib.downloadutils",
        "resources.lib.plex_api",
        "resources.lib.plex_functions",
        "resources.lib.variables",
        "resources.lib.app",
        "resources.lib.widgets",
        "resources.lib.library_sync",
        "resources.lib.library_sync.nodes",
    )
    resources_lib = sys.modules.get("resources.lib")
    if resources_lib is not None:
        for attribute in (
            "entrypoint",
            "discover_cache",
            "watchlist",
            "utils",
            "clientinfo",
            "path_ops",
            "downloadutils",
            "plex_api",
            "plex_functions",
            "variables",
            "app",
            "widgets",
            "library_sync",
        ):
            if hasattr(resources_lib, attribute):
                delattr(resources_lib, attribute)
    for module_name in module_names:
        sys.modules.pop(module_name, None)
    sys.modules.pop("resources.lib.watchlist", None)

    xbmc = types.ModuleType("xbmc")
    xbmc.sleep = lambda milliseconds: None
    sys.modules["xbmc"] = xbmc

    dialog_calls = []
    xbmcgui = types.ModuleType("xbmcgui")
    xbmcgui.ListItem = object

    class Dialog(object):
        def info(self, listitem):
            dialog_calls.append(listitem)

    xbmcgui.Dialog = Dialog
    sys.modules["xbmcgui"] = xbmcgui

    directory_calls = []
    xbmcplugin = types.ModuleType("xbmcplugin")
    xbmcplugin.SORT_METHOD_UNSORTED = 0
    xbmcplugin.setContent = lambda *args, **kwargs: None
    xbmcplugin.setPluginCategory = lambda *args, **kwargs: None
    xbmcplugin.addDirectoryItems = lambda *args, **kwargs: directory_calls.append(args)
    xbmcplugin.addSortMethod = lambda *args, **kwargs: None
    sys.modules["xbmcplugin"] = xbmcplugin

    modules = {}
    for module_name in module_names[4:]:
        modules[module_name] = types.ModuleType(module_name)
        sys.modules[module_name] = modules[module_name]

    utils = modules["resources.lib.utils"]
    utils.window = lambda key: {
        "plex_authenticated": "true",
        "plex_token": "token",
        "plex_restricteduser": "",
    }.get(key, "")
    utils.settings = lambda key: "0"
    utils.extend_url = lambda url, params: "%s?%s" % (url, urlencode(params))

    modules["resources.lib.clientinfo"].getXArgsDeviceInfo = (
        lambda options=None, include_token=True: dict(options or {})
    )
    modules["resources.lib.downloadutils"].DownloadUtils = object
    modules["resources.lib.app"].init = lambda entrypoint=False: None

    variables = modules["resources.lib.variables"]
    variables.ADDON_ID = "plugin.video.plexkodiconnect"
    variables.CONTENT_TYPE_FILE = "files"
    variables.PLEX_TYPE_SEASON = "season"
    variables.CONTENT_FROM_PLEX_TYPE = {"movie": "movies", "show": "tvshows"}

    cache = modules["resources.lib.discover_cache"]
    cache.active_account_hash = lambda: "account-a"
    cache.account_matches = lambda account: account == "account-a"
    cache.CACHE_FRESH = "fresh"
    cache.CACHE_STALE = "stale"
    cache.read_xml = lambda *args, **kwargs: ("miss", None)
    cache.put_xml = lambda *args, **kwargs: True
    cache.enqueue_refresh = lambda *args, **kwargs: True
    cache.read_json = lambda *args: None
    cache.put_json = lambda *args: True
    cache.source_is_current = lambda *args, **kwargs: True
    cache.watchlist_hint = lambda rating_key, fallback=None, listing=None: fallback
    cache.listing_hints = lambda account_hash=None: types.SimpleNamespace(
        account_hash=account_hash or cache.active_account_hash())

    class API(object):
        def __init__(self, xml):
            self.xml = xml
            self.plex_type = xml.get("type")

    mass_api_calls = []
    external_id_calls = []

    def mass_api(xml, check_by_guid=False, match_external_ids=False):
        mass_api_calls.append((list(xml), check_by_guid))
        external_id_calls.append(match_external_ids)
        if check_by_guid:
            return []
        return [API(child) for child in xml]

    mass_api.external_id_calls = external_id_calls
    modules["resources.lib.plex_api"].API = API
    modules["resources.lib.plex_api"].mass_api = mass_api
    modules["resources.lib.library_sync.nodes"].NODE_TYPES = {}

    widgets = modules["resources.lib.widgets"]
    widgets.generate_item = lambda api, account_hash=None: {
        "title": api.xml.get("title"),
        "label": api.xml.get("title"),
        "type": api.plex_type,
        "file": "plugin://plugin.video.plexkodiconnect?mode=play",
        "extraproperties": {},
    }
    widgets.prefetch_calls = []
    widgets.prefetch_kodi_details = lambda apis: widgets.prefetch_calls.append(list(apis))
    widgets.prepare_listitem = lambda item: item
    widgets.create_listitem = lambda item, as_tuple=True, **kwargs: (
        (item["file"], item, item.get("isFolder", False)) if as_tuple else item
    )

    entrypoint = importlib.import_module("resources.lib.entrypoint")
    entrypoint.sys.argv = ["plugin://plugin.video.plexkodiconnect", "1", ""]
    return entrypoint, directory_calls, dialog_calls, mass_api_calls


def provider_metadata(rating_key="abc123", user_state=None):
    root = ET.Element("MediaContainer")
    attributes = {
        "type": "movie",
        "title": "Provider Movie",
        "ratingKey": rating_key,
        "guid": "plex://movie/%s" % rating_key,
    }
    if user_state is not None:
        attributes["userState"] = str(user_state)
    ET.SubElement(root, "Video", **attributes)
    return root


class DiscoverListingTests(unittest.TestCase):
    def test_provider_cache_returns_a_fresh_listing_without_a_network_request(self):
        entrypoint, _, _, _ = load_entrypoint()
        cached = [provider_metadata("cached")]
        calls = []

        class Cache(object):
            active_account_hash = staticmethod(lambda: "account-a")
            account_matches = staticmethod(lambda account: account == "account-a")
            CACHE_STALE = "stale"

            @staticmethod
            def read_xml(url, cache_kind, item_key=None):
                calls.append(("read", url, cache_kind, item_key))
                return "fresh", cached

            @staticmethod
            def put_xml(url, xmls, cache_kind, **kwargs):
                raise AssertionError("a cache hit must not be written or fetched")

            @staticmethod
            def enqueue_refresh(url, cache_kind):
                raise AssertionError("a fresh cache hit must not enqueue a refresh")

        entrypoint.discover_cache = Cache()

        xmls = entrypoint._provider_xmls(
            "https://discover.provider.plex.tv/hubs/sections/home/new-for-you",
            ("discover.provider.plex.tv",),
            "hub",
        )

        self.assertEqual(xmls, cached)
        self.assertEqual(calls[0][0], "read")
        self.assertEqual(calls[0][2], "hub")

    def test_provider_cache_miss_falls_back_to_network_then_stores_response(self):
        entrypoint, _, _, _ = load_entrypoint()
        stored = []

        class Cache(object):
            active_account_hash = staticmethod(lambda: "account-a")
            account_matches = staticmethod(lambda account: account == "account-a")
            CACHE_STALE = "stale"

            @staticmethod
            def read_xml(url, cache_kind, item_key=None):
                return "miss", None

            @staticmethod
            def put_xml(url, xmls, cache_kind, **kwargs):
                stored.append((url, list(xmls), cache_kind))
                return True

            @staticmethod
            def enqueue_refresh(url, cache_kind):
                raise AssertionError("a cold cache miss must fetch immediately")

        class Response(object):
            status_code = 200
            content = ET.tostring(provider_metadata("network"))
            headers = {}

        class Downloader(object):
            calls = []

            def downloadUrl(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return Response()

        downloader = Downloader()
        entrypoint.discover_cache = Cache()
        entrypoint.DU = lambda: downloader

        xmls = entrypoint._provider_xmls(
            "https://discover.provider.plex.tv/hubs/sections/home/new-for-you",
            ("discover.provider.plex.tv",),
            "hub",
        )

        self.assertEqual(len(downloader.calls), 1)
        self.assertEqual(xmls[0][0].get("ratingKey"), "network")
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0][1][0][0].get("ratingKey"), "network")
        self.assertEqual(stored[0][2], "hub")

    def test_provider_stale_cache_renders_without_foreground_network_io(self):
        entrypoint, _, _, _ = load_entrypoint()
        cached = [provider_metadata("stale")]
        refreshes = []

        class Cache(object):
            active_account_hash = staticmethod(lambda: "account-a")
            account_matches = staticmethod(lambda account: account == "account-a")
            CACHE_STALE = "stale"

            @staticmethod
            def read_xml(url, cache_kind, item_key=None):
                return "stale", cached

            @staticmethod
            def enqueue_refresh(url, cache_kind):
                refreshes.append((url, cache_kind))
                return True

            @staticmethod
            def put_xml(url, xmls, cache_kind, **kwargs):
                raise AssertionError("a stale cache must not block on a foreground write")

        entrypoint.discover_cache = Cache()
        entrypoint.DU = lambda: self.fail("stale cache must not call Plex in the UI")

        xmls = entrypoint._provider_xmls(
            "https://discover.provider.plex.tv/hubs/sections/home/new-for-you",
            ("discover.provider.plex.tv",),
            "hub",
        )

        self.assertEqual(xmls, cached)
        self.assertEqual(
            refreshes,
            [
                (
                    "https://discover.provider.plex.tv/hubs/sections/home/new-for-you",
                    "hub",
                )
            ],
        )

    def test_provider_redirect_uses_one_bounded_batch_for_widget_latency(self):
        entrypoint, _, _, _ = load_entrypoint()
        services = ["service-%s" % index for index in range(41)]
        location = (
            "https://discover.provider.plex.tv/hubs/sections/home/new-for-you?%s"
            % (
                urlencode(
                    [
                        ("x-plex-preferred-services[]", service)
                        for service in services
                    ]
                    + [("other", "value")]
                )
            )
        )

        class Response(object):
            def __init__(self, status_code, content=b"", headers=None):
                self.status_code = status_code
                self.content = content
                self.headers = headers or {}

        class Downloader(object):
            def __init__(self):
                self.calls = []
                self.responses = [
                    Response(302, headers={"Location": location}),
                    Response(200, ET.tostring(provider_metadata())),
                ]

            def downloadUrl(self, url, **kwargs):
                self.calls.append((url, kwargs))
                return self.responses.pop(0)

        downloader = Downloader()
        entrypoint.DU = lambda: downloader

        xmls = entrypoint._provider_xmls(
            "https://discover.provider.plex.tv/hubs/sections/home/new-for-you",
            ("discover.provider.plex.tv",),
        )

        self.assertEqual(len(xmls), 1)
        self.assertEqual(len(downloader.calls), 2)
        redirected_url, kwargs = downloader.calls[1]
        self.assertEqual(
            redirected_url.count("x-plex-preferred-services%5B%5D="), 20
        )
        self.assertFalse(kwargs["allow_redirects"])

    def _watchlist_with_cache(self, freshness, cached):
        entrypoint, _, _, _ = load_entrypoint()
        calls = {"download": 0, "read": [], "put": [], "enqueue": [], "listing": []}

        def read_xml(url, kind):
            calls["read"].append((url, kind))
            return freshness, cached

        entrypoint.discover_cache.read_xml = read_xml
        entrypoint.discover_cache.watchlist_generation = lambda: "generation"
        entrypoint.discover_cache.put_xml = (
            lambda url, xmls, kind, generation=None, **kwargs: calls["put"].append(
                (url, xmls, kind, generation)
            )
            or True
        )
        entrypoint.discover_cache.enqueue_refresh = (
            lambda url, kind: calls["enqueue"].append((url, kind)) or True
        )
        downloaded = provider_metadata("downloaded")

        def download():
            calls["download"] += 1
            return downloaded

        entrypoint._download_watchlist = download
        entrypoint._wait_for_auth = lambda: None
        entrypoint.show_listing = lambda xml, *args: calls["listing"].append(xml)
        entrypoint.watchlist()
        return entrypoint, calls, downloaded

    def test_watchlist_fresh_cache_lists_without_network(self):
        cached = provider_metadata("cached")
        _, calls, _ = self._watchlist_with_cache("fresh", [cached])

        self.assertEqual(calls["download"], 0)
        self.assertEqual(calls["enqueue"], [])
        self.assertEqual(calls["listing"], [cached])

    def test_watchlist_stale_cache_lists_and_revalidates_in_background(self):
        cached = provider_metadata("cached")
        entrypoint, calls, _ = self._watchlist_with_cache("stale", [cached])

        self.assertEqual(calls["download"], 0)
        self.assertEqual(calls["enqueue"], [(entrypoint.WATCHLIST_URL, "watchlist")])
        self.assertEqual(calls["listing"], [cached])

    def test_watchlist_cache_miss_downloads_and_stores(self):
        entrypoint, calls, downloaded = self._watchlist_with_cache("miss", None)

        self.assertEqual(calls["download"], 1)
        self.assertEqual(
            calls["put"],
            [(entrypoint.WATCHLIST_URL, [downloaded], "watchlist", "generation")],
        )
        self.assertEqual(calls["listing"], [downloaded])

    def test_watchlist_listing_caches_the_one_url_that_requests_provider_ids(self):
        entrypoint, calls, downloaded = self._watchlist_with_cache("miss", None)

        url = entrypoint.WATCHLIST_URL
        # discover_cache, its membership hints and the service warm-up use
        # the same plex_discover constant
        self.assertIs(url, entrypoint.plex_discover.WATCHLIST_URL)
        self.assertEqual(
            url,
            "https://discover.provider.plex.tv/library/sections/watchlist/all"
            "?includeGuids=1",
        )
        self.assertEqual(calls["read"], [(url, "watchlist")])
        self.assertEqual(calls["put"], [(url, [downloaded], "watchlist", "generation")])

    def _watchlist_listing(self, xml):
        """Render the cached Watchlist through the real show_listing."""
        entrypoint, directory_calls, _, _ = load_entrypoint()
        entrypoint.discover_cache.read_xml = lambda url, kind: ("fresh", [xml])
        entrypoint.v.PLEX_TYPE_VIDEO = "video"
        entrypoint.v.PLEX_TYPE_EPISODE = "episode"
        entrypoint.v.CONTENT_FROM_PLEX_TYPE["video"] = "videos"
        entrypoint.widgets.prepare_listitem = lambda item, key=None: item
        lookups = []

        class WatchlistAPI(object):
            tag = "Video"
            fast_key = None

            def __init__(self, xml, kodi_id=None):
                self.xml = xml
                self.plex_type = xml.get("type")
                self.kodi_id = kodi_id

        def mass_api(metadata, check_by_guid=False, match_external_ids=False):
            lookups.append((check_by_guid, match_external_ids))
            if not check_by_guid:
                return [WatchlistAPI(child) for child in metadata]
            matches = []
            for child in metadata:
                # A legacy-agent library item has no plex:// guid; only its
                # TMDb id matches. mass_api keeps the provider guid.
                if match_external_ids and child.find("Guid[@id='tmdb://603']") is not None:
                    child.set("ratingKey", "42")
                    child.set("key", "/library/metadata/42")
                    matches.append(WatchlistAPI(child, kodi_id=42))
            return matches

        entrypoint.API = WatchlistAPI
        entrypoint.mass_api = mass_api
        entrypoint.widgets.generate_item = lambda api, account_hash=None: {
            "title": api.xml.get("title"),
            "label": api.xml.get("title"),
            "type": api.plex_type,
            "file": (
                "plugin://plugin.video.plexkodiconnect.movies/?plex_id=%s&mode=play"
                % api.xml.get("ratingKey")
            ),
            "extraproperties": {"DBID": str(api.kodi_id)} if api.kodi_id else {},
        }

        entrypoint.watchlist()

        self.assertEqual(len(directory_calls), 1)
        return directory_calls[0][1], lookups

    def test_watchlist_external_id_match_builds_the_native_library_tile(self):
        xml = provider_metadata()
        ET.SubElement(xml[0], "Guid", id="imdb://tt0133093")
        ET.SubElement(xml[0], "Guid", id="tmdb://603")
        ET.SubElement(
            xml,
            "Video",
            type="movie",
            title="Provider Only",
            ratingKey="def456",
            guid="plex://movie/def456",
        )

        items, lookups = self._watchlist_listing(xml)

        # Only the library lookup falls back to TMDb/IMDb/TVDB ids
        self.assertEqual(lookups, [(True, True), (False, False)])
        self.assertEqual(len(items), 2)
        path, item, is_folder = items[0]
        self.assertEqual(
            path,
            "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
        )
        self.assertFalse(is_folder)
        self.assertNotEqual(item.get("IsPlayable"), "false")
        self.assertEqual(item["extraproperties"]["DBID"], "42")

        # An unmatched item stays provider-only behind its provider key
        path, item, is_folder = items[1]
        self.assertIn("mode=discover_detail", path)
        self.assertIn("rating_key=def456", path)
        self.assertFalse(is_folder)
        self.assertEqual(item["IsPlayable"], "false")
        self.assertEqual(item["extraproperties"]["ratingKey"], "def456")
        self.assertNotIn("DBID", item["extraproperties"])

    def test_watchlist_without_a_library_match_stays_provider_only(self):
        xml = provider_metadata()
        ET.SubElement(xml[0], "Guid", id="tmdb://999")

        items, lookups = self._watchlist_listing(xml)

        self.assertEqual(lookups, [(True, True), (False, False)])
        self.assertEqual(len(items), 1)
        path, item, _ = items[0]
        self.assertIn("mode=discover_detail", path)
        self.assertIn("rating_key=abc123", path)
        self.assertEqual(item["IsPlayable"], "false")
        self.assertEqual(item["extraproperties"]["ratingKey"], "abc123")
        self.assertNotIn("DBID", item["extraproperties"])

    def _hub_library_tile(self, xml):
        """Render a Discover hub whose one item is matched to the library."""
        entrypoint, directory_calls, _, _ = load_entrypoint()
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        class LocalAPI(object):
            plex_type = "movie"

            def __init__(self, child):
                self.xml = ET.Element("Video", attrib=dict(child.attrib))
                self.xml.set("ratingKey", "42")

        def mass_api(metadata, check_by_guid=False, match_external_ids=False):
            if check_by_guid:
                return [LocalAPI(child) for child in metadata]
            return [entrypoint.API(child) for child in metadata]

        entrypoint.mass_api = mass_api
        entrypoint.widgets.generate_item = lambda api, account_hash=None: {
            "title": api.xml.get("title"),
            "label": api.xml.get("title"),
            "type": api.plex_type,
            "file": "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
            "extraproperties": {"DBID": "42"},
        }
        entrypoint.discover_hub("new-for-you")
        return directory_calls[0][1][0][1]

    def test_watchlist_library_tile_carries_the_hub_provider_props_and_hint(self):
        def provider_xml():
            xml = provider_metadata(user_state=1)
            ET.SubElement(xml[0], "Guid", id="tmdb://603")
            ET.SubElement(
                xml,
                "Video",
                type="movie",
                title="Provider Only",
                ratingKey="def456",
                guid="plex://movie/def456",
            )
            return xml

        items, _ = self._watchlist_listing(provider_xml())
        hub_item = self._hub_library_tile(provider_metadata(user_state=1))

        provider_keys = ("ratingKey", "plexguid", "PlexWatchlistHint")
        path, item, _ = items[0]
        # The library tile keeps its DBID and native PKC playback path
        self.assertEqual(
            path,
            "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
        )
        self.assertNotEqual(item.get("IsPlayable"), "false")
        self.assertEqual(item["extraproperties"]["DBID"], "42")
        # ...and the provider identity and hint exactly like the hub tile
        expected = {
            "ratingKey": "abc123",
            "plexguid": "plex://movie/abc123",
            "PlexWatchlistHint": "present",
        }
        self.assertEqual(
            {k: hub_item["extraproperties"].get(k) for k in provider_keys},
            expected,
        )
        self.assertEqual(
            {k: item["extraproperties"].get(k) for k in provider_keys},
            expected,
        )

        # A provider-only tile is unchanged: only its provider ratingKey
        path, item, _ = items[1]
        self.assertIn("mode=discover_detail", path)
        self.assertIn("rating_key=def456", path)
        self.assertEqual(item["IsPlayable"], "false")
        self.assertEqual(item["extraproperties"], {"ratingKey": "def456"})

    def test_hub_items_use_bulk_database_lookup_and_direct_detail_routes(self):
        entrypoint, directory_calls, _, mass_api_calls = load_entrypoint()
        xml = provider_metadata()
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        entrypoint.discover_hub("new-for-you")

        self.assertEqual(
            [check_by_guid for _, check_by_guid in mass_api_calls],
            [True, False],
        )
        self.assertEqual(len(directory_calls), 1)
        _, items, _ = directory_calls[0]
        path, item, is_folder = items[0]
        self.assertIn("mode=discover_detail", path)
        self.assertIn("rating_key=abc123", path)
        self.assertFalse(is_folder)
        self.assertEqual(item["IsPlayable"], "false")
        self.assertEqual(item["extraproperties"]["ratingKey"], "abc123")
        self.assertEqual(item["extraproperties"]["PlexDiscoverDetail"], "true")

    def _search(self, entrypoint, records, **kwargs):
        """Run discover_search() on the Plex answer records; returns the requested URLs."""
        starlight = importlib.import_module("resources.lib.starlight")
        urls = []

        def fetch(url, cache_kind=None):
            urls.append(url)
            if "/library/metadata/" in url:
                return {"Metadata": []}
            return {"SearchResults": [{"SearchResult": [{"Metadata": r} for r in records]}]}

        with patch.object(starlight, "_fetch", fetch):
            entrypoint.discover_search(**kwargs)
        return urls

    def test_search_lists_plex_titles_in_plex_order_with_detail_routes(self):
        entrypoint, directory_calls, _, _ = load_entrypoint()
        records = [
            {"type": "movie", "title": "Fast & Loose", "ratingKey": "abc123"},
            {"type": "person", "title": "Somebody", "ratingKey": "person1"},
            {"type": "show", "title": "Fast Show", "ratingKey": "def456"},
        ]

        urls = self._search(entrypoint, records, query=" fast & loose ")

        self.assertEqual(parse_qs(urlsplit(urls[0]).query)["query"], ["fast & loose"])
        self.assertEqual(parse_qs(urlsplit(urls[0]).query)["searchTypes"], ["movies,tv"])
        _, items, _ = directory_calls[0]
        self.assertEqual([item["title"] for _, item, _ in items], ["Fast & Loose", "Fast Show"])
        self.assertIn("mode=discover_detail", items[0][0])
        self.assertIn("plex_type=show", items[1][0])

    def test_search_keeps_a_title_that_is_in_the_library(self):
        entrypoint, directory_calls, _, _ = load_entrypoint()
        local = entrypoint.API(ET.Element(
            "Video", type="movie", title="Mine", ratingKey="42", guid="plex://movie/abc123"))
        entrypoint.mass_api = lambda metadata, check_by_guid=False, match_external_ids=False: (
            [local] if check_by_guid else [entrypoint.API(child) for child in metadata])

        self._search(entrypoint, [{"type": "movie", "title": "Mine", "ratingKey": "abc123"}], query="mine")

        _, items, _ = directory_calls[0]
        self.assertEqual(items[0][0], "plugin://plugin.video.plexkodiconnect?mode=play")
        self.assertNotIn("IsPlayable", items[0][1])

    def test_search_limits_plex_to_the_requested_type(self):
        for plex_type, expected in (("movie", "movies"), ("show", "tv")):
            entrypoint, _, _, _ = load_entrypoint()
            urls = self._search(entrypoint, [], query="alien", plex_type=plex_type)
            self.assertEqual(parse_qs(urlsplit(urls[0]).query)["searchTypes"], [expected])

    def _children(self, xml, local=()):
        entrypoint, _, _ = load_entrypoint()[:3]
        sys.modules["resources.lib.variables"].CONTENT_FROM_PLEX_TYPE = {"season": "seasons", "episode": "episodes"}
        entrypoint.mass_api = lambda metadata, check_by_guid=False, match_external_ids=False: (
            list(local) if check_by_guid else [entrypoint.API(child) for child in metadata])
        requested = []
        entrypoint._provider_xmls = lambda url, *args, **kwargs: requested.append(url) or [xml]
        listed = []
        entrypoint._add_community_cards = lambda cards: listed.extend(cards)
        entrypoint.widgets.generate_item = lambda api, account=None: {"file": "library" if api.xml.get("ratingKey") == "7" else "", "type": api.plex_type, "isFolder": False}
        entrypoint.widgets.prefetch_kodi_details = lambda apis: None
        entrypoint.widgets.prepare_listitem = lambda item, key=None: item
        entrypoint.widgets.create_listitem = lambda item, **kwargs: item
        return entrypoint, requested, listed

    def test_show_children_are_season_folders_with_the_specials_last(self):
        xml = ET.fromstring('<MediaContainer><Directory type="season" index="0" ratingKey="s0" guid="plex://season/s0"/>'
                            '<Directory type="season" index="1" ratingKey="s1" guid="plex://season/s1"/></MediaContainer>')
        entrypoint, requested, listed = self._children(xml)
        entrypoint.discover_children("abc")
        self.assertEqual(["https://metadata.provider.plex.tv/library/metadata/abc/children?includeGuids=1&X-Plex-Container-Start=0&X-Plex-Container-Size=100"], requested)
        self.assertEqual(["s1", "s0"], [item["extraproperties"]["ratingKey"] for item in listed])
        self.assertEqual(["discover_children"] * 2, [parse_qs(urlsplit(item["file"]).query)["mode"][0] for item in listed])
        self.assertTrue(all(item["isFolder"] for item in listed))

    def test_season_children_list_every_page(self):
        def page(start, stop):
            xml = ET.Element("MediaContainer", totalSize="170")
            for index in range(start, stop):
                ET.SubElement(xml, "Video", type="episode", index=str(index), ratingKey="e%d" % index, guid="plex://episode/e%d" % index)
            return xml
        entrypoint, _, listed = self._children(None)
        pages = {"0": page(0, 100), "100": page(100, 170)}
        entrypoint._provider_xmls = lambda url, *args, **kwargs: [pages[parse_qs(urlsplit(url).query)["X-Plex-Container-Start"][0]]]
        entrypoint.discover_children("s1")
        self.assertEqual(["e%d" % index for index in range(170)], [item["extraproperties"]["ratingKey"] for item in listed])

    def test_season_children_play_from_the_library_when_it_has_the_episode(self):
        xml = ET.fromstring('<MediaContainer><Video type="episode" index="1" ratingKey="e1" guid="plex://episode/e1"/>'
                            '<Video type="episode" index="2" ratingKey="e2" guid="plex://episode/e2"/></MediaContainer>')
        owned = types.SimpleNamespace(xml=ET.fromstring('<Video type="episode" ratingKey="7" guid="plex://episode/e1"/>'), plex_type="episode")
        entrypoint, _, listed = self._children(xml, [owned])
        entrypoint.discover_children("s1")
        self.assertEqual("library", listed[0]["file"])
        self.assertIn("mode=discover_detail", listed[1]["file"])

    def test_downloads_keep_the_order_and_open_library_titles_from_the_library(self):
        xml = ET.fromstring('<MediaContainer><Video type="movie" ratingKey="m1" guid="plex://movie/m1"/>'
                            '<Directory type="show" ratingKey="s1" guid="plex://show/s1"/></MediaContainer>')
        owned = types.SimpleNamespace(xml=ET.fromstring('<Directory type="show" ratingKey="7" guid="plex://show/s1"/>'), plex_type="show")
        entrypoint, requested, listed = self._children(xml, [owned])
        entrypoint.downloads("s1.gone.m1")
        self.assertIn("/s1,gone,m1?", requested[0])
        self.assertEqual("library", listed[0]["file"])
        self.assertIn("mode=discover_detail", listed[1]["file"])
        self.assertEqual({"true"}, {item["extraproperties"]["PlexDownload"] for item in listed})

    def test_downloads_without_or_with_unsafe_keys_make_no_request(self):
        entrypoint, requested, listed = self._children(ET.fromstring("<MediaContainer/>"))
        for keys in (None, "", "../x", "a/b.."):
            entrypoint.downloads(keys)
        self.assertEqual(([], []), (requested, listed))

    def test_children_of_an_unsafe_key_are_rejected_without_a_request(self):
        entrypoint, requested, _ = self._children(ET.fromstring("<MediaContainer/>"))
        for key in ("../x", "a/b", None):
            with self.assertRaises(entrypoint.ListingException):
                entrypoint.discover_children(key)
        self.assertEqual([], requested)

    def test_blank_search_is_an_empty_listing_without_a_request(self):
        entrypoint, directory_calls, _, _ = load_entrypoint()
        for query in (None, "", "  "):
            self.assertEqual(self._search(entrypoint, [], query=query), [])
        self.assertEqual(directory_calls, [])

    def test_search_repeats_from_the_cache_without_a_request(self):
        entrypoint, directory_calls, _, _ = load_entrypoint()
        store = {}
        cache = entrypoint.discover_cache
        cache.read_json = lambda url, kind: store.get((url, kind))
        cache.put_json = lambda url, payload, kind, account: store.update({(url, kind): payload})
        records = [{"type": "movie", "title": "Heat", "ratingKey": "abc123"}]

        self.assertTrue(self._search(entrypoint, records, query="heat"))
        self.assertEqual(self._search(entrypoint, records, query="heat"), [])

        self.assertEqual([i["title"] for _, i, _ in directory_calls[1][1]], ["Heat"])

    def test_search_asks_for_one_small_detail_batch(self):
        entrypoint, _, _, _ = load_entrypoint()
        records = [{"type": "movie", "title": "M%d" % i, "ratingKey": "k%d" % i} for i in range(20)]
        urls = self._search(entrypoint, records, query="m")
        self.assertEqual(len(urls), 2)
        self.assertEqual(parse_qs(urlsplit(urls[0]).query)["limit"], ["20"])
        self.assertIn("Role", parse_qs(urlsplit(urls[1]).query)["excludeElements"][0])

    def test_genre_page_lists_the_titles_of_its_first_hubs_once(self):
        entrypoint, directory_calls, _, _ = load_entrypoint()
        page = ET.fromstring(
            '<MediaContainer title="Action">'
            '<Hub key="/library/categories/action/trailers" type="clip" title="Trailers"/>'
            '<Hub key="/library/categories/action/trending" type="mixed" title="Trending"/>'
            '<Hub key="/library/categories/action/on-plex" hubIdentifier="on-plex" type="mixed" title="On Plex"/>'
            '<Hub key="/library/categories/action/popular" type="mixed" title="Popular"/>'
            '</MediaContainer>')
        answers = {"action": page, "trending": provider_metadata("aaa"), "popular": provider_metadata("aaa")}
        answers["popular"].append(provider_metadata("bbb")[0])
        requested = []

        def provider_xmls(url, *args, **kwargs):
            requested.append(urlsplit(url).path.rsplit("/", 1)[1])
            return [answers[requested[-1]]] if requested[-1] in answers else []

        entrypoint._provider_xmls = provider_xmls
        categories = []
        entrypoint.xbmcplugin.setPluginCategory = lambda handle, name: categories.append(name)

        entrypoint.discover_hub("/library/categories/action")

        self.assertEqual(sorted(requested), ["action", "popular", "trending"])
        self.assertEqual([i["extraproperties"]["ratingKey"] for _, i, _ in directory_calls[0][1]], ["aaa", "bbb"])
        self.assertEqual(categories, ["Action"])

    def _browse(self, xml, hub_id):
        entrypoint, _, _, _ = load_entrypoint()
        urls, folders = [], []
        entrypoint._provider_xmls = lambda url, *args, **kwargs: urls.append(url) or [ET.fromstring(xml)]
        entrypoint.directory_item = lambda label, path, folder=True, thumb=None, fanart=None: folders.append(
            (label, path, thumb, fanart))
        entrypoint.discover_hub(hub_id)
        return urls, folders

    def test_genre_hub_lists_its_categories_as_folders(self):
        _, folders = self._browse(
            '<MediaContainer><Directory key="/library/categories/action" title="Action" type="hub"'
            ' thumb="https://provider-static.plex.tv/action.png">'
            '<Image type="clearLogo" url="https://provider-static.plex.tv/logo.svg"/>'
            '<Image type="background" url="https://metadata-static.plex.tv/action.jpg"/>'
            '</Directory></MediaContainer>', "genres")
        self.assertEqual(folders, [(
            "Action",
            "plugin://plugin.video.plexkodiconnect/?mode=discover_hub&hub_id=%2Flibrary%2Fcategories%2Faction",
            "https://provider-static.plex.tv/action.png",
            "https://metadata-static.plex.tv/action.jpg")])

    def test_award_page_lists_its_hubs_without_trailers_or_unsafe_keys(self):
        urls, folders = self._browse(
            '<MediaContainer>'
            '<Hub key="/library/awards/bafta/award_trailers" title="Trailers" type="clip"/>'
            '<Hub key="/library/awards/bafta/award_winners" title="Top Winners" type="mixed"/>'
            '<Hub key="/library/awards/bafta:2020s" title="BAFTA" type="directory"/>'
            '<Hub key="https://evil.example/x" title="Bad" type="mixed"/>'
            '<Hub key="/library/categories/../metadata/1" title="Bad" type="mixed"/>'
            '</MediaContainer>', "/library/awards/bafta")
        self.assertTrue(urls[0].startswith("https://discover.provider.plex.tv/library/awards/bafta?"))
        self.assertEqual([folder[0] for folder in folders], ["Top Winners", "BAFTA"])

    def test_unsafe_hub_path_is_rejected_without_a_request(self):
        entrypoint, _, _, _ = load_entrypoint()
        entrypoint._provider_xmls = lambda *args, **kwargs: self.fail("requested")
        for hub_id in ("/library/metadata/1", "/library/categories/../x", "/library/categories/a?b=c", None):
            with self.assertRaises(entrypoint.ListingException):
                entrypoint.discover_hub(hub_id)

    def test_hub_and_detail_publish_the_provider_watchlist_hint(self):
        entrypoint, directory_calls, dialog_calls, _ = load_entrypoint()
        xml = provider_metadata(user_state=0)
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        entrypoint.discover_hub("new-for-you")
        _, items, _ = directory_calls[0]
        self.assertEqual(
            items[0][1]["extraproperties"]["PlexWatchlistHint"], "absent"
        )

        self.assertTrue(entrypoint.discover_detail("abc123"))
        self.assertEqual(
            dialog_calls[0]["extraproperties"]["PlexWatchlistHint"], "absent"
        )

    def test_hub_filters_trailer_clips_before_detail_or_watchlist_actions(self):
        entrypoint, directory_calls, _, mass_api_calls = load_entrypoint()
        xml = provider_metadata()
        ET.SubElement(
            xml,
            "Video",
            type="clip",
            title="Provider Trailer",
            ratingKey="clip123",
            guid="plex://clip/clip123",
        )
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        entrypoint.discover_hub("new-for-you")

        self.assertEqual(
            [check_by_guid for _, check_by_guid in mass_api_calls],
            [True, False],
        )
        _, items, _ = directory_calls[0]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][1]["extraproperties"]["ratingKey"], "abc123")

    def test_hub_prefers_an_exact_guid_library_match_for_native_playback(self):
        entrypoint, directory_calls, _, _ = load_entrypoint()
        xml = provider_metadata()
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        class LocalAPI(object):
            plex_type = "movie"

            def __init__(self):
                self.xml = ET.Element(
                    "Video",
                    type="movie",
                    title="Provider Movie",
                    ratingKey="42",
                    guid="plex://movie/abc123",
                )

        local_api = LocalAPI()
        lookup_calls = []

        def mass_api(metadata, check_by_guid=False, match_external_ids=False):
            lookup_calls.append(check_by_guid)
            if check_by_guid:
                return [local_api]
            return [entrypoint.API(child) for child in metadata]

        entrypoint.mass_api = mass_api
        entrypoint.widgets.generate_item = lambda api, account_hash=None: {
            "title": api.xml.get("title"),
            "label": api.xml.get("title"),
            "type": api.plex_type,
            "movieid": 42,
            "file": "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
            "extraproperties": {"DBID": "42"},
        }

        entrypoint.discover_hub("new-for-you")

        self.assertEqual(lookup_calls, [True, False])
        _, items, _ = directory_calls[0]
        path, item, is_folder = items[0]
        self.assertEqual(
            path,
            "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
        )
        self.assertFalse(is_folder)
        self.assertNotEqual(item.get("IsPlayable"), "false")
        self.assertEqual(item["extraproperties"]["DBID"], "42")
        self.assertEqual(item["extraproperties"]["ratingKey"], "abc123")
        # The library match's Kodi details are fetched for the whole hub at
        # once, before the tiles are built
        self.assertEqual(entrypoint.widgets.prefetch_calls, [[local_api]])

    def test_detail_rejects_a_trailer_clip_without_building_a_dead_play_item(self):
        entrypoint, _, dialog_calls, mass_api_calls = load_entrypoint()
        xml = provider_metadata("clip123")
        xml[0].set("type", "clip")
        xml[0].set("guid", "plex://clip/clip123")
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        self.assertFalse(entrypoint.discover_detail("clip123"))
        self.assertEqual(mass_api_calls, [])
        self.assertEqual(dialog_calls, [])

    def test_detail_uses_exact_provider_key_and_opens_native_info(self):
        entrypoint, _, dialog_calls, mass_api_calls = load_entrypoint()
        xml = provider_metadata()
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        self.assertTrue(entrypoint.discover_detail("abc123"))

        self.assertEqual(
            mass_api_calls,
            [([xml[0]], True), ([xml[0]], False)],
        )
        self.assertEqual(len(dialog_calls), 1)
        item = dialog_calls[0]
        self.assertEqual(item["file"], "")
        self.assertEqual(item["IsPlayable"], "false")
        self.assertEqual(item["extraproperties"]["ratingKey"], "abc123")
        self.assertEqual(
            item["extraproperties"]["plexguid"], "plex://movie/abc123"
        )

    def test_detail_prefers_an_exact_guid_library_match_for_playback(self):
        entrypoint, _, dialog_calls, _ = load_entrypoint()
        xml = provider_metadata()
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]

        class LocalAPI(object):
            plex_type = "movie"

            def __init__(self):
                self.xml = ET.Element(
                    "Video",
                    type="movie",
                    title="Provider Movie",
                    ratingKey="42",
                    guid="plex://movie/abc123",
                )

        local_api = LocalAPI()
        lookup_calls = []

        def mass_api(metadata, check_by_guid=False, match_external_ids=False):
            lookup_calls.append(check_by_guid)
            if check_by_guid:
                return [local_api]
            self.fail("a GUID-resolved local item must not fall back to provider-only")

        entrypoint.mass_api = mass_api
        entrypoint.widgets.generate_item = lambda api, account_hash=None: {
            "title": api.xml.get("title"),
            "label": api.xml.get("title"),
            "type": api.plex_type,
            "movieid": 42,
            "file": "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
            "extraproperties": {"DBID": "42"},
        }

        self.assertTrue(entrypoint.discover_detail("abc123"))

        self.assertEqual(lookup_calls, [True])
        self.assertEqual(len(dialog_calls), 1)
        item = dialog_calls[0]
        self.assertEqual(
            item["file"],
            "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
        )
        self.assertNotEqual(item.get("IsPlayable"), "false")
        self.assertEqual(item["extraproperties"]["DBID"], "42")
        self.assertEqual(item["extraproperties"]["ratingKey"], "abc123")

    def test_hub_and_detail_request_provider_guids_for_the_library_match(self):
        entrypoint, _, _, mass_api_calls = load_entrypoint()
        xml = provider_metadata()
        urls = []

        def provider_xmls(url, *args, **kwargs):
            urls.append(url)
            return [xml]

        entrypoint._provider_xmls = provider_xmls

        entrypoint.discover_hub("new-for-you")
        self.assertTrue(entrypoint.discover_detail("abc123"))

        self.assertIn("includeGuids=1", urls[0])
        self.assertIn("includeMetadata=1", urls[0])
        self.assertEqual(
            urls[1],
            "https://metadata.provider.plex.tv/library/metadata/abc123"
            "?includeGuids=1",
        )
        # Only the library lookups fall back to TMDb/IMDb/TVDB ids
        self.assertEqual(
            [
                (check_by_guid, match_external_ids)
                for (_, check_by_guid), match_external_ids in zip(
                    mass_api_calls, entrypoint.mass_api.external_id_calls
                )
            ],
            [(True, True), (False, False), (True, True), (False, False)],
        )

    def _legacy_agent_library_match(self, entrypoint):
        """A synced item whose PMS guid is com.plexapp.agents.imdb://..."""

        class LocalAPI(object):
            plex_type = "movie"

            def __init__(self, xml):
                self.xml = xml

        def mass_api(metadata, check_by_guid=False, match_external_ids=False):
            if not check_by_guid:
                return [entrypoint.API(child) for child in metadata]
            if not match_external_ids:
                return []
            # mass_api keeps the provider guid and sets the local ratingKey
            local_xml = metadata[0]
            local_xml.set("ratingKey", "42")
            local_xml.set("key", "/library/metadata/42")
            return [LocalAPI(local_xml)]

        entrypoint.mass_api = mass_api
        entrypoint.widgets.generate_item = lambda api, account_hash=None: {
            "title": api.xml.get("title"),
            "label": api.xml.get("title"),
            "type": api.plex_type,
            "movieid": 42,
            "file": (
                "plugin://plugin.video.plexkodiconnect.movies/?plex_id=%s&mode=play"
                % api.xml.get("ratingKey")
            ),
            "extraproperties": {"DBID": "42"}
            if api.xml.get("ratingKey") == "42"
            else {},
        }

    def test_hub_external_id_match_builds_the_native_library_tile(self):
        entrypoint, directory_calls, _, _ = load_entrypoint()
        xml = provider_metadata()
        ET.SubElement(xml[0], "Guid", id="tmdb://603")
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]
        self._legacy_agent_library_match(entrypoint)

        entrypoint.discover_hub("new-for-you")

        _, items, _ = directory_calls[0]
        self.assertEqual(len(items), 1)
        path, item, is_folder = items[0]
        self.assertEqual(
            path,
            "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
        )
        self.assertFalse(is_folder)
        self.assertNotEqual(item.get("IsPlayable"), "false")
        self.assertEqual(item["extraproperties"]["DBID"], "42")
        # The provider identity stays available for Watchlist actions
        self.assertEqual(item["extraproperties"]["ratingKey"], "abc123")
        self.assertEqual(
            item["extraproperties"]["plexguid"], "plex://movie/abc123"
        )

    def test_detail_external_id_match_opens_the_native_library_item(self):
        entrypoint, _, dialog_calls, _ = load_entrypoint()
        xml = provider_metadata()
        ET.SubElement(xml[0], "Guid", id="imdb://tt0133093")
        entrypoint._provider_xmls = lambda *args, **kwargs: [xml]
        self._legacy_agent_library_match(entrypoint)

        self.assertTrue(entrypoint.discover_detail("abc123"))

        item = dialog_calls[0]
        self.assertEqual(
            item["file"],
            "plugin://plugin.video.plexkodiconnect.movies/?plex_id=42&mode=play",
        )
        self.assertNotEqual(item.get("IsPlayable"), "false")
        self.assertEqual(item["extraproperties"]["DBID"], "42")
        self.assertEqual(item["extraproperties"]["ratingKey"], "abc123")
        self.assertEqual(
            item["extraproperties"]["plexguid"], "plex://movie/abc123"
        )


if __name__ == "__main__":
    unittest.main()
