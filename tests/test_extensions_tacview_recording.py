"""The Tacview extension records through ``core.tacview.RealtimeClient``.

The extension needs a live ``Server`` to exist, so its two recording methods are driven on an
instance built without one; the host side is a real socket that speaks the telemetry protocol.
What is pinned: the handshake carries this instance's port, name and password; ``start_recording``
returns only once the preamble is on disk; ``stop_recording`` waits for the writer, hands back the
file's own path, and leaves nothing behind — and the file it wrote indexes like a recording DCS
wrote itself.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from core.tacview import scan
from extensions.tacview.extension import Tacview

GREETING = b"XtraLib.Stream.0\nTacview.RealTimeTelemetry.0\ngciserver\n\x00"

STREAM = (
    "FileType=text/acmi/tacview\n"
    "FileVersion=2.2\n"
    "0,ReferenceTime=2026-12-01T19:00:00Z\n"
    "0,Title=Extension probe\n"
    "#0.5\n"
    "1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Pilot01,Group=Red\n"
    "#1.5\n"
    "1,T=1|2|3\n"
)


def test_live_recording_and_the_file_copy_are_independent():
    """``alternate_recording`` records while the mission runs; ``target`` copies DCS's file when it
    stops. Asking for one must not silently drop the other."""
    extension = object.__new__(Tacview)
    for config, expected in (
        ({"alternate_recording": True, "target": "G:\\Backup"},
         ["_start_auto_recording", "check_log"]),
        ({"target": "G:\\Backup"}, ["check_log"]),
        ({"alternate_recording": True}, ["_start_auto_recording"]),
        ({}, []),
    ):
        extension.config = config
        assert [worker.__name__ for worker in extension.background_workers()] == expected, config


def _extension(export, port: int) -> Tacview:
    """A Tacview extension with the three attributes its recording methods read."""
    extension = object.__new__(Tacview)
    extension.locals = {"tacviewExportPath": str(export), "tacviewRealTimeTelemetryPort": port,
                        "tacviewRealTimeTelemetryPassword": "test"}
    extension.config = {}
    extension.recorder = None
    extension.record_task = None
    extension.record_path = None
    return extension


async def _host(received: list[bytes]) -> asyncio.Server:
    """A telemetry host that greets, takes the handshake, streams one mission, then holds the link."""

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(GREETING)
        await writer.drain()
        received.append(await reader.readuntil(b"\x00"))
        writer.write(STREAM.encode("utf-8"))
        await writer.drain()
        await reader.read()                     # until the client hangs up
        writer.close()

    return await asyncio.start_server(handler, "127.0.0.1", 0)


@pytest.mark.asyncio
async def test_start_and_stop_write_one_recording_through_the_new_client(tmp_path):
    received: list[bytes] = []
    server = await _host(received)
    port = server.sockets[0].getsockname()[1]
    extension = _extension(tmp_path / "export", port)

    async with server:
        await Tacview.start_recording(extension, "Tacview-test.acmi")
        # start returns with the recording on disk: never waiting for a time frame
        opening = (tmp_path / "export" / "Tacview-test.acmi").read_bytes()
        assert opening.startswith(b"FileType=text/acmi/tacview\n")
        await asyncio.sleep(0.1)
        path = await Tacview.stop_recording(extension)

    assert received[0] == (b"XtraLib.Stream.0\nTacview.RealTimeTelemetry.0\nRecorder\n"
                           b"38E095A027BAF2BC\x00")
    assert path == str(tmp_path / "export" / "Tacview-test.acmi")
    assert Path(path).read_bytes() == STREAM.encode("utf-8")
    recording = scan(path)
    assert recording.header.file_version == "2.2"
    assert [(track.id, track.pilot) for track in recording.tracks] == [(1, "Pilot01")]
    assert extension.recorder is None and extension.record_path is None
    assert extension.record_task is None


@pytest.mark.asyncio
async def test_start_answers_while_a_paused_server_sends_no_frame(tmp_path):
    """The reported hang: a paused mission streams its preamble and no time frame, so a start that
    waited for a frame never answered and Discord stayed on "thinking" until the stop command."""
    received: list[bytes] = []

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(GREETING)
        await writer.drain()
        received.append(await reader.readuntil(b"\x00"))
        writer.write(STREAM.split("#0.5", 1)[0].encode("utf-8"))   # preamble only
        await writer.drain()
        await reader.read()
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    extension = _extension(tmp_path / "export", port)
    path = tmp_path / "export" / "Tacview-paused.acmi"

    async with server:
        try:
            await asyncio.wait_for(Tacview.start_recording(extension, "Tacview-paused.acmi"),
                                   timeout=5)
            for _ in range(100):
                if path.read_bytes() == STREAM.split("#0.5", 1)[0].encode("utf-8"):
                    break
                await asyncio.sleep(0.02)
            assert path.read_bytes() == STREAM.split("#0.5", 1)[0].encode("utf-8")
        finally:
            await Tacview.stop_recording(extension)


@pytest.mark.asyncio
async def test_a_host_that_sends_no_telemetry_answers_an_error_instead_of_hanging(tmp_path,
                                                                                  monkeypatch):
    """The other half of the reported hang: no stream at all must not leave Discord on "thinking"
    for ever — the start answers with a sentence the command can show."""
    from extensions.tacview import extension as extension_module

    monkeypatch.setattr(extension_module, "RECORDING_START_TIMEOUT", 0.2)

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(GREETING)
        await writer.drain()
        await reader.readuntil(b"\x00")          # the handshake, then nothing at all
        await reader.read()
        writer.close()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    extension = _extension(tmp_path / "export", port)

    async with server:
        with pytest.raises(RuntimeError, match="no telemetry"):
            await asyncio.wait_for(Tacview.start_recording(extension, "Tacview-silent.acmi"),
                                   timeout=5)
    assert extension.recorder is None and extension.record_task is None
    assert extension.record_path is None


@pytest.mark.asyncio
async def test_an_auto_recording_says_whether_it_started(tmp_path, caplog):
    """``alternate_recording`` starts its recorder in a fire-and-forget task: a failure has to reach
    the log, or a mission records nothing and nothing anywhere says why."""
    import logging
    import types

    extension = _extension(tmp_path / "export", 1)          # nothing listens on port 1
    extension.config = {"alternate_recording": True}
    extension.log = logging.getLogger("tacview.test")
    extension.server = types.SimpleNamespace(  # type: ignore[assignment] - a double owns no Server
        current_mission=types.SimpleNamespace(name="Operation Live"))

    with caplog.at_level(logging.DEBUG, logger="tacview.test"):
        await extension._start_auto_recording()

    assert "Tacview recording could not start" in caplog.text
    assert extension.recorder is None, "a refused start left a half-open recorder behind"


@pytest.mark.asyncio
async def test_a_second_start_and_a_stop_without_a_recording_are_refused(tmp_path):
    received: list[bytes] = []
    server = await _host(received)
    port = server.sockets[0].getsockname()[1]
    extension = _extension(tmp_path / "export", port)

    with pytest.raises(RuntimeError, match="not running"):
        await Tacview.stop_recording(extension)
    async with server:
        await Tacview.start_recording(extension, "Tacview-test.acmi")
        with pytest.raises(RuntimeError, match="already running"):
            await Tacview.start_recording(extension, "Tacview-second.acmi")
        await Tacview.stop_recording(extension)
