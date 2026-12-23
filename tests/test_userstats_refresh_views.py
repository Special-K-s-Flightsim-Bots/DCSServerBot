"""The userstats hourly refresh must use the CONCURRENTLY form — one statement per ``execute()``, on
an autocommit connection — and only fall back to the locking form when PostgreSQL refuses. After the
refresh, on either path, the same connection runs ``ANALYZE`` over the views it just rewrote and the
base tables the reports aggregate.

``REFRESH MATERIALIZED VIEW CONCURRENTLY`` needs an autocommit connection (a transactional one
raises ``FeatureNotSupported`` by design) and refuses a multi-command string. The pool built in
``core/data/impl/nodeimpl.py`` is transactional by default, so the task switches the connection it
takes before the statement and puts it back afterwards. When the concurrent form still fails, the
non-concurrent refresh runs — one statement per call — on a transactional connection, and its
warning fires once per process rather than once per hourly tick.

The plugin owns every view the public site reads, so this file is the one place that pins the set:
``mv_statistics`` first (``mv_serverstats`` is built from it), then the server board's aggregate and
the site's own views. The same list drives the refresh statements and the ``ANALYZE`` pass; nothing
here retypes the names for the analyse half.
"""
from __future__ import annotations

import logging

from typing import cast

import psycopg
import psycopg.errors
import pytest

from plugins.userstats import commands
from plugins.userstats.commands import UserStatistics

_ORDER = (
    "mv_statistics",
    "mv_serverstats",
    "mv_player_first_seen",
    "mv_site_activity",
    "mv_site_pilots",
    "mv_site_pilot_totals",
    "mv_site_pilot_aircraft",
    "mv_site_missions",
    "mv_site_aircraft",
    "mv_site_hours",
)

_TABLES = ("statistics", "players", "missions")

_CONCURRENT = tuple(f"REFRESH MATERIALIZED VIEW CONCURRENTLY {view};" for view in _ORDER)
_LOCKING = tuple(f"REFRESH MATERIALIZED VIEW {view};" for view in _ORDER)
_ANALYZE = tuple(f"ANALYZE {relation};" for relation in (*_ORDER, *_TABLES))


# --------------------------------------------------------------------------------------- doubles

class _FakeConnection:
    """Records every execute() with the autocommit setting in force when it ran.

    Models the two PostgreSQL behaviours the analyse pass depends on: a failing statement outside a
    savepoint leaves the transaction aborted, so every later statement on it raises
    ``InFailedSqlTransaction`` until the block ends; a failing statement inside ``transaction()``
    rolls back to its savepoint alone and the connection stays usable.
    """

    def __init__(self, pool: "_FakePool") -> None:
        self.pool = pool
        self.autocommit = False
        self.executed: list[tuple[str, bool]] = []
        self.autocommit_calls: list[bool] = []
        self.savepoints: list[str] = []
        self.savepoint_depth = 0
        self.aborted = False

    async def set_autocommit(self, value: bool) -> None:
        self.autocommit_calls.append(value)
        self.autocommit = value

    def transaction(self) -> "_FakeTransaction":
        return _FakeTransaction(self)

    async def execute(self, statement: str) -> None:
        self.executed.append((statement, self.autocommit))
        if self.aborted:
            raise psycopg.errors.InFailedSqlTransaction(
                "current transaction is aborted, commands ignored until end of transaction block"
            )
        body = statement.strip().rstrip(";")
        failure: Exception | None = None
        if self.pool.refuse_concurrently and "CONCURRENTLY" in statement:
            failure = psycopg.errors.FeatureNotSupported(
                "REFRESH MATERIALIZED VIEW CONCURRENTLY cannot run inside a transaction block"
            )
        elif body.startswith("ANALYZE ") and body[len("ANALYZE "):] in self.pool.fail_analyze:
            failure = psycopg.errors.UndefinedTable(
                f'relation "{body[len("ANALYZE "):]}" does not exist'
            )
        if failure is None:
            return
        if not self.autocommit and self.savepoint_depth == 0:
            self.aborted = True
        raise failure


class _FakeTransaction:
    """``psycopg.AsyncConnection.transaction()``: a savepoint that absorbs its own failure."""

    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn
        self.rolled_back = False

    async def __aenter__(self) -> "_FakeTransaction":
        if self.conn.aborted:
            # PostgreSQL refuses to open a savepoint in an aborted transaction.
            raise psycopg.errors.InFailedSqlTransaction(
                "current transaction is aborted, commands ignored until end of transaction block"
            )
        self.conn.savepoint_depth += 1
        self.conn.savepoints.append(f"sp{self.conn.savepoint_depth}")
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.conn.savepoint_depth -= 1
        self.rolled_back = exc_type is not None
        return False


class _ConnectionContext:
    def __init__(self, pool: "_FakePool") -> None:
        self.pool = pool
        self.conn = _FakeConnection(pool)

    async def __aenter__(self) -> _FakeConnection:
        self.pool.connections.append(self.conn)
        return self.conn

    async def __aexit__(self, *exc_info) -> bool:
        return False


class _FakePool:
    def __init__(self, *, refuse_concurrently: bool = False,
                 fail_analyze: tuple[str, ...] = ()) -> None:
        self.refuse_concurrently = refuse_concurrently
        self.fail_analyze = fail_analyze
        self.connections: list[_FakeConnection] = []

    def connection(self) -> _ConnectionContext:
        return _ConnectionContext(self)


def _plugin(pool: _FakePool) -> UserStatistics:
    plugin = object.__new__(UserStatistics)
    plugin.apool = pool
    plugin.log = logging.getLogger("tests.userstats.refresh")
    return plugin


async def _run(plugin: UserStatistics) -> None:
    """The loop's callback without the scheduler machinery."""
    await UserStatistics.refresh_views.coro(plugin)


def _statements(conn: _FakeConnection) -> list[str]:
    return [statement for statement, _ in conn.executed]


def _refresh_statements(conn: _FakeConnection) -> list[str]:
    statements = [s for s in _statements(conn) if s.strip().startswith("REFRESH")]
    assert all(statement.count("REFRESH") == 1 for statement in statements), \
        f"each execute() must carry one REFRESH statement, got {statements!r}"
    return statements


def _analyze_statements(conn: _FakeConnection) -> list[str]:
    return [s for s in _statements(conn) if s.strip().startswith("ANALYZE")]


@pytest.fixture(autouse=True)
def _forget_previous_warnings(monkeypatch):
    """The once-per-process memo is module state; each test starts as a fresh process would."""
    monkeypatch.setattr(commands, "_refresh_fallback_warned", False)


# --------------------------------------------------------------------------- the concurrent path

@pytest.mark.asyncio
async def test_the_concurrent_path_issues_one_single_statement_execute_per_view():
    pool = _FakePool()
    await _run(_plugin(pool))

    assert len(pool.connections) == 1, "the happy path takes one pooled connection"
    conn = pool.connections[0]
    assert _refresh_statements(conn) == list(_CONCURRENT), \
        "mv_statistics first, then the server board and the aggregates the site reads"
    refresh_flags = [autocommit for statement, autocommit in conn.executed
                     if statement.strip().startswith("REFRESH")]
    assert all(refresh_flags), "REFRESH ... CONCURRENTLY must run on an autocommit connection"
    assert conn.autocommit_calls == [True, False], \
        "the connection is switched on for the refresh and restored for the pool"


@pytest.mark.asyncio
async def test_the_concurrent_path_does_not_run_a_multi_command_string():
    pool = _FakePool()
    await _run(_plugin(pool))

    conn = pool.connections[0]
    for statement, _ in conn.executed:
        body = statement.strip().rstrip(";")
        assert ";" not in body, f"one execute() must not carry several statements: {statement!r}"
        assert body.startswith("REFRESH MATERIALIZED VIEW CONCURRENTLY ") or \
            body.startswith("ANALYZE "), f"unexpected statement shape: {statement!r}"


# ------------------------------------------------------------------------------- the ANALYZE pass

@pytest.mark.asyncio
async def test_the_concurrent_path_analyzes_every_refreshed_view_and_the_three_base_tables():
    pool = _FakePool()
    await _run(_plugin(pool))

    conn = pool.connections[0]
    assert _analyze_statements(conn) == list(_ANALYZE), \
        "one ANALYZE per refreshed view, then statistics, players and missions"
    first_analyze = _statements(conn).index(list(_ANALYZE)[0])
    last_refresh = max(i for i, s in enumerate(_statements(conn)) if s.strip().startswith("REFRESH"))
    assert first_analyze > last_refresh, "the ANALYZE pass runs after the refresh block"


@pytest.mark.asyncio
async def test_the_analyze_pass_reads_its_view_names_from_the_refresh_list():
    """One list, two consumers: no second tuple of view names may exist in the module."""
    pool = _FakePool()
    await _run(_plugin(pool))

    assert commands._REFRESH_VIEWS == _ORDER
    assert commands._ANALYZE_TABLES == _TABLES
    expected = [f"ANALYZE {relation};"
                for relation in (*commands._REFRESH_VIEWS, *commands._ANALYZE_TABLES)]
    assert _analyze_statements(pool.connections[0]) == expected


@pytest.mark.asyncio
async def test_the_analyze_pass_runs_on_the_transactional_connection_after_the_reset():
    """ANALYZE is legal inside a transaction block, so the connection is not switched for it."""
    pool = _FakePool()
    await _run(_plugin(pool))

    conn = pool.connections[0]
    analyze_flags = [autocommit for statement, autocommit in conn.executed
                     if statement.strip().startswith("ANALYZE")]
    assert analyze_flags and not any(analyze_flags), \
        "the pass runs after the autocommit reset, on the pool's transactional default"
    assert conn.autocommit_calls == [True, False]


@pytest.mark.asyncio
async def test_the_analyze_pass_logs_one_debug_line_and_nothing_at_info(caplog):
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    pool = _FakePool()

    await _run(_plugin(pool))

    lines = [record for record in caplog.records if "Analysed" in record.getMessage()]
    assert len(lines) == 1, f"one pass, one line, got {[r.getMessage() for r in lines]!r}"
    assert lines[0].levelno == logging.DEBUG
    line = lines[0].getMessage()
    for relation in (*_ORDER, *_TABLES):
        assert relation in line, f"the pass line does not name {relation}"
    assert not [record for record in caplog.records if record.levelno >= logging.INFO], \
        f"the pass must not log above DEBUG, got " \
        f"{[r.getMessage() for r in caplog.records if r.levelno >= logging.INFO]!r}"


@pytest.mark.asyncio
@pytest.mark.parametrize("refuse_concurrently", [False, True])
async def test_one_failed_analyze_skips_neither_the_remaining_statements_nor_the_other_path(
        refuse_concurrently, caplog):
    """A missing relation must not take the hourly task (or the rest of the pass) down with it."""
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    pool = _FakePool(refuse_concurrently=refuse_concurrently, fail_analyze=("mv_statistics",))

    await _run(_plugin(pool))

    conn = pool.connections[-1]
    assert _analyze_statements(conn)[0] == "ANALYZE mv_statistics;"
    assert _analyze_statements(conn) == list(_ANALYZE), \
        "the failed statement must not skip the remaining relations"
    expected_refresh = list(_LOCKING if refuse_concurrently else _CONCURRENT)
    assert _refresh_statements(conn) == expected_refresh, "the refresh block still completed"

    warnings = [record for record in caplog.records if "ANALYZE failed on" in record.getMessage()]
    assert len(warnings) == 1, f"expected one ANALYZE warning, got {len(warnings)}"
    assert warnings[0].levelno == logging.WARNING
    assert "mv_statistics" in warnings[0].getMessage()


@pytest.mark.asyncio
async def test_the_analyze_warning_fires_once_per_plugin_instance(caplog):
    """The memo lives on the instance: two ticks of the same plugin warn once, not twice."""
    caplog.set_level(logging.WARNING, logger="tests.userstats.refresh")
    plugin = _plugin(_FakePool(fail_analyze=("players",)))

    await _run(plugin)
    await _run(plugin)

    warnings = [record for record in caplog.records if "ANALYZE failed on" in record.getMessage()]
    assert len(warnings) == 1, f"expected one ANALYZE warning per instance, got {len(warnings)}"


#: The relations the measured copy no longer had: the first used to silence all the others.
_MISSING = ("mv_site_pilot_totals", "mv_site_pilot_aircraft", "mv_site_missions", "mv_site_hours")


def _analyze_warnings(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if "ANALYZE failed on" in record.getMessage()]


@pytest.mark.asyncio
async def test_every_failing_relation_is_named_once_in_a_single_pass(caplog):
    """One broken relation must not hide the next one: each gets its own line, once."""
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    pool = _FakePool(fail_analyze=_MISSING)

    await _run(_plugin(pool))

    messages = _analyze_warnings(caplog)
    assert len(messages) == len(_MISSING), \
        f"four missing relations, four warnings — got {len(messages)}: {messages!r}"
    for relation in _MISSING:
        named = [message for message in messages if relation in message]
        assert len(named) == 1, f"{relation} must be named exactly once, got {named!r}"
    for record in caplog.records:
        if "ANALYZE failed on" in record.getMessage():
            assert record.levelno == logging.WARNING

    assert _analyze_statements(pool.connections[0]) == list(_ANALYZE), \
        "a failure still does not stop the remaining statements"


@pytest.mark.asyncio
async def test_the_debug_count_matches_the_relations_that_actually_succeeded(caplog):
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    pool = _FakePool(fail_analyze=_MISSING)

    await _run(_plugin(pool))

    expected = [relation for relation in (*_ORDER, *_TABLES) if relation not in _MISSING]
    lines = [record.getMessage() for record in caplog.records if "Analysed" in record.getMessage()]
    assert len(lines) == 1
    assert lines[0].startswith(f"Analysed {len(expected)} relations ")
    for relation in expected:
        assert relation in lines[0], f"the line does not name the analysed {relation}"
    for relation in _MISSING:
        assert relation not in lines[0], f"the line names the failed {relation} as analysed"


@pytest.mark.asyncio
async def test_two_consecutive_runs_over_two_broken_relations_warn_twice_not_four_times(caplog):
    """The memo is per relation and per instance: each is named once, a later tick stays quiet."""
    caplog.set_level(logging.WARNING, logger="tests.userstats.refresh")
    failing = ("players", "mv_site_hours")
    plugin = _plugin(_FakePool(fail_analyze=failing))

    await _run(plugin)
    first_run = len(_analyze_warnings(caplog))
    await _run(plugin)

    messages = _analyze_warnings(caplog)
    assert first_run == 2, f"one warning per broken relation in the first call, got {first_run}"
    assert len(messages) == 2, f"expected two warnings in total, got {len(messages)}: {messages!r}"

    # a THIRD, different relation still gets its own line on the second call
    plugin.apool = _FakePool(fail_analyze=("missions",))
    await _run(plugin)
    messages = _analyze_warnings(caplog)
    assert len(messages) == 3, f"a new broken relation must still be named, got {messages!r}"
    assert "missions" in messages[-1]


# -------------------------------------------------------- one savepoint per statement, not per pass

def _analysed_line(caplog) -> str:
    lines = [record.getMessage() for record in caplog.records if "Analysed" in record.getMessage()]
    assert len(lines) == 1, f"one pass, one line, got {lines!r}"
    return lines[0]


_TWO_RELATIONS = {"_REFRESH_VIEWS": ("mv_missing",), "_ANALYZE_TABLES": ("statistics",)}


def _two_relation_pass(monkeypatch) -> UserStatistics:
    """A pass over exactly two relations: one that does not exist, one that does."""
    for name, value in _TWO_RELATIONS.items():
        monkeypatch.setattr(commands, name, value)
    return _plugin(_FakePool())


async def _analyze_pass(plugin: UserStatistics, conn: _FakeConnection) -> None:
    """One pass of the plugin's analyse helper over the double standing in for the connection."""
    await plugin.analyze_relations(cast(psycopg.AsyncConnection, conn),
                                   *commands._REFRESH_VIEWS, *commands._ANALYZE_TABLES)


@pytest.mark.asyncio
async def test_a_missing_relation_costs_only_its_own_statement(monkeypatch, caplog):
    """(missing, real): the real one is analysed and counted, the failure rolls back alone."""
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    plugin = _two_relation_pass(monkeypatch)
    pool = _FakePool(fail_analyze=("mv_missing",))

    async with pool.connection() as conn:
        await _analyze_pass(plugin, conn)

    assert _analysed_line(caplog).startswith("Analysed 1 relations (statistics"), \
        "the relation after the missing one must still be analysed and counted"
    assert conn.savepoint_depth == 0, "every savepoint is closed before the pass returns"
    assert len(conn.savepoints) == 2, "one savepoint per statement, the failed one included"


@pytest.mark.asyncio
async def test_the_connection_is_usable_after_a_failed_statement(monkeypatch):
    """A rolled-back savepoint leaves no aborted transaction behind for the next tick."""
    plugin = _two_relation_pass(monkeypatch)
    pool = _FakePool(fail_analyze=("mv_missing",))

    async with pool.connection() as conn:
        await _analyze_pass(plugin, conn)
        await conn.execute("SELECT 1;")

    assert conn.aborted is False, "the pass left the connection in an aborted transaction"
    assert conn.executed[-1] == ("SELECT 1;", False), \
        "a plain statement must run on the connection the pass was handed"


@pytest.mark.asyncio
async def test_a_second_pass_on_the_same_connection_analyses_every_existing_relation(caplog):
    """The measured regression: the second call used to fail on every relation, first one included."""
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    plugin = _plugin(_FakePool())
    failing = ("mv_site_pilot_totals",)
    pool = _FakePool(fail_analyze=failing)
    expected = len(_ORDER) + len(_TABLES) - len(failing)

    async with pool.connection() as conn:
        await _analyze_pass(plugin, conn)
        await _analyze_pass(plugin, conn)

    lines = [record.getMessage() for record in caplog.records if "Analysed" in record.getMessage()]
    assert len(lines) == 2, f"two passes, two lines, got {lines!r}"
    for line in lines:
        assert line.startswith(f"Analysed {expected} relations "), line
    for relation in _ORDER + _TABLES:
        if relation not in failing:
            assert relation in lines[-1], f"the second pass did not analyse {relation}"


@pytest.mark.asyncio
async def test_a_broken_relation_is_named_once_across_two_passes_on_one_connection(caplog):
    """The warning set is per relation and survives the pass: no line is repeated on the next tick."""
    caplog.set_level(logging.WARNING, logger="tests.userstats.refresh")
    plugin = _plugin(_FakePool())
    failing = ("mv_site_pilot_totals", "mv_site_hours")
    pool = _FakePool(fail_analyze=failing)

    async with pool.connection() as conn:
        await _analyze_pass(plugin, conn)
        await _analyze_pass(plugin, conn)

    messages = _analyze_warnings(caplog)
    assert len(messages) == len(failing), \
        f"two broken relations, two warnings in total — got {len(messages)}: {messages!r}"
    for relation in failing:
        named = [message for message in messages if relation in message]
        assert len(named) == 1, f"{relation} must be named exactly once, got {named!r}"


# ----------------------------------------------------------------------------- the fallback path

@pytest.mark.asyncio
async def test_the_fallback_issues_one_single_statement_execute_per_view_on_a_transactional_connection():
    pool = _FakePool(refuse_concurrently=True)
    await _run(_plugin(pool))

    assert len(pool.connections) == 2, "the fallback takes a fresh pooled connection"
    first, fallback = pool.connections
    # the concurrent attempt failed on its first statement and never reached the second
    assert _refresh_statements(first) == [_CONCURRENT[0]]
    assert _analyze_statements(first) == [], "a failed refresh attempt analyses nothing"
    assert _refresh_statements(fallback) == list(_LOCKING), \
        "mv_statistics first, then the server board and the aggregates the site reads"
    assert all(not autocommit for statement, autocommit in fallback.executed
               if statement.strip().startswith("REFRESH")), \
        "the fallback stays on the pool's transactional default"
    assert fallback.autocommit_calls == [], "the fallback never switches the connection"
    assert fallback.autocommit is False
    assert first.autocommit is False, "the failed attempt restored its connection for the pool"


@pytest.mark.asyncio
async def test_the_fallback_analyzes_the_views_and_tables_it_refreshed():
    pool = _FakePool(refuse_concurrently=True)
    await _run(_plugin(pool))

    fallback = pool.connections[1]
    assert _analyze_statements(fallback) == list(_ANALYZE), \
        "the locking path analyses the same views and base tables"
    statements = _statements(fallback)
    assert statements.index(list(_ANALYZE)[0]) > statements.index(list(_LOCKING)[-1]), \
        "the pass runs after the last refresh statement"


@pytest.mark.asyncio
async def test_the_fallback_warns_once_per_process_across_two_runs(caplog):
    caplog.set_level(logging.WARNING, logger="tests.userstats.refresh")

    await _run(_plugin(_FakePool(refuse_concurrently=True)))
    await _run(_plugin(_FakePool(refuse_concurrently=True)))

    warnings = [record for record in caplog.records if "CONCURRENTLY is unavailable" in record.message]
    assert len(warnings) == 1, f"expected one fallback warning per process, got {len(warnings)}"
    assert warnings[0].levelno == logging.WARNING


# ------------------------------------------------------------------- the start-of-refresh line

def _refreshed_views(conn: _FakeConnection) -> set[str]:
    """The view names the connection's statements refreshed."""
    return {statement.split()[-1].rstrip(";") for statement in _refresh_statements(conn)}


@pytest.mark.asyncio
async def test_the_concurrent_path_logs_one_line_first_naming_the_views_and_the_mode(caplog):
    """A stall is found in the log only if the window is announced before the refresh runs.

    The line's LEVEL is the product's choice (it has moved between DEBUG and INFO), so this pin reads
    the announcement at DEBUG and asserts what a stall-hunter needs: one line, its mode, the views,
    and that it comes before the first refresh.
    """
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    pool = _FakePool()

    await _run(_plugin(pool))

    starts = [record for record in caplog.records
              if "Refreshing materialized views" in record.getMessage()]
    assert len(starts) == 1, f"one start line per tick, got {[r.getMessage() for r in starts]!r}"
    line = starts[0].getMessage()
    assert "concurrent" in line and "locking" not in line
    assert caplog.records[0] is starts[0], "the line is logged at the start, before any refresh ran"
    for view in _refreshed_views(pool.connections[0]):
        assert view in line, f"the start line does not name {view}"


@pytest.mark.asyncio
async def test_the_fallback_logs_its_own_start_line_with_the_locking_mode(caplog):
    caplog.set_level(logging.DEBUG, logger="tests.userstats.refresh")
    pool = _FakePool(refuse_concurrently=True)

    await _run(_plugin(pool))

    starts = [record for record in caplog.records
              if "Refreshing materialized views" in record.getMessage()]
    assert len(starts) == 2, f"one line per path taken, got {[r.getMessage() for r in starts]!r}"
    assert "concurrent" in starts[0].getMessage()
    locking = starts[1].getMessage()
    assert "locking" in locking and "concurrent" not in locking
    warning = next(r for r in caplog.records if r.levelno == logging.WARNING)
    assert caplog.records.index(starts[1]) == caplog.records.index(warning) + 1, \
        "the locking line is logged at the start of the fallback, right after the warning"
    for view in _refreshed_views(pool.connections[1]):
        assert view in locking, f"the fallback's start line does not name {view}"
