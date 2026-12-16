"""Reading, indexing and trimming ACMI files.

The format is Tacview's text ACMI 2.x: a two-line preamble, an initial time frame made of object
lines, then ``#<offset>`` frame headers followed by the object lines that changed at that offset.

Lines are parsed to the property level; frames keep their logical lines so a trim can copy them
verbatim instead of re-serialising every value in the file.
"""

from __future__ import annotations

import codecs
import gzip
import io
import os
import re
import struct
import zipfile
import zlib
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, TextIO

from core.tacview.checkpoint import Seed
from core.tacview.models import AIRCRAFT_TYPE_MARKERS, Frame, Header, ObjectUpdate, Recording, Track

__all__ = [
    "HUMAN_SLOT_RE",
    "RawFrame",
    "closed_archive",
    "collect_tracks",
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
    "trim",
    "trim_stream",
    "zip_closed",
]

#: A DCS slot named ``<group>#nnn-nn`` is not flown by a player when its group starts the same way.
HUMAN_SLOT_RE = re.compile(r"(.+)#\d+-\d+")

_ZIP_MAGIC = b"PK\x03\x04"
_GZIP_MAGIC = b"\x1f\x8b"

#: The end-of-central-directory record that closes a zip archive, and its fixed size when the
#: archive carries no comment. DCS writes no archive comment, so a finished recording ends with it.
_ZIP_EOCD = b"PK\x05\x06"
_ZIP_EOCD_SIZE = 22

#: The central-directory entry a zip's end-of-central-directory record points at: its signature, and
#: how much of the entry the verdict reads (its fixed prefix — the name and extra field follow it).
_ZIP_CD = b"PK\x01\x02"
_ZIP_CD_ENTRY_SIZE = 46

#: The fixed-size fields the verdict reads out of the two records: the entry count and the comment
#: length of the end-of-central-directory record, its directory size and offset, and an entry's
#: local-header offset.
_EOCD_COUNT = slice(10, 12)
_EOCD_SIZE = slice(12, 16)
_EOCD_OFFSET = slice(16, 20)
_EOCD_COMMENT = slice(20, 22)
_CD_LOCAL_OFFSET = slice(42, 46)


def _u16(raw: bytes, where: slice) -> int:
    return struct.unpack("<H", raw[where])[0]


def _u32(raw: bytes, where: slice) -> int:
    return struct.unpack("<I", raw[where])[0]


def closed_archive(head: bytes, eocd: bytes, entry: bytes | None, total: int) -> bool:
    """Whether a zip archive is FINISHED: one member that starts at byte 0, and its directory last.

    A file that ends with a valid end-of-central-directory record is not proof that it is closed: an
    export DCS is still writing is a sequence of complete archives appended to one another, so the
    file ends with the record of the last chunk while the bytes before it belong to earlier ones.
    Both a finished archive and such a stream carry the record; only a member at byte 0 whose
    directory sits exactly where the record says tells them apart.

    ``head`` is the file's first bytes, ``eocd`` its final :data:`_ZIP_EOCD_SIZE` bytes, ``entry``
    the central-directory entry the record points at (``None`` when it could not be read) and
    ``total`` the file's size. Every one of these must hold:

    * ``head`` opens with the member signature — a member starts at byte 0;
    * the record is whole, opens with its own signature and carries no comment;
    * it names exactly one entry, which is what DCS writes;
    * ``entry`` holds the record's 46-byte prefix, opens with the entry signature, and the member's
      local header is at offset 0;
    * the directory offset, the directory size and the record itself add up to the file's size.

    Anything else — appended chunks, no record, several members, a short or unreadable file — is not
    a closed archive.
    """
    if not isinstance(total, int) or total < _ZIP_EOCD_SIZE:
        return False
    if not bytes(head or b"")[:len(_ZIP_MAGIC)] == _ZIP_MAGIC:
        return False
    record = bytes(eocd or b"")
    if len(record) != _ZIP_EOCD_SIZE or not record.startswith(_ZIP_EOCD):
        return False
    if record[_EOCD_COMMENT] != b"\x00\x00" or _u16(record, _EOCD_COUNT) != 1:
        return False
    directory = bytes(entry or b"")
    if len(directory) != _ZIP_CD_ENTRY_SIZE or not directory.startswith(_ZIP_CD):
        return False
    if _u32(directory, _CD_LOCAL_OFFSET) != 0:
        return False
    return _u32(record, _EOCD_OFFSET) + _u32(record, _EOCD_SIZE) + _ZIP_EOCD_SIZE == total


def _zip_slices(file: Any, total: int) -> tuple[bytes, bytes, bytes | None]:
    """The three slices :func:`closed_archive` reads: the head, the record and its directory entry."""
    file.seek(0)
    head = file.read(len(_ZIP_MAGIC))
    if not head.startswith(_ZIP_MAGIC):
        return head, b"", None
    file.seek(total - _ZIP_EOCD_SIZE)
    eocd = file.read(_ZIP_EOCD_SIZE)
    if len(eocd) != _ZIP_EOCD_SIZE or not eocd.startswith(_ZIP_EOCD):
        return head, eocd, None
    file.seek(_u32(eocd, _EOCD_OFFSET))
    return head, eocd, file.read(_ZIP_CD_ENTRY_SIZE)


def zip_closed(path: str | Path) -> bool:
    """Whether the zip archive at *path* is finished — see :func:`closed_archive`.

    A zip archive writes its directory last, so a file still being written has every member on disk
    and no directory; such a file is open. Three small reads answer it — the head, the final record
    and the directory entry that record points at — never the whole file, so a 200 MB export costs
    nothing. The file is read as BYTES: a recording is never opened as text. A file that cannot be
    read, or is shorter than the record, is not closed.
    """
    try:
        with open(path, "rb") as file:
            file.seek(0, os.SEEK_END)
            total = file.tell()
            if total < _ZIP_EOCD_SIZE:
                return False
            head, eocd, entry = _zip_slices(file, total)
    except OSError:
        return False
    return closed_archive(head, eocd, entry, total)


@dataclass(slots=True)
class RawFrame:
    """A time frame as it stands in the file: an offset, its header line, and its object lines.

    ``header`` is the frame header line exactly as the file carries it (``"#594.0"``), so a
    checkpoint can name the frame the reader has to resume at instead of re-formatting the offset.
    """

    offset: float
    lines: list[str] = field(default_factory=list)
    header: str = ""


# --------------------------------------------------------------------------- #
# Stream access

#: Every field of a zip local file header after its four-byte signature: version, flags, method,
#: mtime, mdate, crc, compressed size, uncompressed size, name length, extra length.
_ZIP_LOCAL = struct.Struct("<HHHHHIIIHH")


def _local_member(raw: Any) -> tuple[int, int, int | None] | None:
    """``(method, data offset, end offset)`` of the first ACMI member, walking the LOCAL headers.

    A zip archive keeps its directory at the END of the file, so an export that is still being written
    (or one that was interrupted) has no directory yet while its recorded frames are already on disk —
    ``zipfile`` refuses it with "File is not a zip file". The local header in front of every member
    carries the same name and method, so the member can be found without the directory.
    """
    raw.seek(0)
    while True:
        if raw.read(4) != _ZIP_MAGIC:
            return None
        header = raw.read(_ZIP_LOCAL.size)
        if len(header) < _ZIP_LOCAL.size:
            return None
        _version, flags, method, _time, _date, _crc, csize, _usize, namelen, extralen = \
            _ZIP_LOCAL.unpack(header)
        name = raw.read(namelen)
        raw.read(extralen)
        offset = raw.tell()
        if name.lower().endswith((b".acmi", b".txt")):
            # a data descriptor (flag 0x8) leaves the size zero: read to the end of the stream
            return method, offset, offset + csize if csize else None
        if not csize:
            return None     # unknown length on a member we do not want: nothing to skip by
        raw.seek(offset + csize)


class _LocalMemberStream(io.RawIOBase):
    """The bytes of a zip member read from its local header alone — no directory, no CRC check.

    Stored members are copied, deflated ones are inflated with a raw inflater; a stream that ends
    before the archive does simply ends, which is what an interrupted export leaves behind. The caller
    parses whatever arrived, so the frames recorded before the interruption still reach the index.
    """

    def __init__(self, raw: Any, method: int, offset: int, end: int | None,
                 chunk_size: int = 1 << 16) -> None:
        super().__init__()
        self._raw = raw
        self._end = end
        self._chunk_size = chunk_size
        self._pending = b""
        self._finished = False
        self._inflater = zlib.decompressobj(-zlib.MAX_WBITS) if method == 8 else None
        if method not in (0, 8):
            raise ValueError(f"unsupported zip compression method {method}")
        raw.seek(offset)

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while not self._pending and not self._finished:
            size = self._chunk_size
            if self._end is not None:
                left = self._end - self._raw.tell()
                if left <= 0:
                    self._finished = True
                    break
                size = min(size, left)
            data = self._raw.read(size)
            if not data:
                self._finished = True
                if self._inflater is not None:
                    try:
                        self._pending = self._inflater.flush()
                    except zlib.error:
                        self._pending = b""
                break
            if self._inflater is None:
                self._pending = data
                break
            try:
                self._pending = self._inflater.decompress(data)
            except zlib.error:
                self._finished = True
                break
            if self._inflater.eof:
                self._finished = True
        view = memoryview(buffer)
        count = min(len(view), len(self._pending))
        view[:count] = self._pending[:count]
        self._pending = self._pending[count:]
        return count


def _open_zip(raw: Any, path: Path) -> Any:
    """The member stream of a zip archive, through its directory or, if that is missing, its headers."""
    try:
        archive = zipfile.ZipFile(raw)
    except zipfile.BadZipFile:
        member = _local_member(raw)
        if member is None:
            raise ValueError(f"{path}: the zip archive is damaged: no complete member header") from None
        return _LocalMemberStream(raw, *member)
    member = next((name for name in archive.namelist()
                   if name.lower().endswith((".acmi", ".txt"))), None)
    if member is None:
        archive.close()
        raise ValueError(f"{path}: the zip archive holds no .acmi member")
    return archive, member


@contextmanager
def open_acmi(path: str | Path) -> Iterator[TextIO]:
    """Open a plain, gzip- or zip-wrapped ``.acmi`` as a UTF-8 text stream.

    A ``.zip.acmi`` is a zip archive holding the text file; the first member whose name ends in
    ``.acmi`` or ``.txt`` is read. A byte-order mark is stripped.
    """
    p = Path(path)
    raw = open(p, "rb")
    extras: list[Any] = []
    try:
        magic = raw.read(4)
        raw.seek(0)
        if magic.startswith(_ZIP_MAGIC):
            opened = _open_zip(raw, p)
            if isinstance(opened, tuple):
                archive, member = opened
                extras.append(archive)
                body = archive.open(member)
            else:
                body = opened
        elif magic.startswith(_GZIP_MAGIC):
            body = gzip.GzipFile(fileobj=raw)
        else:
            body = raw
        extras.insert(0, body)
        stream = io.TextIOWrapper(body, encoding="utf-8-sig", errors="replace")
        extras.insert(0, stream)
        yield stream
    finally:
        for item in extras:
            try:
                item.close()
            except (AttributeError, ValueError):
                pass
        raw.close()


class _ChunkBytes:
    """Forward-only byte reader over an iterable of chunks.

    A chunk may be bytes or text and any length: windows from a node are exactly 1 MiB except the
    last, so a member header or a multi-byte character can straddle a boundary. Nothing is held
    beyond the bytes the caller has not consumed yet.
    """

    __slots__ = ("_chunks", "_buffer", "_position", "_done")

    def __init__(self, chunks: Iterable[Any]) -> None:
        self._chunks = iter(chunks)
        self._buffer = bytearray()
        self._position = 0
        self._done = False

    def _fill(self, size: int) -> None:
        while len(self._buffer) - self._position < size and not self._done:
            try:
                chunk = next(self._chunks)
            except StopIteration:
                self._done = True
                break
            if isinstance(chunk, str):
                chunk = chunk.encode("utf-8")
            if chunk:
                # a long-lived reader must not keep its consumed prefix alive
                if self._position >= 1 << 20:
                    del self._buffer[:self._position]
                    self._position = 0
                self._buffer += bytes(chunk)

    def peek(self, size: int) -> bytes:
        """The next *size* bytes without consuming them (fewer at the end of the stream)."""
        self._fill(size)
        return bytes(self._buffer[self._position:self._position + size])

    def read(self, size: int) -> bytes:
        """Up to *size* bytes, fewer only when the stream ends."""
        self._fill(size)
        end = min(self._position + size, len(self._buffer))
        out = bytes(self._buffer[self._position:end])
        self._position = end
        return out

    def skip(self, size: int) -> None:
        """Discard *size* bytes in bounded steps, never holding them all."""
        while size > 0:
            step = min(size, 1 << 16)
            got = self.read(step)
            if not got:
                return
            size -= len(got)

    def drain(self, size: int = 1 << 16) -> Iterator[bytes]:
        """Yield the rest of the stream, one bounded piece at a time."""
        while True:
            self._fill(size)
            if len(self._buffer) <= self._position:
                return
            out = self.read(len(self._buffer) - self._position)
            yield out


def _inflated_chunks(source: _ChunkBytes, inflater: Any, limit: int | None = None
                     ) -> Iterator[bytes]:
    """Inflate a compressed byte stream, stopping at *limit* compressed bytes or at its end."""
    consumed = 0
    while True:
        size = 1 << 16
        if limit is not None:
            left = limit - consumed
            if left <= 0:
                return
            size = min(size, left)
        data = source.read(size)
        if not data:
            try:
                tail = inflater.flush()
            except zlib.error:
                tail = b""
            if tail:
                yield tail
            return
        consumed += len(data)
        try:
            out = inflater.decompress(data)
        except zlib.error as exc:
            raise ValueError(f"the wrapped ACMI is damaged: {exc}") from None
        if out:
            yield out
        if inflater.eof:
            return


def _stored_chunks(source: _ChunkBytes, limit: int | None = None) -> Iterator[bytes]:
    """Yield a stored (uncompressed) member's bytes, in bounded pieces."""
    consumed = 0
    while True:
        size = 1 << 16
        if limit is not None:
            left = limit - consumed
            if left <= 0:
                return
            size = min(size, left)
        data = source.read(size)
        if not data:
            return
        consumed += len(data)
        yield data


def _zip_member_chunks(source: _ChunkBytes) -> Iterator[bytes]:
    """The first ``.acmi``/``.txt`` member of a zip stream, read through its LOCAL headers."""
    while True:
        if source.read(4) != _ZIP_MAGIC:
            raise ValueError("not an ACMI stream: no complete zip member header")
        header = source.read(_ZIP_LOCAL.size)
        if len(header) < _ZIP_LOCAL.size:
            raise ValueError("the zip archive is damaged: no complete member header")
        (_version, _flags, method, _time, _date, _crc, csize, _usize, namelen,
         extralen) = _ZIP_LOCAL.unpack(header)
        name = source.read(namelen)
        source.skip(extralen)
        if name.lower().endswith((b".acmi", b".txt")):
            break
        if not csize:
            raise ValueError(f"the zip archive's first member {name!r} is not an ACMI and its "
                             "size is unknown")
        source.skip(csize)
    # a member written with a data descriptor carries no size: read it to the end of the stream
    if method == 8:
        yield from _inflated_chunks(source, zlib.decompressobj(-zlib.MAX_WBITS), csize or None)
    elif method == 0:
        yield from _stored_chunks(source, csize or None)
    else:
        raise ValueError(f"unsupported zip compression method {method}")


def open_acmi_stream(chunks: Iterable[Any]) -> Iterator[bytes]:
    """Yield the ACMI text of a plain, gzip- or zip-wrapped chunk stream.

    DCS writes a ``.zip.acmi`` (a zip holding the text member) when compression is on and a plain
    ``.txt.acmi`` while a flight runs, and both reach the trim the same way: a caller that holds
    bounded windows of the file (the site's node reads) pushes them here. A zip whose directory is
    missing — an export still being written — is read from its member's local header, exactly as
    :func:`open_acmi` reads it from a path.
    """
    source = _ChunkBytes(chunks)
    head = source.peek(4)
    if head.startswith(_ZIP_MAGIC):
        yield from _zip_member_chunks(source)
    elif head.startswith(_GZIP_MAGIC):
        yield from _inflated_chunks(source, zlib.decompressobj(16 + zlib.MAX_WBITS))
    else:
        yield from source.drain()


class _Lines:
    """Forward-only line reader with one line of lookahead.

    ``stream`` is anything with a ``readline()``: a decoded file stream or a chunk feed.
    """

    __slots__ = ("_stream", "_buffer", "unterminated")

    def __init__(self, stream: Any):
        self._stream = stream
        self._buffer: str | None = None
        #: Whether the line last returned by :meth:`next` had no line terminator — the end of a file
        #: whose writer stopped mid-line, which is what an export still in progress looks like.
        self.unterminated = False

    def peek(self) -> str:
        if self._buffer is None:
            self._buffer = self._stream.readline()
        line = self._buffer
        return "" if line is None else line

    def next(self) -> str:
        line = self.peek()
        self._buffer = None
        self.unterminated = bool(line) and not line.endswith(("\n", "\r"))
        return line

    def at_end(self) -> bool:
        return self.peek() == ""


def _text(line: str) -> str:
    return line.rstrip("\r\n")


# --------------------------------------------------------------------------- #
# Parsing


def _split_tokens(value: str) -> list[str]:
    """Split on unescaped commas, dropping the escaping backslash."""
    tokens: list[str] = []
    buffer: list[str] = []
    escaped = False
    for char in value:
        if escaped:
            buffer.append(char)
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == ",":
            tokens.append("".join(buffer))
            buffer = []
        else:
            buffer.append(char)
    if escaped:
        raise ValueError(f"invalid escape at the end of {value!r}")
    tokens.append("".join(buffer))
    return tokens


def parse_object_line(line: str) -> ObjectUpdate:
    """Parse one object line: ``<hex id>,Key=Value,…`` or ``-<hex id>`` for a deletion."""
    text = line.strip()
    deleted = text.startswith("-")
    if deleted:
        text = text[1:]
    head, _, rest = text.partition(",")
    object_id = int(head.strip(), 16)
    properties: dict[str, str] = {}
    # the escape walk is only needed when a value actually carries an escaped comma
    tokens = _split_tokens(rest) if "\\" in rest else rest.split(",") if rest else ()
    for token in tokens:
        if not token:
            continue
        key, separator, value = token.partition("=")
        if not separator:
            raise ValueError(f"failed to parse property {token!r} in {line!r}")
        properties[key] = value
    return ObjectUpdate(id=object_id, properties=properties, deleted=deleted)


def _join_continuations(raw_lines: Iterator[str]) -> Iterator[str]:
    """Join a line ending in a backslash with the line after it, keeping a newline in the value."""
    pending: str | None = None
    for line in raw_lines:
        text = f"{pending}\n{line}" if pending is not None else line
        pending = None
        if text.endswith("\\"):
            pending = text[:-1]
            continue
        yield text
    if pending is not None:
        yield pending


def _parse_time(value: str) -> datetime:
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1]
    return datetime.fromisoformat(text)


def _format_time(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _merge(updates: Iterator[ObjectUpdate]) -> list[ObjectUpdate]:
    """Collapse repeated ids into one update, in the order each id first appeared."""
    merged: dict[int, ObjectUpdate] = {}
    for update in updates:
        existing = merged.get(update.id)
        if existing is None:
            merged[update.id] = ObjectUpdate(update.id, dict(update.properties), update.deleted)
        else:
            existing.properties.update(update.properties)
            existing.deleted = update.deleted
    return list(merged.values())


def header_from_lines(preamble: list[str]) -> Header:
    """Build a header from the preamble: the two ``FileType``/``FileVersion`` lines and then the
    initial time frame's object lines."""
    file_type = file_version = None
    initial: list[str] = []
    for raw_line in preamble:
        text = raw_line.lstrip("\ufeff")
        if not text.strip() or text.startswith("//"):
            continue
        if text.startswith("FileType=") and file_type is None:
            file_type = text.split("=", 1)[1].strip()
        elif text.startswith("FileVersion=") and file_version is None:
            file_version = text.split("=", 1)[1].strip()
        else:
            initial.append(text)
    if file_type is None or file_version is None:
        raise ValueError("not an ACMI stream: no FileType/FileVersion header")
    objects = _merge(parse_object_line(line) for line in _join_continuations(iter(initial))
                     if line.strip() and not line.startswith("//"))
    properties: dict[str, str] = {}
    for update in objects:
        if update.id == 0 and not update.deleted:
            properties = dict(update.properties)
    if "ReferenceTime" not in properties:
        raise ValueError("ACMI header has no ReferenceTime")
    return Header(file_type=file_type, file_version=file_version,
                  reference_time=_parse_time(properties["ReferenceTime"]),
                  properties=properties, objects=objects)


def read_header(source: "_Lines | TextIO") -> Header:
    """Read the preamble and the initial time frame, leaving the reader at the first ``#`` line.

    ``source`` is an ``open_acmi`` stream or the internal line reader that wraps one.
    """
    lines = source if isinstance(source, _Lines) else _Lines(source)
    preamble: list[str] = []
    while not lines.at_end():
        text = _text(lines.peek())
        if text.startswith("#"):
            break
        preamble.append(text)
        lines.next()
    return header_from_lines(preamble)


def _complete_prefix(line: str) -> str | None:
    """The line without its final, unfinished property, or ``None`` when no property survives.

    A writer that has not finished flushing stops anywhere: ``4d02,T=…,AG`` carries every property
    before the cut and half of one after it. Everything before the cut is real data, so the line is
    usable up to it — and a line holding nothing but the object id carries nothing worth keeping.
    """
    tokens = line.split(",")
    while len(tokens) > 1 and "=" not in tokens[-1]:
        tokens.pop()
    if len(tokens) == 1:
        # a deletion line is just ``-<id>``: complete without a property, and worth keeping
        return line if tokens[0].startswith("-") else None
    if not any("=" in token for token in tokens[1:]):
        return None
    return ",".join(tokens)


def _iter_raw(lines: _Lines) -> Iterator[RawFrame]:
    while not lines.at_end():
        text = _text(lines.next())
        if not text.strip() or text.startswith("//"):
            continue
        if not text.startswith("#"):
            raise ValueError(f"expected a time frame offset, found {text!r}")
        if lines.unterminated and not text[1:].strip():
            break       # the writer stopped inside a frame marker: nothing follows it
        offset = float(text[1:].strip())
        body: list[str] = []
        while not lines.at_end():
            following = _text(lines.peek())
            if following.startswith("#"):
                break
            line = _text(lines.next())
            if lines.unterminated:
                # the file ends inside this line: keep the properties that arrived whole
                line = _complete_prefix(line) or ""
            if not line.strip() or line.startswith("//"):
                continue
            body.append(line)
        yield RawFrame(offset=offset, lines=list(_join_continuations(iter(body))), header=text)


def iter_raw_frames(path: str | Path) -> Iterator[RawFrame]:
    """Yield every time frame of a file with its object lines unparsed."""
    with open_acmi(path) as stream:
        lines = _Lines(stream)
        read_header(lines)
        yield from _iter_raw(lines)


def _frame(raw: RawFrame) -> Frame:
    return frame_from_lines(raw.offset, raw.lines)


def frame_from_lines(offset: float, lines: list[str]) -> Frame:
    """Parse one time frame's object lines, collapsing repeated ids into a single update."""
    return Frame(offset=offset, updates=_merge(parse_object_line(line) for line in lines))


def iter_frames(path: str | Path) -> Iterator[Frame]:
    """Yield every time frame of a file as parsed property updates."""
    for raw in iter_raw_frames(path):
        yield _frame(raw)


# --------------------------------------------------------------------------- #
# Aircraft selection


def is_aircraft(types: str) -> bool:
    return "Air" in types and any(marker in types for marker in AIRCRAFT_TYPE_MARKERS)


def is_human_slot(pilot: str, group: str) -> bool:
    """False for a slot DCS names ``<group>#nnn-nn``, which nobody is flying."""
    match = HUMAN_SLOT_RE.search(pilot)
    if match is None:
        return True
    return not group.startswith(match.group(1))


def _scan(lines: _Lines, header: Header, *, on_checkpoint: Callable[[float, str, Any], None] | None = None,
          every: float = 300.0) -> Recording:
    """One pass over the lines: the header's objects, then every frame's updates.

    ``on_checkpoint`` is called at each interval boundary with ``(offset, header_line, state)`` —
    the state this pass already accumulates, as it stands *before* the frame at that offset. The
    state is the live dict, so the callback must take its snapshot synchronously. ``every <= 0``
    or no callback leaves the pass exactly as it was.
    """
    state: dict[int, dict[str, str]] = {
        update.id: dict(update.properties) for update in header.objects if not update.deleted}
    alive: dict[int, Track] = {}
    tracks: list[Track] = []
    last = 0.0
    boundary = every

    def observe(update: ObjectUpdate, offset: float) -> None:
        if update.deleted:
            state.pop(update.id, None)
            track = alive.pop(update.id, None)
            if track is not None:
                track.deleted_offset = offset
                tracks.append(track)
            return
        properties = state.setdefault(update.id, {})
        properties.update(update.properties)
        if update.id == 0 or update.id in alive:
            return
        types = properties.get("Type", "")
        pilot = properties.get("Pilot")
        group = properties.get("Group")
        if not is_aircraft(types) or pilot is None or group is None:
            return
        if not is_human_slot(pilot, group):
            return
        alive[update.id] = Track(id=update.id, types=types, name=properties.get("Name", ""),
                                 pilot=pilot, group=group, created_offset=offset,
                                 deleted_offset=0.0)

    # objects declared in the initial time frame are at offset 0, so a trimmed file — which
    # declares the aircraft alive at its window start there — indexes the same way
    for update in header.objects:
        observe(update, 0.0)
    for raw in _iter_raw(lines):
        if on_checkpoint is not None and every > 0 and raw.offset >= boundary:
            on_checkpoint(raw.offset, raw.header, state)
            while boundary <= raw.offset:
                boundary += every
        last = max(last, raw.offset)
        for update in _frame(raw).updates:
            observe(update, raw.offset)
    for track in alive.values():
        track.deleted_offset = last
    tracks.extend(alive.values())
    tracks.sort(key=lambda track: (track.created_offset, track.id))
    return Recording(header=header, tracks=tracks, first_offset=0.0, last_offset=last)


def scan(path: str | Path) -> Recording:
    """One pass over a file: the header, every aircraft track, and the frame span."""
    with open_acmi(path) as stream:
        lines = _Lines(stream)
        header = read_header(lines)
        return _scan(lines, header)


def collect_tracks(path: str | Path) -> list[Track]:
    return scan(path).tracks


# --------------------------------------------------------------------------- #
# Trimming


def _escape(value: str) -> str:
    return value.replace("\n", "\\\n").replace(",", "\\,")


def serialize_object(object_id: int, properties: dict[str, str]) -> str:
    parts = [f"{object_id:x}"]
    for key, value in properties.items():
        parts.append(f"{key}={_escape(value)}")
    return ",".join(parts)


def _apply(raw: RawFrame, state: dict[int, dict[str, str]]) -> None:
    for update in _frame(raw).updates:
        if update.deleted:
            state.pop(update.id, None)
        else:
            state.setdefault(update.id, {}).update(update.properties)


def _write_frame(out: Any, raw: RawFrame, start: float) -> None:
    offset = raw.offset - start
    if offset != 0:
        out.write(f"#{offset:f}\n")
    for line in raw.lines:
        # the lines are already object syntax; only a newline inside a continued value is re-escaped
        out.write(line.replace("\n", "\\\n") + "\n")


def _trim_start(lines: _Lines, start: float, source: Any) -> tuple[Header, dict[int, dict[str, str]],
                                                                  RawFrame]:
    """Read the preamble and every frame before *start*: the state objects have at the window.

    Leaves *lines* on the first frame at or past *start* and returns that frame beside the header
    and the merged object state. A window that starts past the last frame is refused.
    """
    header = read_header(lines)
    state: dict[int, dict[str, str]] = {
        update.id: dict(update.properties) for update in header.objects if not update.deleted}
    first_raw: RawFrame | None = None
    for raw in _iter_raw(lines):
        if raw.offset >= start:
            first_raw = raw
            break
        _apply(raw, state)
    if first_raw is None:
        raise ValueError(f"trim start {start} is past the last frame of {source}")
    return header, state, first_raw


def _read_chunks(handle: Any, size: int = 1 << 20) -> Iterator[bytes]:
    """A file's bytes in bounded windows, the shape :func:`open_acmi_stream` consumes."""
    while True:
        piece = handle.read(size)
        if not piece:
            return
        yield piece


def _opens_a_line(buffer: bytes, index: int, complete: bool) -> bool:
    """Whether a marker at *index* opens a line of the decompressed text.

    Two guards separate a frame header from the same text inside a continued value: the byte before
    it ends a line, and that line terminator is not escaped — ``_escape`` writes a value's newline as
    a backslash followed by a newline, so a value can carry the text of a frame header. A line ends
    with ``\\n`` or ``\\r\\n``. *complete* says whether *buffer* still starts at the stream's first
    byte; only then does a missing byte before it mean "nothing precedes it".
    """
    if index == 0:
        return complete
    if buffer[index - 1:index] != b"\n":
        return False
    before = index - 2
    if before < 0:
        return complete
    if buffer[before:before + 1] == b"\r":
        before -= 1
        if before < 0:
            return complete
    return buffer[before:before + 1] != b"\\"


def _skip_to_marker(chunks: Iterable[Any], marker: bytes) -> Iterator[bytes]:
    """Yield the text from *marker* on, refusing when it is absent or opens no line.

    The skip runs on the DECOMPRESSED stream, never on the stored bytes: a ``.zip.acmi`` member is
    one deflate stream, so the inflater always starts at its first byte and the only thing a
    checkpoint saves is the parse. ``keep`` is three bytes of context, which is what the guards read.
    What leaves here is the stream from the marker to its END, never the retained window alone: a
    recording is far longer than one window, and a caller handed only the window would find none of
    the clip's own frames in it.
    """
    keep = len(marker) + 2
    buffer = b""
    complete = True
    for chunk in chunks:
        buffer += bytes(chunk)
        index = buffer.find(marker)
        while index >= 0:
            if _opens_a_line(buffer, index, complete):
                yield buffer[index:]
                yield from chunks        # the rest of the stream, from the marker's window on
                return
            index = buffer.find(marker, index + 1)
        if len(buffer) > keep:
            buffer = buffer[-keep:]
            complete = False
    raise ValueError(f"the checkpoint's frame marker {marker!r} does not open a line of the stream")


def _trim_seeded(chunks: Iterable[Any], seed: Seed, start: float,
                 source: Any) -> tuple[Header, dict[int, dict[str, str]], RawFrame, _Lines]:
    """Header, state, first frame and the rest of the lines of a seeded trim.

    The seed's state is the state *before* its marker frame, so replaying from the marker until
    *start* reconstructs exactly what :func:`_trim_start` accumulates over the whole prefix. Every
    failure that can be decided — marker absent, stream ended before *start* — resolves here, so a
    caller has written nothing when it raises.
    """
    text = _skip_to_marker(open_acmi_stream(chunks), seed.marker)
    lines = _Lines(_ChunkReader(text))
    state = {object_id: dict(properties) for object_id, properties in seed.state.items()}
    first_raw: RawFrame | None = None
    for raw in _iter_raw(lines):
        if raw.offset >= start:
            first_raw = raw
            break
        _apply(raw, state)
    if first_raw is None:
        raise ValueError(f"trim start {start} is past the last frame of {source}")
    header = Header(file_type=seed.file_type, file_version=seed.file_version,
                    reference_time=seed.reference_time,
                    properties=dict(state.get(0, {})))
    return header, state, first_raw, lines


def _trim_emit(header: Header, state: dict[int, dict[str, str]], first_raw: RawFrame,
               frames: Iterable[RawFrame], out: Any, start: float,
               end: float | None) -> None:
    """Write the trimmed document: the new preamble, the state at the window, then its frames.

    *frames* is the rest of the source after *first_raw*, still forward-only; *out* carries a
    ``write`` method (a file or any callback with the same shape).
    """
    reference_time = header.reference_time + timedelta(seconds=int(start))
    globals_ = dict(state.get(0, header.properties))
    globals_["ReferenceTime"] = _format_time(reference_time)
    out.write("\ufeff")
    out.write(f"FileType={header.file_type}\n")
    out.write(f"FileVersion={header.file_version}\n")
    out.write(serialize_object(0, globals_) + "\n")
    for object_id, properties in state.items():
        if object_id == 0:
            continue
        out.write(serialize_object(object_id, properties) + "\n")
    _write_frame(out, first_raw, start)
    for raw in frames:
        if end is not None and raw.offset > end:
            break
        if raw.offset < start:
            continue
        _write_frame(out, raw, start)


def trim(src: str | Path, dst: str | Path, start: float, end: float | None = None,
         seed: Seed | None = None) -> None:
    """Write the window ``[start, end]`` of ``src`` into ``dst``, rebased to offset 0.

    Objects still alive at ``start`` are declared in the new initial time frame with the state they
    had at that moment, because ACMI object lines are deltas and the frames before the window are
    dropped. The reference time moves forward with ``start`` so the window keeps its absolute clock.

    With a *seed* the prefix is not parsed: the state is rebuilt from the checkpoint, the stream is
    skipped to the seed's marker, and only the gap is replayed. The bytes are the same either way;
    a seed that cannot be followed raises before ``dst`` is opened, so a caller can fall back to
    the from-zero path.
    """
    if seed is None:
        with open_acmi(src) as stream:
            lines = _Lines(stream)
            header, state, first_raw = _trim_start(lines, start, src)
            with open(dst, "w", encoding="utf-8", newline="") as out:
                _trim_emit(header, state, first_raw, _iter_raw(lines), out, start, end)
        return
    with open(src, "rb") as source:
        header, state, first_raw, lines = _trim_seeded(_read_chunks(source), seed, start, src)
        with open(dst, "w", encoding="utf-8", newline="") as out:
            _trim_emit(header, state, first_raw, _iter_raw(lines), out, start, end)


def _decoded(chunks: Iterable[Any]) -> Iterator[str]:
    """Decode an iterable of UTF-8 byte or text chunks, splitting a multi-byte character safely.

    A chunk boundary may fall inside a character, so the incremental decoder carries the partial
    bytes into the next chunk. Text chunks pass through untouched.
    """
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    for chunk in chunks:
        if isinstance(chunk, str):
            if chunk:
                yield chunk
        elif chunk:
            text = decoder.decode(bytes(chunk))
            if text:
                yield text
    text = decoder.decode(b"", final=True)
    if text:
        yield text


class _ChunkReader:
    """A ``readline``-shaped reader over an iterable of text chunks.

    A chunk boundary falls anywhere — mid-line, mid-``\\``-continuation, mid-character — so text is
    buffered up to the next newline and the last unterminated fragment is handed over as the final
    line, exactly as a file's own ``readline`` ends it. A leading byte-order mark is dropped from
    the first text, the way ``open_acmi``'s ``utf-8-sig`` decoder drops it.
    """

    __slots__ = ("_chunks", "_buffer", "_position", "_done", "_first")

    def __init__(self, chunks: Iterable[Any]):
        self._chunks = iter(_decoded(chunks))
        self._buffer = ""
        self._position = 0
        self._done = False
        self._first = True

    def readline(self) -> str:
        while True:
            index = self._buffer.find("\n", self._position)
            if index >= 0:
                line = self._buffer[self._position:index + 1]
                self._position = index + 1
                if self._position >= 1 << 20:
                    self._buffer = self._buffer[self._position:]
                    self._position = 0
                return line
            if self._done:
                line = self._buffer[self._position:]
                self._position = len(self._buffer)
                return line
            try:
                text = next(self._chunks)
            except StopIteration:
                self._done = True
                continue
            if self._first:
                self._first = False
                text = text.lstrip("\ufeff")
            self._buffer += text


class _Writer:
    """A ``write``-shaped sink around a callback, so the trimming code stays one implementation."""

    __slots__ = ("_write",)

    def __init__(self, write: Callable[[str], Any]):
        self._write = write

    def write(self, text: str) -> None:
        self._write(text)


def trim_stream(chunks: Iterable[Any], write: Callable[[str], Any], start: float,
                end: float | None = None, seed: Seed | None = None) -> None:
    """Write the window ``[start, end]`` of a chunked ACMI stream through *write*.

    The same bytes :func:`trim` writes for the same window, without the file: the source arrives as
    an iterable of chunks — a plain, gzip- or zip-wrapped export alike, see
    :func:`open_acmi_stream` — and the document leaves through *write*, one piece at a time, so a
    recording never has to sit in memory whole.

    With a *seed* the decompressed stream is skipped to the seed's marker and only the gap is
    replayed; the emitter is the same one the from-zero path uses. A seed that cannot be followed
    raises before the first piece is written.
    """
    if seed is None:
        lines = _Lines(_ChunkReader(open_acmi_stream(chunks)))
        header, state, first_raw = _trim_start(lines, start, "the stream")
    else:
        header, state, first_raw, lines = _trim_seeded(chunks, seed, start, "the stream")
    _trim_emit(header, state, first_raw, _iter_raw(lines), _Writer(write), start, end)
