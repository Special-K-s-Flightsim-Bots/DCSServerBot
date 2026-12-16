"""Tacview real-time telemetry: the client that subscribes to a running simulator's stream.

The protocol is a small handshake over TCP followed by the same ACMI text a recording would hold,
sent as it is produced. ``RealtimeClient`` performs the handshake, reads the preamble, and yields
parsed time frames; a recorder or a live map consumes those frames without touching the wire.
"""

from __future__ import annotations

import asyncio
import zlib
from pathlib import Path
from typing import AsyncIterator

from core.tacview.acmi import frame_from_lines, header_from_lines
from core.tacview.models import Frame, Header

__all__ = ["RealtimeClient", "crc32_iso_hdlc", "crc64_ecma", "tacview_password_hash",
           "tacview_password_hash_crc32"]

CRC64_POLY = 0x42F0E1EBA9EA3693
CRC64_INIT = 0xFFFFFFFFFFFFFFFF
CRC64_XOROUT = 0xFFFFFFFFFFFFFFFF

DEFAULT_PORT = 42674


def crc64_ecma(data: bytes) -> int:
    """CRC-64 with reflected input and output, as Tacview computes its telemetry password."""
    crc = CRC64_INIT
    for byte in data:
        crc ^= (byte << 56) & 0xFFFFFFFFFFFFFFFF
        for _ in range(8):
            if crc & (1 << 63):
                crc = ((crc << 1) ^ CRC64_POLY) & 0xFFFFFFFFFFFFFFFF
            else:
                crc = (crc << 1) & 0xFFFFFFFFFFFFFFFF
    return crc ^ CRC64_XOROUT


def tacview_password_hash(password: str) -> str:
    """The lowercase, unpadded CRC-64/WE hex hash of a telemetry password (UTF-16LE input)."""
    return f"{crc64_ecma(password.encode('utf-16le')):x}"


def crc32_iso_hdlc(data: bytes) -> int:
    """CRC-32 (ISO-HDLC), as the 32-bit telemetry password hash of DCS-hosted exporters."""
    return zlib.crc32(data) & 0xFFFFFFFF


def tacview_password_hash_crc32(password: str) -> str:
    """The lowercase, unpadded CRC-32/ISO-HDLC hex hash of a telemetry password (UTF-16LE input)."""
    return f"{crc32_iso_hdlc(password.encode('utf-16le')):x}"


#: The lines a host repeats when it starts a new recording inside an open stream.
_PREAMBLE = ("FileType=", "FileVersion=", "0,ReferenceTime=", "0,ReferenceLongitude=",
             "0,ReferenceLatitude=", "0,ReferenceTime=")


def _is_preamble(line: str) -> bool:
    """Whether *line* belongs to a preamble rather than to a body of object updates."""
    text = line.strip()
    return any(text.startswith(prefix) for prefix in _PREAMBLE) or text.startswith("Reference")


class RealtimeClient:
    """A telemetry subscriber: connect, read the header, iterate frames, close."""

    def __init__(self, host: str, port: int = DEFAULT_PORT, *,
                 password: str | None = None, client_name: str = "DCSServerBot",
                 connect_timeout: float = 10.0, max_buffer: int = 4 * 1024 * 1024):
        self.host = host
        self.port = port
        self.password = password
        self.client_name = client_name
        self.connect_timeout = connect_timeout
        self.max_buffer = max_buffer
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._buffer = bytearray()
        self._pending: str | None = None
        self._closed = False
        #: index of the handshake digest used for the current connection (CRC-64/WE first)
        self._digest_index = 0
        #: set once any ACMI stream byte arrived on the current connection
        self._stream_started = False
        #: set once :meth:`record` has the file open, or its attempt has ended
        self.recording_started = asyncio.Event()

    # -- connection --------------------------------------------------------- #

    async def connect(self) -> None:
        """Open the socket and complete the handshake, discarding the host's greeting.

        The CRC-64/WE digest is tried first. A connection whose handshake is refused is replaced
        by the CRC-32/ISO-HDLC digest once; when that is refused too the :class:`ConnectionError`
        reaches the caller.
        """
        self._closed = False
        self._buffer.clear()
        self._pending = None
        self._stream_started = False
        self._digest_index = 0
        digests = self._handshake_digests()
        while True:
            try:
                await self._handshake(digests[self._digest_index])
                return
            except ConnectionError:
                await self._close_socket()
                if self._digest_index + 1 >= len(digests):
                    raise
                self._digest_index += 1

    def _handshake_digests(self) -> tuple[str, ...]:
        """The password digests to try in order: none, CRC-64/WE then CRC-32/ISO-HDLC."""
        if not self.password:
            return ("0",)
        return (tacview_password_hash(self.password),
                tacview_password_hash_crc32(self.password))

    async def _handshake(self, digest: str) -> None:
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port), timeout=self.connect_timeout)
        greeting = await self._read_until(b"\x00", 4096)
        if greeting is None:
            raise ConnectionError(f"{self.host}:{self.port} did not send a handshake")
        leftover = greeting[1]
        if leftover:
            self._buffer.extend(leftover)
            self._stream_started = True
        handshake = (
            "XtraLib.Stream.0\n"
            "Tacview.RealTimeTelemetry.0\n"
            f"{self.client_name}\n"
            f"{digest}\x00"
        ).encode("utf-8")
        self.writer.write(handshake)
        await self.writer.drain()

    async def _close_socket(self) -> None:
        if self.writer is not None:
            self.writer.close()
            try:
                await self.writer.wait_closed()
            except (ConnectionError, OSError):
                pass
        self.reader = None
        self.writer = None

    async def _read_until(self, terminator: bytes, limit: int) -> tuple[bytes, bytes] | None:
        reader = self.reader
        if reader is None:
            return None
        data = bytearray()
        while len(data) < limit:
            chunk = await reader.read(1024)
            if not chunk:
                return None
            data.extend(chunk)
            index = data.find(terminator)
            if index != -1:
                return bytes(data[:index]), bytes(data[index + len(terminator):])
        return None

    async def close(self) -> None:
        self._closed = True
        await self._close_socket()

    # -- stream ------------------------------------------------------------- #

    async def _readline(self) -> str | None:
        while True:
            index = self._buffer.find(b"\n")
            if index != -1:
                line = bytes(self._buffer[:index + 1])
                del self._buffer[:index + 1]
                return line.decode("utf-8", errors="replace")
            if self._closed or self.reader is None:
                return None
            chunk = await self.reader.read(65536)
            if not chunk:
                return None
            self._stream_started = True
            self._buffer.extend(chunk)
            if len(self._buffer) > self.max_buffer:
                raise BufferError(f"{self.host}: no line end within {self.max_buffer} bytes")

    async def header(self) -> Header:
        """Read the ACMI preamble: the format lines and the initial time frame."""
        return header_from_lines(await self._preamble_lines())

    async def header_text(self) -> str:
        """The preamble exactly as it arrived: the format lines and the initial time frame."""
        return "".join(f"{line}\n" for line in await self._preamble_lines())

    async def _preamble_lines(self) -> list[str]:
        """Every line before the first frame, from ``FileType=`` on.

        A host that echoes its own greeting into the stream, or a client that joined a stream
        already in flight, can put something else first; the preamble starts at ``FileType=``, so
        anything before it is dropped rather than parsed as a property.

        A host that refuses the handshake closes the socket before any stream byte arrives; the
        client then reconnects once with the next digest (CRC-32/ISO-HDLC after CRC-64/WE) and
        reads the preamble again.
        """
        while True:
            try:
                return await self._read_preamble_lines()
            except ConnectionError:
                if not self._reconnect_with_next_digest():
                    raise
                await self._close_socket()
                await self._handshake(self._handshake_digests()[self._digest_index])

    async def _read_preamble_lines(self) -> list[str]:
        lines: list[str] = []
        while True:
            line = await self._readline()
            if line is None:
                raise ConnectionError(f"{self.host}: stream ended inside the ACMI header")
            text = line.rstrip("\r\n")
            if text.startswith("#"):
                self._pending = text
                break
            if not lines and not text.startswith("FileType="):
                continue
            lines.append(text)
        return lines

    def _reconnect_with_next_digest(self) -> bool:
        """Advance to the next password digest; whether one remains for this connection."""
        if (not self.password or self._stream_started
                or self._digest_index + 1 >= len(self._handshake_digests())):
            return False
        self._digest_index += 1
        self._buffer.clear()
        self._pending = None
        self._stream_started = False
        return True

    async def frame_blocks(self) -> AsyncIterator[str]:
        """Yield every time frame as the text that arrived: ``#offset`` and its own lines.

        Comments and blank lines are part of the block: a recording is a copy of the host's
        stream, so only the frame headers decide where one block ends.
        """
        while not self._closed:
            if self._pending is not None:
                line, self._pending = self._pending, None
            else:
                raw = await self._readline()
                if raw is None:
                    return
                line = raw.rstrip("\r\n")
            if not line.startswith("#"):
                continue
            block = [line]
            while True:
                raw = await self._readline()
                if raw is None:
                    break
                text = raw.rstrip("\r\n")
                if text.startswith("#"):
                    self._pending = text
                    break
                block.append(text)
            yield "".join(f"{item}\n" for item in block)

    async def frame_texts(self) -> AsyncIterator[tuple[float, list[str]]]:
        """Yield every time frame as its offset and its object lines, unparsed.

        A host that starts a new recording on the same socket writes a fresh preamble in the middle
        of a block — it does not begin with ``#``, so it used to be handed to the object parser,
        which read ``FileType=…`` as a hexadecimal object id and raised. The reader then reconnected
        in silence and the picture froze. Blank lines, ``//`` comments and preamble lines are
        dropped here instead, so a caller that only needs the offset and the deletion scan pays
        nothing for the object parse.
        """
        async for block in self.frame_blocks():
            lines = block.splitlines()
            offset = float(lines[0][1:].strip())
            body = [line for line in lines[1:] if line.strip() and not line.startswith("//")
                    and not _is_preamble(line)]
            yield offset, body

    async def frames(self) -> AsyncIterator[Frame]:
        """Yield every time frame as it arrives, parsed."""
        async for offset, body in self.frame_texts():
            yield frame_from_lines(offset, body)

    async def raw_lines(self) -> AsyncIterator[str]:
        """Yield every line the host sends, from its ``FileType`` line on, as it arrived.

        A host that echoes its greeting into the stream can put something else first; anything
        before the ``FileType`` line is dropped, and the rest is passed through untouched —
        comments, blank lines and all.
        """
        preamble = True
        while not self._closed:
            raw = await self._readline()
            if raw is None:
                return
            text = raw.rstrip("\r\n")
            if preamble:
                if not text.startswith("FileType="):
                    continue
                preamble = False
            yield text + "\n"

    async def record(self, path: str | Path) -> None:
        """Write the stream to *path* as an ACMI file, from the preamble on, until it ends.

        The bytes are the host's own: every line is copied as it arrived, so the file opens in
        Tacview and indexes like a recording DCS wrote itself. ``recording_started`` is set once
        the first line is on disk — never waiting for a time frame, which a paused server does not
        send. :meth:`close` from another task is how a live recording is stopped.
        """
        target = Path(path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as out:
                preamble = True
                async for text in self.raw_lines():
                    out.write(text.encode("utf-8"))
                    if preamble and text.startswith("#"):
                        preamble = False
                    if preamble or text.startswith("#"):
                        # the preamble and each time frame are on disk as they arrive
                        out.flush()
                    if not self.recording_started.is_set():
                        self.recording_started.set()
        except (ConnectionError, OSError):
            pass
        finally:
            self.recording_started.set()
            await self.close()

    async def __aenter__(self) -> "RealtimeClient":
        await self.connect()
        return self

    async def __aexit__(self, *exc_info) -> None:
        await self.close()
