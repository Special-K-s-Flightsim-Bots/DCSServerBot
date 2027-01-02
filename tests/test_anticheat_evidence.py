"""Evidence writes and the documented spawn defaults.

``ac_evidence.measured`` and ``ac_evidence.expected`` are JSONB, and psycopg has no dumper for a
plain ``dict``: the row is only writable when the value is wrapped in ``Jsonb``. These pins hold
both halves of that claim, plus the schema examples in step with the code defaults.
"""
from __future__ import annotations

import re
import sqlite3

from pathlib import Path

import psycopg
import pytest
import yaml

from psycopg import postgres
from psycopg.types.json import Jsonb, JsonbDumper

from plugins.anticheat import writes
from plugins.anticheat.detectors import DETECTOR_DEFAULTS
from plugins.anticheat.detectors import Finding

ROOT = Path(__file__).resolve().parent.parent
TABLES = ROOT / "plugins" / "anticheat" / "db" / "tables.sql"
SCHEMA = ROOT / "plugins" / "anticheat" / "schemas" / "anticheat_schema.yaml"


class Store:
    """Stands in for ``apool``: records every statement and the parameters it was handed."""

    def __init__(self):
        self.calls: list[tuple[str, tuple]] = []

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


def _adapters() -> psycopg.adapt.AdaptersMap:
    return psycopg.adapt.AdaptersMap(postgres.adapters)


def _refuses(value) -> None:
    """Resolve the dumper psycopg would need for this value as a TEXT parameter."""
    _adapters().get_dumper(type(value), 't')


# ---------------------------------------------------------------- the binding

def test_psycopg_refuses_a_raw_dict_and_accepts_jsonb():
    """The failure this pin guards against, before any code of ours is involved."""
    with pytest.raises(psycopg.ProgrammingError) as error:
        _adapters().get_dumper(dict, 't')
    assert "cannot adapt type 'dict'" in str(error.value)
    assert _adapters().get_dumper(Jsonb, 't') is JsonbDumper


@pytest.mark.asyncio
async def test_record_evidence_binds_jsonb_parameters():
    store = Store()
    finding = Finding(
        detector="fuel",
        severity="critical",
        detail="fuel rose by 0.2000 of capacity in the air with no tanker contact",
        measured={"fuel": 1.0, "baseline": 0.8, "rise": 0.2, "type": "FA-18C_hornet"},
        expected={"max_rise": 0.001, "allowed": "ground refuelling"},
    )
    await writes.record_evidence(store, 7, finding, 513.5)

    sql, params = store.calls[0]
    assert sql.startswith("INSERT INTO ac_evidence")
    session_id, detector, severity, mission_time, measured, expected, detail, evidence_ref = params
    assert (session_id, detector, severity, mission_time) == (7, "fuel", "critical", 513.5)
    assert isinstance(measured, Jsonb), f"a raw dict never reaches the column: {type(measured)}"
    assert isinstance(expected, Jsonb), f"a raw dict never reaches the column: {type(expected)}"
    assert measured.obj == finding.measured
    assert expected.obj == finding.expected
    assert (detail, evidence_ref) == (finding.detail, None)

    # every parameter of this insert is adaptable: the statement can actually run
    for value in params:
        _refuses(value)


@pytest.mark.asyncio
async def test_the_unwrapped_insert_fails_the_same_way_it_used_to():
    """The old parameter tuple is still refused, so the pin cannot go green by accident."""
    finding = Finding(detector="fuel", severity="critical", detail="x", measured={"rise": 0.2},
                      expected={"max_rise": 0.001})
    old = (7, finding.detector, finding.severity, 513.5, finding.measured, finding.expected,
           finding.detail, None)
    refused = []
    for value in old:
        try:
            _refuses(value)
        except psycopg.ProgrammingError:
            refused.append(type(value).__name__)
    assert refused == ["dict", "dict"], refused


@pytest.mark.asyncio
async def test_record_incident_binds_a_jsonb_payload():
    store = Store()
    finding = Finding(detector="injected_spawn", severity="critical", detail="x")
    await writes.record_incident(store, "Server 1", finding, 513.5, {"candidates": []})
    _sql, params = store.calls[0]
    assert isinstance(params[4], Jsonb), params[4]
    assert params[4].obj == {"candidates": []}


def _table_columns(name: str) -> str:
    ddl = TABLES.read_text(encoding="utf-8")
    block = re.search(rf"CREATE TABLE IF NOT EXISTS {name} \((.*?)\n\);", ddl, re.S)
    assert block, f"tables.sql declares no {name} table"
    return block.group(1)


def test_every_jsonb_column_of_the_evidence_path_is_declared_jsonb():
    """A TEXT column would let the raw-dict path back in without any pin going red."""
    evidence = _table_columns("ac_evidence")
    assert re.search(r"\bmeasured JSONB\b", evidence)
    assert re.search(r"\bexpected JSONB\b", evidence)
    assert re.search(r"\bpayload JSONB\b", _table_columns("ac_incidents"))


def test_the_screenshot_table_and_migration_carry_the_trigger_columns():
    columns = _table_columns("ac_screenshots")
    assert re.search(r"\bkind TEXT\b", columns)
    assert re.search(r"\bevidence_id INTEGER\b", columns)
    migration = "\n".join(path.read_text(encoding="utf-8")
                          for path in sorted((ROOT / "plugins" / "anticheat" / "db").glob(
                              "update_v*.sql")))
    assert "ADD COLUMN IF NOT EXISTS kind TEXT" in migration
    assert "ADD COLUMN IF NOT EXISTS evidence_id INTEGER" in migration


@pytest.mark.asyncio
async def test_insert_screenshot_binds_the_trigger_kind_and_evidence():
    store = Store()
    await writes.insert_screenshot(store, 7, "ucid-1", "/srv/x.png", 42.0,
                                   kind="detector", evidence_id=13)
    sql, params = store.calls[0]
    assert sql.startswith("INSERT INTO ac_screenshots (session_id, ucid, path, mission_time, "
                          "kind, evidence_id)")
    assert params == (7, "ucid-1", "/srv/x.png", 42.0, "detector", 13)


# ------------------------------------------------------- flag severity follows the evidence

class _SqlitePool:
    """Runs every statement ``writes`` issues against an in-memory SQLite database."""

    def __init__(self, connection: sqlite3.Connection):
        self._db = connection
        self.statements: list[tuple[str, tuple]] = []

    def connection(self):
        pool = self

        class Cursor:
            def __init__(self):
                self._one = None

            async def execute(self, sql, params=None):
                statement = " ".join(sql.split())
                pool.statements.append((statement, tuple(params or ())))
                runnable = statement.replace("%s", "?")
                runnable = runnable.replace("(now() AT TIME ZONE 'utc')", "CURRENT_TIMESTAMP")
                self._one = pool._db.execute(runnable, tuple(params or ())).fetchone()

            async def fetchone(self):
                return self._one

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        class Conn:
            def cursor(self):
                return Cursor()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        return Conn()


def _flag_db() -> tuple[sqlite3.Connection, _SqlitePool]:
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE players (ucid TEXT PRIMARY KEY, discord_id INTEGER, "
                       "name TEXT, last_seen TIMESTAMP)")
    connection.execute("CREATE TABLE ac_flags (id INTEGER PRIMARY KEY AUTOINCREMENT, "
                       "ucid TEXT, session_id INTEGER, severity TEXT, score REAL, "
                       "status TEXT DEFAULT 'open', note TEXT)")
    return connection, _SqlitePool(connection)


@pytest.mark.asyncio
async def test_open_flag_raises_a_statistical_flag_to_critical_on_a_later_critical_finding():
    connection, pool = _flag_db()
    await writes.open_flag(pool, "u1", 5, "statistical", 0.25, "first")
    await writes.open_flag(pool, "u1", 5, "critical", 1.0, "second")
    row = connection.execute(
        "SELECT severity, score, note FROM ac_flags WHERE ucid = 'u1'").fetchone()
    assert row == ("critical", 1.25, "first | second")
    assert connection.execute("SELECT COUNT(*) FROM ac_flags").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_open_flag_never_lowers_critical_to_statistical():
    connection, pool = _flag_db()
    await writes.open_flag(pool, "u1", 5, "critical", 1.0, "first")
    await writes.open_flag(pool, "u1", 5, "statistical", 0.25, "second")
    row = connection.execute(
        "SELECT severity, score, note FROM ac_flags WHERE ucid = 'u1'").fetchone()
    assert row == ("critical", 1.25, "first | second")


@pytest.mark.asyncio
async def test_open_flag_severity_is_stable_across_repeated_findings():
    connection, pool = _flag_db()
    await writes.open_flag(pool, "u1", 5, "statistical", 0.25, "one")
    await writes.open_flag(pool, "u1", 5, "critical", 1.0, "two")
    await writes.open_flag(pool, "u1", 5, "critical", 1.0, "three")
    await writes.open_flag(pool, "u1", 5, "statistical", 0.25, "four")
    row = connection.execute(
        "SELECT severity, score, note FROM ac_flags WHERE ucid = 'u1'").fetchone()
    assert row == ("critical", 2.5, "one | two | three | four")


@pytest.mark.asyncio
async def test_open_flag_inserts_the_incoming_severity_when_no_flag_is_open():
    connection, pool = _flag_db()
    flag_id = await writes.open_flag(pool, "u1", 5, "statistical", 0.25, "only")
    assert flag_id == 1
    row = connection.execute(
        "SELECT severity, score, note FROM ac_flags WHERE id = 1").fetchone()
    assert row == ("statistical", 0.25, "only")


# ---------------------------------------------------------------- the defaults

def test_the_schema_examples_match_the_spawn_defaults():
    defaults = DETECTOR_DEFAULTS["injected_spawn"]
    document = yaml.safe_load(SCHEMA.read_text(encoding="utf-8"))
    block = document["schema;element_schema"]["mapping"]["detectors"]["mapping"] \
        ["injected_spawn"]["mapping"]
    assert set(block) == set(defaults), (
        "the schema injected_spawn block and DETECTOR_DEFAULTS list different keys")
    for key in ("enabled", "alert"):
        assert key in block, f"the schema block lacks {key}"
        assert block[key]["example"].strip().lower() == str(defaults[key]).lower(), (
            f"{key}: schema example {block[key]['example']!r} != default {defaults[key]!r}")
    for key in ("window_s", "min_events", "cooldown_s"):
        assert key in block, f"the schema block lacks {key}"
        assert float(block[key]["example"]) == float(defaults[key]), (
            f"{key}: schema example {block[key]['example']!r} != default {defaults[key]!r}")
