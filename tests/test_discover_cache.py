import importlib
import json
import os
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


LEGACY_WATCHLIST_URL = (
    "https://discover.provider.plex.tv/library/sections/watchlist/all"
)


def load_cache(profile, properties=None):
    module_names = (
        "resources.lib.discover_cache",
        "resources.lib.utils",
        "resources.lib.variables",
        "resources.lib.plex_discover",
    )
    resources_lib = sys.modules.get("resources.lib")
    if resources_lib is not None:
        for attribute in ("discover_cache", "utils", "variables", "plex_discover"):
            if hasattr(resources_lib, attribute):
                delattr(resources_lib, attribute)
    for module_name in module_names:
        sys.modules.pop(module_name, None)

    properties = {"plex_token": "account-one"} if properties is None else properties
    utils = types.ModuleType("resources.lib.utils")

    def window(key, value=None, clear=False):
        if clear:
            properties.pop(key, None)
        elif value is not None:
            properties[key] = value
        else:
            return properties.get(key, "")

    utils.window = window
    sys.modules["resources.lib.utils"] = utils

    variables = types.ModuleType("resources.lib.variables")
    variables.ADDON_PROFILE = profile
    sys.modules["resources.lib.variables"] = variables

    cache = importlib.import_module("resources.lib.discover_cache")
    return cache, properties


def provider_xml(*items):
    root = ET.Element("MediaContainer")
    for rating_key, title in items or (("item", "Cached item"),):
        ET.SubElement(
            root,
            "Video",
            type="movie",
            title=title,
            ratingKey=rating_key,
            guid="plex://movie/%s" % rating_key,
        )
    return root


class DiscoverCacheTests(unittest.TestCase):
    URL = "https://discover.provider.plex.tv/hubs/sections/home/new-for-you?includeMetadata=1&limit=20"
    DETAIL_URL = "https://metadata.provider.plex.tv/library/metadata/item"

    def test_durable_work_emits_typed_service_wake_notifications(self):
        notifications = []
        fake_xbmc = types.ModuleType("xbmc")
        fake_xbmc.executeJSONRPC = notifications.append
        previous_xbmc = sys.modules.get("xbmc")
        sys.modules["xbmc"] = fake_xbmc
        try:
            with tempfile.TemporaryDirectory() as profile:
                cache, _ = load_cache(profile)
                cache.time = lambda: 100.0
                self.assertTrue(self._put_xml(cache))
                self.assertTrue(cache.request_hub_prefetch([self.URL]))
        finally:
            if previous_xbmc is None:
                sys.modules.pop("xbmc", None)
            else:
                sys.modules["xbmc"] = previous_xbmc

        messages = [json.loads(payload)["params"]["message"]
                    for payload in notifications]
        self.assertIn(cache.DISCOVER_MAINTENANCE_MESSAGE, messages)
        self.assertIn(cache.DISCOVER_REFRESH_MESSAGE, messages)

    def _put_xml(self, cache):
        return cache.put_xml(self.URL, [provider_xml()], "hub")

    def test_persistent_record_survives_a_new_plugin_process_and_is_account_scoped(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(self.URL, [provider_xml()], "hub"))

            cache, properties = load_cache(profile)
            cache.time = lambda: 110.0
            freshness, cached = cache.read_xml(self.URL, "hub")

            self.assertEqual(freshness, cache.CACHE_FRESH)
            self.assertEqual(cached[0][0].get("title"), "Cached item")
            properties["plex_token"] = "account-two"
            self.assertEqual(cache.read_xml(self.URL, "hub"), (cache.CACHE_MISS, None))

    def test_json_answer_is_reused_only_while_fresh_for_the_same_account(self):
        payload = {"Metadata": [{"ratingKey": "item", "type": "movie"}]}
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            account = cache.active_account_hash()
            self.assertTrue(cache.put_json(self.DETAIL_URL, payload,
                                           "starlight_detail", account))
            # An XML answer of the same URL is a separate record
            self.assertTrue(cache.put_xml(self.DETAIL_URL, [provider_xml()], "detail"))

            cache, properties = load_cache(profile)
            cache.time = lambda: 110.0
            self.assertEqual(cache.read_json(self.DETAIL_URL, "starlight_detail"), payload)
            self.assertIsNone(cache.read_json(self.DETAIL_URL, "starlight_hub"))
            cache.time = lambda: 101.0 + cache.JSON_CACHE_SECONDS["starlight_detail"]
            self.assertIsNone(cache.read_json(self.DETAIL_URL, "starlight_detail"))
            cache.time = lambda: 110.0
            properties["plex_token"] = "account-two"
            self.assertIsNone(cache.read_json(self.DETAIL_URL, "starlight_detail"))
            # Never stored for an account that is not active anymore
            self.assertFalse(cache.put_json(self.DETAIL_URL, payload,
                                            "starlight_detail", account))

    def test_json_records_have_their_own_cap_and_never_evict_xml_records(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            cache.CACHE_MAX_SOURCE_RECORDS = 2
            cache.CACHE_MAX_JSON_RECORDS = 2
            account = cache.active_account_hash()
            xml_urls = [self.URL + "&n=%d" % number for number in range(2)]
            json_urls = [self.DETAIL_URL + "/%d" % number for number in range(4)]
            paths = []
            for url in xml_urls:
                self.assertTrue(cache.put_xml(url, [provider_xml()], "hub"))
                paths.append(cache._source_path(url))
            for url in json_urls:
                self.assertTrue(cache.put_json(url, {"Metadata": []},
                                               "starlight_detail", account))
                paths.append(cache._source_path(cache.JSON_KEY_PREFIX + url))
            # Oldest first, the XML records the oldest of all
            for age, path in enumerate(paths):
                os.utime(path, (1000 + age, 1000 + age))

            cache.sweep()

            self.assertEqual([Path(path).exists() for path in paths],
                             [True, True, False, False, True, True])

    def test_stale_record_renders_immediately_and_queues_one_refresh(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(self.URL, [provider_xml()], "hub"))

            cache.time = lambda: 100.0 + cache.CACHE_POLICIES["hub"]["fresh"] + 1
            freshness, cached = cache.read_xml(self.URL, "hub")

            self.assertEqual(freshness, cache.CACHE_STALE)
            self.assertEqual(cached[0][0].get("ratingKey"), "item")
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            request = cache.claim_refresh()
            self.assertEqual(request["url"], self.URL)
            self.assertEqual(request["kind"], "hub")
            self.assertTrue(cache.finish_refresh(request, True))
            self.assertIsNone(cache.claim_refresh())

    def test_foreground_write_only_requests_background_maintenance(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            cache._sweep_static_locked = lambda: self.fail(
                "foreground cache writes must not scan the durable cache"
            )

            self.assertTrue(cache.put_xml(self.URL, [provider_xml()], "hub"))
            self.assertEqual(
                properties[cache.CACHE_MAINTENANCE_REQUESTED],
                "100.0",
            )
            self.assertTrue(cache.maintenance_due())

    def test_source_current_check_never_decodes_the_cached_hub_per_tile(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(self.URL, [provider_xml()], "hub"))
            cache._decode_xmls = lambda value: self.fail(
                "source freshness must not decode the full provider response"
            )

            self.assertTrue(cache.source_is_current(self.URL))

    def test_expired_source_is_purged_and_does_not_render(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(self.URL, [provider_xml()], "hub"))
            source_path = cache._source_path(self.URL)

            cache.time = lambda: 100.0 + cache.CACHE_RETENTION_SECONDS + 1
            self.assertEqual(cache.read_xml(self.URL, "hub"), (cache.CACHE_MISS, None))
            cache.sweep()
            self.assertFalse(Path(source_path).exists())

    def test_seen_source_extends_retention_without_preserving_unseen_content(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            second_url = self.URL.replace("new-for-you", "top-watchlisted")
            self.assertTrue(cache.put_xml(self.URL, [provider_xml(("seen", "Seen"))], "hub"))
            self.assertTrue(
                cache.put_xml(second_url, [provider_xml(("unseen", "Unseen"))], "hub")
            )
            seen_path = cache._source_path(self.URL)
            unseen_path = cache._source_path(second_url)

            cache.time = lambda: 100.0 + 13 * 24 * 60 * 60
            self.assertEqual(
                cache.read_xml(self.URL, "hub")[0],
                cache.CACHE_STALE,
            )
            cache.time = lambda: 100.0 + cache.CACHE_RETENTION_SECONDS + 1
            cache.sweep()

            self.assertTrue(Path(seen_path).exists())
            self.assertFalse(Path(unseen_path).exists())
            self.assertEqual(cache.read_xml(self.URL, "hub")[0], cache.CACHE_STALE)

    def test_corrupt_record_is_isolated_and_never_replaces_an_unrelated_item(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            second_url = self.URL.replace("new-for-you", "top-watchlisted")
            self.assertTrue(cache.put_xml(self.URL, [provider_xml(("one", "One"))], "hub"))
            self.assertTrue(
                cache.put_xml(second_url, [provider_xml(("two", "Two"))], "hub")
            )
            Path(cache._source_path(self.URL)).write_text("not json", encoding="utf-8")

            cache.invalidate()
            self.assertEqual(cache.read_xml(self.URL, "hub"), (cache.CACHE_MISS, None))
            freshness, cached = cache.read_xml(second_url, "hub")
            self.assertEqual(freshness, cache.CACHE_FRESH)
            self.assertEqual(cached[0][0].get("ratingKey"), "two")

    def test_watchlist_overlay_expires_before_static_detail_metadata(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(self.DETAIL_URL, [provider_xml()], "detail"))
            self.assertTrue(cache.record_watchlist_state("item", True))

            cache.time = lambda: 101.0
            self.assertEqual(cache.watchlist_hint("item", "absent"), "present")
            cache.time = lambda: 100.0 + cache.WATCHLIST_OVERLAY_SECONDS + 1
            self.assertEqual(cache.watchlist_hint("item", "absent"), "absent")
            self.assertEqual(cache.read_xml(self.DETAIL_URL, "detail")[0], cache.CACHE_FRESH)

    def test_cached_watchlist_listing_answers_membership_hints(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                cache.WATCHLIST_URL,
                [provider_xml(("odyssey", "The Odyssey"))],
                "watchlist",
            ))

            # No verified overlay for these items: the listing decides
            self.assertEqual(cache.watchlist_hint("odyssey", "absent"), "present")
            self.assertEqual(cache.watchlist_hint("other", "present"), "absent")

    def test_membership_hint_is_dropped_with_the_watchlist(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                cache.WATCHLIST_URL,
                [provider_xml(("odyssey", "The Odyssey"))],
                "watchlist",
            ))
            self.assertEqual(cache.watchlist_hint("odyssey"), "present")

            cache.invalidate_watchlist()

            self.assertIsNone(cache.watchlist_hint("odyssey"))

    def test_membership_hints_use_a_cached_watchlist_for_a_day(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            url = cache.WATCHLIST_URL
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                url, [provider_xml(("odyssey", "The Odyssey"))], "watchlist"
            ))

            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0 + 2 * 60 * 60
            # The Watchlist listing itself keeps its one-hour limit
            self.assertEqual(cache.read_xml(url, "watchlist"), (cache.CACHE_MISS, None))
            self.assertEqual(cache.watchlist_hint("odyssey"), "present")
            self.assertEqual(cache.watchlist_hint("other", "present"), "absent")
            # ... and the old copy is revalidated in the background
            self.assertEqual(cache.claim_refresh()["url"], url)

            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0 + cache.WATCHLIST_MEMBERSHIP_STALE_SECONDS + 1
            self.assertEqual(cache.watchlist_hint("odyssey", "absent"), "absent")
            self.assertIsNone(cache.watchlist_hint("odyssey"))

    def test_verified_overlay_wins_over_a_day_old_cached_listing(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                cache.WATCHLIST_URL,
                [provider_xml(("odyssey", "The Odyssey"))],
                "watchlist",
            ))
            cache.time = lambda: 100.0 + 12 * 60 * 60
            self.assertTrue(cache.record_watchlist_state("odyssey", False))

            self.assertEqual(cache.watchlist_hint("odyssey"), "absent")

    def test_verified_overlay_wins_over_the_cached_listing(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                cache.WATCHLIST_URL,
                [provider_xml(("odyssey", "The Odyssey"))],
                "watchlist",
            ))
            self.assertTrue(cache.record_watchlist_state("odyssey", False))

            self.assertEqual(cache.watchlist_hint("odyssey"), "absent")

    def test_watchlist_overlay_is_not_shared_when_the_plex_account_changes(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.record_watchlist_state("item", True))

            cache.time = lambda: 101.0
            self.assertEqual(cache.watchlist_hint("item", "absent"), "present")
            properties["plex_token"] = "account-two"
            self.assertEqual(cache.watchlist_hint("item", "absent"), "absent")

    def count_lookups(self, cache):
        """Counts window property reads and overlay record reads"""
        counts = {"window": 0, "open": 0}
        window, read_json = cache.utils.window, cache._read_json

        def counted_window(key, value=None, clear=False):
            if value is None and not clear:
                counts["window"] += 1
            return window(key, value=value, clear=clear)

        def counted_read_json(filename):
            counts["open"] += 1
            return read_json(filename)
        cache.utils.window = counted_window
        cache._read_json = counted_read_json
        return counts

    def test_listing_reads_the_overlays_once_for_all_tiles(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            # Toggled minutes ago: no overlay can be fresh any more
            self.assertTrue(cache.record_watchlist_state("odyssey", False))
            cache.time = lambda: 100.0 + cache.WATCHLIST_OVERLAY_SECONDS + 1
            counts = self.count_lookups(cache)

            listing = cache.listing_hints()
            per_listing = dict(counts)
            hints = [cache.watchlist_hint("item%s" % number, "absent", listing)
                     for number in range(50)]

            self.assertEqual(hints, ["absent"] * 50)
            # Not 3 window reads and a failed file open per tile
            self.assertEqual(counts, per_listing)

    def test_listing_hints_keep_recent_overlays(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.record_watchlist_state("odyssey", True))
            cache.time = lambda: 101.0

            listing = cache.listing_hints()
            self.assertEqual(cache.watchlist_hint("odyssey", "absent", listing), "present")
            self.assertEqual(cache.watchlist_hint("other", "absent", listing), "absent")

            # Kodi restarted: only the overlay record on disk is left
            for key in [key for key in properties if key != "plex_token"]:
                del properties[key]
            counts = self.count_lookups(cache)
            listing = cache.listing_hints()
            self.assertEqual(cache.watchlist_hint("odyssey", "absent", listing), "present")
            self.assertEqual(cache.watchlist_hint("other", "absent", listing), "absent")
            # Only the record of the item with an overlay is read
            self.assertEqual(counts["open"], 1)

    def test_listing_hints_belong_to_one_account(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.record_watchlist_state("item", True))
            cache.time = lambda: 101.0
            properties["plex_token"] = "account-two"

            listing = cache.listing_hints()
            self.assertEqual(cache.watchlist_hint("item", "absent", listing), "absent")

    def count_decodes(self, cache):
        """Counts base64 and zlib decodes of window or record payloads"""
        decodes = []
        inflate = cache._inflate

        def counted(*args, **kwargs):
            decodes.append(True)
            return inflate(*args, **kwargs)
        cache._inflate = counted
        return decodes

    def test_second_hit_in_one_process_skips_the_window_payload(self):
        # Kodi reuses the plugin's Python interpreter: the decoded hub of the
        # last listing is still in memory
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(self._put_xml(cache))
            decodes = self.count_decodes(cache)
            payload_reads = []
            window = cache.utils.window

            def counted_window(key, value=None, clear=False):
                if key.endswith(cache.CACHE_PAYLOAD_SUFFIX) and value is None \
                        and not clear:
                    payload_reads.append(key)
                return window(key, value=value, clear=clear)
            cache.utils.window = counted_window

            first = cache.read_xml(self.URL, "hub")
            second = cache.read_xml(self.URL, "hub")

            self.assertEqual(first[0], cache.CACHE_FRESH)
            self.assertEqual(second[0], cache.CACHE_FRESH)
            self.assertEqual(second[1][0][0].get("ratingKey"), "item")
            # No 96 KB window copy, base64, zlib or XML parse again
            self.assertEqual(len(decodes), 1)
            self.assertEqual(len(payload_reads), 1)

    def test_listing_changes_to_a_hit_do_not_reach_the_next_hit(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                self.URL, [provider_xml(("one", "One"), ("two", "Two"))], "hub"))

            _, xmls = cache.read_xml(self.URL, "hub")
            # e.g. show_listing() removes entries of the tree
            xmls[0].remove(xmls[0][0])
            xmls[0].set("changed", "true")
            _, again = cache.read_xml(self.URL, "hub")

            self.assertEqual([child.get("ratingKey") for child in again[0]],
                             ["one", "two"])
            self.assertIsNone(again[0].get("changed"))

    def test_a_payload_stored_in_the_same_second_is_picked_up(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                self.URL, [provider_xml(("old", "Old"))], "hub"))
            cache.read_xml(self.URL, "hub")
            self.assertTrue(cache.put_xml(
                self.URL, [provider_xml(("new", "New"))], "hub"))

            self.assertEqual(
                cache.read_xml(self.URL, "hub")[1][0][0].get("ratingKey"), "new")

    def test_a_payload_another_process_stored_is_picked_up(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(
                self.URL, [provider_xml(("old", "Old"))], "hub"))
            self.assertEqual(
                cache.read_xml(self.URL, "hub")[1][0][0].get("ratingKey"), "old")

            # The PKC service refreshes the hub
            service, _ = load_cache(profile, properties)
            service.time = lambda: 200.0
            self.assertTrue(service.put_xml(
                self.URL, [provider_xml(("new", "New"))], "hub"))
            cache.time = lambda: 201.0

            self.assertEqual(
                cache.read_xml(self.URL, "hub")[1][0][0].get("ratingKey"), "new")

    def test_a_cleared_window_copy_is_not_answered_from_memory(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(self._put_xml(cache))
            self.assertEqual(cache.read_xml(self.URL, "hub")[0], cache.CACHE_FRESH)

            # Another PKC process drops the hub, window copy and record
            service, _ = load_cache(profile, properties)
            service.time = lambda: 100.0
            self.assertTrue(service.drop_xml(self.URL))

            self.assertEqual(cache.read_xml(self.URL, "hub"), (cache.CACHE_MISS, None))

    def test_clear_and_account_switch_empty_the_memory_copies(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(self._put_xml(cache))
            cache.read_xml(self.URL, "hub")
            self.assertEqual(len(cache._L1_MEMORY), 1)

            cache.invalidate()
            self.assertEqual(len(cache._L1_MEMORY), 0)

            cache.read_xml(self.URL, "hub")
            cache.read_xml(self.URL, "hub")
            self.assertEqual(len(cache._L1_MEMORY), 1)
            properties["plex_token"] = "account-two"
            # Never the hub of the previous Plex user
            self.assertEqual(cache.read_xml(self.URL, "hub"), (cache.CACHE_MISS, None))
            self.assertEqual(len(cache._L1_MEMORY), 0)

    def test_memory_copies_are_bounded(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            urls = [self.URL + "&page=%s" % number for number in range(12)]
            for url in urls:
                self.assertTrue(cache.put_xml(url, [provider_xml()], "hub"))
                cache.read_xml(url, "hub")

            self.assertLessEqual(len(cache._L1_MEMORY),
                                 cache.L1_MEMORY_ENTRY_LIMIT)
            self.assertLessEqual(
                sum(entry[2] for entry in cache._L1_MEMORY.values()),
                cache.L1_MEMORY_RAW_BYTES)

    def test_claimed_refresh_can_receive_one_dirty_requeue(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            first = cache.claim_refresh()
            self.assertIsNotNone(first)

            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            self.assertTrue(cache.finish_refresh(first, True))
            second = cache.claim_refresh()

            self.assertIsNotNone(second)
            self.assertNotEqual(first["_claim_path"], second["_claim_path"])
            self.assertTrue(cache.finish_refresh(second, True))

    def test_foreground_refreshes_take_priority_over_catalog_prefetches(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            prefetch_url = self.URL
            foreground_url = self.URL.replace("new-for-you", "top-watchlisted")
            self.assertTrue(
                cache.enqueue_refresh(
                    prefetch_url,
                    "hub",
                    priority=cache.REFRESH_PRIORITY_PREFETCH,
                )
            )
            self.assertTrue(cache.enqueue_refresh(foreground_url, "hub"))

            first = cache.claim_refresh()

            self.assertEqual(first["url"], foreground_url)
            self.assertTrue(cache.finish_refresh(first, True))

    def test_catalog_prefetch_is_account_scoped_and_does_not_write_foreground_files(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)

            self.assertTrue(cache.request_hub_prefetch([self.URL]))
            self.assertFalse(Path(cache._directory("refresh")).exists())
            self.assertEqual(cache.claim_hub_prefetch(), (self.URL,))
            self.assertEqual(cache.claim_hub_prefetch(), ())

            self.assertTrue(cache.request_hub_prefetch([self.URL]))
            properties["plex_token"] = "account-two"
            self.assertEqual(cache.claim_hub_prefetch(), ())

    def test_failed_refresh_is_retried_and_active_claims_are_lease_protected(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            request = cache.claim_refresh()
            self.assertIsNotNone(request)
            self.assertEqual(cache.recover_refresh_claims(), 0)
            self.assertTrue(cache.finish_refresh(request, False))

            queued = cache._read_json(cache._refresh_path(self.URL, "hub"))
            self.assertEqual(queued["attempt"], 1)
            cache.time = lambda: queued["not_before"]
            retry = cache.claim_refresh()
            self.assertIsNotNone(retry)
            self.assertTrue(cache.finish_refresh(retry, True))

    def test_permanently_failing_refresh_is_dropped_after_bounded_attempts(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            now = [100.0]
            cache.time = lambda: now[0]
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            queue = cache._refresh_path(self.URL, "hub")
            failures = 0
            while True:
                request = cache.claim_refresh()
                if request is None:
                    break
                failures += 1
                self.assertTrue(cache.finish_refresh(request, False))
                if not os.path.exists(queue):
                    break
                now[0] = cache._read_json(queue)["not_before"]

            self.assertEqual(failures, cache.REFRESH_MAX_FAILED_ATTEMPTS)
            self.assertFalse(os.path.exists(queue))
            self.assertIsNone(cache.claim_refresh())

    def test_immediate_refresh_wake_is_not_deferred_by_a_retry_backoff(self):
        other_url = self.URL.replace("new-for-you", "trending")
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            self.assertTrue(cache.finish_refresh(cache.claim_refresh(), False))
            retry_at = cache._read_json(cache._refresh_path(self.URL, "hub"))[
                "not_before"]
            self.assertEqual(cache.refresh_requested_at(), retry_at)

            cache.time = lambda: 101.0
            self.assertTrue(cache.enqueue_refresh(other_url, "hub"))
            self.assertEqual(cache.refresh_requested_at(), 101.0)

            request = cache.claim_refresh()
            self.assertEqual(request["url"], other_url)
            # The pending retry deadline is re-armed for the scheduler.
            self.assertEqual(cache.refresh_requested_at(), retry_at)

    def test_finish_refresh_backs_off_between_contended_lock_attempts(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            request = cache.claim_refresh()
            sleeps = []
            cache.sleep = sleeps.append

            class Contended(object):
                def __enter__(self):
                    return False

                def __exit__(self, *args):
                    return False

            cache._refresh_lock = lambda account_hash: Contended()

            self.assertFalse(cache.finish_refresh(request, True))
            self.assertEqual(
                sleeps,
                [cache.REFRESH_FINISH_RETRY_SECONDS]
                * (cache.REFRESH_FINISH_ATTEMPTS - 1),
            )

    def test_watchlist_cache_is_fresh_then_stale_then_missed(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            url = cache.WATCHLIST_URL
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(url, [provider_xml()], "watchlist"))
            self.assertEqual(cache.read_xml(url, "watchlist")[0], cache.CACHE_FRESH)

            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0 + 61
            self.assertEqual(cache.read_xml(url, "watchlist")[0], cache.CACHE_STALE)
            self.assertTrue(cache.enqueue_refresh(url, "watchlist"))
            self.assertEqual(cache.claim_refresh()["kind"], "watchlist")

            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0 + cache.CACHE_POLICIES["watchlist"]["stale"] + 1
            self.assertEqual(cache.read_xml(url, "watchlist"), (cache.CACHE_MISS, None))

    def test_browse_hubs_below_a_category_can_be_refreshed(self):
        cache, _ = load_cache(self.enterContext(tempfile.TemporaryDirectory()))
        host = "https://discover.provider.plex.tv"
        for path, valid in (
            ("/library/categories/action/trending-action", True),
            ("/library/awards/bafta:2020s", True),
            ("/library/metadata/abc", False),
            ("/library/categories/../metadata/abc", False),
        ):
            self.assertEqual(cache._valid_refresh_url(host + path + "?limit=20", "hub"), valid, path)

    def test_watchlist_url_carries_provider_ids_and_is_the_one_refresh_url(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)

            self.assertIs(cache.WATCHLIST_URL, cache.plex_discover.WATCHLIST_URL)
            self.assertEqual(
                parse_qs(urlsplit(cache.WATCHLIST_URL).query),
                {"includeGuids": ["1"]},
            )
            self.assertTrue(
                cache._valid_refresh_url(cache.WATCHLIST_URL, "watchlist")
            )
            self.assertFalse(
                cache._valid_refresh_url(LEGACY_WATCHLIST_URL, "watchlist")
            )

    def test_watchlist_cached_under_the_previous_url_ages_out(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            # The previous release cached the listing and queued its refresh
            # under the URL without includeGuids
            cache.WATCHLIST_URL = LEGACY_WATCHLIST_URL
            self.assertTrue(cache.put_xml(
                LEGACY_WATCHLIST_URL,
                [provider_xml(("odyssey", "The Odyssey"))],
                "watchlist",
            ))
            self.assertTrue(cache.enqueue_refresh(LEGACY_WATCHLIST_URL, "watchlist"))
            legacy_path = cache._source_path(LEGACY_WATCHLIST_URL)

            cache, _ = load_cache(profile)
            cache.time = lambda: 101.0
            url = cache.WATCHLIST_URL
            self.assertNotEqual(url, LEGACY_WATCHLIST_URL)
            self.assertEqual(cache.read_xml(url, "watchlist"), (cache.CACHE_MISS, None))
            # The old listing answers no membership hint ...
            self.assertIsNone(cache.watchlist_hint("odyssey"))
            self.assertEqual(cache.watchlist_hint("odyssey", "absent"), "absent")
            # ... its queued refresh is dropped, the new URL is fetched instead
            request = cache.claim_refresh()
            self.assertEqual((request["url"], request["kind"]), (url, "watchlist"))
            self.assertTrue(cache.finish_refresh(request, True))
            self.assertIsNone(cache.claim_refresh())

            cache.time = lambda: 100.0 + cache.CACHE_RETENTION_SECONDS + 1
            cache.sweep()
            self.assertFalse(Path(legacy_path).exists())

    def test_watchlist_invalidation_drops_window_and_durable_copies(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            url = cache.WATCHLIST_URL
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(url, [provider_xml()], "watchlist"))

            self.assertTrue(cache.invalidate_watchlist())

            self.assertEqual(cache.read_xml(url, "watchlist"), (cache.CACHE_MISS, None))
            self.assertFalse(os.path.exists(cache._source_path(url)))

    def test_watchlist_invalidation_queues_its_redownload(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, properties = load_cache(profile)
            url = cache.WATCHLIST_URL
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(url, [provider_xml()], "watchlist"))

            self.assertTrue(cache.invalidate_watchlist(cache.active_account_hash()))

            request = cache.claim_refresh()
            self.assertEqual((request["url"], request["kind"]), (url, "watchlist"))
            self.assertEqual(request["priority"], cache.REFRESH_PRIORITY_FOREGROUND)
            self.assertTrue(cache.finish_refresh(request, True))

            # A mutation by a signed-out account must not refetch for the new one
            previous_account = cache.active_account_hash()
            properties["plex_token"] = "account-two"
            cache.invalidate_watchlist(previous_account)
            self.assertIsNone(cache.claim_refresh())

    def test_watchlist_download_predating_a_mutation_is_not_stored(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            url = cache.WATCHLIST_URL
            generation = cache.watchlist_generation()
            # A Watchlist mutation lands while the download is in flight
            self.assertTrue(cache.invalidate_watchlist())

            self.assertFalse(
                cache.put_xml(url, [provider_xml()], "watchlist", generation=generation)
            )
            self.assertEqual(cache.read_xml(url, "watchlist"), (cache.CACHE_MISS, None))
            self.assertTrue(
                cache.put_xml(
                    url,
                    [provider_xml()],
                    "watchlist",
                    generation=cache.watchlist_generation(),
                )
            )

    def test_watchlist_payload_may_exceed_the_default_cap(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            url = cache.WATCHLIST_URL
            large = provider_xml(
                *[("item%s" % index, "Title %s" % index) for index in range(8000)]
            )
            self.assertGreater(
                len(ET.tostring(large)), cache.CACHE_MAX_RAW_BYTES
            )

            self.assertTrue(cache.put_xml(url, [large], "watchlist"))
            cache, _ = load_cache(profile)
            freshness, xmls = cache.read_xml(url, "watchlist")
            self.assertEqual(freshness, cache.CACHE_FRESH)
            self.assertEqual(len(xmls[0]), 8000)

    def test_claim_refresh_recovers_an_expired_lease_without_a_restart(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            claimed = cache.claim_refresh()
            self.assertIsNotNone(claimed)

            cache.time = lambda: 100.0 + cache.REFRESH_LEASE_SECONDS + 1
            recovered = cache.claim_refresh()

            self.assertIsNotNone(recovered)
            self.assertTrue(cache.finish_refresh(recovered, True))

    def test_sweep_marks_maintenance_complete_only_after_the_background_scan(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.put_xml(self.URL, [provider_xml()], "hub"))
            cache._sweep_static_locked = lambda: 3

            self.assertEqual(cache.sweep(), 3)
            self.assertFalse(cache.maintenance_due())

    @unittest.skipIf(
        os.name == "nt",
        "Windows cannot replace an open lock file while CoreELEC can",
    )
    def test_replaced_stale_lock_is_not_removed_by_its_old_owner(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            lock_root = str(Path(profile) / "locks")
            lock_path = Path(lock_root) / "test.lock"
            first = cache._lock(lock_root, "test")
            self.assertTrue(first.__enter__())
            os.utime(lock_path, (0, 0))
            cache.time = lambda: cache.CACHE_LOCK_STALE_SECONDS + 1
            second = cache._lock(lock_root, "test")
            self.assertTrue(second.__enter__())

            first.__exit__(None, None, None)
            self.assertTrue(lock_path.exists())
            second.__exit__(None, None, None)
            self.assertFalse(lock_path.exists())

    def test_failed_retry_write_keeps_the_only_refresh_claim(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            cache.time = lambda: 100.0
            self.assertTrue(cache.enqueue_refresh(self.URL, "hub"))
            request = cache.claim_refresh()
            self.assertIsNotNone(request)
            original_write = cache._write_json
            cache._write_json = lambda *args, **kwargs: False
            try:
                self.assertFalse(cache.finish_refresh(request, False))
            finally:
                cache._write_json = original_write

            self.assertTrue(Path(request["_claim_path"]).exists())

    def test_refuses_an_unbounded_provider_payload(self):
        with tempfile.TemporaryDirectory() as profile:
            cache, _ = load_cache(profile)
            oversized = provider_xml()
            oversized[0].set("summary", "x" * (cache.CACHE_MAX_RAW_BYTES + 1))

            self.assertFalse(cache.put_xml(self.URL, [oversized], "hub"))


if __name__ == "__main__":
    unittest.main()
