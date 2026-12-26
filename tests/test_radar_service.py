"""The radar reader service in ``services/radar/service.py``.

Nothing here opens a socket. A ``FakeTelemetry`` stands in for ``RealtimeClient`` and a sleep
recorder for ``asyncio.sleep``, so the connect/backoff loop runs at full speed and the assertions can
count what actually happened: how many clients were opened, how long the reader waited, how many
warnings it wrote.

The service half is driven with the ``clock`` seam (a frame is published once per
``1 / publish_hz``) and a stubbed ``snapshot`` (the pull that a remote node would answer over the
bus), which is also how a failing pull is proven not to raise.

What is NOT covered without a live DCS/Tacview: the handshake itself (``core.tacview.realtime`` owns
it), a real telemetry stream's frame rate, the bus round trip of ``@proxy`` to a remote node, and the
real timing of a reconnect against a restarted exporter.
"""
from __future__ import annotations

import asyncio
import logging
import types

from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from core import Status
from core.tacview.models import Frame, Header, ObjectUpdate
from services.webservice.sites import page_offered
from services.radar import service as radar_service
from services.radar.service import (
    BACKOFF,
    CLOSED,
    IDLE,
    LIVE,
    RADAR_OFF,
    TACVIEW_OFF,
    OFFLINE,
    STALE,
    UNREACHABLE,
    RadarService,
    Reader,
    ReaderSettings,
    Target,
    backoff_delay,
    empty_payload,
    instance_settings,
    reader_key,
    telemetry_enabled,
    telemetry_options,
)

# --------------------------------------------------------------------------- #
# Doubles


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self, now: float = 0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class _Stop(Exception):
    """Raised by the sleep recorder to end a reader loop that would otherwise run forever."""


class SleepRecorder:
    """``asyncio.sleep`` double.

    With a *limit* it records the delay and, on the last one, ends the loop. Without one it records
    and then parks the reader forever — the way a real backoff would, so a test's own coroutine is
    the only thing left running.
    """

    def __init__(self, limit: int | None = None) -> None:
        self.delays: list[float] = []
        self._limit = limit
        self._parked = asyncio.Event()

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)
        if self._limit is not None and len(self.delays) >= self._limit:
            raise _Stop
        if self._limit is None:
            await self._parked.wait()


class _Session:
    def __init__(self, owner: "FakeTelemetry") -> None:
        self._owner = owner
        self._frames: list[Frame] = []

    async def connect(self) -> None:
        self._owner.opened += 1
        script = self._owner.sessions.pop(0) if self._owner.sessions else []
        if isinstance(script, BaseException):
            raise script
        self._frames = list(script)

    async def header(self) -> Header:
        return self._owner.header

    async def frame_texts(self):
        """Yield each scripted frame as its offset and object lines, unparsed, like the client."""
        for frame in self._frames:
            yield frame.offset, acmi_lines(frame)

    async def close(self) -> None:
        self._owner.closed += 1


class FakeTelemetry:
    """A ``RealtimeClient`` double.

    ``sessions`` is consumed one entry per connection attempt: a list of frames yields them and
    ends, an exception is raised by ``connect``. An exhausted script connects and yields nothing.
    """

    def __init__(self, sessions: list[Any], header: Header | None = None) -> None:
        self.sessions = list(sessions)
        self.header = header or header_frame()
        self.opened = 0
        self.closed = 0
        self.kwargs: list[dict] = []

    def __call__(self, **kwargs) -> _Session:
        self.kwargs.append(kwargs)
        return _Session(self)


@dataclass
class StubServer:
    name: str
    instance: Any
    status: Any = Status.RUNNING
    options: dict = field(default_factory=dict)
    node: Any = None


@dataclass
class StubInstance:
    name: str
    server: Any = None
    locals: dict = field(default_factory=dict)


class StubNode:
    """What ``Service.__init__`` and a reconcile pass touch, and nothing else."""

    def __init__(self, config_dir, instances: dict | None = None, node_locals: dict | None = None):
        self.name = "node-1"
        self.config_dir = str(config_dir)
        self.config = {"validation": "none"}
        self.pool = None
        self.apool = None
        self.instances = instances if instances is not None else {}
        self.locals = node_locals or {}
        self.master = True
        self.is_remote = False


# --------------------------------------------------------------------------- #
# Fixtures and builders


def header_frame(reference_lat: float = 38.0, reference_lon: float = 34.0) -> Header:
    return Header(
        file_type="text/acmi/tacview",
        file_version="2.2",
        reference_time=datetime(2026, 12, 3, 21, 0, 0),
        properties={"ReferenceLatitude": str(reference_lat),
                    "ReferenceLongitude": str(reference_lon)},
        objects=[],
    )


def moving(object_id: int = 1, offset: float = 1.0, u: float = 500000.0,
           v: float = -250000.0) -> Frame:
    """One aircraft frame; ``U`` is the store's ``z`` and ``V`` its ``x``."""
    return Frame(offset=offset, updates=[ObjectUpdate(id=object_id, properties={
        "Type": "Air+FixedWing", "T": f"0|0|3000|{u}|{v}"})])


def deletion(object_id: int = 1, offset: float = 1.0) -> Frame:
    return Frame(offset=offset, updates=[ObjectUpdate(id=object_id, deleted=True)])


def acmi_lines(frame: Frame) -> list[str]:
    """One frame's updates as the object lines a telemetry stream carries: ``<hex id>,K=V,…``."""
    lines: list[str] = []
    for update in frame.updates:
        head = f"{'-' if update.deleted else ''}{update.id:x}"
        properties = ",".join(f"{key}={value}" for key, value in update.properties.items())
        lines.append(f"{head},{properties}" if properties else head)
    return lines


def tacview_options(port: int | str = 42674, password: str = "", *,
                    telemetry: bool = True, module: bool = True) -> dict:
    return {"plugins": {"Tacview": {
        "tacviewModuleEnabled": module,
        "tacviewRealTimeTelemetryEnabled": telemetry,
        "tacviewRealTimeTelemetryPort": str(port),
        "tacviewRealTimeTelemetryPassword": password,
    }}}


def running(name: str, *, port: int | str = 42674, password: str = "",
            status: Any = Status.RUNNING, options: dict | None = None) -> StubInstance:
    """An instance carrying a running server with Tacview telemetry configured."""
    instance = StubInstance(name=name)
    instance.server = StubServer(name=f"{name}-server", instance=instance, status=status,
                                 options=options if options is not None
                                 else tacview_options(port, password))
    return instance


def stopped(name: str) -> StubInstance:
    return StubInstance(name=name)


def make_service(tmp_path, instances: dict, *, locals: dict | None = None,
                 telemetry: FakeTelemetry | None = None,
                 sleep: SleepRecorder | None = None) -> RadarService:
    node = StubNode(tmp_path, instances)
    subject = RadarService(node)
    subject.locals = {"DEFAULT": {"enabled": True}} if locals is None else locals
    for instance in node.instances.values():
        if instance.server is not None:
            instance.server.node = node
    if telemetry is not None:
        subject._client_factory = telemetry
    if sleep is not None:
        subject._sleep = sleep
    return subject


def make_reader(**kwargs) -> Reader:
    settings = kwargs.pop("settings", ReaderSettings(sample_hz=0))
    return Reader("S1", Target(42674, None), settings, **kwargs)


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 1. Backoff: 1, 2, 5, 10, 30, 30 and no busy loop


def test_the_backoff_sequence_is_1_2_5_10_30_and_then_30_forever():
    assert BACKOFF == (1.0, 2.0, 5.0, 10.0, 30.0)
    assert [backoff_delay(attempt) for attempt in range(8)] == [1, 2, 5, 10, 30, 30, 30, 30]
    assert backoff_delay(-3) == 1.0


def test_a_refused_connect_waits_the_backoff_instead_of_busy_looping():
    """A refusing port must cost one attempt per delay, never a spin."""
    sleeps = SleepRecorder(limit=6)
    telemetry = FakeTelemetry([ConnectionError("refused")] * 6)
    reader = make_reader(client_factory=telemetry, sleep=sleeps)

    with pytest.raises(_Stop):
        asyncio.run(reader.run())

    assert sleeps.delays == [1.0, 2.0, 5.0, 10.0, 30.0, 30.0]
    assert telemetry.opened == 6
    assert reader.state == UNREACHABLE


def test_one_warning_per_state_change_and_not_one_per_attempt(caplog):
    """Five attempts, two state changes into the failing state, so two warnings and no more."""
    sleeps = SleepRecorder(limit=5)
    telemetry = FakeTelemetry([ConnectionError("refused")] * 3 + [[]] + [ConnectionError("refused")])
    reader = make_reader(client_factory=telemetry, sleep=sleeps)

    with caplog.at_level(logging.WARNING, logger=radar_service.__name__):
        with pytest.raises(_Stop):
            asyncio.run(reader.run())

    warnings = [record.message for record in caplog.records
                if record.levelno == logging.WARNING]
    # attempt 1 refuses (unreachable), attempts 2 and 3 refuse again without a word, attempt 4
    # connects and its empty stream ends at once (unreachable again), attempt 5 refuses without one
    assert telemetry.opened == 5
    assert reader.state == UNREACHABLE
    assert len(warnings) == 2, f"one warning per state change, not one per attempt: {warnings}"
    assert len(set(warnings)) == 2, "the second state change was named apart from the first"


def test_a_recovered_reader_says_so_once(caplog):
    telemetry = FakeTelemetry([ConnectionError("refused"), []])
    sleeps = SleepRecorder(limit=2)
    reader = make_reader(client_factory=telemetry, sleep=sleeps)

    with caplog.at_level(logging.INFO, logger=radar_service.__name__):
        with pytest.raises(_Stop):
            asyncio.run(reader.run())

    records = [record for record in caplog.records if record.name == radar_service.__name__]
    levels = [record.levelno for record in records]
    # one refusal, then the connect that worked: the recovery is one INFO line, said once
    assert telemetry.opened == 2
    assert levels.count(logging.INFO) == 1, [record.message for record in records]
    assert levels.index(logging.INFO) == levels.index(logging.WARNING) + 1


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 2. The reader merges the stream into the store


def test_the_reader_merges_the_stream_into_its_store():
    telemetry = FakeTelemetry([[moving(1, offset=1.0), moving(1, offset=2.0, u=600000.0)]])
    sleeps = SleepRecorder(limit=1)
    reader = make_reader(client_factory=telemetry, sleep=sleeps)

    with pytest.raises(_Stop):
        asyncio.run(reader.run())

    assert set(reader.store.tracks) == {1}
    assert reader.store.tracks[1].z == pytest.approx(600000.0)
    assert reader.header is not None and reader.store.epoch == 1
    assert reader.state == UNREACHABLE  # the scripted stream ended, so it is retrying


def test_the_client_gets_the_instance_port_and_password():
    telemetry = FakeTelemetry([[]])
    reader = Reader("S1", Target(42676, "hunter2"), ReaderSettings(sample_hz=0),
                    client_factory=telemetry, sleep=SleepRecorder(limit=1))

    with pytest.raises(_Stop):
        asyncio.run(reader.run())

    assert telemetry.kwargs[0]["host"] == "127.0.0.1"
    assert telemetry.kwargs[0]["port"] == 42676
    assert telemetry.kwargs[0]["password"] == "hunter2"


def test_a_deletion_is_never_sampled_away():
    """DCS sends nothing for a parked aircraft, so the line that removes one must always land."""
    reader = make_reader(settings=ReaderSettings(sample_hz=1))

    assert reader._sampled_now(1.0, False) is True
    assert reader._sampled_now(1.4, False) is False
    assert reader._sampled_now(1.5, True) is True   # a deletion lands between two samples
    assert reader._sampled_now(1.9, False) is False
    assert reader._sampled_now(2.6, False) is True


def test_a_sampled_stream_still_forgets_a_deleted_track():
    """The same rule seen from the store: a frame the sampler wrote off cannot keep a track alive."""
    telemetry = FakeTelemetry([[moving(1, offset=1.0), moving(1, offset=1.2, u=510000.0),
                                deletion(1, offset=1.3), moving(1, offset=1.4, u=520000.0)]])
    reader = make_reader(settings=ReaderSettings(sample_hz=1), client_factory=telemetry,
                         sleep=SleepRecorder(limit=1))

    with pytest.raises(_Stop):
        asyncio.run(reader.run())

    assert 1 not in reader.store.tracks, "the deletion reached the store with no sample due"
    assert reader._sampled == 1.3, "the frames the sampler dropped are the ones after it"


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 3. Frames: keyframe first, then deltas, and a keyframe again on a new epoch


def test_the_first_snapshot_is_a_keyframe_with_trails_then_a_delta():
    reader = make_reader()
    reader.state = LIVE
    reader.store.load(header_frame())
    reader.store.apply(moving(1, offset=1.0))

    first = reader.snapshot()
    assert first["k"] is True
    assert [track["id"] for track in first["u"]] == [1]
    assert [track["id"] for track in first["u"]][0] == 1
    assert first["u"][0]["t"], "a keyframe carries the trail of every track"
    assert first["u"][0]["z"] == 500000 and first["u"][0]["x"] == -250000
    assert first["a"] == [], "aerodromes travel on their own key, beside the tracks"

    unchanged = reader.snapshot()
    assert unchanged["k"] is False and unchanged["u"] == []
    assert "a" not in unchanged, "a delta carries no aerodrome list it did not change"

    reader.store.apply(moving(1, offset=2.0, u=501000.0))
    moved = reader.snapshot()
    assert [track["id"] for track in moved["u"]] == [1]
    assert "t" not in moved["u"][0], "a delta carries no trail"
    assert "a" not in moved

    reader.store.apply(deletion(1, offset=3.0))
    gone = reader.snapshot()
    assert gone["g"] == [1] and gone["u"] == []
    assert "a" not in gone


def test_a_new_epoch_forces_a_keyframe():
    """An id from an old mission must never be drawn over a new one."""
    reader = make_reader()
    reader.state = LIVE
    reader.store.load(header_frame())
    reader.store.apply(moving(1, offset=1.0))
    reader.snapshot()

    reader.store.load(header_frame())  # a new mission: the store is cleared and the epoch moves
    forced = reader.snapshot()

    assert forced["k"] is True
    assert forced["e"] == 2


def test_weapons_are_left_out_when_the_block_disables_them():
    reader = make_reader(settings=ReaderSettings(sample_hz=0, weapons_enabled=False))
    reader.state = LIVE
    reader.store.load(header_frame())
    reader.store.apply(Frame(offset=1.0, updates=[ObjectUpdate(id=9, properties={
        "Type": "Weapon+Missile", "Name": "AIM-120", "Color": "Violet",
        "T": "0|0|1000|5000|-5000"})]))

    payload = reader.snapshot()
    assert payload["w"] == []
    assert 9 not in [track["id"] for track in payload["u"]]


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 4. Reconciliation: one client per RUNNING instance, and nothing else


def test_reconcile_opens_exactly_one_client_per_running_instance():
    telemetry = FakeTelemetry([], None)
    subject = make_service(Path("."), {"S1": running("S1"), "S2": stopped("S2")},
                           telemetry=telemetry)

    async def go():
        await subject.reconcile()
        await asyncio.sleep(0)
        await subject.reconcile()
        await asyncio.sleep(0)
        return subject._readers["S1"].running

    is_running = asyncio.run(go())

    assert set(subject._readers) == {"S1"}
    assert telemetry.opened == 1
    assert is_running


def test_no_client_is_opened_while_the_instance_is_not_running():
    instance = running("S1", status=Status.PAUSED)
    telemetry = FakeTelemetry([[]])
    subject = make_service(Path("."), {"S1": instance}, telemetry=telemetry)

    async def go():
        await subject.reconcile()
        await asyncio.sleep(0)
        return await subject.snapshot(instance.server)

    payload = asyncio.run(go())

    assert telemetry.opened == 0
    assert payload["st"] == OFFLINE
    assert "S1" not in subject._readers, "a reader nobody has read with is not created"
    assert subject._reasons["S1"] == OFFLINE


def test_no_client_is_opened_when_the_tacview_module_is_off():
    instance = running("S1", options=tacview_options(module=False))
    telemetry = FakeTelemetry([[]])
    subject = make_service(Path("."), {"S1": instance}, telemetry=telemetry)

    asyncio.run(subject.reconcile())

    assert telemetry.opened == 0
    assert subject._reasons["S1"] == TACVIEW_OFF


def test_no_client_is_opened_when_the_service_is_disabled_for_the_instance():
    telemetry = FakeTelemetry([[]])
    subject = make_service(Path("."), {"S1": running("S1")},
                           locals={"DEFAULT": {"enabled": False}}, telemetry=telemetry)

    asyncio.run(subject.reconcile())

    assert telemetry.opened == 0
    assert subject._reasons["S1"] == RADAR_OFF
    assert "S1" not in subject._readers


def test_a_host_override_stands_the_per_node_reader_down():
    """Routing telemetry to another host is a configuration change, not a code change."""
    telemetry = FakeTelemetry([[]])
    subject = make_service(Path("."), {"S1": running("S1")},
                           locals={"DEFAULT": {"enabled": True, "host": "192.0.2.10"}},
                           telemetry=telemetry)

    asyncio.run(subject.reconcile())

    assert telemetry.opened == 0
    assert subject._reasons["S1"] == IDLE


def test_a_stopped_instance_has_its_client_closed_and_its_store_kept():
    instance = running("S1")
    telemetry = FakeTelemetry([[moving(1)]])
    subject = make_service(Path("."), {"S1": instance}, telemetry=telemetry,
                           sleep=SleepRecorder())

    async def go():
        await subject.reconcile()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        reader = subject._readers["S1"]
        store = reader.store
        instance.server.status = Status.STOPPED
        await subject.reconcile()
        return reader, store

    reader, store = asyncio.run(go())

    assert not reader.running
    assert reader.state == OFFLINE
    assert subject._readers["S1"] is reader, "the reader (and its store) is kept for a restart"
    assert reader.store is store


def test_an_instance_that_comes_back_reuses_its_reader():
    instance = running("S1")
    telemetry = FakeTelemetry([[moving(1)], [moving(1)]])
    subject = make_service(Path("."), {"S1": instance}, telemetry=telemetry,
                           sleep=SleepRecorder())

    async def go():
        await subject.reconcile()
        await asyncio.sleep(0)
        reader = subject._readers["S1"]
        instance.server.status = Status.STOPPED
        await subject.reconcile()
        instance.server.status = Status.RUNNING
        await subject.reconcile()
        await asyncio.sleep(0)
        return reader, subject._readers["S1"] is reader, reader.running

    reader, kept, is_running = asyncio.run(go())

    assert kept, "a restarted instance reuses the reader it had"
    assert is_running
    assert telemetry.opened == 2


def test_a_changed_telemetry_port_replaces_the_client():
    """A client cannot be re-pointed, so a port change means a new reader."""
    instance = running("S1", port=42674)
    subject = make_service(Path("."), {"S1": instance}, telemetry=FakeTelemetry([[]]),
                           sleep=SleepRecorder())

    async def go():
        await subject.reconcile()
        await asyncio.sleep(0)
        first = subject._readers["S1"]
        instance.server.options = tacview_options(port=42690)
        await subject.reconcile()
        await asyncio.sleep(0)
        return first, subject._readers["S1"]

    first, second = asyncio.run(go())

    assert second is not first
    assert second.target.port == 42690
    assert not first.running


def test_an_instance_that_disappears_from_the_node_has_its_reader_closed():
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance}, telemetry=FakeTelemetry([[]]),
                           sleep=SleepRecorder())

    async def go():
        await subject.reconcile()
        await asyncio.sleep(0)
        reader = subject._readers["S1"]
        subject.node.instances = {}
        await subject.reconcile()
        return reader

    reader = asyncio.run(go())

    assert not reader.running
    assert reader.state == CLOSED
    assert "S1" not in subject._readers


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 5. Port and password resolution


def test_the_port_and_password_are_the_instance_tacview_options():
    instance = running("S1", port=42676, password="hunter2")
    subject = make_service(Path("."), {"S1": instance})

    options = telemetry_options(instance)
    assert options["tacviewRealTimeTelemetryPort"] == "42676"
    assert telemetry_enabled(options) is True
    assert subject._target({"enabled": True}, options) == Target(port=42676,
                                                                 password="hunter2")


def test_the_defaults_of_the_tacview_options_are_read_when_they_are_absent():
    """The extension always writes the block; a partial one still has to resolve."""
    subject = make_service(Path("."), {})

    assert subject._target({}, {}) == Target(port=42674, password=None)
    assert telemetry_enabled({}) is False, "no block means the plugin is not installed"


def test_a_radar_port_overrides_the_instances_telemetry_port():
    instance = running("S1", port=42676)
    subject = make_service(Path("."), {"S1": instance})

    assert subject._target({"port": 50000}, telemetry_options(instance)).port == 50000


def test_an_unparsable_port_falls_back_to_the_default():
    subject = make_service(Path("."), {})

    assert subject._target({}, {"tacviewRealTimeTelemetryPort": "not-a-port"}).port == 42674


def test_the_reader_key_is_the_instance_name():
    instance = running("S1")
    assert reader_key(instance.server) == "S1"
    assert reader_key(types.SimpleNamespace(name="Server Only")) == "Server Only"


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 6. Publishing: one pull per interval, single flight, keyframes, and a stale answer


def payload(count: int = 0, *, state: str = LIVE, keyframe: bool = True) -> dict:
    return {"e": 1, "st": state, "age": 0.0, "k": keyframe,
            "u": [{"id": object_id} for object_id in range(count)], "g": [], "w": []}


def test_a_frame_is_published_once_per_publish_interval():
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance})
    clock = Clock()
    subject._clock = clock
    calls: list[bool] = []

    async def pull(server, *, keyframe: bool = False):
        calls.append(keyframe)
        return payload(1, keyframe=keyframe)

    subject.snapshot = pull

    async def go():
        first = await subject.frame_for(instance.server)
        again = await subject.frame_for(instance.server)
        clock.now += 0.9
        still = await subject.frame_for(instance.server)
        clock.now += 0.2
        next_one = await subject.frame_for(instance.server)
        return first, again, still, next_one

    first, again, still, next_one = asyncio.run(go())

    assert first is again is still, "inside one interval every caller shares the cached frame"
    assert next_one is not first
    assert len(calls) == 2


def test_publish_hz_sets_the_interval():
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance},
                           locals={"DEFAULT": {"enabled": True, "publish_hz": 2}})
    clock = Clock()
    subject._clock = clock
    calls: list[bool] = []

    async def pull(server, *, keyframe: bool = False):
        calls.append(keyframe)
        return payload(0, keyframe=keyframe)

    subject.snapshot = pull

    async def go():
        await subject.frame_for(instance.server)
        clock.now += 0.4
        await subject.frame_for(instance.server)
        held = len(calls)
        clock.now += 0.2
        await subject.frame_for(instance.server)
        return held

    assert asyncio.run(go()) == 1
    assert len(calls) == 2


def test_single_flight_gives_n_callers_one_pull():
    """Ten viewers of one remote server must not cost ten pulls per tick."""
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance})
    clock = Clock()
    subject._clock = clock
    calls: list[bool] = []
    gate = asyncio.Event()

    async def slow(server, *, keyframe: bool = False):
        calls.append(keyframe)
        await gate.wait()
        return payload(2, keyframe=keyframe)

    subject.snapshot = slow

    async def go():
        tasks = [asyncio.create_task(subject.frame_for(instance.server)) for _ in range(8)]
        for _ in range(4):
            await asyncio.sleep(0)
        started = len(calls)
        gate.set()
        return started, await asyncio.gather(*tasks)

    started, frames = asyncio.run(go())

    assert started == 1, "the pull was already in flight when the other callers arrived"
    assert len(frames) == 8
    assert len({id(frame) for frame in frames}) == 1


def test_a_failing_pull_marks_the_store_stale_with_its_age():
    """A node that stops answering must not blank the map or raise at the caller."""
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance})
    clock = Clock()
    subject._clock = clock
    good = payload(3)

    async def works(server, *, keyframe: bool = False):
        return good

    subject.snapshot = works
    first = asyncio.run(subject.frame_for(instance.server, keyframe=True))
    assert first.state == LIVE and first.keyframe is True

    async def broken(server, *, keyframe: bool = False):
        raise ConnectionError("node is down")

    subject.snapshot = broken
    clock.now += 7.0
    stale = asyncio.run(subject.frame_for(instance.server))

    assert stale.state == STALE
    assert stale.age == pytest.approx(7.0, abs=0.1)
    assert stale.payload["u"] == good["u"], "the last picture keeps being served"
    assert stale.keyframe is False


def test_a_pull_that_never_worked_reports_unreachable():
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance})
    subject._clock = Clock()

    async def broken(server, *, keyframe: bool = False):
        raise TimeoutError("no answer")

    subject.snapshot = broken
    frame = asyncio.run(subject.frame_for(instance.server))

    assert frame.state == UNREACHABLE
    assert frame.payload["u"] == []


def test_a_keyframe_every_keyframe_ticks():
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance},
                           locals={"DEFAULT": {"enabled": True, "keyframe_ticks": 10,
                                               "publish_hz": 0}})
    clock = Clock()
    subject._clock = clock

    async def pull(server, *, keyframe: bool = False):
        return payload(1, keyframe=keyframe)

    subject.snapshot = pull

    async def go():
        frames = []
        for _ in range(25):
            clock.now += 1.0
            frames.append(await subject.frame_for(instance.server))
        return frames

    frames = asyncio.run(go())

    assert [frame.tick for frame in frames if frame.keyframe] == [0, 10, 20]
    assert frames[1].keyframe is False


def test_a_state_change_warns_once_on_the_publishing_side(caplog):
    """A node that stops answering warns when it stops, not on every tick after that."""
    instance = running("S1")
    subject = make_service(Path("."), {"S1": instance},
                           locals={"DEFAULT": {"enabled": True, "publish_hz": 0}})
    clock = Clock()
    subject._clock = clock

    async def works(server, *, keyframe: bool = False):
        return payload(1, keyframe=keyframe)

    async def broken(server, *, keyframe: bool = False):
        raise ConnectionError("node is down")

    async def go():
        subject.snapshot = works
        clock.now += 1.0
        frames = [await subject.frame_for(instance.server)]
        subject.snapshot = broken
        for _ in range(3):
            clock.now += 1.0
            frames.append(await subject.frame_for(instance.server))
        return frames

    with caplog.at_level(logging.WARNING, logger=radar_service.__name__):
        frames = asyncio.run(go())

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [frame.state for frame in frames] == [LIVE, STALE, STALE, STALE]
    assert len(warnings) == 1, "the change to stale warns once, the ticks after it do not"


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 7. The service starts and stops cleanly with no socket open


def test_the_service_starts_and_stops_without_opening_a_socket(tmp_path, caplog):
    instance = running("S1")
    telemetry = FakeTelemetry([[]])
    subject = make_service(tmp_path, {"S1": instance}, telemetry=telemetry,
                           sleep=SleepRecorder())

    async def go():
        # the registry sets this around ``start``; a single service is started the same way here
        subject._in_registry_cascade = True
        await subject.start()
        for _ in range(4):
            await asyncio.sleep(0)
        started = subject._readers["S1"].running
        await subject.stop()
        return started

    with caplog.at_level(logging.DEBUG, logger=radar_service.__name__):
        started = asyncio.run(go())

    assert started is True
    assert subject.running is False
    assert not subject._readers["S1"].running
    assert subject._readers["S1"].state == CLOSED
    assert telemetry.opened == 1
    assert any("reconcile running" in record.message for record in caplog.records)


def test_the_service_says_when_it_reads_nothing(tmp_path, caplog):
    """A service that reads nothing looks exactly like one that has stopped reading."""
    subject = make_service(tmp_path, {"S1": running("S1")},
                           locals={"DEFAULT": {"enabled": False}})

    with caplog.at_level(logging.WARNING, logger=radar_service.__name__):
        subject._report()

    assert any("no instance in services/radar.yaml has 'enabled: true'" in record.message
               for record in caplog.records)


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 8. Configuration and the documents


def test_instance_settings_merge_default_then_the_node_block_then_the_instance():
    config = {"DEFAULT": {"enabled": True, "sample_hz": 5, "publish_hz": 1},
              "node-1": {"S1": {"publish_hz": 2}}}

    assert instance_settings(config, "node-1", "S1") == {"enabled": True, "sample_hz": 5,
                                                         "publish_hz": 2}
    assert instance_settings(config, "node-1", "S2") == {"enabled": True, "sample_hz": 5,
                                                         "publish_hz": 1}


def test_the_settings_are_read_from_strings_and_clamped():
    settings = ReaderSettings.from_config({"sample_hz": "5", "publish_hz": "0.5",
                                           "keyframe_ticks": "10", "trail_seconds": "2",
                                           "weapons": {"ttl_seconds": "30", "max": "2000"}})

    assert settings.sample_hz == 5.0
    assert settings.publish_hz == 0.5
    assert settings.publish_interval == 2.0
    assert settings.keyframe_ticks == 10
    assert settings.weapon_max == 2000


def test_an_empty_frame_names_its_state():
    assert empty_payload(RADAR_OFF) == {"e": 0, "st": "radar off", "age": 0.0, "k": True,
                                        "u": [], "g": [], "w": [], "a": []}


SCHEMA_DIR = Path(__file__).resolve().parents[1] / "services" / "radar" / "schemas"
SERVICE_SCHEMA = SCHEMA_DIR / "radar_schema.yaml"
SAMPLE = Path(__file__).resolve().parents[1] / "samples" / "services" / "radar.yaml"


@pytest.fixture
def config_dir(tmp_path, monkeypatch):
    """The validator resolves nodes.yaml through ``COMMAND_LINE_ARGS.config``."""
    directory = tmp_path / "config"
    directory.mkdir()
    (directory / "servers.yaml").write_text("{}\n", encoding="utf-8")
    (directory / "nodes.yaml").write_text(
        "pytest:\n"
        "  public_ip: 127.0.0.1\n"
        "  instances:\n"
        "    DCS.dcs_serverrelease:\n"
        "      home: /home/dcs\n"
        "MyNode:\n"
        "  public_ip: 127.0.0.1\n"
        "  instances:\n"
        "    MyDCSInstance:\n"
        "      home: /home/dcs\n",
        encoding="utf-8")
    import core.commandline as commandline
    from core.utils import validators

    saved_instance = validators.NodeData._instance
    argv = types.SimpleNamespace(config=str(directory), node="pytest")
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS", argv, raising=False)
    monkeypatch.setattr(validators, "COMMAND_LINE_ARGS", argv, raising=False)
    validators.NodeData._instance = None
    yield directory
    validators.NodeData._instance = saved_instance


def test_the_schema_is_the_one_the_loader_globs(config_dir):
    """``Service.read_locals`` globs ``services/<name>/schemas/*.yaml``, so the file name matters."""
    assert [path.name for path in SCHEMA_DIR.glob("*.yaml")] == ["radar_schema.yaml"]


def test_the_schema_accepts_the_default_and_a_node_block(config_dir):
    from core.utils.configwrite import validate_against_schema

    validate_against_schema(
        "DEFAULT:\n"
        "  enabled: true\n"
        "  publish_hz: 1\n"
        "  weapons:\n"
        "    enabled: true\n"
        "    ttl_seconds: 30\n"
        "    max: 2000\n"
        "pytest:\n"
        "  DCS.dcs_serverrelease:\n"
        "    enabled: true\n"
        "    viewers:\n"
        "      unslotted: mission\n",
        [str(SERVICE_SCHEMA)],
        path=config_dir / "services" / "radar.yaml")


def test_the_schema_refuses_an_unknown_key(config_dir):
    """A typo must not silently disable the feature, so the schema is closed."""
    from core.utils.configwrite import ConfigValidationError, validate_against_schema

    with pytest.raises(ConfigValidationError) as refusal:
        validate_against_schema("DEFAULT:\n  publish_rate: 1\n", [str(SERVICE_SCHEMA)],
                                path=config_dir / "services" / "radar.yaml")
    said = f"{refusal.value.error_path}{refusal.value.errors}{refusal.value}"
    assert "publish_rate" in said


def test_the_schema_refuses_an_unknown_unslotted_view(config_dir):
    from core.utils.configwrite import ConfigValidationError, validate_against_schema

    with pytest.raises(ConfigValidationError):
        validate_against_schema("DEFAULT:\n  viewers:\n    unslotted: everything\n",
                                [str(SERVICE_SCHEMA)],
                                path=config_dir / "services" / "radar.yaml")


def test_the_sample_document_is_accepted_by_its_own_schema(config_dir):
    """An operator copies this file; a sample the schema refuses is worse than no sample."""
    from core.utils.configwrite import validate_against_schema

    validate_against_schema(SAMPLE.read_text(encoding="utf-8"), [str(SERVICE_SCHEMA)],
                            path=config_dir / "services" / "radar.yaml")


# ═════════════════════════════════════════════════════════════════════════════════════════════════
# 9. The start gate: the bake is spent only on a site that offers the page


def write_site(directory, nav: str, enabled: bool = True) -> None:
    """``site.yaml`` with one root site whose menu carries *nav*."""
    body = f"sites:\n  root:\n    slug: ''\n    nav: [{nav}]\n"
    if not enabled:
        body += "    enabled: false\n"
    (Path(directory) / "site.yaml").write_text(body, encoding="utf-8")


def baking(monkeypatch) -> list:
    """Replace ``BakeRunner`` with a double; returns the tiles roots it was handed."""
    roots: list = []

    class FakeRunner:
        def __init__(self, node, root, **kwargs):
            roots.append(root)

        def jobs(self):
            return []

        def installs(self):
            return [object()]

        async def ensure_all(self):
            return 0

    monkeypatch.setattr(radar_service, "BakeRunner", FakeRunner)
    return roots


def start_service(tmp_path, *, config_dir=None, locals: dict | None = None, **kwargs):
    """A service with one running instance, ready to be started in an ``asyncio.run`` body."""
    instance = running("S1")
    subject = make_service(tmp_path, {"S1": instance},
                           locals=locals if locals is not None
                           else {"DEFAULT": {"enabled": True}},
                           telemetry=FakeTelemetry([[]]), sleep=SleepRecorder(), **kwargs)
    if config_dir is not None:
        subject.node.config_dir = str(config_dir)
    subject._in_registry_cascade = True
    return subject


def test_a_site_that_does_not_offer_the_page_reads_nothing_and_bakes_nothing(tmp_path, caplog,
                                                                            monkeypatch):
    """The operator's report: no menu entry, no tiles, and no telemetry either."""
    write_site(tmp_path, "overview, leaderboard")
    roots = baking(monkeypatch)
    subject = start_service(tmp_path)

    async def go():
        await subject.start()
        for _ in range(3):
            await asyncio.sleep(0)
        return subject._idle, subject.schedule.is_running(), dict(subject._readers)

    with caplog.at_level(logging.DEBUG, logger=radar_service.__name__):
        idle, scheduled, readers = asyncio.run(go())

    assert idle is True
    assert subject._page_offered is False
    assert scheduled is False
    assert readers == {}
    assert roots == []
    assert subject._bake_task is None
    assert any("no enabled site offers the radar page" in record.message
               for record in caplog.records)


def test_no_site_file_reads_telemetry_and_bakes_nothing(tmp_path, caplog, monkeypatch):
    """A cluster node that holds no site block still reads its own instances."""
    roots = baking(monkeypatch)
    subject = start_service(tmp_path)

    async def go():
        await subject.start()
        for _ in range(4):
            await asyncio.sleep(0)
        # the reconcile retry must not bake on a guess either
        await subject.tick()
        started = subject._readers["S1"].running
        await subject.stop()
        return started

    with caplog.at_level(logging.DEBUG, logger=radar_service.__name__):
        started = asyncio.run(go())

    assert subject._page_offered is None
    assert subject._idle is False
    assert started is True
    assert subject._bake_task is None
    assert roots == []
    reasons = [record.message for record in caplog.records if "not baked" in record.message]
    assert len(reasons) == 1, "the reason must be said once, in one line"
    assert "there is no site file at" in reasons[0]
    assert str(tmp_path / "site.yaml") in reasons[0]


def test_an_unreadable_site_file_reads_telemetry_and_bakes_nothing(tmp_path, caplog, monkeypatch):
    (tmp_path / "site.yaml").write_text("sites: [this is not a map\n  - either\n", encoding="utf-8")
    roots = baking(monkeypatch)
    subject = start_service(tmp_path)

    async def go():
        await subject.start()
        for _ in range(4):
            await asyncio.sleep(0)
        started = subject._readers["S1"].running
        await subject.stop()
        return started

    with caplog.at_level(logging.DEBUG, logger=radar_service.__name__):
        started = asyncio.run(go())

    assert subject._page_offered is None
    assert started is True
    assert roots == []
    assert subject._bake_task is None
    reasons = [record.message for record in caplog.records if "not baked" in record.message]
    assert len(reasons) == 1
    assert "could not be read" in reasons[0]


def test_a_site_that_offers_the_page_bakes(tmp_path, monkeypatch):
    write_site(tmp_path, "overview, radar")
    roots = baking(monkeypatch)
    subject = start_service(tmp_path)

    async def go():
        await subject.start()
        for _ in range(3):
            await asyncio.sleep(0)
        started = subject._bake_task is not None
        await subject.stop()
        return started

    assert asyncio.run(go()) is True
    assert subject._page_offered is True
    assert roots and roots[0] == subject.tiles_root()


def test_a_site_that_offers_the_page_does_not_bake_when_auto_bake_is_off(tmp_path, monkeypatch):
    write_site(tmp_path, "overview, radar")
    roots = baking(monkeypatch)
    subject = start_service(tmp_path,
                            locals={"DEFAULT": {"enabled": True, "auto_bake": False}})

    async def go():
        await subject.start()
        for _ in range(3):
            await asyncio.sleep(0)
        await subject.tick()
        await subject.stop()

    asyncio.run(go())

    assert subject._page_offered is True
    assert subject._bake_task is None
    assert roots == []


def test_a_relative_config_dir_finds_the_site_file_from_another_cwd(tmp_path, monkeypatch,
                                                                   caplog):
    """``node.config_dir`` defaults to ``config``: resolved against the CWD it finds nothing."""
    install = tmp_path / "install"
    (install / "config").mkdir(parents=True)
    write_site(install / "config", "overview, radar")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setattr(radar_service, "REPO", install)
    roots = baking(monkeypatch)
    subject = start_service(tmp_path, config_dir="config")

    async def go():
        await subject.start()
        for _ in range(3):
            await asyncio.sleep(0)
        await subject.stop()

    with caplog.at_level(logging.INFO, logger=radar_service.__name__):
        asyncio.run(go())

    assert page_offered("config", "radar") is None, "the bare relative path misses the file"
    assert subject.config_root() == (install / "config").resolve()
    assert subject._page_offered is True
    assert roots and roots[0] == subject.tiles_root()
