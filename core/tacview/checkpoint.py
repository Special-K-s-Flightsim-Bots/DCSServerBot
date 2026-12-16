"""The checkpoint payload: every live object's accumulated state at one frame offset.

Standard library only — this module belongs to ``core.tacview`` and carries no bot dependency.

The bytes are ``zlib``-compressed JSON whose object data is an EXPLICITLY ordered pair list::

    {"format": 1, "offset": 594.0, "marker": "#594.0",
     "fileType": "text/acmi/tacview", "fileVersion": "2.2",
     "referenceTime": "2026-12-01T19:00:00Z",
     "objects": [[0, [["ReferenceTime", "2026-12-01T19:00:00Z"], ["Title", "..."]]],
                 [1, [["Type", "Air+FixedWing"], ["Name", "FA-18C_hornet"]]]]}

Two orders must survive the round trip, and both are ``dict`` insertion order in CPython:

* the order objects first appeared in the state — an object deleted and later re-declared moves to
  the END of the dict, and that order is what the trimmed preamble writes;
* the order each object's properties first appeared in — a property added later is appended, an
  existing one keeps its place.

A JSON object keyed by property name is ordered in CPython and still loses that order to one
``sort_keys=True``, one ``jsonb`` round trip or one ``dict(sorted(...))``. A pair list cannot.
"""

from __future__ import annotations

import json
import zlib
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Mapping

__all__ = ["FORMAT", "LEVEL", "Seed", "SeedUnusable", "pack", "unpack"]

#: The payload's own version. An unknown value is refused, and the reader then takes a from-zero
#: trim, so a future format never breaks a live install.
FORMAT = 1

#: The compression level: paid once per recording by the index pass, held by the database forever.
LEVEL = 6

#: The wire spelling of a reference time — the same ``…Z`` form the ACMI preamble carries.
_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class SeedUnusable(ValueError):
    """The payload cannot be read as a seed: corrupt bytes, an unknown format, or a broken shape."""


@dataclass(frozen=True, slots=True)
class Seed:
    """The state a clip resumes from, and the file the state belongs to.

    ``state`` maps each live object to its accumulated properties, object 0 first, in the order the
    objects and their properties appeared in the recording. ``offset`` is the frame the state
    belongs to and is therefore the state *before* that frame — the frame the marker names has not
    been applied yet. ``marker`` is that frame's header line as ``bytes``, exactly as it stands in
    the file, so the reader can find it in the decompressed stream.
    """

    state: dict[int, dict[str, str]]
    offset: float
    marker: bytes
    file_type: str
    file_version: str
    reference_time: datetime


def _format_time(value: datetime) -> str:
    return value.strftime(_TIME_FORMAT)


def _parse_time(text: str) -> datetime:
    return datetime.fromisoformat(text[:-1] if text.endswith("Z") else text)


def pack(state: Mapping[int, Mapping[str, str]], offset: float, marker: str | bytes,
         file_type: str, file_version: str, reference_time: datetime) -> bytes:
    """Serialise the state at *offset* into one payload, ``zlib`` level 6.

    The caller must read the live state synchronously: this is the only snapshot taken of it.
    *marker* is the frame's header line as text (``"#594.0"``); unpack hands it back as bytes.
    """
    if isinstance(marker, bytes):
        marker = marker.decode("utf-8")
    if not marker:
        raise ValueError("a checkpoint marker is a frame header line and cannot be empty")
    body = {
        "format": FORMAT,
        "offset": float(offset),
        "marker": marker,
        "fileType": file_type,
        "fileVersion": file_version,
        "referenceTime": _format_time(reference_time),
        "objects": [[object_id, [[key, value] for key, value in properties.items()]]
                    for object_id, properties in state.items()],
    }
    return zlib.compress(json.dumps(body, separators=(",", ":")).encode("utf-8"), LEVEL)


def _pairs(raw: Any) -> dict[str, str]:
    """One object's ``[[key, value], …]`` list as a dict, keeping its order."""
    properties: dict[str, str] = {}
    for key, value in raw:
        properties[str(key)] = str(value)
    return properties


def unpack(blob: bytes) -> Seed:
    """Read one payload back into a :class:`Seed`, raising :class:`SeedUnusable` on any defect."""
    try:
        body = json.loads(zlib.decompress(blob).decode("utf-8"))
    except (zlib.error, UnicodeDecodeError, ValueError) as error:
        raise SeedUnusable(f"the checkpoint payload does not decode: {error}") from None
    if not isinstance(body, dict):
        raise SeedUnusable(f"the checkpoint payload is a {type(body).__name__}, not an object")
    if body.get("format") != FORMAT:
        raise SeedUnusable(f"unknown checkpoint format {body.get('format')!r}, expected {FORMAT}")
    try:
        state = {int(object_id): _pairs(pairs) for object_id, pairs in body["objects"]}
        marker = str(body["marker"]).encode("utf-8")
        offset = float(body["offset"])
        file_type = str(body["fileType"])
        file_version = str(body["fileVersion"])
        reference_time = _parse_time(str(body["referenceTime"]))
    except (KeyError, TypeError, ValueError) as error:
        raise SeedUnusable(f"the checkpoint payload is incomplete: {error}") from None
    if not marker:
        raise SeedUnusable("the checkpoint payload carries an empty marker")
    return Seed(state=state, offset=offset, marker=marker, file_type=file_type,
                file_version=file_version, reference_time=reference_time)
