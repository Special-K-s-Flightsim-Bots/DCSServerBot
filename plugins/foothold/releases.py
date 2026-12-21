"""Read the public Foothold release catalog and verify its download assets."""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from hashlib import sha256
from urllib.parse import urljoin, urlsplit

REPO = "leka1986/Lekas-Foothold"
RELEASE_URL = f"https://github.com/{REPO}/releases"
LATEST_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
_TAG = re.compile(r"v[0-9]+(?:\.[0-9]+){1,3}")
_DIGEST = re.compile(r"sha256:([0-9a-f]{64})")
_ASSET = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
_MISSION = re.compile(r"(?:Foothold_|WWII_Normandy_Foothold_).+\.zip", re.IGNORECASE)
_HOSTS = {"api.github.com", "github.com", "release-assets.githubusercontent.com", "objects.githubusercontent.com"}
_CACHE_SECONDS = 60.0
_FAILURE_SECONDS = 15.0


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    url: str
    size: int
    digest: str


@dataclass(frozen=True)
class Release:
    tag: str
    assets: dict[str, ReleaseAsset]
    # Distinguish an unavailable update manifest from a release that never offered one.
    unverified_assets: frozenset[str] = frozenset()

    @property
    def mission_assets(self) -> tuple[ReleaseAsset, ...]:
        return tuple(sorted((asset for asset in self.assets.values() if _MISSION.fullmatch(asset.name)),
                            key=lambda asset: asset.name.casefold()))


_cached: tuple[float, Release] | None = None
_failure: tuple[float, str] | None = None


def clear_cache() -> None:
    """Drop the cached release and any cached failure."""
    global _cached, _failure
    _cached = None
    _failure = None


def parse_release(raw: bytes) -> Release:
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Invalid Foothold release response.")
    tag = data.get("tag_name")
    if (not isinstance(tag, str) or not _TAG.fullmatch(tag) or len(tag) > 24
            or data.get("draft") is not False or data.get("prerelease") is not False):
        raise ValueError("The Foothold release is not a published version.")
    assets = data.get("assets")
    if not isinstance(assets, list):
        raise ValueError("The Foothold release has no assets.")
    accepted = {}
    unverified = set()
    seen = set()
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        if not isinstance(name, str) or not _ASSET.fullmatch(name):
            continue
        url = f"{RELEASE_URL}/download/{tag}/{name}"
        size = item.get("size")
        if (item.get("browser_download_url") != url or item.get("state") != "uploaded"
                or type(size) is not int or size <= 0):
            unverified.add(name.casefold())
            continue
        checksum = item.get("digest")
        match = _DIGEST.fullmatch(checksum) if isinstance(checksum, str) else None
        if not match:
            unverified.add(name.casefold())
            continue
        if name.casefold() in seen:
            raise ValueError("Duplicate Foothold release asset name.")
        seen.add(name.casefold())
        accepted[name] = ReleaseAsset(name, url, size, match[1])
    return Release(tag, accepted, frozenset(unverified))


def _session(timeout: float):
    """Return an aiohttp client session with a total *timeout*."""
    import aiohttp

    return aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout))


async def _fetch(url: str, limit: int) -> bytes:
    import aiohttp

    try:
        async with _session(15.0) as session:
            for _ in range(5):
                parsed = urlsplit(url)
                if (parsed.scheme != "https" or parsed.hostname not in _HOSTS
                        or parsed.username or parsed.password or parsed.port not in (None, 443)):
                    raise ValueError("Unexpected destination for a Foothold release download.")
                async with session.get(url, allow_redirects=False) as response:
                    location = response.headers.get("location")
                    if response.status in (301, 302, 303, 307, 308) and location:
                        url = urljoin(url, location)
                        continue
                    if not (200 <= response.status < 300):
                        raise aiohttp.ClientResponseError(
                            response.request_info, response.history, status=response.status,
                            message=f"HTTP {response.status}", headers=response.headers)
                    data = bytearray()
                    async for chunk in response.content.iter_any():
                        if len(data) + len(chunk) > limit:
                            raise ValueError("Foothold release download exceeds its expected size.")
                        data.extend(chunk)
                    return bytes(data)
    except aiohttp.ClientError as error:
        raise ValueError("GitHub could not deliver the Foothold release asset.") from error
    except (asyncio.TimeoutError, TimeoutError) as error:
        raise ValueError("GitHub could not deliver the Foothold release asset.") from error
    raise ValueError("Too many redirects for the Foothold release asset.")


async def latest() -> Release:
    global _cached, _failure
    now = time.monotonic()
    if _cached is not None and _cached[0] > now:
        return _cached[1]
    if _failure is not None and _failure[0] > now:
        raise ValueError(_failure[1])
    try:
        result = parse_release(await _fetch(LATEST_URL, 1024 * 1024))
    except ValueError as error:
        _failure = (now + _FAILURE_SECONDS, str(error))
        raise
    _cached = (now + _CACHE_SECONDS, result)
    _failure = None
    return result


async def download(asset: ReleaseAsset, *, max_bytes: int) -> bytes:
    if asset.size > max_bytes:
        raise ValueError("The Foothold asset exceeds the supported download size.")
    data = await _fetch(asset.url, asset.size)
    if len(data) != asset.size or sha256(data).hexdigest() != asset.digest:
        raise ValueError("The Foothold asset does not match the published size and digest.")
    return data
