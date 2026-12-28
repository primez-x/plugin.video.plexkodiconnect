#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Crash-safe, account-scoped cache for Plex Discover provider metadata.

Kodi creates a new Python process for most plug-in listings. The cache keeps
small responses in Home-window properties for the current process and stores
the complete provider response on disk for subsequent processes. A cached hub
already contains its cards, while a cached metadata endpoint is the durable
item-detail cache. Keeping one atomic record per provider response avoids
per-card flash writes on the foreground navigation path.
"""

from base64 import b64decode, b64encode
from binascii import Error as BinasciiError
from collections import namedtuple, OrderedDict
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256
from threading import Lock
import json
from logging import getLogger
import os
from time import sleep, time
from urllib.parse import urlsplit
from uuid import uuid4
import xml.etree.ElementTree as etree
import zlib

from . import plex_discover, utils, variables as v

LOG = getLogger("PLEX.discover_cache")

CACHE_VERSION = "v3"
RECORD_SCHEMA_VERSION = 1
CACHE_PREFIX = "PKC.Discover.Cache."
CACHE_INDEX = CACHE_PREFIX + "Index"
CACHE_PAYLOAD_SUFFIX = ".Payload"
CACHE_UPDATED_SUFFIX = ".Updated"
CACHE_OVERLAY_PREFIX = CACHE_PREFIX + "Watchlist."
# Time of the newest Watchlist overlay window property: a listing reads the
# overlay properties of the tiles only while one of them can be fresh
CACHE_OVERLAY_LATEST = CACHE_OVERLAY_PREFIX + "Latest"
CACHE_MAINTENANCE_REQUESTED = CACHE_PREFIX + "Maintenance.Requested"
CACHE_MAINTENANCE_COMPLETED = CACHE_PREFIX + "Maintenance.Completed"
CACHE_REFRESH_REQUESTED = CACHE_PREFIX + "Refresh.Requested"
CACHE_PREFETCH_REQUEST = CACHE_PREFIX + "Prefetch.Request"
# Changed by every Watchlist invalidation. Kodi window properties are shared
# between the plugin and service processes, so a Watchlist download can tell
# whether a mutation happened meanwhile.
CACHE_WATCHLIST_GENERATION = CACHE_PREFIX + "Watchlist.Generation"
CACHE_WRAPPER_TAG = "PKCDiscoverCache"

DISCOVER_SIGNAL_SENDER = "plugin.video.plexkodiconnect.SIGNAL"
DISCOVER_REFRESH_MESSAGE = "discover_cache_refresh"
DISCOVER_MAINTENANCE_MESSAGE = "discover_cache_maintenance"

CACHE_ENTRY_LIMIT = 24
CACHE_MAX_SOURCE_RECORDS = 128
# Plex JSON records (see read_json) are counted apart from the XML records
CACHE_MAX_JSON_RECORDS = 128
CACHE_MAX_RAW_BYTES = 512 * 1024
CACHE_MAX_ENCODED_BYTES = 768 * 1024
CACHE_L1_MAX_ENCODED_BYTES = 96 * 1024
# Kodi reuses the Python interpreter of PKC listings (reuselanguageinvoker):
# the decoded Home-window copies stay in memory, see _load_l1(). Bounded in
# number and in their uncompressed XML size (32-bit boxes)
L1_MEMORY_ENTRY_LIMIT = 8
L1_MEMORY_RAW_BYTES = 1024 * 1024
CACHE_MAX_DISK_BYTES = 128 * 1024 * 1024
CACHE_RETENTION_SECONDS = 14 * 24 * 60 * 60
CACHE_TOUCH_INTERVAL_SECONDS = 60 * 60
CACHE_LOCK_STALE_SECONDS = 60
CACHE_TEMP_RETENTION_SECONDS = 60 * 60
CACHE_MAINTENANCE_INTERVAL_SECONDS = 30 * 60
WATCHLIST_OVERLAY_SECONDS = 5 * 60
# How long a process reuses its decoded copy of the cached Watchlist listing
WATCHLIST_MEMBERSHIP_SECONDS = 30
# Oldest cached Watchlist that may still answer Discover membership hints.
# Only hints use it: a recent verified overlay still wins, and the Watchlist
# listing itself keeps the shorter "watchlist" policy limit.
WATCHLIST_MEMBERSHIP_STALE_SECONDS = 24 * 60 * 60
_WATCHLIST_MEMBERSHIP = {}
REFRESH_REQUEST_RETENTION_SECONDS = 24 * 60 * 60
REFRESH_RETRY_LIMIT_SECONDS = 10 * 60
REFRESH_REQUEST_LIMIT = 32
REFRESH_LEASE_SECONDS = 60
REFRESH_FINISH_ATTEMPTS = 3
# A refresh that keeps failing (e.g. a permanently broken provider URL) is
# dropped; the next stale foreground read simply enqueues a fresh request.
REFRESH_MAX_FAILED_ATTEMPTS = 5
REFRESH_FINISH_RETRY_SECONDS = 0.05
REFRESH_PRIORITY_FOREGROUND = 0
REFRESH_PRIORITY_PREFETCH = 1
PREFETCH_HUB_LIMIT = 3

# Cache kinds whose uncacheable payload was already logged at info level
_UNCACHEABLE_LOGGED = set()

CACHE_FRESH = "fresh"
CACHE_STALE = "stale"
CACHE_MISS = "miss"

# A Discover source preserves ranked membership/order. Plex does not expose a
# Discover delta API, so a stale source renders locally and is revalidated by
# the low-priority service worker.
CACHE_POLICIES = {
    "community_account": {"fresh": 60, "stale": 60},
    "community_reviews": {"fresh": 120, "stale": 120},
    "community_lists": {"fresh": 60, "stale": 60},
    "community_list_items": {"fresh": 60, "stale": 60},
    "community_membership": {"fresh": 30, "stale": 30},
    "catalog": {"fresh": 6 * 60 * 60},
    "hub": {"fresh": 2 * 60 * 60},
    "detail": {"fresh": 24 * 60 * 60},
    # The Watchlist widget reloads after every library sync. Serve it from
    # cache briefly and revalidate in the background; a record older than
    # "stale" is a miss so a long-idle Kodi never shows an old Watchlist.
    # Large Watchlists exceed the default payload cap.
    "watchlist": {
        "fresh": 60,
        "stale": 60 * 60,
        "max_raw_bytes": 4 * 1024 * 1024,
    },
}
# Seconds a Plex JSON answer (MediaContainer) stays fresh, see read_json().
# Not revalidated in the background: an older answer is downloaded again
JSON_CACHE_SECONDS = {
    "starlight_hub": 2 * 60 * 60,
    "starlight_detail": 24 * 60 * 60,
    # Titles of one search with their details
    "discover_search": 10 * 60,
}
# Keeps JSON records apart from XML records of the same URL
JSON_KEY_PREFIX = "json:"
# A Watchlist cached under an earlier URL is never read again and ages out
WATCHLIST_URL = plex_discover.WATCHLIST_URL
REFRESH_HOSTS = {
    "community_membership": ("community.plex.tv",),
    "catalog": (
        getattr(plex_discover, "DISCOVER_PROVIDER_HOST", "discover.provider.plex.tv"),
    ),
    "hub": (
        getattr(plex_discover, "DISCOVER_PROVIDER_HOST", "discover.provider.plex.tv"),
    ),
    "detail": (
        getattr(plex_discover, "METADATA_PROVIDER_HOST", "metadata.provider.plex.tv"),
    ),
    "watchlist": (
        getattr(plex_discover, "DISCOVER_PROVIDER_HOST", "discover.provider.plex.tv"),
    ),
}


# (token, account hash) of the last account_hash_for_token() call
_ACCOUNT_HASH = (None, None)


def account_hash_for_token(token):
    """Return a non-secret stable cache namespace for a Plex access token."""
    global _ACCOUNT_HASH
    if not token:
        return None
    token = str(token)
    cached_token, account_hash = _ACCOUNT_HASH
    if cached_token != token:
        account_hash = sha256(token.encode("utf-8")).hexdigest()
        _ACCOUNT_HASH = (token, account_hash)
    return account_hash


def active_account_hash():
    """Return the cache namespace for the currently active Plex token."""
    return account_hash_for_token(_window_get("plex_token"))


def account_matches(account_hash):
    """Whether account_hash still names the active Plex account."""
    return bool(account_hash) and account_hash == active_account_hash()


def _valid_account_hash(account_hash):
    return (
        isinstance(account_hash, str)
        and len(account_hash) == 64
        and all(character in "0123456789abcdef" for character in account_hash)
    )


def _profile_root():
    profile = getattr(v, "ADDON_PROFILE", None)
    if not profile:
        return None
    return os.path.join(profile, "discover-cache", CACHE_VERSION)


def _cache_root(account_hash=None):
    account_hash = active_account_hash() if account_hash is None else account_hash
    profile_root = _profile_root()
    if not profile_root or not _valid_account_hash(account_hash):
        return None
    return os.path.join(profile_root, account_hash)


def _directory(name, account_hash=None):
    root = _cache_root(account_hash)
    return os.path.join(root, name) if root else None


def _window_get(key):
    try:
        return utils.window(key) or ""
    except Exception:
        return ""


def _window_set(key, value):
    try:
        utils.window(key, value=value)
        return True
    except Exception:
        return False


def _window_clear(key):
    try:
        utils.window(key, clear=True)
        return True
    except Exception:
        return False


def _notify_service(message):
    """Wake the long-lived PKC service after durable work is queued."""
    try:
        import xbmc

        xbmc.executeJSONRPC(
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": "pkc-discover-wake",
                    "method": "JSONRPC.NotifyAll",
                    "params": {
                        "sender": DISCOVER_SIGNAL_SENDER,
                        "message": message,
                        "data": [],
                    },
                }
            )
        )
        return True
    except Exception:
        # The durable window signal remains the recovery path when Kodi is
        # shutting down or the caller is running in a unit-test environment.
        return False


def _ensure_directory(directory):
    if not directory:
        return False
    try:
        os.makedirs(directory, exist_ok=True)
    except OSError as err:
        LOG.debug(
            "Could not create Plex Discover cache directory %s: %s", directory, err
        )
        return False
    return True


def _listdir(directory):
    if not directory:
        return ()
    try:
        return os.listdir(directory)
    except OSError:
        return ()


def _safe_remove(filename):
    if not filename:
        return False
    try:
        os.remove(filename)
    except OSError:
        return False
    return True


def _safe_mtime(filename, fallback=0):
    try:
        return os.path.getmtime(filename)
    except OSError:
        return fallback


def _lock_owner(filename):
    try:
        with open(filename, "r", encoding="ascii") as lock_file:
            return lock_file.read()
    except (OSError, UnicodeError):
        return None


@contextmanager
def _lock(lock_root, name):
    """Acquire a short-lived cross-process lock without blocking Kodi UI work."""
    if not _ensure_directory(lock_root):
        yield False
        return
    filename = os.path.join(lock_root, "%s.lock" % name)
    descriptor = None
    owner = uuid4().hex
    try:
        descriptor = os.open(filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        if time() - _safe_mtime(filename, time()) > CACHE_LOCK_STALE_SECONDS:
            _safe_remove(filename)
            try:
                descriptor = os.open(filename, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except OSError:
                descriptor = None
    except OSError:
        descriptor = None
    if descriptor is None:
        yield False
        return
    try:
        try:
            os.write(descriptor, owner.encode("ascii"))
        except OSError:
            try:
                os.close(descriptor)
            except OSError:
                pass
            descriptor = None
            _safe_remove(filename)
            yield False
            return
        yield True
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
            # A stale-lock recovery can replace this path while the original
            # owner is still running.  Only remove the file we created.
            if _lock_owner(filename) == owner:
                _safe_remove(filename)


@contextmanager
def _static_lock():
    profile_root = _profile_root()
    lock_root = os.path.join(profile_root, "locks") if profile_root else None
    with _lock(lock_root, "static") as locked:
        yield locked


@contextmanager
def _refresh_lock(account_hash):
    root = _cache_root(account_hash)
    lock_root = os.path.join(root, "locks") if root else None
    with _lock(lock_root, "refresh") as locked:
        yield locked


def _l1_key(url, account_hash=None):
    account_hash = active_account_hash() if account_hash is None else account_hash
    if not account_hash or not isinstance(url, str) or not url:
        return None
    material = "\x00".join((CACHE_VERSION, account_hash, url))
    return sha256(material.encode("utf-8")).hexdigest()


def _payload_property(key):
    return CACHE_PREFIX + key + CACHE_PAYLOAD_SUFFIX


def _updated_property(key):
    return CACHE_PREFIX + key + CACHE_UPDATED_SUFFIX


def _index():
    return [key for key in _window_get(CACHE_INDEX).split("|") if key]


def _clear_l1(key):
    _l1_memory_forget(key)
    _window_clear(_payload_property(key))
    _window_clear(_updated_property(key))


def _remember_l1_key(key):
    keys = [cached_key for cached_key in _index() if cached_key != key]
    keys.append(key)
    while len(keys) > CACHE_ENTRY_LIMIT:
        _clear_l1(keys.pop(0))
    _window_set(CACHE_INDEX, "|".join(keys))


def _max_raw_bytes(cache_kind):
    return (_policy(cache_kind) or {}).get("max_raw_bytes", CACHE_MAX_RAW_BYTES)


def _max_encoded_bytes(max_raw_bytes):
    return max_raw_bytes * CACHE_MAX_ENCODED_BYTES // CACHE_MAX_RAW_BYTES


def _encode_xmls(xmls, max_raw_bytes=CACHE_MAX_RAW_BYTES):
    if not xmls:
        return None
    try:
        wrapper = etree.Element(CACHE_WRAPPER_TAG)
        for xml in xmls:
            wrapper.append(deepcopy(xml))
        raw = etree.tostring(wrapper, encoding="utf-8")
    except (AttributeError, TypeError, ValueError):
        return None
    if not raw or len(raw) > max_raw_bytes:
        return None
    encoded = b64encode(zlib.compress(raw)).decode("ascii")
    return encoded if len(encoded) <= _max_encoded_bytes(max_raw_bytes) else None


def _inflate(encoded, max_raw_bytes=CACHE_MAX_RAW_BYTES):
    """The XML bytes of an encoded payload, or None"""
    if (
        not isinstance(encoded, str)
        or not encoded
        or len(encoded) > _max_encoded_bytes(max_raw_bytes)
    ):
        return None
    try:
        compressed = b64decode(encoded.encode("ascii"), validate=True)
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(compressed, max_raw_bytes + 1)
        if (
            len(raw) > max_raw_bytes
            or decompressor.unconsumed_tail
            or not decompressor.eof
            or decompressor.unused_data
        ):
            return None
        raw += decompressor.flush()
    except (BinasciiError, TypeError, ValueError, zlib.error):
        return None
    return raw if len(raw) <= max_raw_bytes else None


def _parse_xmls(raw):
    if raw is None:
        return None
    try:
        root = etree.fromstring(raw)
    except etree.ParseError:
        return None
    if root.tag != CACHE_WRAPPER_TAG:
        return None
    return list(root)


def _decode_xmls(encoded, max_raw_bytes=CACHE_MAX_RAW_BYTES):
    return _parse_xmls(_inflate(encoded, max_raw_bytes))


# {L1 key: (stored_at, xmls, raw XML bytes)} of this process, least recently
# used first. Callers get deep copies: show_listing() changes the tree
_L1_MEMORY = OrderedDict()
# The account of the entries of _L1_MEMORY
_L1_MEMORY_ACCOUNT = [None]
_L1_MEMORY_LOCK = Lock()


def _l1_memory_account(account_hash):
    """Forgets every memory copy once another Plex account is active"""
    with _L1_MEMORY_LOCK:
        if _L1_MEMORY_ACCOUNT[0] != account_hash:
            _L1_MEMORY.clear()
            _L1_MEMORY_ACCOUNT[0] = account_hash


def _l1_memory_get(key, stored_at):
    """Copies of the decoded payload stored at stored_at, or None"""
    with _L1_MEMORY_LOCK:
        entry = _L1_MEMORY.get(key)
        if entry is None:
            return None
        if entry[0] != stored_at:
            # Another payload is stored now
            del _L1_MEMORY[key]
            return None
        _L1_MEMORY.move_to_end(key)
        return [deepcopy(xml) for xml in entry[1]]


def _l1_memory_put(key, stored_at, xmls, size, account_hash):
    with _L1_MEMORY_LOCK:
        if _L1_MEMORY_ACCOUNT[0] != account_hash:
            # The account changed while the payload was decoded
            return
        _L1_MEMORY.pop(key, None)
        if size > L1_MEMORY_RAW_BYTES:
            return
        _L1_MEMORY[key] = (stored_at, xmls, size)
        total = sum(entry[2] for entry in _L1_MEMORY.values())
        while (
            len(_L1_MEMORY) > L1_MEMORY_ENTRY_LIMIT
            or total > L1_MEMORY_RAW_BYTES
        ):
            total -= _L1_MEMORY.popitem(last=False)[1][2]


def _l1_memory_forget(key=None):
    """Forgets the memory copy of key, or every memory copy"""
    with _L1_MEMORY_LOCK:
        if key is None:
            _L1_MEMORY.clear()
        else:
            _L1_MEMORY.pop(key, None)


def _l1_stored_at(url, account_hash=None):
    """Read only the L1 timestamp without decompressing the source payload."""
    key = _l1_key(url, account_hash)
    if key is None:
        return None
    try:
        return float(_window_get(_updated_property(key)))
    except (TypeError, ValueError):
        return None


def _load_l1(url, account_hash=None):
    """
    The Home-window copy (stored_at, xmls) of url, or (None, None). A copy
    decoded earlier in this process is answered from memory while the
    window holds the same payload: only the small timestamp is read
    """
    account_hash = active_account_hash() if account_hash is None else account_hash
    # Never answer with the data of the previous Plex user
    _l1_memory_account(account_hash)
    key = _l1_key(url, account_hash)
    stored_at = _l1_stored_at(url, account_hash)
    if key is None or stored_at is None:
        if key is not None:
            # E.g. another PKC process cleared the window copy
            _l1_memory_forget(key)
        return None, None
    xmls = _l1_memory_get(key, stored_at)
    if xmls is not None:
        return stored_at, xmls
    raw = _inflate(_window_get(_payload_property(key)))
    xmls = _parse_xmls(raw)
    if xmls is None:
        _clear_l1(key)
        return None, None
    _l1_memory_put(key, stored_at, xmls, len(raw), account_hash)
    return stored_at, [deepcopy(xml) for xml in xmls]


def _store_l1(url, xmls, stored_at=None, account_hash=None, encoded=None):
    """encoded: _encode_xmls(xmls) if the caller has it already"""
    key = _l1_key(url, account_hash)
    if encoded is None:
        encoded = _encode_xmls(xmls)
    if key is None or encoded is None or len(encoded) > CACHE_L1_MAX_ENCODED_BYTES:
        return False
    # A new payload may have the stored_at of the memory copy
    _l1_memory_forget(key)
    if not _window_set(_payload_property(key), encoded):
        return False
    _window_set(_updated_property(key), str(stored_at or time()))
    _remember_l1_key(key)
    return True


def _l1_encoded(encoded, cache_kind):
    """
    The encoded payload of a source record as an L1 payload, or None if it
    must be encoded again: L1 decodes at most CACHE_MAX_RAW_BYTES
    """
    return encoded if _max_raw_bytes(cache_kind) <= CACHE_MAX_RAW_BYTES else None


def _source_path(url, account_hash=None):
    directory = _directory("entries", account_hash)
    if not directory or not isinstance(url, str) or not url:
        return None
    return os.path.join(directory, "%s.json" % sha256(url.encode("utf-8")).hexdigest())


def _overlay_path(rating_key, account_hash=None):
    directory = _directory("overlays", account_hash)
    rating_key = plex_discover.normalize_rating_key(rating_key)
    if not directory or rating_key is None:
        return None
    return os.path.join(
        directory, "%s.json" % sha256(rating_key.encode("utf-8")).hexdigest()
    )


def _refresh_path(url, cache_kind, account_hash=None):
    directory = _directory("refresh", account_hash)
    if not directory or not isinstance(url, str) or not url:
        return None
    material = "%s\x00%s" % (cache_kind, url)
    return os.path.join(
        directory, "%s.json" % sha256(material.encode("utf-8")).hexdigest()
    )


def _record_timestamp(record):
    for key in ("last_accessed_at", "stored_at", "created_at"):
        try:
            return float(record[key])
        except (KeyError, TypeError, ValueError):
            continue
    return time()


def _write_json(filename, record):
    """Atomically replace one record, keeping its logical access timestamp."""
    directory = os.path.dirname(filename) if filename else None
    if not _ensure_directory(directory):
        return False
    temporary = "%s.%s.%s.tmp" % (filename, os.getpid(), uuid4().hex)
    try:
        with open(temporary, "w", encoding="utf-8") as cache_file:
            json.dump(record, cache_file, separators=(",", ":"), sort_keys=True)
            cache_file.flush()
            os.fsync(cache_file.fileno())
        timestamp = _record_timestamp(record)
        try:
            os.utime(temporary, (timestamp, timestamp))
        except OSError:
            pass
        # A cache: the rename may get lost in a power cut, then the record
        # is missing. No need to sync the directory as well
        os.replace(temporary, filename)
        return True
    except (OSError, TypeError, ValueError) as err:
        LOG.debug("Could not persist Plex Discover cache record %s: %s", filename, err)
        _safe_remove(temporary)
        return False


def _read_json(filename):
    if not filename:
        return None
    try:
        with open(filename, "r", encoding="utf-8") as cache_file:
            record = json.load(cache_file)
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None
    return record if isinstance(record, dict) else None


def _freshness(stored_at, fresh_seconds, stale_seconds):
    try:
        age = max(0.0, time() - float(stored_at))
    except (TypeError, ValueError):
        return CACHE_MISS
    if age <= fresh_seconds:
        return CACHE_FRESH
    if age <= stale_seconds:
        return CACHE_STALE
    return CACHE_MISS


def _policy(cache_kind):
    return CACHE_POLICIES.get(cache_kind)


def _load_source_record(filename, cache_kind, account_hash):
    record = _read_json(filename)
    if (
        record is None
        or record.get("schema") != RECORD_SCHEMA_VERSION
        or record.get("kind") != cache_kind
        or record.get("account") != account_hash
    ):
        return None
    try:
        float(record["stored_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return record


def _record_freshness(filename, record, fresh_seconds):
    stored_at = record.get("stored_at")
    try:
        last_accessed = max(float(stored_at), _safe_mtime(filename, 0))
    except (TypeError, ValueError):
        return CACHE_MISS
    if max(0.0, time() - last_accessed) > CACHE_RETENTION_SECONDS:
        return CACHE_MISS
    return (
        CACHE_FRESH
        if _freshness(stored_at, fresh_seconds, fresh_seconds) == CACHE_FRESH
        else CACHE_STALE
    )


def _touch_record(filename):
    now = time()
    previous = _safe_mtime(filename, 0)
    if now - previous < CACHE_TOUCH_INTERVAL_SECONDS:
        return
    try:
        os.utime(filename, (now, now))
    except OSError:
        pass


def read_xml(url, cache_kind, item_key=None, stale_seconds=None):
    """Return a fresh, stale, or missed provider response.

    stale_seconds replaces the policy's stale limit for this read only.
    """
    del item_key  # Detail URLs are already exact per-item cache keys.
    policy = _policy(cache_kind)
    account_hash = active_account_hash()
    if policy is None or account_hash is None:
        return CACHE_MISS, None
    stale_limit = policy.get("stale") if stale_seconds is None else stale_seconds
    try:
        l1_stored_at, l1_xmls = _load_l1(url, account_hash)
        if (
            l1_xmls is not None
            and _freshness(l1_stored_at, policy["fresh"], policy["fresh"])
            == CACHE_FRESH
            and account_matches(account_hash)
        ):
            return CACHE_FRESH, l1_xmls

        filename = _source_path(url, account_hash)
        record = _load_source_record(filename, cache_kind, account_hash)
        if record is None:
            return CACHE_MISS, None
        freshness = _record_freshness(filename, record, policy["fresh"])
        if freshness == CACHE_MISS:
            return CACHE_MISS, None
        if (
            freshness == CACHE_STALE
            and stale_limit is not None
            and _freshness(record.get("stored_at"), stale_limit, stale_limit)
            != CACHE_FRESH
        ):
            return CACHE_MISS, None
        xmls = _decode_xmls(record.get("payload"), _max_raw_bytes(cache_kind))
        if xmls is None:
            return CACHE_MISS, None
        if not account_matches(account_hash):
            return CACHE_MISS, None
        _touch_record(filename)
        _store_l1(url, xmls, record.get("stored_at"), account_hash,
                  _l1_encoded(record.get("payload"), cache_kind))
        return freshness, xmls
    except Exception as err:
        LOG.debug("Could not read Plex Discover cache for %s: %s", url, err)
        return CACHE_MISS, None


def get_xml(url, max_age_seconds):
    """Compatibility API returning only a fresh source response, if present."""
    try:
        max_age_seconds = float(max_age_seconds)
    except (TypeError, ValueError):
        return None
    if max_age_seconds <= 0:
        return None
    account_hash = active_account_hash()
    l1_stored_at, l1_xmls = _load_l1(url, account_hash)
    if (
        l1_xmls is not None
        and _freshness(l1_stored_at, max_age_seconds, max_age_seconds) == CACHE_FRESH
        and account_matches(account_hash)
    ):
        return l1_xmls
    return None


def source_is_current(url, max_age_seconds=WATCHLIST_OVERLAY_SECONDS):
    """Whether a lightweight L1 timestamp keeps embedded userState current.

    This runs while creating every list item in a hub.  It must never decode
    the full XML response or JSON-load its durable payload on that hot path.
    A source without an L1 timestamp simply relies on the verified Watchlist
    overlay/status worker instead of its embedded provider hint.
    """
    try:
        max_age_seconds = float(max_age_seconds)
    except (TypeError, ValueError):
        return False
    if max_age_seconds <= 0:
        return False
    account_hash = active_account_hash()
    l1_stored_at = _l1_stored_at(url, account_hash)
    if (
        l1_stored_at is not None
        and _freshness(l1_stored_at, max_age_seconds, max_age_seconds) == CACHE_FRESH
        and account_matches(account_hash)
    ):
        return True
    return False


def _payload_record(encoded, stored_at, cache_kind, account_hash):
    return {
        "schema": RECORD_SCHEMA_VERSION,
        "record_id": uuid4().hex,
        "account": account_hash,
        "stored_at": stored_at,
        "last_accessed_at": stored_at,
        "kind": cache_kind,
        "payload": encoded,
    }


def put_xml(url, xmls, cache_kind=None, account_hash=None, generation=None):
    """Persist one bounded source response without delaying card rendering.

    Pass the watchlist_generation() captured before downloading a Watchlist
    to skip storing it if a Watchlist mutation happened meanwhile.
    """
    policy = _policy(cache_kind)
    account_hash = active_account_hash() if account_hash is None else account_hash
    if policy is None or not account_matches(account_hash):
        return False
    max_raw_bytes = _max_raw_bytes(cache_kind)
    encoded = _encode_xmls(xmls, max_raw_bytes)
    if encoded is None:
        log = LOG.debug if cache_kind in _UNCACHEABLE_LOGGED else LOG.info
        _UNCACHEABLE_LOGGED.add(cache_kind)
        log(
            "Not caching Plex Discover %s source %s: empty, invalid or "
            "larger than %s bytes",
            cache_kind,
            url,
            max_raw_bytes,
        )
        return False
    stored_at = time()
    filename = _source_path(url, account_hash)
    if filename is None:
        return False
    try:
        with _static_lock() as locked:
            if not locked or not account_matches(account_hash):
                return False
            if generation is not None and generation != watchlist_generation():
                # A mutation happened meanwhile; this download may predate it
                LOG.debug("Watchlist changed during download, not caching %s", url)
                return False
            stored = _write_json(
                filename,
                _payload_record(encoded, stored_at, cache_kind, account_hash),
            )
            if stored:
                _store_l1(url, xmls, stored_at, account_hash,
                          _l1_encoded(encoded, cache_kind))
                _request_maintenance()
            return stored
    except Exception as err:
        LOG.debug("Could not store Plex Discover cache for %s: %s", url, err)
        return False


def read_json(url, cache_kind):
    """Return the fresh cached JSON payload of url for the active account."""
    fresh_seconds = JSON_CACHE_SECONDS.get(cache_kind)
    account_hash = active_account_hash()
    if fresh_seconds is None or account_hash is None:
        return None
    try:
        filename = _source_path(JSON_KEY_PREFIX + url, account_hash)
        record = _load_source_record(filename, cache_kind, account_hash)
        if (
            record is None
            or _record_freshness(filename, record, fresh_seconds) != CACHE_FRESH
        ):
            return None
        payload = record.get("payload")
        if not isinstance(payload, dict) or not account_matches(account_hash):
            return None
        _touch_record(filename)
        return payload
    except Exception as err:
        LOG.debug("Could not read Plex JSON cache for %s: %s", url, err)
        return None


def put_json(url, payload, cache_kind, account_hash):
    """Persist one bounded JSON payload of url for account_hash."""
    if cache_kind not in JSON_CACHE_SECONDS or not account_matches(account_hash):
        return False
    filename = _source_path(JSON_KEY_PREFIX + url, account_hash)
    if filename is None or not isinstance(payload, dict):
        return False
    try:
        if len(json.dumps(payload, separators=(",", ":"))) > CACHE_MAX_ENCODED_BYTES:
            return False
        with _static_lock() as locked:
            if not locked or not account_matches(account_hash):
                return False
            stored = _write_json(
                filename,
                _payload_record(payload, time(), cache_kind, account_hash),
            )
            if stored:
                _request_maintenance()
            return stored
    except Exception as err:
        LOG.debug("Could not store Plex JSON cache for %s: %s", url, err)
        return False


def drop_xml(url, account_hash=None):
    """Forget one cached source (both the Kodi window copy and the record)."""
    account_hash = active_account_hash() if account_hash is None else account_hash
    if account_hash is None:
        return False
    _clear_l1(_l1_key(url, account_hash))
    filename = _source_path(url, account_hash)
    if filename is None:
        return False
    try:
        with _static_lock() as locked:
            if not locked:
                return False
            if os.path.exists(filename):
                return _safe_remove(filename)
            return True
    except Exception as err:
        LOG.debug("Could not drop Plex Discover cache for %s: %s", url, err)
        return False


def watchlist_generation():
    """Capture before downloading the Watchlist; see put_xml()."""
    return _window_get(CACHE_WATCHLIST_GENERATION)


def invalidate_watchlist(account_hash=None):
    """Drop the cached Watchlist listing after a Watchlist mutation and queue
    its re-download, so Discover membership hints are back within seconds."""
    # Bump the generation first so an in-flight download is not stored
    _window_set(CACHE_WATCHLIST_GENERATION, uuid4().hex)
    dropped = drop_xml(WATCHLIST_URL, account_hash)
    if account_hash is None or account_matches(account_hash):
        enqueue_refresh(WATCHLIST_URL, "watchlist")
    return dropped


def _overlay_properties(rating_key, account_hash=None):
    account_hash = active_account_hash() if account_hash is None else account_hash
    rating_key = plex_discover.normalize_rating_key(rating_key)
    if rating_key is None or not _valid_account_hash(account_hash):
        return None, None
    digest = sha256(
        ("%s\x00%s" % (account_hash, rating_key)).encode("utf-8")
    ).hexdigest()
    return (
        CACHE_OVERLAY_PREFIX + digest + ".State",
        CACHE_OVERLAY_PREFIX + digest + ".Updated",
    )


def record_watchlist_state(rating_key, present, account_hash=None):
    """Persist one verified Watchlist state without flushing Discover content."""
    account_hash = active_account_hash() if account_hash is None else account_hash
    rating_key = plex_discover.normalize_rating_key(rating_key)
    if (
        rating_key is None
        or present not in (True, False, "present", "absent")
        or not account_matches(account_hash)
    ):
        return False
    state = "present" if present is True or present == "present" else "absent"
    stored_at = time()
    state_property, updated_property = _overlay_properties(rating_key, account_hash)
    if state_property:
        _window_set(state_property, state)
        _window_set(updated_property, str(stored_at))
        _window_set(CACHE_OVERLAY_LATEST, str(stored_at))
    filename = _overlay_path(rating_key, account_hash)
    if filename is None:
        return state_property is not None
    record = {
        "schema": RECORD_SCHEMA_VERSION,
        "record_id": uuid4().hex,
        "account": account_hash,
        "rating_key": rating_key,
        "state": state,
        "stored_at": stored_at,
        "last_accessed_at": stored_at,
    }
    try:
        with _static_lock() as locked:
            if not locked:
                return state_property is not None
            stored = _write_json(filename, record)
            if stored:
                _request_maintenance()
            return stored or state_property is not None
    except Exception as err:
        LOG.debug("Could not store Plex Watchlist overlay: %s", err)
        return state_property is not None


def watchlist_membership(account_hash=None):
    """Rating keys of the cached Watchlist listing, or None.

    A cached Watchlist up to WATCHLIST_MEMBERSHIP_STALE_SECONDS old counts;
    the PKC service refreshes it periodically and after every mutation.
    Decoded at most once per WATCHLIST_MEMBERSHIP_SECONDS per process, so a
    Discover listing can look up every tile cheaply.
    """
    account_hash = active_account_hash() if account_hash is None else account_hash
    if account_hash is None:
        return None
    memo = _WATCHLIST_MEMBERSHIP
    if (
        memo.get("account") == account_hash
        and memo.get("generation") == watchlist_generation()
        and 0 <= time() - memo.get("loaded_at", 0) <= WATCHLIST_MEMBERSHIP_SECONDS
    ):
        return memo.get("keys")
    keys = None
    _freshness_state, xmls = read_xml(
        WATCHLIST_URL, "watchlist", stale_seconds=WATCHLIST_MEMBERSHIP_STALE_SECONDS
    )
    if xmls:
        keys = frozenset(
            key
            for xml in xmls
            for key in (
                plex_discover.normalize_rating_key(child.get("ratingKey"))
                for child in xml
            )
            if key is not None
        )
    if keys is None or _freshness_state == CACHE_STALE:
        # Warm the listing in the service so the next detail answers instantly
        enqueue_refresh(WATCHLIST_URL, "watchlist")
    memo.clear()
    memo.update(
        account=account_hash,
        generation=watchlist_generation(),
        loaded_at=time(),
        keys=keys,
    )
    return keys


# What a listing reads once for the Watchlist hints of all tiles:
# account_hash: the active account. window_overlays: False if no overlay
# window property can be fresh. overlay_files: names of the overlay records on
# disk, or None if unknown. watchlist_keys: see watchlist_membership()
ListingHints = namedtuple(
    "ListingHints",
    ("account_hash", "window_overlays", "overlay_files", "watchlist_keys"),
)


def _watchlist_keys(account_hash):
    try:
        return watchlist_membership(account_hash)
    except Exception as err:
        LOG.debug("Could not read the cached Plex Watchlist: %s", err)
        return None


def listing_hints(account_hash=None):
    """Read once per listing what watchlist_hint() needs for every tile."""
    account_hash = active_account_hash() if account_hash is None else account_hash
    window_overlays = _freshness(
        _window_get(CACHE_OVERLAY_LATEST) or None,
        WATCHLIST_OVERLAY_SECONDS,
        WATCHLIST_OVERLAY_SECONDS,
    ) == CACHE_FRESH
    if account_hash is None:
        return ListingHints(None, False, frozenset(), None)
    directory = _directory("overlays", account_hash)
    if directory is None:
        # No overlay record can exist for this account
        overlay_files = frozenset()
    else:
        try:
            with os.scandir(directory) as entries:
                overlay_files = frozenset(entry.name for entry in entries)
        except FileNotFoundError:
            overlay_files = frozenset()
        except OSError as err:
            LOG.debug("Could not list the Plex Watchlist overlays: %s", err)
            overlay_files = None
    return ListingHints(
        account_hash, window_overlays, overlay_files, _watchlist_keys(account_hash)
    )


def watchlist_hint(rating_key, fallback=None, listing=None):
    """Prefer a recent verified overlay, then the cached Watchlist listing, to
    a recent embedded provider hint. Pass listing=listing_hints() when
    building many tiles."""
    account_hash = (
        active_account_hash() if listing is None else listing.account_hash
    )
    rating_key = plex_discover.normalize_rating_key(rating_key)
    if rating_key is None or account_hash is None:
        return fallback
    overlay = _overlay_hint(rating_key, account_hash, listing)
    if overlay is not None:
        return overlay
    if listing is None:
        members = _watchlist_keys(account_hash)
    else:
        members = listing.watchlist_keys
    if members is not None:
        return "present" if rating_key in members else "absent"
    return fallback


def _overlay_hint(rating_key, account_hash, listing=None):
    """A recently verified state for one item, or None."""
    fallback = None
    state_property, updated_property = _overlay_properties(rating_key, account_hash)
    if listing is None or listing.window_overlays:
        try:
            updated = float(_window_get(updated_property)) if updated_property else None
        except (TypeError, ValueError):
            updated = None
        state = _window_get(state_property) if state_property else None
        if (
            state in ("present", "absent")
            and updated is not None
            and _freshness(updated, WATCHLIST_OVERLAY_SECONDS, WATCHLIST_OVERLAY_SECONDS)
            == CACHE_FRESH
        ):
            return state

    filename = _overlay_path(rating_key, account_hash)
    if (
        listing is not None
        and listing.overlay_files is not None
        and (filename is None or os.path.basename(filename) not in listing.overlay_files)
    ):
        return fallback
    record = _read_json(filename)
    if (
        record is None
        or record.get("schema") != RECORD_SCHEMA_VERSION
        or record.get("account") != account_hash
        or record.get("rating_key") != rating_key
    ):
        return fallback
    state = record.get("state")
    if state not in ("present", "absent"):
        return fallback
    if (
        _freshness(
            record.get("stored_at"),
            WATCHLIST_OVERLAY_SECONDS,
            WATCHLIST_OVERLAY_SECONDS,
        )
        != CACHE_FRESH
    ):
        return fallback
    if state_property:
        _window_set(state_property, state)
        _window_set(updated_property, str(record.get("stored_at")))
    return state


# --- tmdb → ratingKey resolution cache ---------------------------------------
# Persists resolved tmdb→ratingKey mappings so a detail dialog opened a second
# time (or after a Kodi restart) skips the metadata match API call (~300 ms).

TMDB_KEY_RETENTION_SECONDS = 14 * 24 * 60 * 60


def _tmdb_key_path(identity, account_hash=None):
    directory = _directory("tmdb_keys", account_hash)
    if not directory or not isinstance(identity, str) or not identity:
        return None
    return os.path.join(
        directory, "%s.json" % sha256(identity.encode("utf-8")).hexdigest()
    )


def record_tmdb_rating_key(identity, rating_key, account_hash=None):
    """Persist a resolved tmdb→ratingKey mapping to disk."""
    account_hash = active_account_hash() if account_hash is None else account_hash
    rating_key = plex_discover.normalize_rating_key(rating_key)
    if (
        rating_key is None
        or not isinstance(identity, str)
        or not identity
        or not account_matches(account_hash)
    ):
        return False
    filename = _tmdb_key_path(identity, account_hash)
    if filename is None:
        return False
    stored_at = time()
    record = {
        "schema": RECORD_SCHEMA_VERSION,
        "record_id": uuid4().hex,
        "account": account_hash,
        "identity": identity,
        "rating_key": rating_key,
        "stored_at": stored_at,
        "last_accessed_at": stored_at,
    }
    try:
        with _static_lock() as locked:
            if not locked:
                return False
            return _write_json(filename, record)
    except Exception as err:
        LOG.debug("Could not store tmdb ratingKey mapping: %s", err)
        return False


def cached_tmdb_rating_key(identity, account_hash=None):
    """Return a previously resolved ratingKey for *identity*, or ``None``."""
    account_hash = active_account_hash() if account_hash is None else account_hash
    if (
        not isinstance(identity, str)
        or not identity
        or not _valid_account_hash(account_hash)
    ):
        return None
    filename = _tmdb_key_path(identity, account_hash)
    record = _read_json(filename)
    if (
        record is None
        or record.get("schema") != RECORD_SCHEMA_VERSION
        or record.get("account") != account_hash
        or record.get("identity") != identity
    ):
        return None
    if (
        _freshness(
            record.get("stored_at"),
            TMDB_KEY_RETENTION_SECONDS,
            TMDB_KEY_RETENTION_SECONDS,
        )
        != CACHE_FRESH
    ):
        return None
    return plex_discover.normalize_rating_key(record.get("rating_key"))


def refresh_hosts(cache_kind):
    return REFRESH_HOSTS.get(cache_kind, ())


def _normalize_refresh_priority(priority):
    try:
        priority = int(priority)
    except (TypeError, ValueError):
        return None
    return (
        priority
        if REFRESH_PRIORITY_FOREGROUND <= priority <= REFRESH_PRIORITY_PREFETCH
        else None
    )


def _request_refresh(due_at=None):
    now = time()
    try:
        requested_at = max(now, float(due_at)) if due_at is not None else now
    except (TypeError, ValueError):
        requested_at = now
    # The wake signal tracks the earliest pending deadline: an immediate
    # request must not wait behind a retry backoff. claim_refresh() re-arms the
    # wake for any later retry deadline still in the queue, so an earlier wake
    # never makes a pending retry invisible to the scheduler.
    current = _window_timestamp(CACHE_REFRESH_REQUESTED)
    if current > now:
        requested_at = min(requested_at, current)
    stored = _window_set(CACHE_REFRESH_REQUESTED, str(requested_at))
    if stored:
        _notify_service(DISCOVER_REFRESH_MESSAGE)
    return stored


def refresh_requested_at():
    """Return the latest in-memory refresh wake signal for the service."""
    return _window_timestamp(CACHE_REFRESH_REQUESTED)


def _valid_refresh_url(url, cache_kind):
    hosts = {host.lower() for host in refresh_hosts(cache_kind)}
    if not isinstance(url, str) or not hosts:
        return False
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return False
    if (
        parsed.scheme.lower() != "https"
        or hostname not in hosts
        or parsed.username
        or parsed.password
        or port is not None
    ):
        return False
    if cache_kind == "catalog":
        return parsed.path == "/hubs/sections/home"
    if cache_kind == "community_membership":
        return url == "https://community.plex.tv/api/favourites"
    if cache_kind == "hub":
        return parsed.path.startswith("/hubs/sections/home/") or bool(
            plex_discover.BROWSE_PATH.fullmatch(parsed.path)
        )
    if cache_kind == "watchlist":
        return url == WATCHLIST_URL
    if cache_kind == "detail":
        rating_key = parsed.path.rsplit("/", 1)[-1]
        return parsed.path.startswith("/library/metadata/") and (
            plex_discover.normalize_rating_key(rating_key) is not None
        )
    return False


def request_hub_prefetch(urls):
    """Hand a few likely hub URLs to the idle service without foreground I/O."""
    account_hash = active_account_hash()
    if account_hash is None:
        return False
    unique_urls = []
    for url in urls or ():
        if (
            isinstance(url, str)
            and url not in unique_urls
            and _valid_refresh_url(url, "hub")
        ):
            unique_urls.append(url)
        if len(unique_urls) >= PREFETCH_HUB_LIMIT:
            break
    if not unique_urls:
        return False
    try:
        payload = json.dumps(
            {"account": account_hash, "urls": unique_urls},
            separators=(",", ":"),
            sort_keys=True,
        )
    except (TypeError, ValueError):
        return False
    if not _window_set(CACHE_PREFETCH_REQUEST, payload):
        return False
    _request_refresh()
    return True


def claim_hub_prefetch():
    """Consume the current account's non-durable catalog prefetch request."""
    payload = _window_get(CACHE_PREFETCH_REQUEST)
    _window_clear(CACHE_PREFETCH_REQUEST)
    account_hash = active_account_hash()
    try:
        request = json.loads(payload)
    except (TypeError, ValueError):
        return ()
    if (
        not isinstance(request, dict)
        or request.get("account") != account_hash
        or not account_matches(account_hash)
        or not isinstance(request.get("urls"), list)
    ):
        return ()
    return tuple(
        url
        for url in request["urls"][:PREFETCH_HUB_LIMIT]
        if _valid_refresh_url(url, "hub")
    )


def _valid_refresh_record(record, account_hash):
    if (
        not isinstance(record, dict)
        or record.get("schema") != RECORD_SCHEMA_VERSION
        or record.get("account") != account_hash
        or not _valid_refresh_url(record.get("url"), record.get("kind"))
    ):
        return None
    try:
        created_at = float(record["created_at"])
        not_before = float(record["not_before"])
        attempt = int(record.get("attempt", 0))
        priority = _normalize_refresh_priority(
            record.get("priority", REFRESH_PRIORITY_FOREGROUND)
        )
    except (KeyError, TypeError, ValueError):
        return None
    if attempt < 0 or attempt > 8 or priority is None:
        return None
    result = dict(record)
    result["created_at"] = created_at
    result["not_before"] = not_before
    result["attempt"] = attempt
    result["priority"] = priority
    return result


def _claim_path(queue, claimed_at):
    return "%s.%d.%s.claim" % (queue[: -len(".json")], int(claimed_at), uuid4().hex)


def _queue_path_from_claim(claim):
    directory = os.path.dirname(claim)
    name = os.path.basename(claim)
    if not name.endswith(".claim"):
        return None, None
    stem = name[: -len(".claim")]
    parts = stem.split(".")
    if len(parts) == 3 and len(parts[0]) == 64:
        try:
            claimed_at = float(parts[1])
        except ValueError:
            claimed_at = _safe_mtime(claim, 0)
        return os.path.join(directory, "%s.json" % parts[0]), claimed_at
    # Compatibility with an interrupted cache created before lease filenames.
    return os.path.join(directory, "%s.json" % stem), _safe_mtime(claim, 0)


def _cleanup_refresh_temps(directory):
    removed = 0
    for name in _listdir(directory):
        if not name.endswith(".tmp"):
            continue
        filename = os.path.join(directory, name)
        if time() - _safe_mtime(filename, time()) > CACHE_TEMP_RETENTION_SECONDS:
            removed += int(_safe_remove(filename))
    return removed


def enqueue_refresh(url, cache_kind, priority=REFRESH_PRIORITY_FOREGROUND):
    """Queue one validated refresh; a live claim may receive one dirty requeue."""
    account_hash = active_account_hash()
    priority = _normalize_refresh_priority(priority)
    if (
        account_hash is None
        or priority is None
        or not _valid_refresh_url(url, cache_kind)
    ):
        return False
    queue = _refresh_path(url, cache_kind, account_hash)
    directory = _directory("refresh", account_hash)
    if queue is None or directory is None:
        return False
    try:
        with _refresh_lock(account_hash) as locked:
            if not locked:
                return False
            _cleanup_refresh_temps(directory)
            if os.path.exists(queue):
                existing = _valid_refresh_record(_read_json(queue), account_hash)
                if existing is not None:
                    if priority >= existing["priority"]:
                        return True
                    existing["priority"] = priority
                    existing["record_id"] = uuid4().hex
                    if _write_json(queue, existing):
                        _request_refresh()
                        return True
                    return False
                _safe_remove(queue)
            pending = [
                name
                for name in _listdir(directory)
                if name.endswith(".json") or name.endswith(".claim")
            ]
            if len(pending) >= REFRESH_REQUEST_LIMIT:
                return False
            now = time()
            queued = _write_json(
                queue,
                {
                    "schema": RECORD_SCHEMA_VERSION,
                    "record_id": uuid4().hex,
                    "account": account_hash,
                    "url": url,
                    "kind": cache_kind,
                    "created_at": now,
                    "not_before": now,
                    "attempt": 0,
                    "priority": priority,
                },
            )
            if queued:
                _request_refresh()
            return queued
    except Exception as err:
        LOG.debug("Could not enqueue Plex Discover refresh: %s", err)
        return False


def _recover_refresh_claims_locked(account_hash, directory):
    """Recover expired claims while the account refresh lock is held."""
    recovered = 0
    _cleanup_refresh_temps(directory)
    now = time()
    for name in _listdir(directory):
        if not name.endswith(".claim"):
            continue
        claim = os.path.join(directory, name)
        queue, claimed_at = _queue_path_from_claim(claim)
        request = _valid_refresh_record(_read_json(claim), account_hash)
        if request is None:
            recovered += int(_safe_remove(claim))
            continue
        if max(0.0, now - claimed_at) < REFRESH_LEASE_SECONDS:
            continue
        if queue is None or os.path.exists(queue):
            recovered += int(_safe_remove(claim))
            continue
        try:
            os.replace(claim, queue)
            recovered += 1
        except OSError:
            pass
    return recovered


def recover_refresh_claims():
    """Recover only expired claims; another live Kodi service keeps its lease."""
    account_hash = active_account_hash()
    directory = _directory("refresh", account_hash)
    if account_hash is None or directory is None:
        return 0
    try:
        with _refresh_lock(account_hash) as locked:
            return (
                _recover_refresh_claims_locked(account_hash, directory) if locked else 0
            )
    except Exception as err:
        LOG.debug("Could not recover Plex Discover refresh claims: %s", err)
        return 0


def claim_refresh():
    """Atomically claim one due refresh request for the active account."""
    account_hash = active_account_hash()
    directory = _directory("refresh", account_hash)
    if account_hash is None or directory is None:
        return None
    try:
        with _refresh_lock(account_hash) as locked:
            if not locked:
                return None
            _recover_refresh_claims_locked(account_hash, directory)
            queues = [
                os.path.join(directory, name)
                for name in _listdir(directory)
                if name.endswith(".json")
            ]
            candidates = []
            next_deadline = None
            now = time()
            for queue in queues[:REFRESH_REQUEST_LIMIT]:
                request = _valid_refresh_record(_read_json(queue), account_hash)
                if request is None:
                    _safe_remove(queue)
                    continue
                if now - request["created_at"] > REFRESH_REQUEST_RETENTION_SECONDS:
                    _safe_remove(queue)
                    continue
                if request["not_before"] > now:
                    if next_deadline is None or request["not_before"] < next_deadline:
                        next_deadline = request["not_before"]
                    continue
                candidates.append(
                    (
                        request["priority"],
                        _safe_mtime(queue, float("inf")),
                        queue,
                        request,
                    )
                )
            if next_deadline is not None:
                # Keep a deferred retry visible after an earlier wake consumed
                # the signal.
                _request_refresh(next_deadline)
            for _, _, queue, request in sorted(candidates):
                claim = _claim_path(queue, now)
                try:
                    os.replace(queue, claim)
                except OSError:
                    continue
                request["_account_hash"] = account_hash
                request["_queue_path"] = queue
                request["_claim_path"] = claim
                return request
    except Exception as err:
        LOG.debug("Could not claim Plex Discover refresh: %s", err)
    return None


def _refresh_request_paths(request):
    account_hash = request.get("_account_hash") if isinstance(request, dict) else None
    directory = _directory("refresh", account_hash)
    queue = request.get("_queue_path") if isinstance(request, dict) else None
    claim = request.get("_claim_path") if isinstance(request, dict) else None
    if not directory or not queue or not claim:
        return None, None, None
    directory = os.path.abspath(directory)
    if (
        os.path.abspath(os.path.dirname(queue)) != directory
        or os.path.abspath(os.path.dirname(claim)) != directory
        or not queue.endswith(".json")
        or not claim.endswith(".claim")
    ):
        return None, None, None
    return account_hash, queue, claim


def finish_refresh(request, success):
    """Acknowledge a claim, retaining it if its retry cannot be persisted.

    The caller is the low-priority service worker, so a few very short lock
    retries are preferable to leaving a completed claim until its lease
    expires.  The claim remains recoverable if the cache directory is truly
    unavailable.
    """
    account_hash, queue, claim = _refresh_request_paths(request)
    if account_hash is None:
        return False
    for lock_attempt in range(REFRESH_FINISH_ATTEMPTS):
        if lock_attempt:
            # Back off between attempts, including after a contended lock.
            sleep(REFRESH_FINISH_RETRY_SECONDS)
        try:
            with _refresh_lock(account_hash) as locked:
                if not locked:
                    continue
                if success:
                    return _safe_remove(claim)
                if os.path.exists(queue):
                    _safe_remove(claim)
                    return True
                retry = dict(request)
                retry.pop("_account_hash", None)
                retry.pop("_queue_path", None)
                retry.pop("_claim_path", None)
                try:
                    attempt = int(retry.get("attempt", 0))
                except (TypeError, ValueError):
                    attempt = 0
                attempt = max(attempt, 0) + 1
                if attempt >= REFRESH_MAX_FAILED_ATTEMPTS:
                    LOG.debug(
                        "Dropping Plex Discover refresh after %s failed attempts",
                        attempt,
                    )
                    return _safe_remove(claim)
                retry["attempt"] = min(attempt, 8)
                retry["not_before"] = time() + min(
                    2 ** retry["attempt"], REFRESH_RETRY_LIMIT_SECONDS
                )
                retry["account"] = account_hash
                retry["record_id"] = uuid4().hex
                if not _write_json(queue, retry):
                    return False
                _safe_remove(claim)
                _request_refresh(retry["not_before"])
                return True
        except Exception as err:
            LOG.debug("Could not finish Plex Discover refresh: %s", err)
            return False
    return False


def _namespace_hashes():
    return [name for name in _listdir(_profile_root()) if _valid_account_hash(name)]


def _window_timestamp(key):
    try:
        return float(_window_get(key))
    except (TypeError, ValueError):
        return 0.0


def _request_maintenance():
    """Ask the service worker to enforce retention outside a listing process."""
    stored = _window_set(CACHE_MAINTENANCE_REQUESTED, str(time()))
    if stored:
        _notify_service(DISCOVER_MAINTENANCE_MESSAGE)
    return stored


def maintenance_due():
    """Return whether background cache housekeeping should be scheduled."""
    if _profile_root() is None:
        return False
    requested_at = _window_timestamp(CACHE_MAINTENANCE_REQUESTED)
    completed_at = _window_timestamp(CACHE_MAINTENANCE_COMPLETED)
    now = time()
    return requested_at > completed_at or (
        completed_at <= 0
        or max(0.0, now - completed_at) >= CACHE_MAINTENANCE_INTERVAL_SECONDS
    )


def _cleanup_static_temps(directory):
    removed = 0
    for name in _listdir(directory):
        if not name.endswith(".tmp"):
            continue
        filename = os.path.join(directory, name)
        if time() - _safe_mtime(filename, time()) > CACHE_TEMP_RETENTION_SECONDS:
            removed += int(_safe_remove(filename))
    return removed


def _sweep_static_locked():
    """Purge inactive namespace data and enforce global source/disk limits."""
    now = time()
    removed = 0
    source_records = []
    json_records = []
    static_records = []
    for account_hash in _namespace_hashes():
        for directory_name in ("entries", "overlays"):
            directory = _directory(directory_name, account_hash)
            if not directory:
                continue
            removed += _cleanup_static_temps(directory)
            for name in _listdir(directory):
                if not name.endswith(".json"):
                    continue
                filename = os.path.join(directory, name)
                record = _read_json(filename)
                if (
                    record is None
                    or record.get("schema") != RECORD_SCHEMA_VERSION
                    or record.get("account") != account_hash
                ):
                    removed += int(_safe_remove(filename))
                    continue
                stored_at = _record_timestamp(record)
                last_accessed = max(stored_at, _safe_mtime(filename, 0))
                if now - last_accessed > CACHE_RETENTION_SECONDS:
                    removed += int(_safe_remove(filename))
                    continue
                try:
                    size = os.path.getsize(filename)
                except OSError:
                    continue
                record_info = (last_accessed, size, filename)
                static_records.append(record_info)
                if directory_name == "entries":
                    if record.get("kind") in JSON_CACHE_SECONDS:
                        json_records.append(record_info)
                    else:
                        source_records.append(record_info)

    for records, limit in (
        (source_records, CACHE_MAX_SOURCE_RECORDS),
        (json_records, CACHE_MAX_JSON_RECORDS),
    ):
        for _, _, filename in sorted(records)[: max(0, len(records) - limit)]:
            if _safe_remove(filename):
                removed += 1
                static_records = [
                    record for record in static_records if record[2] != filename
                ]

    total_size = sum(size for _, size, _ in static_records)
    for _, size, filename in sorted(static_records):
        if total_size <= CACHE_MAX_DISK_BYTES:
            break
        if _safe_remove(filename):
            total_size -= size
            removed += 1
    return removed


def sweep():
    """Run bounded retention/cap cleanup across every account namespace."""
    try:
        with _static_lock() as locked:
            if not locked:
                return 0
            removed = _sweep_static_locked()
            _window_set(CACHE_MAINTENANCE_COMPLETED, str(time()))
            return removed
    except Exception as err:
        LOG.debug("Could not sweep Plex Discover cache: %s", err)
        return 0


def invalidate():
    """Clear only volatile Home-window state; durable cache remains reusable."""
    for key in _index():
        _clear_l1(key)
    _window_clear(CACHE_INDEX)
    _l1_memory_forget()
