"""Release weapon catalog for the Foothold bucket editor.

The editor uses the latest published catalog independently of mission and Config
stamps. Downloads must match the published size and SHA-256, schema and release
tag. If a refresh fails, keep the last verified list in memory.

Explicit load(release_tag) requests remain isolated from the editor's latest list.
"""
from __future__ import annotations

import asyncio
import json
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

from . import releases

CATALOG_NAME = "foothold-weapon-catalog.json"
CATALOG_URL = f"{releases.RELEASE_URL}/download/{{tag}}/{CATALOG_NAME}"
TIMEOUT_SECONDS = 6.0
SCHEMA_VERSION = 1
MAX_IDS = 5000
MAX_BODY_BYTES = 2 * 1024 * 1024
MIN_ID_LENGTH = 10
MAX_ID_LENGTH = 250
#: Seconds a loaded (or failed) tag stays cached; failures included so a dead catalog is
#: not re-fetched on every render.
CACHE_TTL = 60.0
#: Upper bound on cached tags; the oldest entry is evicted first.
CACHE_MAX = 64

_ID_RE = re.compile(r"weapons\.[a-z0-9_]+\.\S+(?: +\S+)*")
#: Accepted release tag shape: ``v`` optional, 2..4 numeric components, at most MAX_TAG_LENGTH chars.
MAX_TAG_LENGTH = 32
_TAG_RE = re.compile(r"^v?\d+(?:\.\d+){1,3}$")

_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}
_last_asset: releases.ReleaseAsset | None = None
_last_good: tuple[str, ...] = ()
_SearchRow = tuple[list[str], list[str]] | tuple[list[str], list[str], dict[str, list[str]]]
_last_search: dict[str, _SearchRow] = {}
_last_mods: tuple[str, ...] | None = None
_pending: asyncio.Task[tuple[str, ...]] | None = None


def search_metadata() -> dict[str, _SearchRow]:
    return _last_search or _local_search()


def mod_weapon_ids() -> tuple[str, ...]:
    return _last_mods if _last_mods is not None else _embedded_mod_weapon_ids()


@lru_cache(maxsize=1)
def _embedded_mod_weapon_ids() -> tuple[str, ...]:
    """Fallback for older catalogs and stores outside the release's stock list."""
    return tuple(Path(__file__).with_name("WarehouseWeaponMods.txt").read_text(encoding="utf-8").splitlines())


@lru_cache(maxsize=1)
def _local_search() -> dict[str, _SearchRow]:
    """Desktop Manager labels, role aliases and carriers, keyed by exact DCS ID.

    Only annotate choices supplied by the Config and verified catalog. These
    files are not a second source of membership or installable weapon IDs.
    """
    def rows(name: str) -> dict[str, list[str]]:
        lines = Path(__file__).with_name(name).read_text(encoding="utf-8").splitlines()
        return {key: values for key, *values in (line.split("\t") for line in lines) if values}

    labels = rows("WarehouseWeaponIds.txt")
    aircraft = rows("WarehouseWeaponAircraft.txt")
    return {key: (labels.get(key, []), aircraft.get(key, [])) for key in labels.keys() | aircraft.keys()}


def _editor_catalog(data: Mapping, ids: tuple[str, ...]) -> tuple[
    tuple[str, ...], dict[str, _SearchRow], tuple[str, ...] | None
]:
    """Include verified adapters and optional stores as suggestions only."""
    metadata = data.get("metadata", {})
    extra = data.get("supplemental", {})
    mounts = data.get("mounts", {})
    if not all(isinstance(part, dict) for part in (metadata, extra, mounts)):
        raise ValueError("Invalid weapon search data.")
    groups = data.get("modWeapons")
    if not (metadata or extra or mounts) and groups is None:
        return ids, {}, None
    choices = dict.fromkeys(ids)
    if len(choices.keys() | metadata.keys() | extra.keys()) > MAX_IDS or extra.keys() & (choices.keys() | metadata.keys()):
        raise ValueError("Invalid supplemental stores.")

    def valid(text):
        return isinstance(text, str) and 0 < len(text) <= 320 and text.strip() and text.isprintable()

    def names(values):
        if not isinstance(values, list) or len(values) > 256 or not all(map(valid, values)):
            raise ValueError("Invalid weapon search terms.")
        return values

    search = _local_search().copy()
    for key, details in (metadata | extra).items():
        if (not MIN_ID_LENGTH <= len(key) <= MAX_ID_LENGTH or not _ID_RE.fullmatch(key) or not key.isprintable()
                or key not in choices and key not in extra and not key.startswith("weapons.adapters.")
                or not isinstance(details, dict)):
            raise ValueError("Invalid weapon metadata.")
        choices[key] = None
        label = details.get("label")
        if label is not None and not valid(label):
            raise ValueError("Invalid weapon label.")
        labels = [label or "", *names(details.get("aliases", []))]
        search[key] = (labels, names(details.get("aircraft", [])))
    for key, families in mounts.items():
        if key not in metadata or not key.startswith("weapons.adapters.") or not isinstance(families, dict):
            raise ValueError("Invalid adapter.")
        labels, aircraft = search[key]
        for family, carriers in families.items():
            if not re.fullmatch("[a-z]+", family) or not set(names(carriers)).issubset(aircraft):
                raise ValueError("Invalid adapter aircraft.")
        search[key] = (labels, aircraft, families)
    if groups is None:
        return tuple(choices), search, None
    if not isinstance(groups, dict):
        raise ValueError("Invalid mod weapon list.")
    mods = set()
    for family, stores in groups.items():
        if not re.fullmatch("[a-z]+", family) or not isinstance(stores, list):
            raise ValueError("Invalid mod weapon family.")
        for name in stores:
            key = f"weapons.{family}.{name}"
            if not isinstance(name, str) or key not in choices or key in mods:
                raise ValueError("Invalid mod weapon ID.")
            mods.add(key)
    mods.update(set(_embedded_mod_weapon_ids()).difference(ids))
    return tuple(choices), search, tuple(sorted(mods))


class BodyTooLarge(Exception):
    """The streamed response body exceeded MAX_BODY_BYTES."""


def clear_cache() -> None:
    """Drop every cached catalog result."""
    global _last_asset, _last_good, _last_search, _last_mods, _pending
    if _pending is not None:
        _pending.cancel()
        _pending = None
    _CACHE.clear()
    _last_asset = None
    _last_good = ()
    _last_search = {}
    _last_mods = None


def _cache_get(tag: str) -> tuple[bool, tuple[str, ...]]:
    entry = _CACHE.get(tag)
    if entry is None:
        return False, ()
    expires, value = entry
    if time.monotonic() >= expires:
        _CACHE.pop(tag, None)
        return False, ()
    return True, value


def _cache_put(tag: str, value: tuple[str, ...]) -> None:
    now = time.monotonic()
    for stale in [key for key, (expires, _) in _CACHE.items() if expires <= now]:
        _CACHE.pop(stale, None)
    while len(_CACHE) >= CACHE_MAX:
        _CACHE.pop(next(iter(_CACHE)))
    _CACHE[tag] = (now + CACHE_TTL, value)


def valid_tag(release_tag: Any) -> str | None:
    """Return the stripped tag when it is a strict version tag, else ``None``."""
    tag = str(release_tag or "").strip()
    if not (1 <= len(tag) <= MAX_TAG_LENGTH) or not _TAG_RE.fullmatch(tag):
        return None
    return tag


def parse(body: Any, release_tag: str) -> tuple[str, ...]:
    """Validate a catalog payload (JSON text/bytes or a decoded mapping) for *release_tag*."""
    data: Any
    try:
        if isinstance(body, (bytes, bytearray)):
            if not body or len(body) > MAX_BODY_BYTES:
                return ()
            data = json.loads(bytes(body).decode("utf-8"))
        elif isinstance(body, str):
            if not body.strip():
                return ()
            if len(body.encode("utf-8")) > MAX_BODY_BYTES:
                return ()
            data = json.loads(body)
        elif isinstance(body, Mapping):
            data = body
        else:
            return ()
    except Exception:
        return ()
    if not isinstance(data, Mapping):
        return ()
    schema = data.get("schema")
    if type(schema) is not int or schema != SCHEMA_VERSION:
        return ()
    if str(data.get("releaseTag") or "") != str(release_tag or ""):
        return ()
    ids = data.get("weaponIds")
    if not isinstance(ids, list) or len(ids) > MAX_IDS:
        return ()
    result: list[str] = []
    seen: set[str] = set()
    for item in ids:
        if not isinstance(item, str):
            return ()
        if not (MIN_ID_LENGTH <= len(item) <= MAX_ID_LENGTH):
            return ()
        if not _ID_RE.fullmatch(item):
            return ()
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return tuple(result)


async def _verified_ids(asset: releases.ReleaseAsset, tag: str) -> tuple[str, ...]:
    body = await releases.download(asset, max_bytes=MAX_BODY_BYTES)
    return parse(body, tag)


async def load_latest() -> tuple[str, ...]:
    """Share a single refresh even when one editor request is cancelled."""
    global _pending
    if _cache_get("latest")[0]:
        return _last_good
    if _pending is None or _pending.done():
        _pending = asyncio.create_task(_refresh_latest())
    return await asyncio.shield(_pending)


async def editor_snapshot(known_digest: str | None) -> tuple[
    tuple[str, ...], str, dict[str, _SearchRow] | None, tuple[str, ...] | None
]:
    """Only send the search index and badges when the browser needs a new copy."""
    ids = await load_latest()
    while True:
        asset = _last_asset
        digest = asset.digest if asset else "embedded"
        if known_digest == digest:
            return ids, digest, None, None
        if _last_search and _last_mods is not None:
            return ids, digest, search_metadata(), mod_weapon_ids()
        # Older catalogs can require disk reads. Only retry if a refresh overtook them.
        search, mods = await asyncio.to_thread(lambda: (search_metadata(), mod_weapon_ids()))
        if asset is _last_asset:
            return ids, digest, search, mods
        ids = _last_good


async def _refresh_latest() -> tuple[str, ...]:
    global _last_asset, _last_good, _last_search, _last_mods, _pending
    retry_key = "latest"
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            release = await releases.latest()
            asset = release.assets.get(CATALOG_NAME)
            if asset is None or asset == _last_asset:
                return _last_good
            # A replacement under the same tag can have a different digest.
            retry_key = asset.digest
            if _cache_get(retry_key)[0]:
                return _last_good
            body = await releases.download(asset, max_bytes=MAX_BODY_BYTES)
            data = json.loads(body.decode("utf-8"))
            ids = parse(data, release.tag)
            if ids:
                _last_good, _last_search, _last_mods = await asyncio.to_thread(_editor_catalog, data, ids)
                _last_asset = asset
            else:
                _cache_put(retry_key, ())
    except (OSError, RuntimeError, ValueError) as error:
        # releases.latest() already caches its own lookup errors.
        if retry_key != "latest" or not isinstance(error, ValueError):
            _cache_put(retry_key, ())
    finally:
        if _pending is asyncio.current_task():
            _pending = None
    return _last_good


async def load(release_tag: str) -> tuple[str, ...]:
    """Return the validated weapon ids for *release_tag*, or ``()`` when unavailable."""
    tag = valid_tag(release_tag)
    if tag is None:
        return ()
    hit, cached = _cache_get(tag)
    if hit:
        return cached
    try:
        async with asyncio.timeout(TIMEOUT_SECONDS):
            url = f"https://api.github.com/repos/{releases.REPO}/releases/tags/{tag}"
            release = releases.parse_release(await releases._fetch(url, 1024 * 1024))
            asset = release.assets.get(CATALOG_NAME)
            ids = await _verified_ids(asset, tag) if asset and release.tag == tag else ()
    except (OSError, RuntimeError, ValueError):
        ids = ()
    _cache_put(tag, ids)
    return ids
