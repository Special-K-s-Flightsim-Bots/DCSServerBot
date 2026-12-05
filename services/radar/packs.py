"""Pre-baked theatre tiles, downloaded instead of cut on the spot.

A bake is mostly waiting: the public Overpass endpoints answer one cell at a time, and a theatre
needs dozens of them plus its terrain tiles. A community that already has the tiles can publish
them once, and every other installation then downloads a few megabytes instead of spending hours.

A pack is a zip of one theatre's tile directory — the tiles and the ``manifest.json`` beside them —
published with its size and sha256 in one index file::

    {"packs": {"Kola": {"file": "radar-kola-1f3c9a7b2d10.zip",
                        "sha256": "…", "bytes": 33120440,
                        "evidence": "sha256:13f7fc0c…"}}}

The index is the only thing fetched first. A pack whose ``evidence`` is not the fingerprint this
installation computes from its own ``beacons.lua`` is refused: it was cut for a different version of
that map, and drawing it would place the tracks by the wrong metres.
"""

from __future__ import annotations

import hashlib
import json
import logging
import shutil
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any

from services.radar.grid import read_manifest
from services.radar.manifest import RECIPE

__all__ = ["PackError", "PackSource", "pack_url"]

log = logging.getLogger(__name__)

#: Sent with every request, so a host can tell a bot fetch from an open browser.
USER_AGENT = "DCSServerBot-radar/1.0 (+https://github.com/Special-K-s-Flightsim-Bots/DCSServerBot)"

#: A pack is a few megabytes; anything past this is not a pack.
MAX_BYTES = 512 * 1024 * 1024


class PackError(RuntimeError):
    """A pack that cannot be used: unreachable, the wrong bytes, or the wrong map."""


def pack_url(index_url: str, name: str) -> str:
    """The absolute URL of *name* listed in an index that lives at *index_url*."""
    return urllib.parse.urljoin(str(index_url), name)


class PackSource:
    """The published tile packs of one installation, with the index read once."""

    def __init__(self, index_url: str, *, timeout: float = 60.0):
        self.index_url = str(index_url)
        self.timeout = timeout
        self._index: dict[str, dict] | None = None

    # -- index ---------------------------------------------------------- #

    def index(self) -> dict[str, dict]:
        """``theatre -> entry`` from the published index; ``{}`` when it cannot be read.

        An unreachable index is not an error: the bake still has to run, and a community that has
        not published packs is the normal case.
        """
        if self._index is not None:
            return self._index
        try:
            raw = self._get(self.index_url)
            parsed = json.loads(raw)
        except (PackError, ValueError) as exc:
            log.info("Radar packs: no usable index at %s (%s) - baking instead.",
                     self.index_url, exc)
            self._index = {}
            return self._index
        packs = parsed.get("packs") or parsed
        self._index = {str(name): dict(entry) for name, entry in packs.items()
                       if isinstance(entry, dict) and entry.get("file")}
        return self._index

    def entry(self, theatre: str) -> dict | None:
        index = self.index()
        for name, entry in index.items():
            if name.lower() == str(theatre).lower():
                return entry
        return None

    # -- fetch ---------------------------------------------------------- #

    def fetch(self, theatre: str, evidence: str, root: Any) -> bool:
        """Install *theatre*'s pack into *root*; ``False`` when there is no usable pack.

        Never raises: a pack that is missing, corrupt or cut for another version of the map is a
        reason to bake, not a reason to stop.
        """
        entry = self.entry(theatre)
        if not entry:
            return False
        if str(entry.get("evidence") or "") != str(evidence):
            log.info("Radar packs: %s is published for another version of the map - baking it.",
                     theatre)
            return False
        url = pack_url(self.index_url, str(entry["file"]))
        root = Path(root)
        target = root / str(theatre).lower()
        staging = root / ".packs"
        staging.mkdir(parents=True, exist_ok=True)
        archive = staging / Path(str(entry["file"])).name
        try:
            self._download(url, archive, expected_bytes=entry.get("bytes"),
                           expected_sha=entry.get("sha256"))
            self._extract(archive, target)
        except (PackError, OSError, zipfile.BadZipFile) as exc:
            log.warning("Radar packs: %s (%s) unusable (%s) - baking it.", theatre, url, exc)
            shutil.rmtree(target, ignore_errors=True)
            archive.unlink(missing_ok=True)
            return False
        stored = read_manifest(root, theatre)
        if not stored:
            log.warning("Radar packs: %s carried no usable manifest - baking it.", theatre)
            shutil.rmtree(target, ignore_errors=True)
            return False
        # a pack is published once and left in place: the evidence proves it is the same map, never
        # that it was cut by the cutter this build ships. Tiles from another recipe are the old map
        if stored.get("recipe") != RECIPE:
            log.info("Radar packs: %s was cut by recipe %s, this build cuts %s - baking it.",
                     theatre, stored.get("recipe"), RECIPE)
            shutil.rmtree(target, ignore_errors=True)
            return False
        log.info("Radar packs: %s installed from %s (%s bytes).", theatre, url, entry.get("bytes"))
        return True

    # -- transport ------------------------------------------------------ #

    def _get(self, url: str) -> bytes:
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return response.read(MAX_BYTES)
        except (urllib.error.URLError, OSError) as exc:
            raise PackError(str(exc)) from exc

    def _download(self, url: str, path: Path, *, expected_bytes: Any = None,
                  expected_sha: Any = None) -> None:
        data = self._get(url)
        if expected_bytes is not None and int(expected_bytes) != len(data):
            raise PackError(f"{len(data)} bytes, the index says {expected_bytes}")
        if expected_sha:
            digest = hashlib.sha256(data).hexdigest()
            if digest != str(expected_sha):
                raise PackError(f"sha256 {digest[:12]} does not match the index")
        path.write_bytes(data)

    def _extract(self, archive: Path, target: Path) -> None:
        """Unpack into *target* after clearing it: a half-merged tile set is worse than none."""
        shutil.rmtree(target, ignore_errors=True)
        target.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(archive) as zf:
            for member in zf.infolist():
                name = Path(member.filename)
                if name.is_absolute() or ".." in name.parts:
                    raise PackError(f"refusing a path outside the pack: {member.filename}")
            zf.extractall(target)
