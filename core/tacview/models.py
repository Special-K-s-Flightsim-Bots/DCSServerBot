from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

__all__ = [
    "AIRCRAFT_TYPE_MARKERS",
    "Frame",
    "Header",
    "ObjectUpdate",
    "Recording",
    "Track",
]

#: A Tacview object is an aircraft when its ``Type`` hierarchy carries ``Air`` together with one
#: of these. Everything else (ground, weapons, navaids) is not indexed.
AIRCRAFT_TYPE_MARKERS = ("FixedWing", "Rotorcraft")


@dataclass(slots=True)
class ObjectUpdate:
    """One object line of a time frame: a full or partial property set, or a deletion."""

    id: int
    properties: dict[str, str] = field(default_factory=dict)
    deleted: bool = False


@dataclass(slots=True)
class Frame:
    """A time frame, ``offset`` seconds after the recording's reference time."""

    offset: float
    updates: list[ObjectUpdate] = field(default_factory=list)


@dataclass(slots=True)
class Header:
    """The ACMI preamble: the two ``FileType``/``FileVersion`` lines plus the initial time frame.

    ``properties`` is object 0 merged across every line that declared it; ``objects`` holds object 0
    and every other object declared before the first ``#`` offset line.
    """

    file_type: str
    file_version: str
    reference_time: datetime
    properties: dict[str, str] = field(default_factory=dict)
    objects: list[ObjectUpdate] = field(default_factory=list)


@dataclass(slots=True)
class Track:
    """One aircraft, from its first appearance to its disappearance or the end of the recording."""

    id: int
    types: str
    name: str
    pilot: str
    group: str
    created_offset: float
    deleted_offset: float

    @property
    def duration(self) -> float:
        return self.deleted_offset - self.created_offset


@dataclass(slots=True)
class Recording:
    """Everything one pass over a file yields: the header, the aircraft, and the frame span."""

    header: Header
    tracks: list[Track] = field(default_factory=list)
    first_offset: float = 0.0
    last_offset: float = 0.0

    @property
    def duration(self) -> float:
        return self.last_offset - self.first_offset
