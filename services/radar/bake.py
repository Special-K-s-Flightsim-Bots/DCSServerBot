"""Automatic tile baking: which installed theatres still need tiles, and the child that cuts them.

The radar service runs this when a site serves the radar page. It looks at the DCS installs of
this node — the terrains are plain directories under ``Mods/terrains`` — and for every theatre
that has a manifest but no tiles, or a terrain the manifest table does not carry yet, it queues
one bake.

Two properties matter more than speed:

- the bot stays responsive: the bake is a CHILD PROCESS, never work on the event loop;
- a run is resumable: every fetched source lands in ``.cache`` as it arrives and every tile as it
  is cut, so a run cut short by a restart continues from disk instead of starting over.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from services.radar.grid import manifest_path, read_manifest, tile_path, write_manifest
from services.radar.beacons import parse_beacons, parse_towns
from services.radar.manifest import (DEFAULT_LEEWAY, build_manifest, canonical_name,
                                     points_from_towns, same_map)

__all__ = [
    "BakeJob",
    "BakeRunner",
    "REPO",
    "installed_terrains",
    "plan",
    "tiles_built",
]

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parents[2]

#: The bake command, relative to the installation root.
BUILD_SCRIPT = Path("services") / "radar" / "cli" / "build_tiles.py"

#: Where a theatre's tiles are served from: ``<install>/radar/<theatre>/``.
TILES_DIR = "radar"


@dataclass(frozen=True)
class BakeJob:
    """One theatre to bake: the manifest that places it and the file that names its airfields."""

    theatre: str
    beacons: Path
    manifest: dict


def installed_terrains(home: Path) -> dict[str, Path]:
    """Every terrain installed under the DCS install *home*, as canonical name -> ``beacons.lua``.

    A terrain folder whose name the projection table does not know is skipped: its tiles could
    not be placed, and a plan is not the place to guess.
    """
    root = Path(home) / "Mods" / "terrains"
    found: dict[str, Path] = {}
    if not root.is_dir():
        return found
    for folder in sorted(root.iterdir()):
        beacons = folder / "beacons.lua"
        if not folder.is_dir() or not beacons.is_file():
            continue
        try:
            found[canonical_name(folder.name)] = beacons
        except KeyError:
            log.info("Radar bake: terrain %s has no projection constants - skipped.", folder.name)
    return found


def tiles_built(root: Path, manifest: dict) -> bool:
    """True when every tile of the deepest level is on disk.

    A partial bake leaves gaps in the deepest level, so the check walks that level and not one
    file: a sentinel tile would call a half-built theatre built.
    """
    top = max(manifest["levels"])
    side = 2 ** top
    base = Path(root)
    for tx in range(side):
        for ty in range(side):
            if not tile_path(base, manifest, top, tx, ty).is_file():
                return False
    return True


def _positions(theatre: str, beacons: Path) -> tuple[list[dict], str]:
    """The terrain's own positions, and which file they came from."""
    points = parse_beacons(beacons)
    evidence = "beacons.lua"
    if not points:
        # three terrains ship an empty beacons.lua: their towns are the only plain position source
        towns = parse_towns(beacons.parent / "Map" / "towns.lua")
        if towns:
            points = points_from_towns(theatre, towns)
            evidence = "towns.lua"
    if not points:
        raise ValueError("neither airfields nor towns place this terrain; add its projection to "
                         "services/radar/projection.py")
    return points, evidence


def plan(root: Path, home: Path, *, leeway: float = DEFAULT_LEEWAY,
         packs: Any = None, source: str = "natural_earth") -> list[BakeJob]:
    """The theatres of one install that still need tiles, in the order they were installed.

    The manifest is derived from the terrain's own positions on every pass and compared with the one
    stored beside its tiles: no manifest yet, or a fingerprint that no longer matches (a new
    airfield, an enlarged map after a DCS update), means the tiles are stale and are cut again. The
    plan is recomputed from disk on every start, which is what makes an interrupted run continue.
    Nothing generated is ever written into the package.

    *packs* is a published tile source (``services.radar.packs.PackSource``): a theatre it can
    install is never queued, which is what keeps a new installation from spending hours on a map
    somebody already baked.
    """
    jobs: list[BakeJob] = []
    for theatre, beacons in installed_terrains(home).items():
        try:
            points, evidence = _positions(theatre, beacons)
        except ValueError as exc:
            log.warning("Radar bake: %s skipped - %s", theatre, exc)
            continue
        fresh = build_manifest(theatre, points, leeway=leeway, evidence=evidence, source=source)
        stored = read_manifest(root, theatre)
        manifest = fresh
        if same_map(stored, fresh):
            if tiles_built(Path(root), fresh):
                continue
            # half-cut under the stored manifest: keep it, so the remaining tiles line up
            if stored is not None:
                manifest = stored
        else:
            if packs is not None and packs.fetch(
                    theatre, fresh["evidence"]["sha256"], root):
                continue
            if stored is not None:
                log.info("Radar bake: %s changed on disk (%s) - its tiles are rebuilt.",
                         theatre, evidence)
                shutil.rmtree(Path(root) / theatre.lower(), ignore_errors=True)
            try:
                write_manifest(root, fresh)
            except OSError as exc:
                # a packaged install can carry a read-only tree; one theatre that cannot be placed
                # must not stop the others
                log.error("Radar bake: cannot write the manifest for %s (%s): %s",
                          theatre, manifest_path(root, theatre), exc)
                continue
            log.info("Radar bake: manifest written for %s (%s).",
                     theatre, manifest_path(root, theatre))
        if not tiles_built(Path(root), manifest):
            jobs.append(BakeJob(theatre, beacons, manifest))
    return jobs


class BakeRunner:
    """Runs one bake at a time, in a child process, and reports what it did.

    One at a time is deliberate: a bake is one core and a few GB, and two of them on one node
    would compete with the DCS servers the node exists to run.
    """

    def __init__(self, node, root: Path | None = None, *, leeway: float = DEFAULT_LEEWAY,
                 packs: Any = None, source: str = "natural_earth"):
        self.node = node
        self.root = Path(root) if root is not None else Path(node.config_dir).parent / TILES_DIR
        self.leeway = leeway
        #: where the base map comes from: ``natural_earth`` (minutes) or ``osm`` (hours)
        self.source = source
        #: a published tile source, tried before cutting anything (see services.radar.packs)
        self.packs = packs
        #: the running tile-cutting child, so a stop can take it down with the bot
        self._child: subprocess.Popen | None = None

    def lock_path(self) -> Path:
        return self.root / ".bake.lock"

    def _acquire(self) -> bool:
        """Take the one-worker lock; a lock whose owner is gone is taken over."""
        path = self.lock_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            handle = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                owner = int(path.read_text(encoding="utf-8").strip() or 0)
            except (OSError, ValueError):
                owner = 0
            if owner and _alive(owner):
                return False
            path.unlink(missing_ok=True)
            return self._acquire()
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(str(os.getpid()))
        return True

    def _release(self) -> None:
        self.lock_path().unlink(missing_ok=True)

    def installs(self) -> list[Path]:
        """Every DCS installation this node can bake for, the node's own install FIRST.

        The DCS program lives at ``nodes.yaml``'s ``DCS/installation`` — an instance's ``home`` is
        its Saved Games folder, which carries no ``Mods/terrains`` at all. An instance that points
        at its own copy (a portable install) is honoured as a second candidate, and a candidate
        with no terrain is simply skipped.
        """
        seen: set[Path] = set()
        out: list[Path] = []

        def add(candidate: Any) -> None:
            if not candidate:
                return
            try:
                path = Path(str(candidate))
            except (TypeError, ValueError):
                return
            if path in seen:
                return
            seen.add(path)
            out.append(path)

        try:
            add(getattr(self.node, "installation", None))
        except NotImplementedError:  # a node type that has no installation (a remote agent)
            pass
        for instance in (self.node.instances or {}).values():
            try:
                add(getattr(instance, "home", None))
            except NotImplementedError:
                continue
        return out

    def jobs(self) -> list[BakeJob]:
        """Every theatre this node's installations still need tiles for."""
        seen: dict[str, BakeJob] = {}
        for home in self.installs():
            terrains = installed_terrains(home)
            if not terrains:
                log.debug("Radar bake: %s carries no DCS terrain - skipped.", home)
                continue
            log.info("Radar bake: %d terrain(s) installed in %s.", len(terrains), home)
            for job in plan(self.root, home, leeway=self.leeway, packs=self.packs,
                            source=self.source):
                seen.setdefault(job.theatre, job)
        return list(seen.values())

    async def ensure_all(self) -> int:
        """Bake every missing theatre once; returns how many were baked."""
        if not self._acquire():
            log.info("Radar bake: another bake is running - this node waits for the next start.")
            return 0
        try:
            jobs = self.jobs()
            if not jobs:
                log.info("Radar bake: every installed theatre has its tiles.")
                return 0
            log.info("Radar bake: %d theatre(s) to build (%s). This runs in the background; "
                     "the map renders once its tiles exist.",
                     len(jobs), ", ".join(job.theatre for job in jobs))
            done = 0
            for job in jobs:
                if await self._bake(job):
                    done += 1
            return done
        finally:
            self._release()

    async def _bake(self, job: BakeJob) -> bool:
        """Cut one theatre's tiles in a child process; a failure is reported and skipped.

        The child is spawned with ``subprocess.Popen`` and read on a worker thread. On Windows the
        bot runs on a selector event loop (its database and Discord clients need one), and that loop
        answers ``NotImplementedError`` to ``asyncio.create_subprocess_exec`` — an asyncio child is
        simply not available on every node this service runs on. A plain pipe read on a thread is.
        """
        command = [sys.executable, str(REPO / BUILD_SCRIPT), "--theatre", job.theatre,
                   "--airbases", str(job.beacons), "--source", self.source, "--out",
                   str(self.root / job.theatre.lower())]
        log.info("Radar bake: %s starting.", job.theatre)
        try:
            process = subprocess.Popen(command, stdout=subprocess.PIPE,
                                       stderr=subprocess.STDOUT, cwd=str(REPO), bufsize=1,
                                       text=True, encoding="utf-8", errors="replace")
        except OSError as exc:
            log.error("Radar bake: %s could not start: %s", job.theatre, exc)
            return False
        self._child = process
        try:
            assert process.stdout is not None
            while True:
                line = await asyncio.to_thread(process.stdout.readline)
                if not line:
                    break
                line = line.rstrip()
                if line:
                    log.info("Radar bake [%s] %s", job.theatre, line)
            code = await asyncio.to_thread(process.wait)
        except asyncio.CancelledError:
            # the bot is stopping: take the child down with it instead of leaving an orphan that
            # holds the lock and the console. The tiles already cut stay; the next start resumes.
            process.terminate()
            with suppress(Exception):
                await asyncio.to_thread(process.wait, 15)
            raise
        finally:
            self._child = None
        if code == 0:
            log.info("Radar bake: %s finished.", job.theatre)
        else:
            log.error("Radar bake: %s failed with exit code %s; the next start retries the "
                      "theatres still missing tiles.", job.theatre, code)
        return code == 0


def _alive(pid: int) -> bool:
    """Whether a process id is still running (a stale lock must not block a start forever).

    ``os.kill(pid, 0)`` CANNOT be used: on Windows it is not a probe — anything but the two
    console-control signals is passed to ``TerminateProcess``, so the liveness check would kill
    the very process it is inspecting. ``psutil.pid_exists`` only looks.
    """
    if pid <= 0:
        return False
    try:
        import psutil
    except ImportError:  # pragma: no cover - psutil is a hard dependency of the bot
        return pid == os.getpid()
    try:
        return psutil.pid_exists(pid)
    except Exception:  # noqa: BLE001 - an unreadable pid is simply not alive
        return False
