"""Injected spawns: births with no initiator are counted, one burst raises one incident.

DCS raises ``S_EVENT_BIRTH`` without an ``initiator`` key for an object created outside the
mission. The counter is framework-free; the listener turns its finding into one row and one alert
that name candidates, never a suspect.
"""
from __future__ import annotations

import logging

from pathlib import Path

import pytest

from plugins.anticheat.detectors import SpawnWatch
from plugins.anticheat.listener import AnticheatEventListener

SERVER = "Open Conflict Server 1"

#: The payload a real server logged for every injected unit (mission time 513.524, id 15).
BIRTH = {"time": 513.524, "channel": "-1", "id": 15, "eventName": "S_EVENT_BIRTH",
         "command": "onMissionEvent"}


def birth(t: float = 513.524) -> dict:
    return {**BIRTH, "time": t}


def ordinary_birth(t: float = 513.524) -> dict:
    """What a mission's own spawn looks like: an initiator the script can name."""
    return {**birth(t), "initiator": {"type": "UNIT", "name": "Pilot-1", "coalition": 2,
                                      "group_name": "VFA-166_WOLF2", "unit_type": "FA-18C_hornet"}}


# ---------------------------------------------------------------- the counter

def feed_all(watch: SpawnWatch, times) -> list:
    """Feed births and confirm a finding the way the listener does on a delivered alert."""
    results = []
    for t in times:
        finding = watch.feed(t)
        if finding is not None:
            watch.confirm()
        results.append(finding)
    return results


def test_below_the_threshold_is_not_an_incident():
    watch = SpawnWatch()
    assert [watch.feed(500.0 + i * 0.5) for i in range(4)] == [None] * 4


def test_the_threshold_inside_the_window_is_one_finding():
    watch = SpawnWatch()
    results = [watch.feed(500.0 + i) for i in range(5)]
    findings = [finding for finding in results if finding is not None]
    assert len(findings) == 1, results
    finding = findings[0]
    assert finding.detector == "injected_spawn"
    assert finding.severity == "critical"
    assert finding.measured == {"events": 5, "window_s": 10.0}
    assert finding.expected == {"min_events": 5}
    assert "no initiator" in finding.detail
    assert watch.pending, "a raised finding waits for its alert before it is committed"
    watch.confirm()
    assert not watch.pending


def test_the_same_events_spread_past_the_window_are_not_an_incident():
    watch = SpawnWatch()
    assert [watch.feed(500.0 + i * 3.0) for i in range(5)] == [None] * 5


def test_a_second_burst_inside_the_cooldown_is_suppressed_and_one_after_it_is_not():
    watch = SpawnWatch()
    first = feed_all(watch, [500.0 + i for i in range(5)])
    assert sum(finding is not None for finding in first) == 1
    # 60 s later, well inside spawn_cooldown_s (120): the burst is absorbed
    second = feed_all(watch, [560.0 + i for i in range(5)])
    assert [finding for finding in second if finding is not None] == []
    # past the cooldown: counted again
    third = feed_all(watch, [700.0 + i for i in range(5)])
    assert sum(finding is not None for finding in third) == 1


def test_a_withdrawn_finding_refires_the_same_burst_on_the_next_birth():
    """An alert that never landed must not spend the burst: re-arm puts it back in play."""
    watch = SpawnWatch()
    for i in range(4):
        assert watch.feed(500.0 + i) is None
    finding = watch.feed(504.0)
    assert finding is not None
    watch.rearm()
    assert not watch.pending
    again = watch.feed(504.5)
    assert again is not None, "the un-alerted burst has to be able to fire again"
    assert again.measured["events"] >= 5


def test_the_mission_clock_going_backwards_restarts_the_count():
    watch = SpawnWatch()
    for i in range(4):
        watch.feed(500.0 + i)
    assert watch.feed(10.0) is None


# ---------------------------------------------------------------- the listener

class Store:
    """Stands in for ``apool``: records every statement the handler executes."""

    def __init__(self):
        self.calls = []

    def connection(self):
        store = self

        class Cursor:
            async def execute(self, sql, params=None):
                store.calls.append((" ".join(sql.split()), params))

            async def fetchone(self):
                return (1,)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Conn:
            def cursor(self):
                return Cursor()

            async def execute(self, sql, params=None):
                store.calls.append((" ".join(sql.split()), params))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return Conn()


class Alerts:
    def __init__(self):
        self.sent = []

    async def alert(self, **kwargs):
        self.sent.append(kwargs)


class Spectator:
    name = "Peeky"
    ucid = "spectator-ucid"
    ipaddr = "203.0.113.7"
    slot = -1


class Pilot:
    name = "203 | 5kid"
    ucid = "pilot-ucid"
    ipaddr = "203.0.113.8"
    slot = 3


class FakeServer:
    name = SERVER

    def get_active_players(self):
        return [Spectator(), Pilot()]


def build(store=None):
    listener = object.__new__(AnticheatEventListener)
    listener.plugin = type("P", (), {
        "get_config": staticmethod(lambda server, **kwargs: {"enabled": True})})()
    listener.states = {}
    listener.apool = store or Store()
    listener.log = logging.getLogger("test.anticheat.spawn")
    return listener


async def dispatch(listener, data):
    await AnticheatEventListener.onMissionEvent.callback(listener, FakeServer(), data)


@pytest.fixture
def bot_alert(monkeypatch):
    """Route ``BotService.alert`` of the listener onto a recorder."""
    import plugins.anticheat.listener as listener_module

    alerts = Alerts()

    class Bot:
        alert = staticmethod(alerts.alert)

    monkeypatch.setattr(listener_module.ServiceRegistry, "get", staticmethod(lambda _service: Bot))
    return alerts


@pytest.mark.asyncio
async def test_five_unattributed_births_record_one_incident_and_one_alert(bot_alert):
    listener = build()
    for index in range(5):
        await dispatch(listener, birth(513.5 + index * 0.1))

    inserts = [call for call in listener.apool.calls if call[0].startswith("INSERT INTO ac_incidents")]
    assert len(inserts) == 1, listener.apool.calls
    sql, params = inserts[0]
    server_name, detector, severity, mission_time, payload, detail = params
    assert (server_name, detector, severity) == (SERVER, "injected_spawn", "critical")
    assert mission_time == pytest.approx(513.9)
    candidates = payload.obj["candidates"]
    assert candidates == [{"name": "Peeky", "ucid": "spectator-ucid", "ipaddr": "203.0.113.7"}], candidates
    assert "no initiator" in detail

    assert len(bot_alert.sent) == 1, bot_alert.sent
    message = bot_alert.sent[0]["message"]
    assert "5 objects" in message
    assert "Peeky (spectator-ucid)" in message
    assert "203.0.113.7" not in message, "an unproven alert must not hand out a home address"
    assert "203 | 5kid" not in message, "a player in a unit is not a candidate"
    assert "candidates only, not proof" in message
    assert "nothing was sanctioned" in message

    # nothing is attributed to a player: no session, no evidence row, no flag
    assert [call for call in listener.apool.calls if "ac_flags" in call[0]] == []
    assert [call for call in listener.apool.calls if "ac_sessions" in call[0]] == []


@pytest.mark.asyncio
async def test_a_birth_with_an_initiator_feeds_nothing(bot_alert):
    listener = build()
    for index in range(4):
        await dispatch(listener, ordinary_birth(513.5 + index * 0.1))
    # an ordinary spawn never reaches the counter at all: no server state was even built
    assert listener.states == {}
    # and it does not count towards the threshold: four ordinary births plus one unattributed
    # birth is not a burst of five
    await dispatch(listener, birth(514.0))
    assert listener.apool.calls == []
    assert bot_alert.sent == []
    assert list(listener.states[SERVER].spawn.events) == [514.0]


#: The initiator of a late-activated mission group as the field log recorded it: ``id`` is the
#: Mission Editor unit id as a string, the unit's internal id lives in ``unit.id_``.
FIELD_INITIATOR = {"unit_name": "defenders#001-01", "id": "1000001",
                   "unit": {"id_": 16965633}, "group": {"id_": 1000000},
                   "unit_type": "T-55", "category": 2}


def mission_birth(initiator: dict, t: float = 513.524) -> dict:
    return {**birth(t), "initiator": initiator}


@pytest.mark.asyncio
async def test_field_sample_mission_owned_birth_is_not_counted(bot_alert):
    listener = build()
    await dispatch(listener, {**birth(513.5), "initiator": dict(FIELD_INITIATOR)})
    assert listener.states == {}, "a mission-owned late activation is not an injected spawn"
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("object_id", [16965633, 16965889, 16966145, 16966401, 16966657,
                                       1, 257, 513])
async def test_mission_owned_object_ids_with_low_byte_1_are_not_counted(bot_alert, object_id):
    """Mission-owned units carry an internal object id whose low byte is 1 (owner 1)."""
    listener = build()
    await dispatch(listener, mission_birth({"id": "1000001", "unit": {"id_": object_id}}, 513.5))
    assert listener.states == {}, "a mission-owned birth is not an injected spawn"
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("object_id", [1, 257, 513])
async def test_object_id_fallback_with_low_byte_1_is_not_counted(bot_alert, object_id):
    listener = build()
    await dispatch(listener, mission_birth({"id": "1000001", "object_id": object_id}, 513.5))
    assert listener.states == {}
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("object_id", [16965634, 2, 258])
async def test_object_ids_with_other_owner_bytes_are_counted(bot_alert, object_id):
    listener = build()
    await dispatch(listener, mission_birth({"id": "1000001", "unit": {"id_": object_id}}, 513.5))
    assert list(listener.states[SERVER].spawn.events) == [513.5]
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("initiator", [None, {}, {"id": None}, {"id": "257"}])
async def test_births_without_an_integer_id_are_counted_as_before(bot_alert, initiator):
    listener = build()
    payload = birth(513.5)
    if initiator is not None:
        payload = {**payload, "initiator": initiator}
    await dispatch(listener, payload)
    assert list(listener.states[SERVER].spawn.events) == [513.5]
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("initiator", [
    {"id": "1000001"},
    {"id": "16965633"},
    {"id": "1000001", "unit": {}},
    {"id": "1000001", "unit": {"id_": None}},
    {"id": "1000001", "unit": None},
    {"id": "1000001", "unit": {"id_": True}},
    {"id": "1000001", "unit": {"id_": "16965633"}},
    {"id": "1000001", "object_id": "513"},
])
async def test_births_without_an_integer_object_id_are_counted(bot_alert, initiator):
    """The ME id is a string and is never parsed for the owner check."""
    listener = build()
    await dispatch(listener, mission_birth(initiator, 513.5))
    assert list(listener.states[SERVER].spawn.events) == [513.5]
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_unattributed_birth_with_initiator_name_none_and_owner_id_1_is_no_finding(bot_alert):
    listener = build()
    await dispatch(listener, {**birth(513.5), "initiator": {"name": None, "unit": {"id_": 257}}})
    assert listener.states == {}
    assert listener.apool.calls == []
    assert bot_alert.sent == []


@pytest.mark.asyncio
async def test_a_second_burst_inside_the_cooldown_does_not_alert_again(bot_alert):
    listener = build()
    for index in range(5):
        await dispatch(listener, birth(513.5 + index * 0.1))
    for index in range(5):
        await dispatch(listener, birth(560.0 + index * 0.1))
    inserts = [call for call in listener.apool.calls if "ac_incidents" in call[0]]
    assert len(inserts) == 1
    assert len(bot_alert.sent) == 1


@pytest.mark.asyncio
async def test_an_unavailable_store_still_raises_the_alert(bot_alert):
    class BrokenStore(Store):
        def connection(self):
            raise RuntimeError("the database is down")

    listener = build(BrokenStore())
    for index in range(5):
        await dispatch(listener, birth(513.5 + index * 0.1))
    assert len(bot_alert.sent) == 1, "an admins alert must not depend on the row landing"


class FlakyAlerts:
    """Fails a set number of sends before it records any."""

    def __init__(self, failures: int = 1):
        self.failures = failures
        self.sent: list[dict] = []

    async def alert(self, **kwargs):
        if self.failures:
            self.failures -= 1
            raise RuntimeError("Discord hiccup")
        self.sent.append(kwargs)


@pytest.fixture
def flaky_alert(monkeypatch):
    import plugins.anticheat.listener as listener_module

    alerts = FlakyAlerts()

    class Bot:
        alert = staticmethod(alerts.alert)

    monkeypatch.setattr(listener_module.ServiceRegistry, "get", staticmethod(lambda _service: Bot))
    return alerts


@pytest.mark.asyncio
async def test_a_failed_alert_is_retried_on_the_next_birth_inside_the_cooldown(flaky_alert):
    """A Discord hiccup at the burst must not cost the alert for the whole cooldown."""
    listener = build()
    for index in range(5):
        await dispatch(listener, birth(513.5 + index * 0.1))
    # the send raised: the burst is still armed and no cooldown was started
    assert flaky_alert.sent == []
    state = listener.states[SERVER]
    assert state.spawn_alert is not None, "the finding has to survive a failed alert"
    assert not state.spawn.pending
    assert state.spawn.events, "the burst stays counted for the retry"

    # the next un-attributed birth, well inside spawn_cooldown_s (120 s), retries the alert
    await dispatch(listener, birth(520.0))
    assert len(flaky_alert.sent) == 1, "a row with no alert must not be the end state"
    assert "5 objects" in flaky_alert.sent[0]["message"]
    assert state.spawn_alert is None
    inserts = [call for call in listener.apool.calls if call[0].startswith("INSERT INTO ac_incidents")]
    assert len(inserts) == 1, "the retry re-sends the alert, it does not log a second row"

    # and the delivered alert now starts the cooldown
    for index in range(5):
        await dispatch(listener, birth(530.0 + index * 0.1))
    assert len(flaky_alert.sent) == 1
    inserts = [call for call in listener.apool.calls if call[0].startswith("INSERT INTO ac_incidents")]
    assert len(inserts) == 1


@pytest.mark.asyncio
async def test_a_birth_with_no_usable_mission_time_is_skipped(bot_alert, caplog):
    """Mission time and monotonic time are incommensurable: an untimed birth is not counted."""
    listener = build()
    caplog.set_level(logging.DEBUG, logger="test.anticheat.spawn")
    untimed = [
        {"eventName": "S_EVENT_BIRTH", "command": "onMissionEvent"},   # no "time" key at all
        birth(0.0),
        birth(-12.5),
        {**BIRTH, "time": "not-a-number"},
        {**BIRTH, "time": None},
    ]
    for payload in untimed:
        for _ in range(2):
            await dispatch(listener, payload)
    assert listener.apool.calls == [], "an untimed birth never reaches the store"
    assert bot_alert.sent == []
    assert "not counted" in caplog.text
    # none of them entered the window: four timed births are still four
    for index in range(4):
        await dispatch(listener, birth(513.5 + index * 0.1))
    assert listener.apool.calls == []
    events = list(listener.states[SERVER].spawn.events)
    assert len(events) == 4, events
    assert max(events) == pytest.approx(513.8)


# ---------------------------------------------------------------- the store


def _incident_columns() -> list[str]:
    """Column names of ``ac_incidents`` as the shipped DDL declares them."""
    import re
    from pathlib import Path

    text = Path(__file__).resolve().parent.parent / "plugins" / "anticheat" / "db" / "tables.sql"
    ddl = text.read_text(encoding="utf-8")
    block = re.search(r"CREATE TABLE IF NOT EXISTS ac_incidents \((.*?)\n\);", ddl, re.S)
    assert block, "tables.sql declares no ac_incidents table"
    columns = []
    for line in block.group(1).splitlines():
        line = line.strip().rstrip(",")
        if not line or line.upper().startswith("FOREIGN KEY"):
            continue
        columns.append(line.split()[0])
    return columns


def test_the_insert_names_only_columns_the_table_declares():
    declared = _incident_columns()
    assert declared == ["id", "server_name", "mission_name", "detector", "severity",
                        "mission_time", "created", "payload", "detail", "status"], declared
    inserted = ["server_name", "detector", "severity", "mission_time", "payload", "detail"]
    assert set(inserted) <= set(declared)
    assert "ucid" not in declared, "an unattributable incident must not be forced onto a player"


def test_the_table_is_server_scoped_and_cascades_with_the_server():
    from pathlib import Path

    ddl = (Path(__file__).resolve().parent.parent / "plugins" / "anticheat" / "db" / "tables.sql"
           ).read_text(encoding="utf-8")
    assert "FOREIGN KEY (server_name) REFERENCES servers (server_name)" in ddl
    assert "idx_ac_incidents_server ON ac_incidents(server_name, created)" in ddl


# ---------------------------------------------------------------- the version step

def repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def plugin_dir() -> Path:
    """``./plugins/<name>`` as core/plugin.py resolves it, name taken from the cog's module."""
    from plugins.anticheat.commands import Anticheat

    return repo_root() / 'plugins' / Anticheat.__module__.split('.')[-2]


def shipped_version() -> str:
    from plugins.anticheat import __version__

    return __version__


def previous_version(version: str) -> str:
    """The release before ``version``: core/plugin.py steps the revision one up per round."""
    ver, rev = version.split('.')
    return f'{ver}.{int(rev) - 1}'


def update_file(installed: str) -> Path:
    """The file core/plugin.py opens for a step out of ``installed``."""
    return plugin_dir() / 'db' / f'update_v{installed}.sql'


def statements(path: Path) -> list[str]:
    """Comments dropped, whitespace collapsed, every statement of a .sql file in order."""
    import sqlparse

    out = []
    for raw in sqlparse.split(path.read_text(encoding='utf-8')):
        body = "\n".join(line for line in raw.splitlines() if not line.strip().startswith('--'))
        normalized = " ".join(body.split()).rstrip(';')
        if normalized:
            out.append(normalized)
    return out


def incident_ddl(path: Path) -> list[str]:
    return [stmt for stmt in statements(path) if 'ac_incidents' in stmt]


def test_the_step_out_of_the_previous_version_is_a_db_update_file_that_exists():
    installed = previous_version(shipped_version())
    step = update_file(installed)
    assert step.is_file(), step
    # one round of the loop lands on the shipped version: 0.1 -> 0.2 needs no further step
    ver, rev = installed.split('.')
    assert f'{ver}.{int(rev) + 1}' == shipped_version()


def test_the_update_file_is_idempotent_and_cannot_drift_from_tables_sql():
    update = incident_ddl(update_file(previous_version(shipped_version())))
    assert len(update) == 2, update
    assert update[0].startswith('CREATE TABLE IF NOT EXISTS ac_incidents')
    assert update[1].startswith('CREATE INDEX IF NOT EXISTS idx_ac_incidents_server')
    for stmt in update:
        assert 'IF NOT EXISTS' in stmt, stmt
    # a re-run of the whole step creates nothing twice and changes nothing
    assert update == incident_ddl(plugin_dir() / 'db' / 'tables.sql')


def test_the_plugin_does_not_override_the_migrate_hook():
    from core import Plugin as BasePlugin
    from plugins.anticheat.commands import Anticheat

    assert 'migrate' not in Anticheat.__dict__
    assert Anticheat.migrate is BasePlugin.migrate

