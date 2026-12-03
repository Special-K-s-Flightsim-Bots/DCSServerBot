"""Reading, indexing and trimming Tacview ACMI recordings, and the real-time telemetry client."""

from __future__ import annotations

from core.tacview.acmi import (
    HUMAN_SLOT_RE,
    RawFrame,
    collect_tracks,
    frame_from_lines,
    header_from_lines,
    is_aircraft,
    is_human_slot,
    iter_frames,
    iter_raw_frames,
    open_acmi,
    open_acmi_stream,
    parse_object_line,
    read_header,
    scan,
    serialize_object,
    trim,
    trim_stream,
)
from core.tacview.models import (
    AIRCRAFT_TYPE_MARKERS,
    Frame,
    Header,
    ObjectUpdate,
    Recording,
    Track,
)
from core.tacview.realtime import RealtimeClient, crc64_ecma, tacview_password_hash

__all__ = [
    "AIRCRAFT_TYPE_MARKERS",
    "Frame",
    "HUMAN_SLOT_RE",
    "Header",
    "ObjectUpdate",
    "RawFrame",
    "RealtimeClient",
    "Recording",
    "Track",
    "collect_tracks",
    "crc64_ecma",
    "frame_from_lines",
    "header_from_lines",
    "is_aircraft",
    "is_human_slot",
    "iter_frames",
    "iter_raw_frames",
    "open_acmi",
    "open_acmi_stream",
    "parse_object_line",
    "read_header",
    "scan",
    "serialize_object",
    "tacview_password_hash",
    "trim",
    "trim_stream",
]
