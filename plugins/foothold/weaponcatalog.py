"""Release weapon catalog for the Foothold bucket editor.

``load(release_tag)`` fetches the release asset
``https://github.com/leka1986/Lekas-Foothold/releases/download/<tag>/foothold-weapon-catalog.json``
with a 6 s timeout and validates it strictly: schema 1, ``releaseTag`` equal to the requested
tag, at most 5000 ids, every id matching ``weapons.<lowercase-category>.<rest>`` and 10..250
characters long, duplicates dropped. Any failure returns ``()``.

The release tag is attacker-controlled (the mission stamp is a ``.miz`` comment), so only a
strict version tag is accepted before any URL is built. Results, successful or not, are cached
in-process per tag for ``CACHE_TTL`` seconds so a slow or unreachable GitHub is not paid on
every editor render.
"""
from __future__ import annotations

import json
import re
import time
from typing import Any, Mapping

CATALOG_URL = (
    "https://github.com/leka1986/Lekas-Foothold/releases/download/{tag}/"
    "foothold-weapon-catalog.json"
)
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

_ID_RE = re.compile(r"^weapons\.[a-z0-9_]+\.[^\s]+$")
#: Accepted release tag shape: ``v`` optional, 2..4 numeric components, at most MAX_TAG_LENGTH chars.
MAX_TAG_LENGTH = 32
_TAG_RE = re.compile(r"^v?\d+(?:\.\d+){1,3}$")

_CACHE: dict[str, tuple[float, tuple[str, ...]]] = {}


class BodyTooLarge(Exception):
    """The streamed response body exceeded MAX_BODY_BYTES."""


def clear_cache() -> None:
    """Drop every cached catalog result."""
    _CACHE.clear()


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
        if not _ID_RE.match(item):
            return ()
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return tuple(result)


def _session(timeout: float):
    """Return an aiohttp client session with a total *timeout*."""
    import aiohttp

    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))


async def _fetch(url: str) -> bytes:
    """Stream *url* into memory; raise past MAX_BODY_BYTES, on any non-200 or transport error."""
    import aiohttp

    async with _session(TIMEOUT_SECONDS) as session:
        async with session.get(url, allow_redirects=True) as response:
            if response.status != 200:
                raise aiohttp.ClientResponseError(
                    response.request_info, response.history, status=response.status,
                    message=f"HTTP {response.status}", headers=response.headers)
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.content.iter_any():
                if not chunk:
                    continue
                total += len(chunk)
                if total > MAX_BODY_BYTES:
                    raise BodyTooLarge(f"response body exceeds {MAX_BODY_BYTES} bytes")
                chunks.append(chunk)
            return b"".join(chunks)


async def load(release_tag: str) -> tuple[str, ...]:
    """Return the validated weapon ids for *release_tag*, or ``()`` when unavailable."""
    tag = valid_tag(release_tag)
    if tag is None:
        return ()
    hit, cached = _cache_get(tag)
    if hit:
        return cached
    try:
        body = await _fetch(CATALOG_URL.format(tag=tag))
    except Exception:
        ids: tuple[str, ...] = ()
    else:
        ids = parse(body, tag)
    _cache_put(tag, ids)
    return ids
