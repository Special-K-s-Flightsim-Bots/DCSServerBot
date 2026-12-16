"""The real-time telemetry client in ``core.tacview.realtime``.

The handshake and the password hash are pinned against Tacview's own documentation
("for the password ``test`` the corresponding crc64 will be ``0x38e095a027baf2bc``"), and the
frames are read from a socket that speaks the protocol.
"""
from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from core.tacview import (
    RealtimeClient,
    crc32_iso_hdlc,
    crc64_ecma,
    scan,
    tacview_password_hash,
    tacview_password_hash_crc32,
)

GREETING = b"XtraLib.Stream.0\nTacview.RealTimeTelemetry.0\ngciserver\n\x00"

STREAM = """\
FileType=text/acmi/tacview
FileVersion=2.2
0,ReferenceTime=2026-12-01T19:00:00Z
0,Title=Through the Inferno
#0.5
1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red
#1.5
1,T=1|2|3
"""


def test_password_hash_matches_the_documented_vector():
    # Tacview's documentation: password "test" -> 0x38e095a027baf2bc
    assert crc64_ecma("test".encode("utf-16le")) == 0x38E095A027BAF2BC
    assert tacview_password_hash("test") == "38e095a027baf2bc"
    assert tacview_password_hash("local") == "16d6497244e5930b"
    assert crc32_iso_hdlc("local".encode("utf-16le")) == 0xE528F7A6
    assert tacview_password_hash_crc32("local") == "e528f7a6"
    # a value shorter than 16 digits keeps no zero padding
    assert tacview_password_hash_crc32("c") == "f092a9b"


async def _hash_host(expected: str, *,
                     response: bytes = STREAM.encode("utf-8")) -> tuple[asyncio.Server, int, list[bytes]]:
    """A host that accepts the stream only for *expected* and closes right after any other digest."""
    digests: list[bytes] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(GREETING)
        await writer.drain()
        try:
            handshake = await reader.readuntil(b"\x00")
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()
            return
        digest = handshake.split(b"\n")[-1].rstrip(b"\x00")
        digests.append(digest)
        if digest.decode() == expected:
            writer.write(response)
            await writer.drain()
            await asyncio.sleep(0.05)
        writer.close()
        try:
            await writer.wait_closed()
        except (ConnectionError, OSError):
            pass

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], digests


@pytest.mark.asyncio
async def test_client_retries_with_the_crc32_hash_when_the_crc64_handshake_is_closed():
    server, port, digests = await _hash_host(tacview_password_hash_crc32("local"))
    async with server:
        client = RealtimeClient("127.0.0.1", port, password="local")
        await client.connect()
        header = await client.header()
        frames = [frame async for frame in client.frames()]
        await client.close()
    assert digests == [b"16d6497244e5930b", b"e528f7a6"]
    assert header.file_version == "2.2"
    assert [frame.offset for frame in frames] == [0.5, 1.5]


@pytest.mark.asyncio
async def test_client_connects_on_the_first_attempt_against_a_crc64_host():
    server, port, digests = await _hash_host(tacview_password_hash("test"))
    async with server:
        client = RealtimeClient("127.0.0.1", port, password="test")
        await client.connect()
        header = await client.header()
        await client.close()
    assert digests == [b"38e095a027baf2bc"]
    assert header.file_version == "2.2"


@pytest.mark.asyncio
async def test_a_later_reconnect_cycle_retries_the_crc32_hash_again():
    server, port, digests = await _hash_host(tacview_password_hash_crc32("local"))
    async with server:
        for _ in range(2):
            client = RealtimeClient("127.0.0.1", port, password="local")
            await client.connect()
            await client.header()
            await client.close()
    assert digests == [b"16d6497244e5930b", b"e528f7a6", b"16d6497244e5930b", b"e528f7a6"]


@pytest.mark.asyncio
async def test_a_wrong_password_on_both_hashes_fails_without_looping():
    server, port, digests = await _hash_host("no-such-hash")
    async with server:
        client = RealtimeClient("127.0.0.1", port, password="local")
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(client.connect(), timeout=5)
            await asyncio.wait_for(client.header(), timeout=5)
        await client.close()
    assert digests == [b"16d6497244e5930b", b"e528f7a6"]


async def _serve(response: bytes, received: list[bytes], *,
                 greeting: bytes = GREETING) -> tuple[asyncio.Server, int, asyncio.Event]:
    got_handshake = asyncio.Event()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(greeting)
        await writer.drain()
        try:
            received.append(await reader.readuntil(b"\x00"))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        got_handshake.set()
        writer.write(response)
        await writer.drain()
        await asyncio.sleep(0.05)
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], got_handshake


@pytest.mark.asyncio
async def test_client_handshakes_and_yields_frames():
    received: list[bytes] = []
    server, port, got_handshake = await _serve(STREAM.encode("utf-8"), received)
    async with server:
        client = RealtimeClient("127.0.0.1", port, password="test", client_name="Bot")
        await client.connect()
        await asyncio.wait_for(got_handshake.wait(), timeout=5)
        assert received[0] == (
            b"XtraLib.Stream.0\nTacview.RealTimeTelemetry.0\nBot\n38e095a027baf2bc\x00")
        header = await client.header()
        assert header.file_version == "2.2"
        assert header.reference_time == datetime(2026, 12, 1, 19, 0, 0)
        assert header.properties["Title"] == "Through the Inferno"
        frames = [frame async for frame in client.frames()]
        await client.close()
    assert [frame.offset for frame in frames] == [0.5, 1.5]
    assert frames[0].updates[0].properties["Pilot"] == "Pilot01"
    assert frames[1].updates[0].properties["T"] == "1|2|3"


@pytest.mark.asyncio
async def test_client_sends_a_zero_digest_without_a_password():
    received: list[bytes] = []
    server, port, got_handshake = await _serve(STREAM.encode("utf-8"), received)
    async with server:
        client = RealtimeClient("127.0.0.1", port)
        await client.connect()
        await asyncio.wait_for(got_handshake.wait(), timeout=5)
        assert received[0].endswith(b"\n0\x00")
        await client.close()
    assert len(received) == 1


@pytest.mark.asyncio
async def test_a_socket_without_a_greeting_is_refused():
    received: list[bytes] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"XtraLib.Stream.0\nno terminator here\n")
        await writer.drain()
        writer.close()          # a host that never terminates its greeting

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with server:
        client = RealtimeClient("127.0.0.1", port)
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(client.connect(), timeout=5)
        await client.close()


# ------------------------------------------------------------------- recording the stream

#: what a host sends once a mission is running: a comment and a blank line inside a frame.
RECORDED = """\
FileType=text/acmi/tacview
FileVersion=2.2
0,ReferenceTime=2026-12-01T19:00:00Z
0,Title=Recorded
#0.5
1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red
// a comment the host sent
#1.5
1,T=1|2|3

"""

PREAMBLE_TEXT = ("FileType=text/acmi/tacview\nFileVersion=2.2\n"
                 "0,ReferenceTime=2026-12-01T19:00:00Z\n0,Title=Recorded\n")

BLOCKS = ["#0.5\n1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red\n"
          "// a comment the host sent\n",
          "#1.5\n1,T=1|2|3\n\n"]


@pytest.mark.asyncio
async def test_preamble_and_frames_are_read_as_the_host_wrote_them():
    """A recording copies the stream, so the text side must keep every line — a pre-preamble echo is
    dropped, a comment and a blank line inside a frame are not."""
    received: list[bytes] = []
    server, port, got_handshake = await _serve(("echoed greeting\n" + RECORDED).encode(), received)
    async with server:
        client = RealtimeClient("127.0.0.1", port)
        await client.connect()
        await asyncio.wait_for(got_handshake.wait(), timeout=5)
        assert await client.header_text() == PREAMBLE_TEXT
        blocks = [block async for block in client.frame_blocks()]
        await client.close()
    assert blocks == BLOCKS


@pytest.mark.asyncio
async def test_record_writes_a_file_that_indexes_like_a_recording(tmp_path):
    """`record` writes the host's own preamble and frames, so the result indexes like a recording
    DCS wrote itself — not like a re-serialised stream."""
    received: list[bytes] = []
    server, port, got_handshake = await _serve(RECORDED.encode(), received)
    path = tmp_path / "export" / "Tacview-test.acmi"
    async with server:
        client = RealtimeClient("127.0.0.1", port, client_name="Recorder")
        await client.connect()
        await asyncio.wait_for(got_handshake.wait(), timeout=5)
        task = asyncio.create_task(client.record(path))
        await asyncio.wait_for(client.recording_started.wait(), timeout=5)
        await asyncio.wait_for(task, timeout=5)
    assert path.read_bytes() == (PREAMBLE_TEXT + "".join(BLOCKS)).encode("utf-8")
    recording = scan(path)
    assert recording.header.file_version == "2.2"
    tracks = {track.id: track for track in recording.tracks}
    assert tracks[1].pilot == "Pilot01"
    assert recording.last_offset == 1.5


@pytest.mark.asyncio
async def test_record_starts_before_the_first_frame_arrives(tmp_path):
    """A paused server sends its preamble and no time frame at all: the recording must be on disk
    anyway, or the command that starts it never answers — `recording_started` is about the file,
    never about a frame."""
    links: list[asyncio.StreamWriter] = []
    greeted = asyncio.Event()
    preamble = RECORDED.split("#0.5", 1)[0]

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(GREETING)
        await writer.drain()
        try:
            await reader.readuntil(b"\x00")
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        writer.write(preamble.encode("utf-8"))
        await writer.drain()
        links.append(writer)
        greeted.set()
        await reader.read()                     # until the client hangs up
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    path = tmp_path / "paused.acmi"
    async with server:
        client = RealtimeClient("127.0.0.1", port)
        await client.connect()
        task = asyncio.create_task(client.record(path))
        try:
            await asyncio.wait_for(client.recording_started.wait(), timeout=5)
            await asyncio.wait_for(greeted.wait(), timeout=5)
            # the file is open and growing: the preamble follows line by line, no frame needed
            for _ in range(100):
                if path.read_bytes() == preamble.encode("utf-8"):
                    break
                await asyncio.sleep(0.02)
            assert path.read_bytes() == preamble.encode("utf-8")
            links[0].write(b"#0.5\n1,T=1|2|3\n")
            await links[0].drain()
            for _ in range(100):                # the frame lands on disk as it arrives
                if b"#0.5" in path.read_bytes():
                    break
                await asyncio.sleep(0.02)
            assert b"#0.5\n" in path.read_bytes()
        finally:
            await client.close()
            await asyncio.wait_for(task, timeout=5)
    assert path.read_bytes().startswith(preamble.encode("utf-8"))


@pytest.mark.asyncio
async def test_close_stops_a_live_recording_with_its_tail_written(tmp_path):
    """Stopping is `close()` from another task: the writer must finish the frame in hand, close the
    file, and the file still indexes."""
    received: list[bytes] = []
    written = asyncio.Event()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(GREETING)
        await writer.drain()
        try:
            received.append(await reader.readuntil(b"\x00"))
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        writer.write(RECORDED.encode())
        await writer.drain()
        written.set()
        await reader.read()                     # until the client hangs up
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    path = tmp_path / "live.acmi"
    async with server:
        client = RealtimeClient("127.0.0.1", port)
        await client.connect()
        task = asyncio.create_task(client.record(path))
        await asyncio.wait_for(client.recording_started.wait(), timeout=5)
        await asyncio.wait_for(written.wait(), timeout=5)
        for _ in range(50):                     # let the writer drain what the host sent
            if path.stat().st_size >= len(PREAMBLE_TEXT + "".join(BLOCKS)):
                break
            await asyncio.sleep(0.02)
        await client.close()
        await asyncio.wait_for(task, timeout=5)
    assert path.read_bytes() == (PREAMBLE_TEXT + "".join(BLOCKS)).encode("utf-8")
    assert {track.id for track in scan(path).tracks} == {1}
