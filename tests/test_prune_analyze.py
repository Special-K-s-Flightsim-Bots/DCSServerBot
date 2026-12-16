"""``/prune`` must leave the planner's statistics matching the rows the deletes left behind.

``plugins/admin/commands.py`` runs every plugin's ``prune(conn, days)`` on ONE pooled connection, and
that pool is transactional: ``core/data/impl/nodeimpl.py`` builds it without ``autocommit``. Each
prune therefore deletes inside the transaction the next plugin's deletes run in, so a statement that
raises poisons it — without a savepoint the first failed ``ANALYZE`` would abort every later plugin's
``DELETE`` and the run would end by rolling the whole prune back. Each ``ANALYZE`` therefore runs in
its own savepoint, and a failure is reported and skipped.

The pins: each plugin analyses exactly the tables its own ``DELETE`` removes rows from — plus, for
``mission``, the tables a ``DELETE FROM missions`` cascades into — after that delete, on the
connection it was handed; a prune that deletes nothing gains no statement; one failure neither stops
the remaining relations of its own plugin nor the plugins that follow.
"""
from __future__ import annotations

import logging
import re

import psycopg.errors
import pytest
from typing import cast

from plugins.funkman.commands import FunkMan
from plugins.gamemaster.commands import GameMaster
from plugins.greenieboard.commands import GreenieBoard
from plugins.mission.commands import Mission
from plugins.missionstats.commands import MissionStatistics
from plugins.userstats.commands import UserStatistics

from core.plugin import Plugin

_DAY = 10

#: The tables each plugin's ``prune()`` deletes from, in the order the ``ANALYZE`` pass names them.
_EXPECTED: dict[type, tuple[str, ...]] = {
    UserStatistics: ("statistics",),
    MissionStatistics: ("missionstats",),
    Mission: ("missions", "statistics", "missionstats"),
    GreenieBoard: ("traps",),
    FunkMan: ("bomb_runs", "strafe_runs"),
    GameMaster: ("campaigns",),
}

#: The tables a ``DELETE FROM missions`` removes rows from without naming them: the two plugins
#: holding a ``mission_id`` foreign key with ``ON DELETE CASCADE``.
_CASCADE: dict[type, tuple[str, ...]] = {
    Mission: ("statistics", "missionstats"),
}

#: Plugin order of one ``/prune`` run. The real order is the bot's cog order; the pins below hold in
#: any of them, and this one keeps the failures in the middle of the run for the loop test.
_ORDER: tuple[type, ...] = (UserStatistics, MissionStatistics, Mission, GreenieBoard, FunkMan, GameMaster)


# --------------------------------------------------------------------------------------- doubles

def _one_line(statement: str) -> str:
    return " ".join(statement.split())


def _relation_of(statement: str) -> str | None:
    """The relation an ``ANALYZE`` names, or ``None`` for anything else."""
    body = _one_line(statement).rstrip(";")
    match = re.fullmatch(r"ANALYZE (\w+)", body, flags=re.IGNORECASE)
    return match.group(1) if match else None


def _deleted_relation_of(statement: str) -> str | None:
    body = _one_line(statement).rstrip(";")
    match = re.fullmatch(r"DELETE FROM (\w+).*", body, flags=re.IGNORECASE | re.DOTALL)
    return match.group(1) if match else None


class _Savepoint:
    """A savepoint: entering it snapshots whether the transaction was already unusable."""

    def __init__(self, conn: "_FakeConnection") -> None:
        self.conn = conn
        self.aborted_on_entry = False

    async def __aenter__(self) -> "_FakeConnection":
        self.aborted_on_entry = self.conn.aborted
        self.conn.savepoints.append(self)
        return self.conn

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        if exc_type is not None:
            # ROLLBACK TO SAVEPOINT: the transaction is usable again, the deletes before it stand.
            self.conn.aborted = self.aborted_on_entry
        return False


class _FakeConnection:
    """A transactional connection that a failed statement poisons until a savepoint rolls back.

    ``psycopg`` raises ``InFailedSqlTransaction`` for every statement after a failure until the
    transaction is rolled back, which is the failure mode this file is about.
    """

    def __init__(self, fail_analyze: tuple[str, ...] = ()) -> None:
        self.fail_analyze = set(fail_analyze)
        self.statements: list[str] = []
        self.aborted = False
        self.savepoints: list[_Savepoint] = []

    def transaction(self) -> _Savepoint:
        return _Savepoint(self)

    async def execute(self, statement: str, params=None) -> None:
        if self.aborted:
            raise psycopg.errors.InFailedSqlTransaction("current transaction is aborted")
        self.statements.append(_one_line(statement))
        relation = _relation_of(statement)
        if relation in self.fail_analyze:
            self.aborted = True
            raise psycopg.errors.UndefinedTable(f'relation "{relation}" does not exist')

    # -- assertions helpers ---------------------------------------------------------------

    def analyze_relations(self) -> list[str]:
        return [relation for statement in self.statements
                if (relation := _relation_of(statement)) is not None]

    def deleted_relations(self) -> list[str]:
        return [relation for statement in self.statements
                if (relation := _deleted_relation_of(statement)) is not None]

    def index_of_first_analyze(self) -> int:
        return next(i for i, statement in enumerate(self.statements) if _relation_of(statement))

    def index_of_last_delete(self) -> int:
        return max(i for i, statement in enumerate(self.statements) if _deleted_relation_of(statement))


def _plugin(plugin_cls: type):
    """The prune callback without the cog machinery: it reads nothing but ``self.log``."""
    plugin = object.__new__(plugin_cls)
    plugin.log = logging.getLogger(f"tests.prune.{plugin_cls.__module__}")
    return plugin


async def _prune(plugin_cls: type, conn: _FakeConnection) -> None:
    await plugin_cls.prune(_plugin(plugin_cls), conn, _DAY)


# ------------------------------------------------------------------- the statement per plugin

@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_cls", list(_EXPECTED), ids=lambda cls: cls.__name__)
async def test_prune_analyzes_the_tables_its_delete_removed_rows_from(plugin_cls):
    conn = _FakeConnection()

    await _prune(plugin_cls, conn)

    cascade = _CASCADE.get(plugin_cls, ())
    assert conn.deleted_relations() == [table for table in _EXPECTED[plugin_cls] if table not in cascade], \
        "the prune removes rows from the missions themselves and, for mission, cascades into two tables"
    assert conn.analyze_relations() == list(_EXPECTED[plugin_cls]), \
        "one ANALYZE per table the DELETE touched, in the order the plugin names them"


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_cls", list(_EXPECTED), ids=lambda cls: cls.__name__)
async def test_the_analyze_runs_after_the_delete_on_the_connection_the_prune_was_handed(plugin_cls):
    handed, other = _FakeConnection(), _FakeConnection()

    await _prune(plugin_cls, handed)

    assert handed.index_of_first_analyze() > handed.index_of_last_delete(), \
        "the ANALYZE pass runs once the DELETE is done"
    assert handed.statements, "the prune ran on the connection it was handed"
    assert other.statements == [], "and on no other connection"


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_cls", list(_EXPECTED), ids=lambda cls: cls.__name__)
async def test_the_analyzed_tables_are_a_class_constant_the_pass_reads(plugin_cls):
    """One list, one consumer: nothing here retypes a table name at the call site."""
    assert plugin_cls.PRUNE_RELATIONS == _EXPECTED[plugin_cls]

    conn = _FakeConnection()
    await _prune(plugin_cls, conn)
    assert conn.analyze_relations() == [f"{table}" for table in plugin_cls.PRUNE_RELATIONS]


@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_cls", list(_EXPECTED), ids=lambda cls: cls.__name__)
async def test_a_plugin_analyzes_no_table_its_own_prune_does_not_delete_from(plugin_cls):
    """A prune that deletes nothing gains no statement: the pass walks the delete list, not a schema."""
    conn = _FakeConnection()

    await _prune(plugin_cls, conn)

    touched = set(conn.deleted_relations()) | set(_CASCADE.get(plugin_cls, ()))
    assert set(conn.analyze_relations()) <= touched, \
        f"the prune analysed a table it never deleted from: {set(conn.analyze_relations()) - touched}"


@pytest.mark.asyncio
async def test_an_empty_relation_list_issues_no_statement_at_all():
    """The guard the previous pin rests on: no relations in, no statement and no line out."""
    conn = _FakeConnection()

    await _plugin(GreenieBoard).analyze_relations(cast(psycopg.AsyncConnection, conn))

    assert conn.statements == []
    assert conn.savepoints == []


@pytest.mark.asyncio
async def test_a_plugin_that_declares_no_relations_issues_no_statement_at_all():
    """The base default is empty: a plugin without a ``prune()`` delete gains no statement."""
    plugin = object.__new__(Plugin)
    plugin.log = logging.getLogger("tests.prune.base")
    conn = _FakeConnection()

    await plugin.analyze_relations(cast(psycopg.AsyncConnection, conn), *plugin.PRUNE_RELATIONS)

    assert plugin.PRUNE_RELATIONS == ()
    assert conn.statements == []
    assert conn.savepoints == []


# --------------------------------------------------------------------------- the cascade check

def _cascaded_relations() -> set[str]:
    """Every table whose ``mission_id`` foreign key is ``ON DELETE CASCADE`` onto ``missions``."""
    from pathlib import Path

    plugins = Path(__file__).resolve().parent.parent / "plugins"
    pattern = re.compile(r"CREATE TABLE IF NOT EXISTS (\w+)\s*\((.*?)\);", re.DOTALL)
    cascaded: set[str] = set()
    for sql_file in plugins.glob("*/db/*.sql"):
        for table, body in pattern.findall(sql_file.read_text(encoding="utf-8")):
            if re.search(r"FOREIGN KEY \(mission_id\) REFERENCES missions \(id\) ON DELETE CASCADE", body):
                cascaded.add(table)
    return cascaded


def test_the_tables_mission_analyzes_beyond_missions_declare_the_cascading_foreign_key():
    """The two extra names are not a guess: each one declares the cascade in its plugin's schema."""
    cascaded = _cascaded_relations()
    assert set(_CASCADE[Mission]) <= cascaded, \
        "mission's prune analyses a table that does not cascade from missions"
    assert {"statistics", "missionstats"} == set(_CASCADE[Mission])


# ------------------------------------------------------------------------------- the log lines

@pytest.mark.asyncio
@pytest.mark.parametrize("plugin_cls", list(_EXPECTED), ids=lambda cls: cls.__name__)
async def test_the_pass_logs_one_debug_line_per_plugin_naming_its_tables_and_milliseconds(plugin_cls,
                                                                                          caplog):
    logger = f"tests.prune.{plugin_cls.__module__}"
    caplog.set_level(logging.DEBUG, logger=logger)

    await _prune(plugin_cls, _FakeConnection())

    lines = [record for record in caplog.records if "Analysed" in record.getMessage()]
    assert len(lines) == 1, f"one line per plugin, got {[r.getMessage() for r in lines]!r}"
    assert lines[0].levelno == logging.DEBUG
    line = lines[0].getMessage()
    for table in _EXPECTED[plugin_cls]:
        assert table in line, f"the line does not name {table}"
    assert line.count(" ms") == len(_EXPECTED[plugin_cls]), f"no milliseconds per table: {line!r}"
    assert not [record for record in caplog.records if record.levelno >= logging.INFO], \
        f"the pass must not log above DEBUG, got " \
        f"{[r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]!r}"


# ------------------------------------------------------- one failure must not stop the run

@pytest.mark.asyncio
async def test_a_failed_analyze_stops_neither_the_remaining_tables_nor_the_remaining_plugins(caplog):
    """The delete of every plugin still runs, and the transaction is still usable at the end."""
    caplog.set_level(logging.DEBUG)
    conn = _FakeConnection(fail_analyze=("missionstats", "campaigns"))

    for plugin_cls in _ORDER:
        await _prune(plugin_cls, conn)

    assert conn.aborted is False, "a failed ANALYZE must leave the prune's transaction usable"
    assert conn.deleted_relations() == ["statistics", "missionstats", "missions", "traps", "bomb_runs",
                                       "strafe_runs", "campaigns"], \
        "every plugin's DELETE ran, including the ones after the first failure"
    assert conn.analyze_relations() == ["statistics", "missionstats", "missions", "statistics",
                                       "missionstats", "traps", "bomb_runs", "strafe_runs", "campaigns"], \
        "every relation was attempted, failed or not"

    warnings = [record for record in caplog.records if "ANALYZE failed on" in record.getMessage()]
    failed = [relation for relation in ("missionstats", "campaigns")
              if any(relation in record.getMessage() for record in warnings)]
    assert failed == ["missionstats", "campaigns"], \
        f"both failures were reported, got {[r.getMessage() for r in warnings]!r}"
    assert all(record.levelno == logging.WARNING for record in warnings)
    assert not [record for record in caplog.records if record.levelno == logging.INFO], \
        "a failure is reported at WARNING, never at INFO"


@pytest.mark.asyncio
async def test_the_pass_after_a_failed_relation_still_logs_the_tables_it_did_analyze(caplog):
    caplog.set_level(logging.DEBUG, logger=f"tests.prune.{Mission.__module__}")
    conn = _FakeConnection(fail_analyze=("statistics",))

    await _prune(Mission, conn)

    lines = [record for record in caplog.records if "Analysed" in record.getMessage()]
    assert len(lines) == 1
    line = lines[0].getMessage()
    assert "missions" in line and "missionstats" in line
    assert "statistics" not in line, "a failed relation is not reported as analysed"
