"""The mission's own facts — its bullseye and its start time — read from the ``.miz`` on disk.

The moving map draws in DCS world metres — the same coordinates Tacview reports and the same ones
the mission file stores — so the bullseye needs no projection: the ``x``/``y`` pair of the mission
is the point the map already knows how to place. Reading the mission file keeps the page honest
while the mission is paused or between restarts, when no Lua answer is available.

DCS writes the mission entry of a ``.miz`` as a Lua table dump, and the dump has two shapes in the
wild: quoted indexing, ``["coalition"] = { ["blue"] = { ["bullseye"] = { ["x"] = 1, ... } } }``,
and plain identifiers, ``coalition = { blue = { bullseye = { x = 1, ... } } }``. Both are the same
table; only the spelling of the key differs, so every key here is matched in either form.
"""

from __future__ import annotations

import functools
import re
import zipfile
from pathlib import Path
from typing import Any

#: The mission entry of a ``.miz``.
_MISSION_ENTRY = "mission"

#: The coalitions that carry a meaningful bullseye; ``neutrals`` is always there and always at 0,0.
_COALITIONS = ("blue", "red")

#: How far back from a bullseye its coalition key may sit: the bullseye opens the coalition table,
#: so its own member key is usually a few hundred characters back and never thousands.
_LOOK_BACK = 4000

#: One bullseye table, in either spelling, with its body captured.
_BULLSEYE = re.compile(r"(?:\[\s*['\"]bullseye['\"]\s*\]|\bbullseye\b)\s*=\s*\{([^}]*)\}")

#: One coalition member key inside the coalition table, in either spelling.
_MEMBER = re.compile(
    r"(?:\[\s*['\"](blue|red|neutrals)['\"]\s*\]|\b(blue|red|neutrals)\b)\s*=\s*\{")


def _key(name: str) -> str:
    """A regex for one table key, quoted (``["blue"]``) or bare (``blue =``)."""
    return r"(?:\[\s*['\"]%s['\"]\s*\]|\b%s\b)\s*=\s*\{" % (name, name)


def _number(block: str, key: str) -> float | None:
    """One numeric field of a bullseye table, in either spelling."""
    match = re.search(r"(?:\[\s*['\"]%s['\"]\s*\]|\b%s\b)\s*=\s*"
                      r"(-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?)" % (key, key), block)
    return float(match.group(1)) if match else None


def read_bullseyes(miz: Any) -> dict[str, dict[str, float]]:
    """``{"blue": {"x": .., "z": ..}, "red": {...}}`` from a mission file; ``{}`` when it has none.

    A mission may define one coalition's bullseye and not the other's, so each coalition is read on
    its own and a missing one is simply absent. Anything unreadable is ``{}`` as well: a page with
    no bullseyes is a page without that layer, never an error page.
    """
    if not miz:
        return {}
    try:
        with zipfile.ZipFile(str(miz)) as archive:
            raw = archive.read(_MISSION_ENTRY).decode("utf-8", "replace")
    except (OSError, KeyError, zipfile.BadZipFile, RuntimeError):
        return {}

    # Every bullseye table in the mission, and the coalition it belongs to: the member key nearest
    # BEFORE it, quoted or bare. Searching back from the bullseye rather than forward from a
    # "coalition" table is what makes this hold for both dump shapes — the same mission can carry a
    # top-level ``coalitions = { blue = { 21, 11, ... } }`` of country ids that is not this table,
    # and reading forward from it finds a country list where the bullseye should be.
    found: dict[str, dict[str, float]] = {}
    for block in _BULLSEYE.finditer(raw):
        head = None
        for member in _MEMBER.finditer(raw, max(0, block.start() - _LOOK_BACK), block.start()):
            head = member
        if head is None:
            continue
        coalition = head.group(1) or head.group(2)
        if coalition not in _COALITIONS:
            continue
        x, y = _number(block.group(1), "x"), _number(block.group(1), "y")
        if x is None or y is None:
            continue
        if x == 0 and y == 0:  # the unset default, which is not a bullseye
            continue
        found[coalition] = {"x": x, "z": y}
    return found


def read_start_time(miz: Any) -> int:
    """The mission's ``start_time`` — seconds of the day it was built to start at — or ``0``.

    The bot learns a running mission's start time from the mission's status update; a mission it
    did not start itself can reach the page with that field still unset, and a clock counting from
    midnight is then wrong by the mission's whole start offset. The file always knows.
    """
    if not miz:
        return 0
    try:
        with zipfile.ZipFile(str(miz)) as archive:
            raw = archive.read(_MISSION_ENTRY).decode("utf-8", "replace")
    except (OSError, KeyError, zipfile.BadZipFile, RuntimeError):
        return 0
    # the mission's OWN start time is a top-level key of the mission table, written flush left;
    # triggers and actions carry their own "start_time" far deeper, and the first match in the file
    # is one of those (always 0), not the mission's
    found = re.findall(r"\n\s{0,4}(?:\[\s*['\"]start_time['\"]\s*\]|\bstart_time\b)\s*=\s*(-?\d+)",
                       raw)
    return int(found[-1]) if found else 0


@functools.lru_cache(maxsize=8)
def _start_cached(path: str, stamp: float) -> int:
    return read_start_time(path)


def start_time_of(miz: Any) -> int:
    """The start time of *miz*, remembered per file content like the bullseyes."""
    if not miz:
        return 0
    try:
        stat = Path(str(miz)).stat()
    except OSError:
        return 0
    return _start_cached(str(miz), float(stat.st_mtime_ns))


@functools.lru_cache(maxsize=8)
def _cached(path: str, stamp: float) -> dict[str, dict[str, float]]:
    return read_bullseyes(path)


def bullseyes_of(miz: Any) -> dict[str, dict[str, float]]:
    """The bullseyes of *miz*, remembered per file content so a page render never re-reads it.

    The cache key carries the file's modification time: a mission edited or replaced under the same
    path is read again, and a stale bullseye is never drawn for it.
    """
    if not miz:
        return {}
    try:
        stat = Path(str(miz)).stat()
    except OSError:
        return {}
    return _cached(str(miz), float(stat.st_mtime_ns))
