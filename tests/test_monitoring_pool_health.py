"""Pool health: a critical database pool is diagnosed on its OWN connection before it is reported.

``services/monitoring/poolhealth.py`` holds the pure verdict logic — connect errors and one
``pg_stat_activity`` snapshot become a cause and a single action. The service only does the I/O,
the debounce and the rendering, so every verdict is pinned here with constructed objects and no
database.

The pins cover: an out-of-connections connect error (which must NOT suggest a bigger pool), an
unreachable server, a leaked transaction, slow queries, a lock chain, an undersized pool, a server
at its ceiling, the federation pool (never assessed, never connected), the debounce, a pool that is
full without delaying anybody (a note, never a warning), a diagnosis that raises while the warning
still goes out, and the ``application_name`` every pool must carry.

The wording pins are parametrised over EVERY cause, so a verdict cannot ship without an
instruction, without naming the file or setting it takes, or with internal vocabulary in it.
"""

import ast
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from services.monitoring import poolhealth
from services.monitoring.poolhealth import (
    CAPACITY_SHARE,
    LEVEL_ALERT,
    LEVEL_NOTE,
    LEVEL_RECOVERY,
    LEVEL_WARN,
    LEAKED_TX_SECONDS,
    SLOW_QUERY_SECONDS,
    PoolState,
    classify_connect_error,
    interpret_activity,
    should_warn,
)
from services.monitoring.service import MonitoringService

LOGGER = "monitoring-poolhealth-test"
REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)

#: Every cause the module can return, so the wording pins cannot miss one.
CAUSES = (
    poolhealth.CAUSE_OUT_OF_CONNECTIONS,
    poolhealth.CAUSE_UNREACHABLE,
    poolhealth.CAUSE_LEAKED_TX,
    poolhealth.CAUSE_SLOW,
    poolhealth.CAUSE_LOCK,
    poolhealth.CAUSE_UNDERSIZED,
    poolhealth.CAUSE_AT_CAPACITY,
    poolhealth.CAUSE_NOT_ASSESSED,
)

#: Vocabulary the operator does not read in their own configuration.
JARGON = ("pg_stat_activity", "pid", "sqlstate", "idle in transaction", "backend", "asyncpg",
          "psycopg", "pool_timeout")

#: A message must name at least one of these, or it gives the operator nothing to edit.
#: ``main.yaml``'s database block is legacy: every install defines its connections in nodes.yaml.
EDIT_KEYS = ("nodes.yaml", "max_connections")

#: Both lines of one message stay under this many characters. A message names the config key that
#: fired and its value ("thresholds.Pool.warn_minutes" is 30 characters on its own), and the budget
#: it prints carries the sum of every pool the node runs, which the budget was raised for; the
#: Discord limit it guards is 2000.
MESSAGE_LIMIT = 900


# --- doubles -------------------------------------------------------------------------------

class _ConnectError(Exception):
    """A psycopg-style error carrying an optional SQLSTATE."""

    def __init__(self, message, sqlstate=None):
        super().__init__(message)
        self.sqlstate = sqlstate


class _Bot:
    """Records what the service sent, without a Discord client."""

    def __init__(self):
        self.audits: list[str] = []
        self.alerts: list[tuple] = []

    async def audit(self, message, **kwargs):
        self.audits.append(message)

    async def alert(self, title=None, message=None, **kwargs):
        self.alerts.append((title, message))


def _service(bot=None, config=None) -> MonitoringService:
    """The shipped service with only the attributes a pool check reads."""
    service = MonitoringService.__new__(MonitoringService)
    service.log = logging.getLogger(LOGGER)
    service.node = SimpleNamespace(name="NODE1")
    service.locals = {"DEFAULT": config or {}}
    service._bot = bot or _Bot()
    return service


def _session(pid, state, **fields):
    row = {"pid": pid, "state": state, "query": fields.pop("query", ""),
           "query_start": fields.pop("query_start", None),
           "state_change": fields.pop("state_change", None),
           "xact_start": fields.pop("xact_start", None),
           "wait_event_type": fields.pop("wait_event_type", None),
           "wait_event": fields.pop("wait_event", None),
           "blocking_pids": fields.pop("blocking_pids", [])}
    row.update(fields)
    return row


def _records(caplog):
    return [record for record in caplog.records if record.name == LOGGER]


def _level_records(caplog, levelno):
    """The records this module logged at exactly *levelno*."""
    return [record for record in _records(caplog) if record.levelno == levelno]


def _verdicts() -> dict:
    """One verdict per cause, each built from constructed rows and no database."""
    return {
        poolhealth.CAUSE_OUT_OF_CONNECTIONS: classify_connect_error(
            _ConnectError("FATAL: sorry, too many clients already", "53300")),
        poolhealth.CAUSE_UNREACHABLE: classify_connect_error(
            _ConnectError("could not connect to server: Connection refused", "08006")),
        poolhealth.CAUSE_LEAKED_TX: interpret_activity(
            [_session(42, "idle in transaction",
                      state_change=NOW - timedelta(minutes=4),
                      xact_start=NOW - timedelta(minutes=5), query="SELECT 1")],
            now=NOW, max_connections=200, pool_name="AsyncPool", pool_max=20),
        poolhealth.CAUSE_SLOW: interpret_activity(
            [_session(1, "active", query_start=NOW - timedelta(seconds=42),
                      query="SELECT slow_one")],
            now=NOW, max_connections=200, pool_name="AsyncPool", pool_max=20),
        poolhealth.CAUSE_LOCK: interpret_activity(
            [_session(9, "active", query_start=NOW - timedelta(seconds=2),
                      wait_event_type="Lock", wait_event="transactionid",
                      blocking_pids=[101, 202], query="UPDATE bans SET expired = true")],
            now=NOW, max_connections=200, pool_name="AsyncPool", pool_max=20),
        poolhealth.CAUSE_UNDERSIZED: interpret_activity(
            [_session(pid, "idle") for pid in range(1, 6)],
            now=NOW, max_connections=100, pool_name="AsyncPool", pool_max=20),
        poolhealth.CAUSE_AT_CAPACITY: interpret_activity(
            [_session(pid, "idle") for pid in range(1, 87)],
            now=NOW, max_connections=100, pool_name="AsyncPool", pool_max=20),
        poolhealth.CAUSE_NOT_ASSESSED: poolhealth.not_assessed(),
    }


VERDICTS = _verdicts()

#: The pool numbers the service measures, used to render a whole message.
PSTATS = {"pool_available": 0, "requests_queued": 7, "requests_wait_ms": 4200}


# --- 1 & 2: a connect error is the loudest verdict -----------------------------------------

def test_sqlstate_53300_is_out_of_connections_and_never_suggests_a_bigger_pool():
    verdict = classify_connect_error(
        _ConnectError("connection failed: FATAL: sorry, too many clients already", "53300"))

    assert verdict.cause == "out of connections"
    assert "raise max_connections" in verdict.render()
    assert "pool_max" not in verdict.action, \
        "a server out of connection slots must never be told to grow the pool"


def test_a_too_many_clients_message_is_recognised_without_a_sqlstate():
    verdict = classify_connect_error(_ConnectError("FATAL: too many clients already"))

    assert verdict.cause == "out of connections"
    assert "pool_max" not in verdict.action


def test_any_other_connect_error_is_database_unreachable():
    verdict = classify_connect_error(
        _ConnectError("could not connect to server: Connection refused", "08006"))

    assert verdict.cause == "database unreachable"
    assert "not answering" in verdict.render()
    assert "Connection refused" in verdict.render(), "the operator's own error text is carried"


# --- 3: a leaked transaction holds a connection --------------------------------------------

def test_idle_in_transaction_over_thirty_seconds_is_a_leaked_transaction():
    row = _session(42, "idle in transaction",
                   state_change=NOW - timedelta(seconds=95),
                   xact_start=NOW - timedelta(seconds=120),
                   query="BEGIN; SELECT * FROM players WHERE ucid = 'x';")
    verdict = interpret_activity([row], now=NOW, max_connections=200,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == "leaked transaction"
    rendered = verdict.render()
    assert "2 minutes" in rendered, "the age is carried, in plain minutes"
    assert "restart the bot" in rendered
    assert "SELECT" not in rendered, "only the slow-query verdict carries a statement"


def test_a_short_idle_in_transaction_is_not_reported_as_leaked():
    row = _session(42, "idle in transaction",
                   state_change=NOW - timedelta(seconds=LEAKED_TX_SECONDS - 5),
                   xact_start=NOW - timedelta(seconds=LEAKED_TX_SECONDS - 5))
    verdict = interpret_activity([row], now=NOW, max_connections=200,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause != "leaked transaction"


# --- 4: slow queries ------------------------------------------------------------------------

def test_slow_active_queries_name_the_longest_and_its_statement():
    rows = [
        _session(1, "active", query_start=NOW - timedelta(seconds=40), wait_event_type="IO",
                 wait_event="DataFileRead", query="SELECT slow_one"),
        _session(2, "active", query_start=NOW - timedelta(seconds=30), wait_event_type=None,
                 wait_event=None, query="SELECT slow_two"),
        _session(3, "active", query_start=NOW - timedelta(seconds=20), wait_event_type="Client",
                 wait_event="ClientRead", query="SELECT slow_three"),
        _session(4, "active", query_start=NOW - timedelta(seconds=15), wait_event_type=None,
                 wait_event=None, query="SELECT slow_four"),
    ]
    verdict = interpret_activity(rows, now=NOW, max_connections=200,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == "slow queries"
    rendered = verdict.render()
    assert "4 queries" in rendered, "the count is carried"
    assert "40 seconds" in rendered, "the longest query is the one named"
    assert "query: SELECT slow_one" in rendered, "the text is truncated and prefixed"
    assert "slow_four" not in rendered, "only the longest query is quoted"
    assert len(verdict.facts) == 1


def test_a_fast_active_query_alone_is_not_a_slow_query():
    row = _session(1, "active", query_start=NOW - timedelta(seconds=SLOW_QUERY_SECONDS - 5),
                   query="SELECT 1")
    verdict = interpret_activity([row], now=NOW, max_connections=200,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause != "slow queries"


# --- 5: a lock chain --------------------------------------------------------------------------

def test_a_lock_wait_says_how_long_the_request_waited():
    row = _session(9, "active", query_start=NOW - timedelta(seconds=2),
                   wait_event_type="Lock", wait_event="transactionid",
                   blocking_pids=[101, 202], query="UPDATE bans SET expired = true")
    verdict = interpret_activity([row], now=NOW, max_connections=200,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == "lock chain"
    rendered = verdict.render()
    assert "waited 2 seconds" in rendered
    assert "101" not in rendered, "an internal process id is not operator vocabulary"
    assert "restart the bot" in rendered


# --- 6 & 7: capacity vs undersized ----------------------------------------------------------

def test_short_sessions_under_the_capacity_share_suggest_a_bigger_pool():
    rows = [_session(pid, "idle") for pid in range(1, 6)]
    verdict = interpret_activity(rows, now=NOW, max_connections=100,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == "undersized pool"
    assert "nodes.yaml" in verdict.action
    assert "20 -> 40" in verdict.action, "the current value and the value to set"
    assert "main.yaml" not in verdict.action, "the legacy database block is not the place to edit"


def test_sessions_at_the_ceiling_refuse_to_suggest_a_bigger_pool():
    rows = [_session(pid, "idle") for pid in range(1, 82)]
    verdict = interpret_activity(rows, now=NOW, max_connections=100,
                                 pool_name="AsyncPool", pool_max=20)

    assert 82 / 100 > CAPACITY_SHARE
    assert verdict.cause == "server at capacity"
    assert "raise database.pool_max" not in verdict.action, \
        "a server near max_connections must not be told to grow the pool"
    assert "raise max_connections" in verdict.action


# --- 8: the federation pool is never assessed ------------------------------------------------

def test_cluster_pool_is_not_assessed_and_attempts_no_connection(monkeypatch):
    import services.monitoring.service as service_module

    attempted: list[tuple] = []
    monkeypatch.setattr(service_module.psycopg, "connect",
                        lambda *args, **kwargs: attempted.append((args, kwargs)))
    service = _service()
    pool = SimpleNamespace(name="ClusterPool", conninfo="postgresql://fed/db", max_size=4)

    verdict = asyncio.run(service.assess_pool("ClusterPool", pool))

    assert verdict is not None and "not checked" in verdict.render()
    assert "nodes.yaml" in verdict.render(), "the operator is pointed at cluster.url"
    assert attempted == [], "the federation database is a different DBMS; nothing is opened"


# --- 9: the debounce ------------------------------------------------------------------------

def test_three_zero_minutes_with_a_wait_warn_once_and_recovery_rearms():
    state = PoolState(warn_minutes=3)

    assert should_warn(state, available=0, wait_ms=0, minutes_zeroed=1) == (None, False)
    assert should_warn(state, available=0, wait_ms=40, minutes_zeroed=2) == (None, False)
    assert should_warn(state, available=0, wait_ms=40, minutes_zeroed=3) == (LEVEL_WARN, False)
    assert should_warn(state, available=0, wait_ms=40, minutes_zeroed=4) == (None, False), \
        "one message per incident: the fourth zero minute is silent"

    assert should_warn(state, available=2, wait_ms=0, minutes_zeroed=0) == (None, False)
    assert should_warn(state, available=2, wait_ms=0, minutes_zeroed=0) == (None, False)
    assert should_warn(state, available=2, wait_ms=0, minutes_zeroed=0) == (LEVEL_RECOVERY, True)

    assert should_warn(state, available=0, wait_ms=40, minutes_zeroed=1) == (None, False)
    assert should_warn(state, available=0, wait_ms=40, minutes_zeroed=2) == (None, False)
    assert should_warn(state, available=0, wait_ms=40, minutes_zeroed=3) == (LEVEL_WARN, False), \
        "after a full recovery the pool can warn again"


def test_a_wait_over_the_threshold_alerts_once_and_a_pool_timeout_counts_as_an_alert():
    state = PoolState(warn_minutes=3, alert_wait_ms=5000)

    assert should_warn(state, available=1, wait_ms=9000, minutes_zeroed=0) == (LEVEL_ALERT, False)
    assert should_warn(state, available=1, wait_ms=9000, minutes_zeroed=0) == (None, False)

    other = PoolState(warn_minutes=3, alert_wait_ms=5000)
    assert should_warn(other, available=1, wait_ms=0, minutes_zeroed=0,
                       pool_timeout=True) == (LEVEL_ALERT, False)


# --- 10: the warning is never held back by a failed diagnosis -------------------------------

def test_the_warning_is_delivered_when_the_diagnosis_raises(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    bot = _Bot()
    service = _service(bot=bot)

    async def boom(name, pool):
        raise TimeoutError("diagnosis timed out")

    service.assess_pool = boom
    pool = SimpleNamespace(name="AsyncPool", conninfo="postgresql://x/y", max_size=20)
    pstats = {"pool_available": 0, "requests_queued": 4, "requests_wait_ms": 40}

    async def drive():
        lines = []
        for _ in range(3):
            lines.append(await service.pool_health("AsyncPool", pool, dict(pstats)))
        return lines

    lines = asyncio.run(drive())

    warnings = [record for record in _records(caplog) if record.levelno == logging.WARNING]
    assert len(warnings) == 1, "the third zero minute warns exactly once"
    message = warnings[0].getMessage()
    assert "AsyncPool" in message and "NODE1" in message
    assert "diagnosis did not finish" in message, "a failed diagnosis is said, not invented"
    assert "Do this:" in message, "a message that ends without an instruction is a failure"
    assert bot.audits and "AsyncPool" in bot.audits[-1]
    assert lines[2] == message


# --- 11: every pool carries its own application_name ---------------------------------------

def _pool_calls(path: Path) -> list[ast.Call]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {"ConnectionPool", "AsyncConnectionPool"}
    return [node for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and ((isinstance(node.func, ast.Name) and node.func.id in names)
                 or (isinstance(node.func, ast.Attribute) and node.func.attr in names))]


def test_every_node_pool_is_built_with_an_application_name():
    calls = _pool_calls(REPO / "core/data/impl/nodeimpl.py")
    assert len(calls) == 3, "SyncPool, AsyncPool and ClusterPool"

    for call in calls:
        kwargs = next((kw.value for kw in call.keywords if kw.arg == "kwargs"), None)
        assert isinstance(kwargs, ast.Dict), "the connection arguments are a dict literal"
        entries = {key.value: value for key, value in zip(kwargs.keys, kwargs.values)}
        literal = entries.get("application_name")
        assert isinstance(literal, ast.JoinedStr), "application_name is an f-string"
        head = literal.values[0]
        assert isinstance(head, ast.Constant) and head.value == "DCSSB:"


def test_the_webservice_pool_is_built_with_an_application_name(monkeypatch):
    import services.webservice.db_pool as db_pool

    captured: dict = {}

    class _FakePool:
        closed = False
        check_connection = staticmethod(lambda conn: True)

        def __init__(self, **kwargs):
            captured.update(kwargs)

        async def open(self):
            return None

        async def close(self):
            return None

        def get_stats(self):
            return {}

    monkeypatch.setattr(db_pool, "AsyncConnectionPool", _FakePool)
    monkeypatch.setattr(db_pool.asyncio, "create_task", lambda coro: coro.close())
    monkeypatch.setattr(db_pool, "_pool", None)
    node = SimpleNamespace(
        name="NODE1",
        apool=SimpleNamespace(conninfo="postgresql://x/y"),
        locals={"database": {}},
        config={"database": {}},
    )

    asyncio.run(db_pool.start(node))

    assert captured["kwargs"]["application_name"] == "DCSSB:NODE1/WebServicePool"


def test_application_name_names_the_pool_for_the_activity_view():
    assert re.fullmatch(r"DCSSB:[^/]+/[A-Za-z]+", "DCSSB:NODE1/AsyncPool")


# --- 12: every message is written for the operator and ends with the exact edit -------------

def test_the_wording_pins_cover_every_cause_the_module_can_return():
    assert set(VERDICTS) == set(CAUSES), "a new cause needs its own wording and its own pin"


@pytest.mark.parametrize("cause", CAUSES)
def test_every_verdict_ends_with_the_edit_that_fixes_it(cause):
    rendered = VERDICTS[cause].render(pool="AsyncPool", node="NODE1")
    lines = rendered.splitlines()

    assert len(lines) == 2, f"{cause} is not the two-line shape: {rendered!r}"
    assert lines[1].startswith("Do this: "), f"{cause} gives the operator nothing to do"
    assert any(key in rendered for key in EDIT_KEYS), \
        f"{cause} names no file and no setting the operator can edit"


@pytest.mark.parametrize("cause", CAUSES)
def test_every_verdict_avoids_internal_vocabulary(cause):
    rendered = VERDICTS[cause].render(pool="AsyncPool", node="NODE1").lower()

    for word in JARGON:
        assert word not in rendered, f"{cause} speaks internal vocabulary: {word!r}"


@pytest.mark.parametrize("cause", CAUSES)
def test_every_verdict_names_the_pool_once_and_names_no_legacy_file(cause):
    rendered = VERDICTS[cause].render(pool="AsyncPool", node="NODE1")

    assert rendered.count("AsyncPool") == 1
    assert "NODE1" in rendered
    assert "main.yaml" not in rendered, "the legacy database block is not where the edit goes"


@pytest.mark.parametrize("cause", CAUSES)
@pytest.mark.parametrize("level", [LEVEL_WARN, LEVEL_ALERT])
def test_the_rendered_message_stays_below_the_character_limit(cause, level):
    service = _service()
    message = service.render_pool_message("AsyncPool", dict(PSTATS), level,
                                          PoolState(warn_minutes=3), VERDICTS[cause])

    assert len(message) < MESSAGE_LIMIT, f"{cause} renders {len(message)} characters"
    assert "Do this:" in message
    assert any(key in message for key in EDIT_KEYS)
    assert len(message.splitlines()) == 2


def test_a_message_without_a_diagnosis_still_ends_with_an_instruction():
    service = _service()
    pstats = {"pool_available": 0, "requests_queued": 7, "requests_wait_ms": 0}

    message = service.render_pool_message("AsyncPool", pstats, LEVEL_WARN,
                                          PoolState(warn_minutes=3), None)

    assert len(message.splitlines()) == 2
    assert message.splitlines()[1].startswith("Do this: ")
    assert "nodes.yaml" in message
    assert "main.yaml" not in message


def test_the_recovery_message_closes_the_incident_without_do_this():
    service = _service()
    pstats = {"pool_available": 4, "requests_queued": 0, "requests_wait_ms": 0}

    message = service.render_pool_message("AsyncPool", pstats, LEVEL_RECOVERY,
                                          PoolState(warn_minutes=3), None)

    assert len(message.splitlines()) == 2
    assert message.splitlines()[1] == "This message closes the incident.", message
    assert "Do this:" not in message
    assert "nothing" not in message


def test_the_recovery_message_ignores_the_configured_alert_template():
    service = _service()
    service.node = SimpleNamespace(name="NODE1")
    pstats = {"pool_available": 4, "requests_queued": 0, "requests_wait_ms": 0}

    message = service.render_pool_message("AsyncPool", pstats, LEVEL_RECOVERY,
                                          PoolState(warn_minutes=3), None,
                                          _shipped_template())

    assert message.splitlines()[1] == "This message closes the incident.", message
    assert "out of database connections" not in message
    assert "Do this:" not in message


def test_the_sample_pool_message_shows_the_two_line_shape():
    text = (REPO / "samples/services/monitoring.yaml").read_text(encoding="utf-8")
    line = next(row for row in text.splitlines()
                if row.lstrip().startswith("message:") and "{pool}" in row)

    assert "\\nDo this: " in line, "the sample message is two lines, the second an instruction"


def test_a_custom_template_gets_the_edit_with_the_node_already_filled_in():
    service = _service()
    text = (REPO / "samples/services/monitoring.yaml").read_text(encoding="utf-8")
    template = next(row for row in text.splitlines()
                    if row.lstrip().startswith("message:") and "{pool}" in row)
    template = template.split('"')[1].replace("\\n", "\n").replace("\\u2014", "\u2014")

    message = service.render_pool_message("AsyncPool", dict(PSTATS), LEVEL_WARN,
                                          PoolState(warn_minutes=3),
                                          VERDICTS[poolhealth.CAUSE_UNDERSIZED], template)

    assert "{node}" not in message and "{" not in message, "no placeholder survives formatting"
    assert "NODE1" in message.splitlines()[1]
    assert "20 -> 40" in message


# --- wiring: every written row is evaluated, and one failure costs only its own pool --------

def test_nodestats_assesses_each_pool_and_survives_one_failure(monkeypatch):
    import services.monitoring.service as service_module

    statements: list = []

    class _Conn:
        async def execute(self, statement, params):
            statements.append((statement, params))

    class _Apool:
        def connection(self):
            conn = _Conn()

            class _Ctx:
                async def __aenter__(self_inner):
                    return conn

                async def __aexit__(self_inner, *args):
                    return False

            return _Ctx()

    class _Pool:
        def __init__(self, name):
            self.name = name
            self.popped = False

        def get_stats(self):
            return {"pool_available": 0, "requests_queued": 2, "requests_wait_ms": 0}

        def pop_stats(self):
            self.popped = True

    service = _service()
    service.apool = _Apool()
    pools = [_Pool("AsyncPool"), _Pool("SyncPool")]
    service.stat_pools = lambda: [(pool.name, pool) for pool in pools]
    evaluated: list[str] = []

    async def assess(name, pool, pstats):
        if name == "AsyncPool":
            raise RuntimeError("the first pool's assessment fails on purpose")
        evaluated.append(name)

    service.pool_health = assess
    bus = SimpleNamespace(udp_server=SimpleNamespace(message_queue={}), loop=None)
    service.bus = bus
    monkeypatch.setattr(service_module.ServiceRegistry, "get", staticmethod(lambda cls: bus))

    async def drive():
        bus.loop = asyncio.get_running_loop()
        await service.nodestats()

    asyncio.run(drive())

    assert len(statements) == 2, "one INSERT per pool"
    assert all(pool.popped for pool in pools), "a written row resets the pool's counters"
    assert evaluated == ["SyncPool"], "a failing assessment must not cost the next pool"


# --- 13: a full pool that delayed nobody is not an alarm -----------------------------------

#: The live install the false alarm came from: 31 sessions of 200 allowed, one pool sized 10.
OWNER_POOL_MAX = 10
OWNER_PSTATS = {"pool_available": 0, "requests_queued": 2, "requests_wait_ms": 0}


def _owner_diagnosis():
    """The capacity comparison as the owner's server would produce it: 31 sessions of 200."""
    return interpret_activity([_session(pid, "idle") for pid in range(1, 32)],
                              now=NOW, max_connections=200, pool_name="AsyncPool",
                              pool_max=OWNER_POOL_MAX)


def _drive(service, minutes, pstats):
    """Feed the service *minutes* consecutive minutes of *pstats* and collect what it returned."""
    diagnosis = _owner_diagnosis()

    async def assess(name, pool):
        return diagnosis

    service.assess_pool = assess

    async def run():
        pool = SimpleNamespace(name="AsyncPool", conninfo="postgresql://x/y",
                               max_size=OWNER_POOL_MAX)
        return [await service.pool_health("AsyncPool", pool, dict(pstats))
                for _ in range(minutes)]

    return asyncio.run(run())


def test_a_wait_in_any_empty_minute_earns_the_warning():
    state = PoolState(warn_minutes=3)

    assert should_warn(state, available=0, wait_ms=40, minutes_zeroed=1) == (None, False)
    assert should_warn(state, available=0, wait_ms=0, minutes_zeroed=2) == (None, False)
    assert should_warn(state, available=0, wait_ms=0, minutes_zeroed=3) == (LEVEL_WARN, False), \
        "one minute with a wait already proves a caller was delayed"


def test_zero_wait_never_warns_however_long_the_pool_is_full():
    state = PoolState(warn_minutes=3)

    levels = [should_warn(state, available=0, wait_ms=0, minutes_zeroed=n)[0]
              for n in range(1, 7)]

    assert LEVEL_WARN not in levels, "a pool handing connections back in under a millisecond is healthy"
    assert levels.count(LEVEL_NOTE) == 1, "the empty-with-no-wait case is said once, at DEBUG"


def test_the_owner_case_full_for_three_minutes_with_no_wait_is_silent(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    bot = _Bot()
    service = _service(bot=bot)

    lines = _drive(service, 3, OWNER_PSTATS)

    assert lines == [None, None, None], "nothing was delayed, so the owner gets no message"
    assert _level_records(caplog, logging.WARNING) == []
    assert _level_records(caplog, logging.ERROR) == []
    assert bot.alerts == [] and bot.audits == [], "a false alarm never reaches Discord"


def test_a_forty_millisecond_wait_warns_and_leads_with_the_pools_own_numbers(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    bot = _Bot()
    service = _service(bot=bot)

    lines = _drive(service, 3, dict(OWNER_PSTATS, requests_wait_ms=40))

    warnings = _level_records(caplog, logging.WARNING)
    assert len(warnings) == 1, "the third minute with a wait warns exactly once"
    message = warnings[0].getMessage()
    assert lines[2] == message
    assert bot.audits[-1] == message

    first = message.splitlines()[0]
    assert first.startswith(
        "The pool has 10 connections and 2 requests had to wait for a connection in the last "
        "minute (0.0 s in total, 0.02 s each on average), for 3 consecutive minutes "
        "(thresholds.Pool.warn_minutes), mean wait 20 ms per queued request"), first
    subject = first.split(" \u2014 ")[0]
    assert "31 of 200" not in subject, "the server's session count is never the subject"
    assert "but the pool is sized" not in message
    assert "Not enough" not in message
    assert "the database itself has 31 of 200 connections in use" in message, \
        "the server's figure survives as the context of the advice"
    assert "10 -> 20" in message.splitlines()[1]


def test_a_wait_over_the_alert_threshold_still_alerts(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    bot = _Bot()
    service = _service(bot=bot)

    _drive(service, 1, dict(OWNER_PSTATS, requests_wait_ms=12000))

    alerts = _level_records(caplog, logging.ERROR)
    assert len(alerts) == 1
    assert len(bot.alerts) == 1
    assert bot.alerts[0][1].startswith(
        "The pool has 10 connections and 2 requests had to wait for a connection in the last "
        "minute (12.0 s in total, 6.00 s each on average), mean wait 6000 ms per queued request "
        "in the last minute, above thresholds.Pool.alert_wait_ms (5000)"), bot.alerts[0][1]


def test_a_full_pool_that_delays_nobody_is_noted_once_per_incident(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    service = _service(bot=_Bot())

    lines = _drive(service, 5, OWNER_PSTATS)

    assert lines == [None] * 5, "a note is logged, never returned as a message"
    notes = _level_records(caplog, logging.DEBUG)
    assert len(notes) == 1, "one DEBUG line per incident, not one per minute"
    assert "AsyncPool" in notes[0].getMessage()
    assert _level_records(caplog, logging.WARNING) == []


def test_the_undersized_case_offers_a_size_and_never_calls_the_pool_not_enough_when_nothing_waited():
    service = _service()

    message = service.render_pool_message("AsyncPool", dict(OWNER_PSTATS), LEVEL_WARN,
                                          PoolState(warn_minutes=3),
                                          VERDICTS[poolhealth.CAUSE_UNDERSIZED],
                                          pool_max=OWNER_POOL_MAX)

    assert len(message.splitlines()) == 2
    assert "Do this:" in message
    assert "nodes.yaml" in message
    assert "10 -> 20" in message, "the value to set is still there"
    lowered = message.lower()
    assert "not enough" not in lowered
    assert "too small" not in lowered
    assert "nothing needs to change" in lowered, "a full pool that delayed nobody demands no change"


# --- 14: the ceiling is the role's limit, not max_connections ------------------------------

#: The live install: a managed server that allows 40 connections while max_connections reads 1706.
ROLE_LIMIT = 40
CLOUD_MAX_CONNECTIONS = 1706
OWNER_NODES = 2


def _few_sessions(count=5):
    """Enough sessions to see the database, too few to be near any ceiling."""
    return [_session(pid, "idle") for pid in range(1, count + 1)]


def _rendered(verdict):
    return verdict.render(pool="AsyncPool", node="NODE1")


def test_a_role_limit_below_max_connections_is_the_ceiling_and_the_sentence_names_it():
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=CLOUD_MAX_CONNECTIONS,
                                 role_limit=ROLE_LIMIT, node_count=OWNER_NODES,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    rendered = _rendered(verdict)
    assert "the server allows 40 connections: your role's limit" in rendered, \
        "the ceiling's source is named when it is not max_connections"
    assert "1706" not in rendered, "the figure the owner never hits is not used"
    assert "20 -> 40" not in verdict.action, "40 is the whole database, not this pool"
    assert "one node may hold 18" in verdict.action, "two nodes share 40 - 3 reserved, so 18 each"
    assert "SyncPool 10 + WebServicePool 8" in verdict.action, \
        "the other pools that fill those 18 are named"
    assert "nodes.yaml" in verdict.action, "the edit names the file"


def test_an_unlimited_role_leaves_max_connections_in_charge():
    assert poolhealth.resolve_ceiling(200, -1) == (200, poolhealth.CEILING_MAX_CONNECTIONS)
    assert poolhealth.resolve_ceiling(200, 500) == (200, poolhealth.CEILING_MAX_CONNECTIONS), \
        "a role limit above max_connections is not the tighter of the two"

    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=200,
                                 role_limit=-1, node_count=1,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "your role's limit" not in verdict.action
    assert "20 -> 40" in verdict.action


def test_a_configured_connection_ceiling_beats_both_and_the_sentence_names_the_config():
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=CLOUD_MAX_CONNECTIONS,
                                 role_limit=200, connection_ceiling=ROLE_LIMIT,
                                 node_count=OWNER_NODES,
                                 pool_name="AsyncPool", pool_max=20)

    assert poolhealth.resolve_ceiling(CLOUD_MAX_CONNECTIONS, 200, ROLE_LIMIT) == \
        (ROLE_LIMIT, poolhealth.CEILING_CONFIG)
    rendered = _rendered(verdict)
    assert "connection_ceiling from config" in rendered
    assert "your role's limit" not in rendered, "the config override is the only source named"
    assert "1706" not in rendered
    assert "one node may hold 18" in verdict.action


def test_three_nodes_sharing_the_ceiling_are_told_the_per_node_figure():
    assert poolhealth.per_node_budget(ROLE_LIMIT, 3) == 12

    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=CLOUD_MAX_CONNECTIONS,
                                 role_limit=ROLE_LIMIT, node_count=3,
                                 pool_name="AsyncPool", pool_max=20)

    action = verdict.action
    assert "shared by 3 nodes" in action, "how many nodes share the connections is said"
    assert "one node may hold 12" in action, \
        f"the figure the reader can check is the node's share: {action!r}"
    assert "40" in action and "3 kept free" in action
    assert not re.search(r"database\.pool_max: \d+ -> \d+", action), \
        f"nothing is left for the async pool, so no value is offered: {action!r}"


def test_the_owner_case_renders_two_lines_under_the_message_budget():
    service = _service()
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=CLOUD_MAX_CONNECTIONS,
                                 role_limit=ROLE_LIMIT, node_count=3,
                                 pool_name="AsyncPool", pool_max=20)
    pstats = {"pool_available": 0, "requests_queued": 21, "requests_wait_ms": 10007}

    message = service.render_pool_message("AsyncPool", pstats, LEVEL_WARN,
                                          PoolState(warn_minutes=3), verdict, pool_max=20)

    assert len(message.splitlines()) == 2
    assert len(message) < MESSAGE_LIMIT, f"the owner's case renders {len(message)} characters"
    assert "Do this:" in message


def test_a_pool_that_fits_its_share_gets_no_ceiling_advice():
    assert poolhealth.per_node_budget(120, 3) == 39

    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=120,
                                 node_count=3, pool_name="AsyncPool", pool_max=10)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "10 -> 20" in verdict.action, "a raise that still fits is still offered"
    lowered = verdict.action.lower()
    for word in ("budget", "share", "kept free", "connection_ceiling", "your role's limit"):
        assert word not in lowered, f"a pool inside its budget is not lectured about the ceiling: {word!r}"


def test_the_pool_thresholds_read_the_connection_ceiling_from_config():
    service = _service(config={"thresholds": {"Pool": {"connection_ceiling": "40"}}})

    assert service.pool_thresholds()["connection_ceiling"] == ROLE_LIMIT


def test_the_connection_ceiling_defaults_to_the_read_ceiling_when_the_config_is_silent():
    service = _service(config={"thresholds": {"Pool": {"warn_minutes": 5}}})

    assert service.pool_thresholds()["connection_ceiling"] is None


def test_the_diagnosis_reads_the_role_limit_in_the_same_pass(monkeypatch):
    import services.monitoring.service as service_module

    statements: list[str] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params=None):
            self.statement = " ".join(statement.split())
            statements.append(self.statement)

        def fetchone(self):
            if "rolconnlimit" in self.statement:
                return {"max_connections": CLOUD_MAX_CONNECTIONS, "role_connection_limit": ROLE_LIMIT}
            return None

        def fetchall(self):
            return _few_sessions()

    class _Conn:
        autocommit = False

        def cursor(self, **kwargs):
            return _Cursor()

        def close(self):
            pass

    monkeypatch.setattr(service_module.psycopg, "connect", lambda *args, **kwargs: _Conn())
    service = _service()

    verdict = service._diagnose_sync("postgresql://x/y", "AsyncPool", 20, None, OWNER_NODES)

    assert len(statements) == 2, "one connection pass: the ceiling and the activity"
    assert "rolconnlimit" in statements[0] and "max_connections" in statements[0]
    assert "pg_stat_activity" in statements[1]
    assert "your role's limit" in _rendered(verdict)


def test_the_diagnosis_falls_back_to_max_connections_when_the_role_limit_cannot_be_read(monkeypatch):
    import services.monitoring.service as service_module

    statements: list[str] = []

    class _Cursor:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, statement, params=None):
            self.statement = " ".join(statement.split())
            statements.append(self.statement)
            if "rolconnlimit" in self.statement:
                raise service_module.psycopg.Error("permission denied for table pg_roles")

        def fetchone(self):
            return {"max_connections": 200}

        def fetchall(self):
            return _few_sessions()

    class _Conn:
        autocommit = False

        def cursor(self, **kwargs):
            return _Cursor()

        def close(self):
            pass

    monkeypatch.setattr(service_module.psycopg, "connect", lambda *args, **kwargs: _Conn())
    service = _service()

    verdict = service._diagnose_sync("postgresql://x/y", "AsyncPool", 20, None, 1)

    assert "pg_stat_activity" in statements[-1], "the activity is still read after the fallback"
    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "20 -> 40" in verdict.action
    assert "your role's limit" not in _rendered(verdict)


# --- 15: the action matches the ceiling's source, and the budget is named -------------------

#: The owner's own reading: 39 of the role's 40 connections, a pool sized 20.
OWNER_USED = 39


def _at_capacity(*, max_connections=None, role_limit=None, connection_ceiling=None,
                 node_count=1, pool_max=20, used=OWNER_USED, other_pools=None):
    """The owner's case as the diagnosis builds it, from a chosen ceiling source."""
    rows = [_session(pid, "idle") for pid in range(1, used + 1)]
    return interpret_activity(rows, now=NOW, max_connections=max_connections,
                              role_limit=role_limit, connection_ceiling=connection_ceiling,
                              node_count=node_count, pool_name="AsyncPool", pool_max=pool_max,
                              other_pools=other_pools)


def test_a_role_ceiling_sends_the_operator_to_the_role_not_to_a_config_key():
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                           node_count=OWNER_NODES)

    assert verdict.cause == poolhealth.CAUSE_AT_CAPACITY
    action = verdict.action
    assert "raise your database user's connection limit (currently 40)" in action
    assert "provider" in action, "the plan a managed server enforces is named too"
    assert "connection_ceiling" not in action, \
        "the owner never set that key; naming it sends them to a lever that does not exist"
    assert "max_connections" not in action


def test_a_max_connections_ceiling_names_max_connections_and_its_restart():
    verdict = _at_capacity(max_connections=100, used=85)

    assert verdict.cause == poolhealth.CAUSE_AT_CAPACITY
    action = verdict.action
    assert "raise max_connections in your Postgres configuration (currently 100)" in action
    assert "restart the database service" in action
    assert "connection_ceiling" not in action
    assert "your database user's" not in action


def test_a_configured_ceiling_names_the_connection_ceiling_key():
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=200,
                           connection_ceiling=ROLE_LIMIT)

    assert verdict.cause == poolhealth.CAUSE_AT_CAPACITY
    action = verdict.action
    assert "raise thresholds.Pool.connection_ceiling (currently 40)" in action
    assert "max_connections" not in action
    assert "your database user's" not in action


@pytest.mark.parametrize(("nodes", "offer"), [(2, 8), (3, 2)])
def test_the_lowering_half_names_the_budget_and_how_many_nodes_share_the_ceiling(nodes, offer):
    """Two nodes share 40 - 3 reserved; SyncPool 10 leaves 18 - 10 = 8, three nodes 12 - 10 = 2."""
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                           node_count=nodes, other_pools=poolhealth.NodePools(sync=10, web=0))

    action = verdict.action
    assert re.findall(r"database\.pool_max: \d+ -> (\d+)", action) == [str(offer)], \
        f"{nodes} nodes share 40 - 3 reserved and SyncPool takes 10 of it: {action!r}"
    assert f"shared by {nodes} nodes" in action
    assert action.endswith("A bigger bot pool makes this worse.")


def test_an_unreadable_node_count_invents_no_per_node_figure():
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                           node_count=None)

    action = verdict.action
    assert "share" in action, "the ceiling is still said to be shared, with no number"
    assert re.search(r"\d+\s+nodes?", action) is None, f"a node count was invented: {action!r}"
    assert "nodes.yaml > {node} > database.pool_max: 20 -> 19" in action, \
        f"the whole ceiling's spare less the other pools is 19: {action!r}"
    assert "no single pool may hold more than 37" in action, \
        f"the whole ceiling's spare is the only honest figure: {action!r}"
    assert "SyncPool 10 + WebServicePool 8" in action


def test_an_undersized_pool_beyond_its_share_is_given_the_budget_not_a_doubling():
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                           node_count=3, pool_max=12, used=5)

    assert poolhealth.per_node_budget(ROLE_LIMIT, 3) == 12
    assert 2 * 12 > poolhealth.per_node_budget(ROLE_LIMIT, 3), \
        "2x the pool no longer fits one node's share of 40"
    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "12 -> 24" not in verdict.action
    assert "one node may hold 12" in verdict.action, "the budget is named instead of a raise"
    assert "shared by 3 nodes" in verdict.action
    assert "Shrink nodes.yaml > {node} > database.pool_max_sync" in verdict.action, \
        "the pools that fill those 12 are the ones to shrink"


# --- 16: the message names the rule that fired, and its own threshold -----------------------
#
# warn_minutes 3 next to a message that arrives after ONE minute is only explicable when the
# message says which rule fired: alert_wait_ms passed in that single minute, so no dwell was ever
# due. Our own case: warn_minutes 3, the default 5000 ms alert threshold, one 12956 ms sample.

#: The owner's single sample: above the alert threshold, far below the warn dwell.
OWNER_WAIT_MS = 12956
OWNER_ALERT_PSTATS = {"pool_available": 0, "requests_queued": 2,
                      "requests_wait_ms": OWNER_WAIT_MS}
OWNER_ALERT_WARN_MINUTES = 3


def _render(level, pstats, verdict, template=None, *, warn_minutes=OWNER_ALERT_WARN_MINUTES,
            alert_wait_ms=poolhealth.DEFAULT_ALERT_WAIT_MS,
            pool_max=OWNER_POOL_MAX) -> str:
    """One message rendered by the shipped service, with the resolved thresholds in the state."""
    service = _service()
    state = PoolState(warn_minutes=warn_minutes, alert_wait_ms=alert_wait_ms)
    return service.render_pool_message("AsyncPool", dict(pstats), level, state, verdict,
                                       template, pool_max=pool_max)


def _shipped_template() -> str:
    """The pool message the sample configuration ships, as the loader reads it."""
    text = (REPO / "samples/services/monitoring.yaml").read_text(encoding="utf-8")
    row = next(line for line in text.splitlines()
               if line.lstrip().startswith("message:") and "{pool}" in line)
    return row.split('"')[1].replace("\\n", "\n")


def test_the_alert_names_alert_wait_ms_and_its_value_and_claims_no_dwell():
    message = _render(LEVEL_ALERT, OWNER_ALERT_PSTATS, _owner_diagnosis())
    first = message.splitlines()[0]
    lowered = message.lower()

    assert "thresholds.Pool.alert_wait_ms (5000)" in first, \
        f"the rule that fired is not named with its value: {first!r}"
    assert f"mean wait {OWNER_WAIT_MS // 2} ms per queued request in the last minute" in first, \
        "the sample the rule fired on is named as a per-request mean over one minute"
    assert "over 1 min" not in lowered, "one minute is not a duration that had to be met"
    assert "over 3 min" not in lowered and "3 consecutive minutes" not in lowered, \
        "no dwell is claimed for a level that never needed one"
    assert "warn_minutes" not in message, \
        "the warning's key did not fire here and must not be named as the reason"


def test_the_alert_after_the_owners_first_minute_arrives_naming_the_threshold(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    bot = _Bot()
    service = _service(bot=bot)

    lines = _drive(service, 1, dict(OWNER_PSTATS, requests_wait_ms=OWNER_WAIT_MS))

    assert lines[0] is not None, "one minute above alert_wait_ms alerts at once"
    message = _level_records(caplog, logging.ERROR)[0].getMessage()
    assert lines[0] == message and bot.alerts[0][1] == message
    assert "thresholds.Pool.alert_wait_ms (5000)" in message
    assert "over 1 min" not in message.lower()


def test_the_warning_names_warn_minutes_and_the_dwell_it_actually_waited_for(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    service = _service(bot=_Bot())

    _drive(service, 3, dict(OWNER_PSTATS, requests_wait_ms=40))

    message = _level_records(caplog, logging.WARNING)[0].getMessage()
    assert "for 3 consecutive minutes (thresholds.Pool.warn_minutes)" in message, \
        f"the dwell and its key are not named: {message!r}"
    assert "alert_wait_ms" not in message, "no alert rule fired in a warning message"


def test_a_warning_from_an_empty_final_minute_still_names_the_dwell(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    service = _service(bot=_Bot())

    _drive(service, 3, OWNER_PSTATS)

    notes = _level_records(caplog, logging.DEBUG)
    assert notes, "the no-wait incident is logged at DEBUG"
    assert "thresholds.Pool.warn_minutes" in notes[0].getMessage()
    assert _level_records(caplog, logging.WARNING) == []


def test_a_pool_timeout_alert_says_the_request_gave_up_and_names_no_wait(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    service = _service(bot=_Bot())

    lines = _drive(service, 1, dict(OWNER_PSTATS, requests_wait_ms=0, requests_errors=1))

    assert lines[0] is not None, "a PoolTimeout alerts with no wait and no dwell"
    message = lines[0]
    wait_alert = _render(LEVEL_ALERT, OWNER_ALERT_PSTATS, _owner_diagnosis())

    assert message.splitlines()[0] != wait_alert.splitlines()[0], \
        "a timeout and a long wait are different events and read differently"
    assert "a request gave up waiting for a connection" in message
    assert "timed out" in message, "the timeout is named"
    assert "longest wait" not in message, "no caller waited, so no wait figure is claimed"
    assert "over 1 min" not in message.lower()


def test_the_no_wait_message_borrows_no_trigger_wording():
    message = _render(LEVEL_WARN, {"pool_available": 0, "requests_queued": 0,
                                   "requests_wait_ms": 0},
                      VERDICTS[poolhealth.CAUSE_UNDERSIZED])

    assert "The pool ran at its maximum and no request had to wait for a connection" in message
    assert "longest wait" not in message, "nobody waited, so no wait is claimed"
    assert "alert_wait_ms" not in message


def test_a_customised_template_with_only_the_old_placeholders_still_renders():
    old = ("{pool} on {node} is out of database connections: {available} free, {queued} "
           "requests waiting, {wait_ms} ms longest wait over {duration}\n"
           "Do this: {action}\n{happened} / {verdict}")

    warned = _render(LEVEL_WARN, dict(OWNER_PSTATS, requests_wait_ms=40),
                     _owner_diagnosis(), old)
    alerted = _render(LEVEL_ALERT, OWNER_ALERT_PSTATS, _owner_diagnosis(), old)

    assert "{" not in warned and "{" not in alerted, "no placeholder may survive formatting"
    assert warned.splitlines()[1].startswith("Do this: ")
    assert "AsyncPool" in warned and "NODE1" in warned
    assert f"{OWNER_WAIT_MS}" in alerted
    assert "over 3 consecutive minutes" in warned, \
        "{duration} still fills, and now names the dwell a warning waited for"
    assert "over the last minute" in alerted, \
        "{duration} still fills for an alert, and names the one minute it was measured over"


def test_the_shipped_sample_template_names_the_trigger_for_the_owners_case():
    message = _render(LEVEL_ALERT, OWNER_ALERT_PSTATS, _owner_diagnosis(), _shipped_template())

    assert "{" not in message, "the shipped template renders without a KeyError"
    first = message.splitlines()[0]
    assert first.startswith(
        "AsyncPool on NODE1 is out of database connections: The pool has 10 connections and "
        "2 requests had to wait for a connection in the last minute (13.0 s in total, "
        "6.48 s each on average), mean wait 6478 ms per queued request in the last minute, "
        "above thresholds.Pool.alert_wait_ms (5000)"), first
    assert "3 consecutive minutes" not in first, "the warn dwell is not borrowed by an alert"


def test_the_shipped_sample_template_names_the_dwell_for_a_warning():
    message = _render(LEVEL_WARN, dict(OWNER_PSTATS, requests_wait_ms=40),
                      _owner_diagnosis(), _shipped_template())

    first = message.splitlines()[0]
    assert "for 3 consecutive minutes (thresholds.Pool.warn_minutes)" in first, first
    assert "alert_wait_ms" not in first


# --- 17: the budget counts every pool the node runs, not just database.pool_max --------------
#
# A node does not hold one pool. The at-capacity advice divided 40 - 3 by the node count and told
# the owner to set pool_max 18 — while his node also ran SyncPool 10 and WebServicePool 8, so one
# node alone asked for 40 and two nodes for 80. The budget is the node's, and pool_max only gets
# what the other pools leave of it.

#: The owner's node: SyncPool 10 and the webservice's pool 8, no federation.
OWNER_POOLS = poolhealth.NodePools(sync=10, cluster=0, web=8)
#: A node whose other pools are small enough to leave room for the async pool.
ROOMY_POOLS = poolhealth.NodePools(sync=4, cluster=0, web=4)


def test_the_budget_subtracts_every_other_pool_from_the_nodes_share():
    budget = poolhealth.node_budget(ROLE_LIMIT, OWNER_NODES, OWNER_POOLS)

    assert budget.budget == 18, "40 - 3 reserved, shared by 2 nodes"
    assert budget.pools.total() == 18, "SyncPool 10 + WebServicePool 8"
    assert budget.offer == 0, "the other pools alone fill the node's share"


def test_a_smaller_set_of_other_pools_leaves_that_much_for_the_async_pool():
    budget = poolhealth.node_budget(ROLE_LIMIT, OWNER_NODES, ROOMY_POOLS)

    assert budget.budget == 18
    assert budget.pools.total() == 8
    assert budget.offer == 10, "18 node budget - SyncPool 4 - WebServicePool 4"


def test_the_cluster_pool_is_counted_only_when_federation_is_configured():
    federated = poolhealth.NodePools(sync=10, cluster=10, web=8)
    plain = poolhealth.NodePools(sync=10, cluster=0, web=8)

    assert "ClusterPool 10" in federated.sentence()
    assert "ClusterPool" not in plain.sentence()
    assert federated.total() == plain.total() + 10
    assert poolhealth.node_budget(40, 2, federated).offer < 0, \
        "40 - 3 shared by 2 nodes is 18, and the federated node's other pools ask for 28"
    assert poolhealth.node_budget(40, 2, plain).offer == 0


def test_an_offer_of_zero_says_the_other_pools_fill_the_budget_and_never_grows_pool_max():
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                           node_count=OWNER_NODES)

    assert verdict.cause == poolhealth.CAUSE_AT_CAPACITY
    action = verdict.action
    assert "SyncPool 10" in action and "WebServicePool 8" in action, \
        f"the pools that fill the budget are not named: {action!r}"
    assert "database.pool_max_sync" in action, "the operator is told which key shrinks them"
    assert re.search(r"database\.pool_max: \d+ -> \d+", action) is None, \
        f"no pool_max value can fit; offering one is the wrong advice: {action!r}"
    assert action.endswith("A bigger bot pool makes this worse.")


def test_an_undersized_pool_is_not_told_to_grow_when_the_other_pools_fill_the_share():
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=CLOUD_MAX_CONNECTIONS,
                                 role_limit=ROLE_LIMIT, node_count=OWNER_NODES,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    action = verdict.action
    assert re.search(r"database\.pool_max: \d+ -> \d+", action) is None, \
        f"there is no room for a bigger async pool: {action!r}"
    assert "20 -> 40" not in action
    assert "SyncPool 10" in action and "WebServicePool 8" in action
    assert "shrink" in action.lower(), "the operator is sent to the pools that hold the budget"


def test_a_pool_inside_what_the_other_pools_leave_is_raised_to_the_offer():
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                           node_count=OWNER_NODES, pool_max=20, used=OWNER_USED,
                           other_pools=ROOMY_POOLS)
    raised = interpret_activity(_few_sessions(), now=NOW, max_connections=CLOUD_MAX_CONNECTIONS,
                                role_limit=ROLE_LIMIT, node_count=OWNER_NODES,
                                pool_name="AsyncPool", pool_max=20, other_pools=ROOMY_POOLS)

    assert re.findall(r"database\.pool_max: \d+ -> (\d+)", verdict.action) == ["10"]
    assert re.findall(r"database\.pool_max: \d+ -> (\d+)", raised.action) == ["10"], \
        "18 - SyncPool 4 - WebServicePool 4 = 10, the only value the ceiling leaves"


@pytest.mark.parametrize("pools", [OWNER_POOLS, ROOMY_POOLS])
def test_every_printed_budget_carries_the_sum_it_came_from(pools):
    at_capacity = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                               node_count=OWNER_NODES, pool_max=20, other_pools=pools)
    undersized = interpret_activity(_few_sessions(), now=NOW, max_connections=CLOUD_MAX_CONNECTIONS,
                                    role_limit=ROLE_LIMIT, node_count=OWNER_NODES,
                                    pool_name="AsyncPool", pool_max=20, other_pools=pools)

    for action in (at_capacity.action, undersized.action):
        assert "sync" in action.lower(), f"the sum's terms are missing: {action!r}"
        assert pools.sentence() in action, \
            f"a budget the reader cannot reproduce is how the first wrong advice passed: {action!r}"


def test_the_owners_at_capacity_message_fits_the_budget_with_the_sum():
    """The live failure: ceiling 40, 2 nodes, his sizes (async 18, sync 10, web 8)."""
    verdict = _at_capacity(max_connections=CLOUD_MAX_CONNECTIONS, role_limit=ROLE_LIMIT,
                           node_count=OWNER_NODES, pool_max=18, other_pools=OWNER_POOLS)
    message = _render(LEVEL_ALERT, OWNER_ALERT_PSTATS, verdict, pool_max=18)

    assert len(message) < MESSAGE_LIMIT, f"the owner's case renders {len(message)} characters"
    assert "the node's pools (SyncPool 10 + WebServicePool 8) already hold 18" in message
    assert "database.pool_max_sync" in message
    assert re.search(r"database\.pool_max: \d+ -> \d+", message) is None, \
        f"nothing fits, so no value is offered: {message!r}"


def test_a_role_connection_limit_is_recognised_and_named_as_the_users_limit():
    verdict = classify_connect_error(_ConnectError(
        'connection failed: FATAL: too many connections for role "ual5s0rli7om9b"'))

    assert verdict.cause == poolhealth.CAUSE_OUT_OF_CONNECTIONS
    rendered = verdict.render()
    assert "your database user's" in verdict.action, verdict.action
    assert "raise max_connections" not in verdict.action, \
        "a role limit is not the server's max_connections"
    for pool in ("SyncPool", "AsyncPool", "ClusterPool", "webservice"):
        assert pool in verdict.action, f"{pool} draws from the same limit: {verdict.action!r}"
    assert "ual5s0rli7om9b" in rendered, "the operator's own error text is carried"


def test_the_webservice_pool_default_matches_the_pool_the_service_builds():
    from services.webservice import db_pool

    assert poolhealth.DEFAULT_POOL_MAX_WEB == db_pool.DEFAULT_MAX
    assert poolhealth.DEFAULT_POOL_MAX_SYNC == 10


# --- 18: the service reads the same sizes the node runs ------------------------------------

def test_the_service_reads_the_sync_size_from_the_node_and_the_cluster_from_main_yaml():
    service = _service()
    service.node = SimpleNamespace(
        name="NODE1",
        locals={"database": {"pool_max": 20, "pool_max_sync": 6}},
        config={"database": {"pool_max": 10}})
    service._federated = lambda: True
    service._webservice_pool_max = lambda: 7

    pools = service.node_pools()

    assert (pools.sync, pools.cluster, pools.web) == (6, 10, 7)


def test_the_node_defaults_apply_when_the_keys_are_unset():
    service = _service()
    service.node = SimpleNamespace(name="NODE1", locals={}, config={})
    service._federated = lambda: False
    service._webservice_pool_max = lambda: 0

    pools = service.node_pools()

    assert (pools.sync, pools.cluster, pools.web) == (10, 0, 0), \
        "an installation that never set the keys keeps 10 and no cluster pool"


def test_federation_is_decided_by_comparing_the_local_and_the_cluster_database():
    service = _service()
    service.node = SimpleNamespace(
        name="NODE1", locals={}, config={},
        get_database_urls=lambda: ("postgresql://h/dcssb", "postgresql://h/dcssb_nodes"))
    service._webservice_pool_max = lambda: 0

    assert service._federated() is True
    assert service.node_pools().cluster == poolhealth.DEFAULT_POOL_MAX

    service.node.get_database_urls = lambda: ("postgresql://h/dcssb", "postgresql://h/dcssb")
    assert service._federated() is False
    assert service.node_pools().cluster == 0


def test_the_webservice_pool_is_counted_only_while_it_runs_in_this_process(monkeypatch):
    import services.webservice.db_pool as db_pool

    service = _service()
    service.node = SimpleNamespace(name="NODE1", locals={}, config={})
    service._federated = lambda: False

    monkeypatch.setattr(db_pool, "pool", lambda: None)
    assert service.node_pools().web == 0, "no webservice pool, no connection to count"

    monkeypatch.setattr(db_pool, "pool", lambda: SimpleNamespace(max_size=5))
    assert service.node_pools().web == 5


# --- 19: requests_wait_ms is a minute SUM, not a longest wait ------------------------------
#
# psycopg_pool adds every queued request's wait into requests_wait_ms over the minute and counts
# the requests that waited in requests_queued. The message carries both and derives the mean;
# the alert compares that mean with alert_wait_ms. The owner's WebServicePool (max 8) waited
# 29666 ms across 70 requests: 29.7 s in total, 0.42 s each on average, far below the 5000 ms
# per-request threshold.

#: The owner's exact burst: 70 requests queued for 29.666 s in total, 8 free at the sampling instant.
OWNER_BURST_PSTATS = {"pool_available": 8, "requests_queued": 70, "requests_wait_ms": 29666}


def test_wait_total_is_reported_as_a_total_and_a_mean_never_as_a_longest_wait():
    service = _service()
    verdict = interpret_activity([_session(pid, "idle") for pid in range(1, 24)],
                                 now=NOW, max_connections=200,
                                 pool_name="WebServicePool", pool_max=8)

    message = service.render_pool_message("WebServicePool", dict(OWNER_BURST_PSTATS),
                                          LEVEL_ALERT, PoolState(warn_minutes=3),
                                          verdict, pool_max=8)

    assert "29.7 s in total, 0.42 s each on average" in message, message
    assert "70 requests had to wait for a connection in the last minute" in message, message
    assert "longest wait" not in message.lower(), message


def test_the_shipped_template_also_reports_the_sum_and_the_mean_not_a_longest_wait():
    message = _render(LEVEL_ALERT, OWNER_BURST_PSTATS, _owner_diagnosis(),
                      _shipped_template(), pool_max=8)

    assert "29.7 s in total, 0.42 s each on average" in message, message
    assert "longest wait" not in message.lower(), message


def test_the_alert_compares_the_mean_wait_per_queued_request():
    state = PoolState(warn_minutes=3, alert_wait_ms=5000)
    level, _ = should_warn(state, available=8, wait_ms=29666, queued=70, minutes_zeroed=0)
    assert level != LEVEL_ALERT, "70 requests waiting 0.42 s each is not a 5 s per-request alert"
    assert level == LEVEL_NOTE, "the burst is still reported, at note level"

    other = PoolState(warn_minutes=3, alert_wait_ms=5000)
    assert should_warn(other, available=8, wait_ms=12000, queued=2,
                       minutes_zeroed=0) == (LEVEL_ALERT, False), \
        "2 requests waiting 6 s each is above the per-request threshold"

    timeout = PoolState(warn_minutes=3, alert_wait_ms=5000)
    assert should_warn(timeout, available=8, wait_ms=0, queued=0,
                       minutes_zeroed=0, pool_timeout=True) == (LEVEL_ALERT, False)


def test_a_burst_below_the_mean_threshold_is_noted_once_and_never_alerted(caplog):
    caplog.set_level(logging.DEBUG, logger=LOGGER)
    bot = _Bot()
    service = _service(bot=bot)
    service.node = SimpleNamespace(name="Legion")
    diagnosis = _owner_diagnosis()

    async def assess(name, pool):
        return diagnosis

    service.assess_pool = assess

    async def run():
        pool = SimpleNamespace(name="WebServicePool", conninfo="postgresql://x/y", max_size=8)
        return [await service.pool_health("WebServicePool", pool, dict(OWNER_BURST_PSTATS))
                for _ in range(2)]

    lines = asyncio.run(run())

    assert lines == [None, None], "a burst under the mean threshold is logged, never pushed"
    assert bot.alerts == [] and bot.audits == []
    assert _level_records(caplog, logging.ERROR) == []
    notes = _level_records(caplog, logging.DEBUG)
    assert len(notes) == 1, "one note per burst, not one per minute"
    note = notes[0].getMessage()
    assert "29.7 s in total, 0.42 s each on average" in note, note
    assert "longest wait" not in note.lower(), note


def test_a_minute_with_queued_requests_never_claims_connections_are_free():
    service = _service()
    text = service.pool_observed(8, 70, 29666, "", 8)

    assert "connections free" not in text, text
    assert "had 8 of 8 connections free" not in text, text
    assert "The pool has 8 connections and 70 requests had to wait" in text, text
    assert "29.7 s in total, 0.42 s each on average" in text, text


def test_a_minute_with_no_queued_requests_keeps_the_free_connection_sentence():
    service = _service()
    text = service.pool_observed(5, 0, 0, "", 8)

    assert "5 of 8 connections free" in text, text


def test_webservice_pool_advice_names_its_own_config_file_and_key():
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=200,
                                 pool_name="WebServicePool", pool_max=8)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "services/webservice.yaml" in verdict.action, verdict.action
    assert "db_pool_max: 8 -> 16" in verdict.action, verdict.action
    assert "nodes.yaml" not in verdict.action, verdict.action


def test_async_pool_advice_keeps_nodes_yaml():
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=200,
                                 pool_name="AsyncPool", pool_max=20)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "nodes.yaml" in verdict.action, verdict.action
    assert "database.pool_max: 20 -> 40" in verdict.action, verdict.action


def test_cluster_pool_advice_names_main_yaml():
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=200,
                                 pool_name="ClusterPool", pool_max=10)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "main.yaml" in verdict.action, verdict.action
    assert "database.pool_max: 10 -> 20" in verdict.action, verdict.action
    assert "nodes.yaml" not in verdict.action, verdict.action


def test_an_unknown_pool_advice_falls_back_to_generic_phrasing():
    verdict = interpret_activity(_few_sessions(), now=NOW, max_connections=200,
                                 pool_name="MysteryPool", pool_max=10)

    assert verdict.cause == poolhealth.CAUSE_UNDERSIZED
    assert "raise the pool that owns" in verdict.action, verdict.action
    assert "nodes.yaml" not in verdict.action, verdict.action


def test_the_webservice_owner_case_renders_both_numbers_and_its_own_file():
    service = _service()
    service.node = SimpleNamespace(name="Legion")
    verdict = interpret_activity([_session(pid, "idle") for pid in range(1, 24)],
                                 now=NOW, max_connections=200,
                                 pool_name="WebServicePool", pool_max=8)

    message = service.render_pool_message("WebServicePool", dict(OWNER_BURST_PSTATS),
                                          LEVEL_ALERT, PoolState(warn_minutes=3),
                                          verdict, pool_max=8)

    first, second = message.splitlines()
    assert "The pool has 8 connections and 70 requests had to wait" in first, first
    assert "29.7 s in total, 0.42 s each on average" in first, first
    assert "the database itself has 23 of 200 connections in use" in first, first
    assert "connections free" not in message, message
    assert "longest wait" not in message.lower(), message
    assert "WebServicePool on Legion" in first, first
    assert "services/webservice.yaml" in second and "db_pool_max: 8 -> 16" in second, second
    assert "nodes.yaml" not in second, second


