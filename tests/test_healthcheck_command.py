"""The install-wide health check: its verdicts, its wording and its field order.

The checks are pure (`plugins/admin/healthcheck.py` takes config values and ``nodestats`` rows,
never a connection), so every pin below builds the scenario it judges. The one pin that needs the
report to survive a dead database drives ``gather`` with a connector that refuses, which is the
shape an operator sees when Postgres is down.

Pins are ordered as the card lists them: pool_inversion, connection arithmetic, unreachable
database, a silent pool, a stale plugin row, the wording of every check, the shared Discord
section, and the field order of the rendered embed.
"""
from __future__ import annotations

import inspect
from pathlib import Path

import psycopg
import pytest

from plugins.admin import healthcheck as hc


# --------------------------------------------------------------------------- fixtures

REPO_ROOT = Path(__file__).resolve().parent.parent


def _node(name: str = "Legion", pool_min: int = 5, pool_max: int = 10,
          pool_timeout: float | None = None, executor_threads: int | None = None,
          federated: bool = False, cluster_pool_max: int = 10) -> hc.NodeDatabase:
    return hc.NodeDatabase(node=name, pool_min=pool_min, pool_max=pool_max,
                           pool_timeout=pool_timeout, executor_threads=executor_threads,
                           federated=federated, cluster_pool_max=cluster_pool_max)


def _stats(pools: dict | None = None, waits: tuple[int, ...] = ()) -> hc.NodeStats:
    return hc.NodeStats(pools=dict(pools or {}), waits=tuple(waits))


NODES_YAML = """\
Legion:
  listen_address: 127.0.0.1
  listen_port: 10042
  database:
    url: postgresql://dcssb:***@localhost:5432/dcssb
    pool_min: 5
    pool_max: 10
"""


class _Node:
    """The three facts ``gather`` reads off a node: its config dir, main config, database URL."""

    def __init__(self, config_dir: Path, url: str = "postgresql://dcssb:pw@localhost:5432/dcssb",
                 name: str = "Legion"):
        self.name = name
        self.config_dir = str(config_dir)
        self.config = {"database": {"url": "postgresql://dcssb:***@localhost:5432/dcssb"}}
        self._url = url

    def get_database_urls(self):
        return self._url, self._url


class _Cursor:
    def __init__(self, rows):
        self._rows = list(rows)

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class _Conn:
    """Answers the four statements ``gather`` runs, keyed on what each one asks for."""

    def __init__(self, max_connections=100, pool_rows=(), wait_rows=(), plugin_rows=()):
        self.max_connections = max_connections
        self.pool_rows = list(pool_rows)
        self.wait_rows = list(wait_rows)
        self.plugin_rows = list(plugin_rows)
        self.statements: list[str] = []

    async def execute(self, sql, params=None):
        self.statements.append(sql)
        if "max_connections" in sql:
            return _Cursor([(self.max_connections,)])
        if "FROM nodestats" in sql and "10 minutes" in sql:
            return _Cursor(self.pool_rows)
        if "FROM nodestats" in sql:
            return _Cursor(self.wait_rows)
        if "FROM plugins" in sql:
            return _Cursor(self.plugin_rows)
        return _Cursor([])

    async def close(self):
        return None


class _BrokenConn(_Conn):
    """A connection that was opened and then fails on every read."""

    async def execute(self, sql, params=None):
        raise psycopg.OperationalError("server closed the connection unexpectedly")


async def _refusing_connect(url, connect_timeout=5):
    raise psycopg.OperationalError("connection failed: Connection refused")


def _answering_connect(conn):
    async def connect(url, connect_timeout=5):
        return conn

    return connect


def _temporary_config(tmp_path: Path, text: str = NODES_YAML) -> _Node:
    (tmp_path / "nodes.yaml").write_text(text, encoding="utf-8")
    return _Node(tmp_path)


# ------------------------------------------------------------------- pin 1: pool inversion

def test_a_pool_min_above_pool_max_is_a_failure_naming_the_file_and_the_key():
    finding = hc.pool_sanity(_node(pool_min=40, pool_max=10))

    assert finding.status == hc.STATUS_FAIL
    assert "nodes.yaml" in finding.sentence, finding.sentence
    assert "pool_min" in finding.sentence, finding.sentence
    assert "Do this:" in finding.sentence, finding.sentence


def test_the_pool_inversion_reaches_the_embed_as_its_own_field():
    finding = hc.pool_sanity(_node(pool_min=40, pool_max=10))

    fields = hc.render_fields([finding])

    assert fields[0].value == finding.sentence
    assert "nodes.yaml" in fields[0].value


# ------------------------------------------------- pin 2: connection arithmetic vs the server

def test_five_nodes_at_pool_max_40_against_a_hundred_connections_warns_with_the_arithmetic():
    nodes = [_node(name=f"n{i}", pool_max=40) for i in range(5)]

    finding = hc.connection_headroom(nodes, max_connections=100)

    assert finding.status == hc.STATUS_WARN, finding.sentence
    # every pool the node runs, not just its async pool: 40 + 10 + 8 = 58 per node, 290 in total
    for number in ("5 nodes", "40", "58 per node", "290", "100"):
        assert number in finding.sentence, (number, finding.sentence)
    # both edits: the bot's own key and the server's ceiling
    assert "database.pool_max" in finding.sentence
    assert "max_connections" in finding.sentence
    assert "Do this:" in finding.sentence


def test_the_arithmetic_passes_under_the_share_and_is_unknown_without_a_ceiling():
    nodes = [_node(name=f"n{i}", pool_max=10) for i in range(5)]

    assert hc.connection_headroom(nodes, max_connections=500).status == hc.STATUS_PASS

    unknown = hc.connection_headroom(nodes, max_connections=None)
    assert unknown.status == hc.STATUS_UNKNOWN
    assert "max_connections" in unknown.sentence


def test_the_headroom_check_sums_every_pool_the_node_runs():
    """One node holds more than its async pool: the sum has to name all of them."""
    nodes = [_node(name="Legion", pool_max=10), _node(name="Arena", pool_max=10)]

    finding = hc.connection_headroom(nodes, max_connections=200)

    assert finding.status == hc.STATUS_PASS, finding.sentence
    assert "SyncPool 10" in finding.sentence and "WebServicePool 8" in finding.sentence, \
        f"the other pools are missing from the sum: {finding.sentence!r}"
    assert "28 per node" in finding.sentence and "56" in finding.sentence, \
        f"2 nodes at 10 + 10 + 8 each ask for 56: {finding.sentence!r}"


def test_the_headroom_warning_uses_the_whole_node_sum_and_the_share_it_leaves():
    nodes = [_node(name=f"n{i}", pool_max=10) for i in range(5)]

    finding = hc.connection_headroom(nodes, max_connections=100)

    assert finding.status == hc.STATUS_WARN, finding.sentence
    assert "140 of the 100" in finding.sentence, finding.sentence
    assert "database.pool_max: 10 -> 1" in finding.sentence, \
        f"one node's share is (100 - 3) // 5 = 19, minus the other pools' 18: {finding.sentence!r}"


def test_a_federated_node_counts_its_cluster_pool_and_a_plain_one_does_not():
    plain = hc.connection_headroom([_node(name="Legion", pool_max=10)], max_connections=200)
    federated = hc.connection_headroom(
        [_node(name="Legion", pool_max=10, federated=True, cluster_pool_max=10)],
        max_connections=200)

    assert "ClusterPool" not in plain.sentence
    assert "ClusterPool 10" in federated.sentence
    assert "38 per node" in federated.sentence, federated.sentence


# ------------------------------------------------------- pin 3: an unreachable database

def test_an_unreachable_database_fails_that_check_and_the_report_still_renders(tmp_path):
    node = _temporary_config(tmp_path)
    conn = _Conn(pool_rows=[("Legion", "SyncPool"), ("Legion", "AsyncPool")],
                 wait_rows=[("Legion", 10)])

    findings = _run(hc.gather(node, "Legion", connect=_refusing_connect))

    reachable = next(f for f in findings if f.title == hc.TITLE_REACHABLE)
    assert reachable.status == hc.STATUS_FAIL
    assert "Do this:" in reachable.sentence

    fields = hc.render_fields(findings)
    assert fields[0].value == reachable.sentence
    assert len(fields) > 2, "the other findings were dropped when the connection failed"
    assert any("checks passed" in f.name for f in fields), \
        "the passing checks are not collapsed into the summary field"


def test_too_many_clients_is_a_failure_with_its_own_sentence():
    exc = psycopg.OperationalError("FATAL: sorry, too many clients already")
    exc.sqlstate = "53300"

    finding = hc.reachability(exc)

    assert finding.status == hc.STATUS_FAIL
    assert "no free connection slots" in finding.sentence
    assert "Do this:" in finding.sentence


def test_a_healthy_read_passes_the_connection_coverage_and_schema_checks(tmp_path):
    node = _temporary_config(tmp_path)
    declared = hc.declared_versions()
    conn = _Conn(max_connections=500,
                 pool_rows=[("Legion", "SyncPool", 0.2), ("Legion", "AsyncPool", 0.4)],
                 wait_rows=[("Legion", 5)],
                 plugin_rows=[("admin", declared["admin"]),
                              ("monitoring", declared["monitoring"])])

    findings = _run(hc.gather(node, "Legion", connect=_answering_connect(conn)))

    assert [f.status for f in findings if f.title == hc.TITLE_CONNECTIONS] == [hc.STATUS_PASS]
    assert [f.status for f in findings if f.title == hc.TITLE_REACHABLE] == [hc.STATUS_PASS]
    assert [f.status for f in findings if f.status == hc.STATUS_FAIL] == []
    assert hc.render_fields(findings)[0].name == "8 checks passed"


def test_a_read_failure_after_the_connection_answered_is_unknown_not_unreachable(tmp_path):
    node = _temporary_config(tmp_path)

    findings = _run(hc.gather(node, "Legion", connect=_answering_connect(_BrokenConn())))

    assert [f.status for f in findings if f.title == hc.TITLE_REACHABLE] == [hc.STATUS_PASS], \
        "a read that failed after the connect is not an unreachable database"
    unknown = [f for f in findings if f.status == hc.STATUS_UNKNOWN]
    assert unknown, "the checks that could not read their rows are not UNKNOWN"
    assert all("could not be read" in f.sentence for f in unknown), \
        [f.sentence for f in unknown]


def test_an_unreadable_database_url_is_unknown_not_unreachable(tmp_path):
    class _Blind(_Node):
        def get_database_urls(self):
            raise RuntimeError("no database secret on this host")

    (tmp_path / "nodes.yaml").write_text(NODES_YAML, encoding="utf-8")
    node = _Blind(tmp_path)

    findings = _run(hc.gather(node, "Legion"))

    reachable = next(f for f in findings if f.title == hc.TITLE_REACHABLE)
    assert reachable.status == hc.STATUS_UNKNOWN
    assert "could not be read" in reachable.sentence
    assert [f for f in findings if f.status == hc.STATUS_FAIL] == []


# ---------------------------------------------------- pin 4: a pool that writes nothing

def test_a_pool_without_a_nodestats_row_in_ten_minutes_warns_naming_the_pool():
    node = _node()

    findings = hc.pool_coverage(node, expected=("SyncPool", "AsyncPool"),
                                stats=_stats(pools={"SyncPool": 0.5}))

    assert len(findings) == 1
    assert findings[0].status == hc.STATUS_WARN
    assert "AsyncPool" in findings[0].sentence
    assert "last 10 minutes" in findings[0].sentence
    assert "Do this:" in findings[0].sentence


def test_a_pool_that_writes_passes_and_names_the_window():
    findings = hc.pool_coverage(_node(), expected=("SyncPool", "AsyncPool"),
                                stats=_stats(pools={"SyncPool": 0.2, "AsyncPool": 0.4}))

    assert [f.status for f in findings] == [hc.STATUS_PASS]
    assert "last 10 minutes" in findings[0].sentence


# ------------------------------------------------------- pin 5: a stale plugin version

def test_a_plugin_whose_recorded_version_is_behind_fails_naming_the_plugin():
    findings = hc.migration_state(records={"admin": "3.2", "monitoring": "3.5"},
                                  declared={"admin": "3.4", "monitoring": "3.5"},
                                  node="Legion")

    stale = findings[0]
    assert stale.status == hc.STATUS_FAIL
    assert "admin" in stale.sentence
    assert "3.2" in stale.sentence and "3.4" in stale.sentence
    assert "migration has not run" in stale.sentence
    assert "Do this:" in stale.sentence
    assert findings[1].status == hc.STATUS_PASS


def test_a_missing_plugin_row_is_unknown_with_its_reason():
    findings = hc.migration_state(records={}, declared={"admin": "3.4"}, node="Legion")

    assert findings[0].status == hc.STATUS_UNKNOWN
    assert "No version is recorded" in findings[0].sentence


# ------------------------------- pin 6: every check carries its instruction or its window

@pytest.mark.parametrize("spec", hc.CHECKS, ids=[spec.name for spec in hc.CHECKS])
def test_every_check_ships_its_instruction_and_states_what_it_looked_at(spec):
    findings = spec.sample()
    assert findings, f"the sample of {spec.name} produces no finding"

    for finding in findings:
        assert finding.title.strip(), spec.name
        assert finding.sentence.strip(), (spec.name, finding.title)
        if finding.status in (hc.STATUS_WARN, hc.STATUS_FAIL):
            assert "Do this:" in finding.sentence, (spec.name, finding.sentence)
        elif finding.status == hc.STATUS_UNKNOWN:
            assert finding.sentence.strip() != "", spec.name
    if spec.window:
        assert any(spec.window in finding.sentence for finding in findings), \
            (spec.name, spec.window, [f.sentence for f in findings])


# ------------------------------------------- pin 7: the Discord section is the shared helper

def test_the_discord_section_comes_from_the_shared_helper(monkeypatch):
    from plugins.discord import commands as discord_commands

    calls = []

    class _Checks:
        fields = [("Admin Roles", "Admin", False)]
        view = None
        footer = None

    def _fake(bot, guild):
        calls.append((bot, guild))
        return _Checks()

    monkeypatch.setattr(discord_commands, "discord_healthcheck", _fake)

    fields, view = hc.discord_section(_Bot())

    assert calls, "the shared helper was not called"
    assert [(f.name, f.value) for f in fields] == [("Admin Roles", "Admin")], \
        "the section is not the helper's own fields"
    assert view is None


def test_the_discord_healthcheck_command_renders_through_the_shared_helper():
    from plugins.discord import commands as discord_commands

    source = inspect.getsource(discord_commands.Discord.healthcheck.callback)
    assert "discord_healthcheck(" in source, \
        "the command re-implements the checks instead of calling the helper"


def test_a_missing_discord_plugin_is_an_unknown_finding(monkeypatch):
    from plugins.discord import commands as discord_commands

    def _boom(bot, guild):
        raise AssertionError("must not be called")

    monkeypatch.setattr(discord_commands, "discord_healthcheck", _boom)
    monkeypatch.setattr(hc, "_import_discord_healthcheck",
                        lambda: (_ for _ in ()).throw(ImportError("no discord plugin")), raising=False)

    fields, view = hc.discord_section(_Bot())

    assert view is None
    assert "not installed" in fields[0].value


# ---------------------------------------------------------- pin 8: worst first, passes last

def test_the_first_field_of_the_embed_is_the_worst_finding():
    failing = hc.pool_sanity(_node(pool_min=40, pool_max=10))
    warning = hc.pool_coverage(_node(), ("SyncPool",), _stats())[0]
    passing = hc.pool_sanity(_node())

    embed = hc.build_embed("Healthcheck", [passing, warning, failing])

    assert embed.fields[0].value == failing.sentence
    assert embed.fields[-1].name.endswith("checks passed")


def test_an_all_pass_run_collapses_to_the_summary_field():
    findings = [hc.pool_sanity(_node(name=f"n{i}")) for i in range(12)]

    embed = hc.build_embed("Healthcheck", findings)

    assert len(embed.fields) == 1
    assert embed.fields[0].name == "12 checks passed"


def test_warnings_are_grouped_behind_a_ruler_once_failures_are_present():
    failing = hc.pool_sanity(_node(pool_min=40, pool_max=10))
    warning = hc.pool_coverage(_node(), ("SyncPool",), _stats())[0]

    embed = hc.build_embed("Healthcheck", [warning, failing])

    assert embed.fields[0].value == failing.sentence
    assert "Warnings" in embed.fields[1].name
    assert embed.fields[1].value == "_ _"
    assert embed.fields[2].value == warning.sentence


def test_a_section_sits_between_the_problems_and_the_pass_summary():
    failing = hc.pool_sanity(_node(pool_min=40, pool_max=10))
    passing = hc.pool_sanity(_node())

    embed = hc.build_embed("Healthcheck", [passing, failing],
                           extra=[hc.Field("Admin Roles", "Admin")], extra_ruler="Discord")

    names = [field.name for field in embed.fields]
    assert names[0] == failing.title
    assert "Discord" in names[1]
    assert names[2] == "Admin Roles"
    assert names[-1].endswith("checks passed")


def test_a_section_alone_still_shows_the_verdict_first():
    passing = [hc.pool_sanity(_node())]

    embed = hc.build_embed("Healthcheck", passing,
                           extra=[hc.Field("Admin Roles", "Admin")], extra_ruler="Discord")

    assert embed.fields[0].name == "1 checks passed"
    assert embed.fields[-1].name == "Admin Roles"


# ------------------------------------------- pin 9: the summary never contradicts a finding

def test_a_failure_above_the_summary_drops_the_verdict_sentence():
    findings = [hc.pool_sanity(_node(pool_min=40, pool_max=10)), hc.pool_sanity(_node())]

    fields = hc.render_fields(findings)

    summary = fields[-1]
    assert summary.name == "1 checks passed"
    assert summary.value != hc.PASS_SUMMARY, \
        "the summary claims the configuration is fine while a failure sits above it"


def test_a_warning_above_the_summary_drops_the_verdict_sentence():
    warning = hc.pool_coverage(_node(), ("SyncPool",), _stats())[0]
    findings = [warning, hc.pool_sanity(_node())]

    fields = hc.render_fields(findings)

    assert fields[-1].value != hc.PASS_SUMMARY


def test_an_unknown_above_the_summary_drops_the_verdict_sentence():
    unknown = hc.Finding(hc.STATUS_UNKNOWN, "Could not be checked", "The row was not readable.")
    findings = [unknown, hc.pool_sanity(_node())]

    fields = hc.render_fields(findings)

    assert fields[-1].value != hc.PASS_SUMMARY


def test_an_all_pass_run_still_carries_the_verdict_sentence():
    findings = [hc.pool_sanity(_node(name=f"n{i}")) for i in range(12)]

    fields = hc.render_fields(findings)

    assert fields[0].name == "12 checks passed"
    assert fields[0].value == hc.PASS_SUMMARY


def test_the_summary_stays_the_last_field_whatever_the_findings_are():
    failing = hc.pool_sanity(_node(pool_min=40, pool_max=10))
    warning = hc.pool_coverage(_node(), ("SyncPool",), _stats())[0]
    unknown = hc.Finding(hc.STATUS_UNKNOWN, "Could not be checked", "The row was not readable.")
    passing = hc.pool_sanity(_node())

    fields = hc.render_fields([passing, unknown, warning, failing],
                              extra=[hc.Field("Admin Roles", "Admin")], extra_ruler="Discord")

    assert fields[-1].name == "1 checks passed"
    assert fields[-1].value != hc.PASS_SUMMARY
    assert [f.name for f in fields].index("Admin Roles") < len(fields) - 1


# --------------------------------------------------------------------------- helpers

def test_the_install_wide_command_is_gated_on_administrator():
    from plugins.admin.commands import Admin

    command = Admin.healthcheck

    assert command.name == "healthcheck"
    assert command.parent is None, "the install-wide form is a root command"
    assert command.default_permissions.administrator is True


def test_the_per_node_form_is_a_healthcheck_of_the_node_group():
    from plugins.admin.commands import Admin

    sub = Admin.node_group.get_command("healthcheck")

    assert sub is not None, "the node group carries no healthcheck"
    assert sub.parent is Admin.node_group
    assert Admin.healthcheck_node is sub


def test_the_install_wide_command_asks_the_discord_plugin_for_its_section():
    import inspect as _inspect

    from plugins.admin.commands import Admin

    source = _inspect.getsource(Admin._healthcheck_report)
    assert "healthchecks.discord_section(" in source, \
        "the install-wide report re-implements the Discord checks"


class _Bot:
    guilds = ["guild"]


def _run(coro):
    import asyncio
    return asyncio.run(coro)
