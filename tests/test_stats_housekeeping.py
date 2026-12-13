"""The stats retention job: one owner, one configured rule, batched deletes, ANALYZE, autovacuum.

WHAT THIS SUITE PINS
--------------------
1. RETENTION FROM CONFIG — ``stats_retention_days`` of ``config/plugins/monitoring.yaml`` reaches the
   purge as the cutoff it binds to ``DELETE ... WHERE time < %s``: 30 days when the key is unset, the
   configured value when it is set. No interval literal sits in the statement.
2. BATCHED PURGE — a relation is drained with one ``DELETE`` per :data:`plugins.monitoring.commands.PURGE_BATCH_SIZE`
   rows, stopping at the first batch that deletes nothing; the batch ceiling stops a run that never
   drains and logs how many rows older than the cutoff are left.
3. ANALYZE — exactly the relations a batch removed rows from are analysed, every one of them, and a
   no-op pass analyses nothing. The relation names are the statement, never a ``*``.
4. FIREWALL — the firewall cog no longer deletes ``serverstats`` and still prunes its own
   ``port_traffic``.
5. ADMIN — the admin cog no longer deletes ``nodestats``; the monitoring plugin does.
6. MIGRATIONS — ``serverstats`` and ``nodestats`` both carry ``autovacuum_vacuum_scale_factor = 0.05``
   and ``autovacuum_analyze_scale_factor = 0.02`` in the fresh schema AND in the hop their loader
   picks; the ``nodestats`` hop is guarded by ``to_regclass``.
7. CONTROL — the ``nodestats`` writer in the monitoring service is untouched.

The hop convention: ``core/plugin.py::_init_db`` runs ``db/update_v<installed>.sql`` and then bumps
``installed`` one revision, looping while ``installed < plugin_version``. A hop is therefore named
after the version it starts FROM, and ``version.py`` is the next revision above the newest hop.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import sqlparse

from core import DEFAULT_TAG
from plugins.monitoring.commands import (
    Monitoring, PURGE_BATCH_SIZE, PURGE_MAX_BATCHES, STATS_RELATIONS, STATS_RETENTION_DAYS)

REPO = Path(__file__).resolve().parent.parent
PLUGINS = REPO / "plugins"
MONITORING = PLUGINS / "monitoring"
ADMIN = PLUGINS / "admin"
FIREWALL = PLUGINS / "firewall"

MON_TABLES = MONITORING / "db" / "tables.sql"
MON_HOP = MONITORING / "db" / "update_v3.5.sql"
ADMIN_TABLES = ADMIN / "db" / "tables.sql"
ADMIN_HOP = ADMIN / "db" / "update_v3.4.sql"

LOGGER = "test-stats-housekeeping"

#: What both fresh schemas and both hops must set, per table.
STORAGE_PARAMETERS = {
    "autovacuum_vacuum_scale_factor": "0.05",
    "autovacuum_analyze_scale_factor": "0.02",
}


# ══════════════════════════════════════════════════════════════ the connection double


class _Cursor:
    def __init__(self, *, rowcount: int = 0, row: tuple | None = None):
        self.rowcount = rowcount
        self._row = row

    async def fetchone(self):
        return self._row


class _Transaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _Conn:
    """A connection that answers by statement shape, records every call, and batches from a script.

    ``batches`` is the ``rowcount`` each DELETE reports, in call order; a ``present`` entry per
    relation answers the ``to_regclass`` probe. Nothing here touches a database.
    """

    def __init__(self, *, batches=(), present=(), remaining: int = 0):
        self.batches = list(batches)
        self.present = list(present) if present else [True] * len(STATS_RELATIONS)
        self.remaining = remaining
        self.calls: list[tuple[str, tuple]] = []

    async def execute(self, statement: str, params: tuple = ()):
        self.calls.append((statement, params))
        normalised = " ".join(statement.split())
        if normalised.startswith("SELECT to_regclass"):
            assert len(params) == len(STATS_RELATIONS), params
            return _Cursor(row=tuple(self.present))
        if normalised.startswith("DELETE FROM"):
            return _Cursor(rowcount=self.batches.pop(0) if self.batches else 0)
        if normalised.startswith("SELECT COUNT(*)"):
            return _Cursor(row=(self.remaining, ))
        if normalised.startswith("ANALYZE"):
            return _Cursor()
        raise AssertionError(f"unexpected statement: {normalised}")

    def transaction(self):
        return _Transaction()


def _deletes(conn: _Conn) -> list[tuple[str, tuple]]:
    return [call for call in conn.calls if " ".join(call[0].split()).startswith("DELETE FROM")]


def _analysed(conn: _Conn) -> list[str]:
    """The relations the pass analysed, in statement order."""
    names = []
    for statement, _ in conn.calls:
        normalised = " ".join(statement.split())
        match = re.fullmatch(r"ANALYZE (\w+);", normalised)
        if match:
            names.append(match.group(1))
    return names


def _cog(days=None) -> Monitoring:
    """The plugin's real methods on an instance built without a bot: config, logger and nothing else."""
    cog = object.__new__(Monitoring)
    cog.locals = {} if days is None else {DEFAULT_TAG: {"stats_retention_days": days}}
    cog.log = logging.getLogger(LOGGER)
    return cog


def _utc_now() -> datetime:
    return datetime.now(tz=timezone.utc).replace(tzinfo=None)


# ══════════════════════════════════════════════════════ 1. retention comes from the config


def test_retention_defaults_to_thirty_days():
    cog = _cog()

    assert STATS_RETENTION_DAYS == 30
    assert cog.stats_retention_days() == 30
    cutoff = cog.stats_cutoff()
    assert cutoff.tzinfo is None, "a naive UTC value is what the TIMESTAMP column compares in UTC"
    assert timedelta(days=29.9) < _utc_now() - cutoff < timedelta(days=30.1)


def test_configured_retention_is_honoured():
    cog = _cog(7)

    assert cog.stats_retention_days() == 7
    assert timedelta(days=6.9) < _utc_now() - cog.stats_cutoff() < timedelta(days=7.1)


def test_an_unreadable_retention_falls_back_to_the_default(caplog):
    cog = _cog("forever")
    caplog.set_level(logging.WARNING, logger=LOGGER)

    assert cog.stats_retention_days() == 30
    assert any("stats_retention_days" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_the_delete_binds_the_cutoff_and_carries_no_interval_literal():
    cog = _cog()
    conn = _Conn(batches=[0])

    await cog.purge_stats(conn)

    deletes = _deletes(conn)
    assert len(deletes) == len(STATS_RELATIONS), deletes
    for statement, params in deletes:
        assert len(params) == 1 and isinstance(params[0], datetime), params
        assert abs(params[0] - cog.stats_cutoff()) < timedelta(seconds=5), params
        assert "interval" not in statement.lower(), statement
        assert "time < %s" in statement, statement


@pytest.mark.asyncio
async def test_the_configured_retention_is_the_cutoff_the_delete_binds():
    cog = _cog(7)
    conn = _Conn(batches=[0])

    await cog.purge_stats(conn)

    for _, params in _deletes(conn):
        age = _utc_now() - params[0]
        assert timedelta(days=6.9) < age < timedelta(days=7.1), age


# ══════════════════════════════════════════════════════════════════ 2. the batched purge


@pytest.mark.asyncio
async def test_the_purge_is_batched_and_stops_at_the_first_empty_batch():
    cog = _cog()
    conn = _Conn(batches=[10000, 10000, 0], present=[True, False])

    deleted = await cog.purge_stats(conn)

    assert len(_deletes(conn)) == 3, "10000, 10000, then the batch that deletes nothing"
    assert deleted == {"serverstats": 20000}
    statement = " ".join(_deletes(conn)[0][0].split())
    assert "DELETE FROM serverstats WHERE ctid IN (" in statement, statement
    assert f"SELECT ctid FROM serverstats WHERE time < %s LIMIT {PURGE_BATCH_SIZE})" in statement, statement
    assert PURGE_BATCH_SIZE == 10000


@pytest.mark.asyncio
async def test_the_batch_ceiling_stops_a_run_that_never_drains_and_logs_what_is_left(caplog):
    cog = _cog()
    conn = _Conn(batches=[PURGE_BATCH_SIZE] * (PURGE_MAX_BATCHES + 3), present=[True, False],
                 remaining=4321)
    caplog.set_level(logging.INFO, logger=LOGGER)

    deleted = await cog.purge_stats(conn)

    assert len(_deletes(conn)) == PURGE_MAX_BATCHES
    assert deleted == {"serverstats": PURGE_BATCH_SIZE * PURGE_MAX_BATCHES}
    counted = [" ".join(statement.split()) for statement, _ in conn.calls
               if " ".join(statement.split()).startswith("SELECT COUNT(*)")]
    assert counted, "the ceiling must count what it left behind"
    messages = [record.getMessage() for record in caplog.records]
    assert any("4321" in message and "left" in message for message in messages), messages


@pytest.mark.asyncio
async def test_a_relation_this_database_does_not_have_is_skipped():
    """``nodestats`` belongs to the admin plugin: an install without it has no such table to purge."""
    cog = _cog()
    conn = _Conn(batches=[0], present=[True, False])

    deleted = await cog.purge_stats(conn)

    assert deleted == {"serverstats": 0}
    assert all("nodestats" not in statement for statement, _ in conn.calls)


@pytest.mark.asyncio
async def test_an_unknown_relation_is_refused():
    cog = _cog()
    conn = _Conn()

    with pytest.raises(ValueError):
        await cog.purge_relation(conn, "players; DROP TABLE players", cog.stats_cutoff())
    assert conn.calls == []


# ═══════════════════════════════════════════════════════════════════════════ 3. the ANALYZE pass


@pytest.mark.asyncio
async def test_analyse_runs_on_the_one_relation_a_batch_removed_rows_from():
    cog = _cog()
    conn = _Conn(batches=[5, 0], present=[True, True])

    await cog.purge_stats(conn)

    assert _analysed(conn) == ["serverstats"]


@pytest.mark.asyncio
async def test_analyse_names_every_relation_that_shrank():
    cog = _cog()
    conn = _Conn(batches=[5, 0, 7, 0], present=[True, True])

    deleted = await cog.purge_stats(conn)

    assert deleted == {"serverstats": 5, "nodestats": 7}
    assert _analysed(conn) == ["serverstats", "nodestats"]


@pytest.mark.asyncio
async def test_nothing_is_analysed_when_nothing_was_deleted():
    cog = _cog()
    conn = _Conn(batches=[0], present=[True, True])

    deleted = await cog.purge_stats(conn)

    assert deleted == {"serverstats": 0, "nodestats": 0}
    assert _analysed(conn) == []


# ═════════════════════════════════════════════════════════════ 4./5. the other two owners are gone


def test_the_firewall_cog_no_longer_deletes_serverstats():
    text = (FIREWALL / "commands.py").read_text(encoding="utf-8")

    assert "DELETE FROM serverstats" not in text
    assert "DELETE FROM port_traffic" in text, "the firewall keeps pruning its own table"


def test_the_admin_cog_no_longer_deletes_nodestats():
    text = (ADMIN / "commands.py").read_text(encoding="utf-8")

    assert "DELETE FROM nodestats" not in text
    assert "@tasks.loop" not in text, "the nodestats loop is gone, not just its statement"
    assert "def cleanup" not in text


def test_the_monitoring_cog_owns_both_relations():
    source = (MONITORING / "commands.py").read_text(encoding="utf-8")

    assert STATS_RELATIONS == ("serverstats", "nodestats")
    assert "await self.purge_stats(conn)" in source, "the 12 h job runs the purge"
    assert "interval '1 month'" not in source, "the retention is no longer a SQL literal"


# ═════════════════════════════════════════════════════════════════════ 6. the autovacuum settings


def _statements(path: Path) -> list[str]:
    return [statement.strip() for statement in sqlparse.split(path.read_text(encoding="utf-8"),
                                                             encoding="utf-8")
            if statement.strip()]


def _storage_statements(path: Path) -> list[str]:
    return [statement for statement in _statements(path) if "autovacuum_" in statement]


def _parameters(statement: str) -> dict[str, str]:
    return dict(re.findall(r"(autovacuum_\w+)\s*=\s*([\d.]+)", statement))


def _declared_version(plugin: Path) -> str:
    match = re.search(r"""__version__\s*=\s*['"]([^'"]+)['"]""",
                      (plugin / "version.py").read_text(encoding="utf-8"))
    assert match, f"{plugin.name}/version.py declares no __version__"
    return match.group(1)


def _newest_hop(plugin: Path) -> str:
    hops = [path.stem.removeprefix("update_v") for path in (plugin / "db").glob("update_v*.sql")]
    assert hops, f"no hop in {plugin.name}/db/"
    return max(hops, key=lambda version: tuple(int(part) for part in version.split(".")))


@pytest.mark.parametrize("path, table", [
    (MON_TABLES, "serverstats"),
    (MON_HOP, "serverstats"),
    (ADMIN_TABLES, "nodestats"),
    (ADMIN_HOP, "nodestats"),
])
def test_both_storage_parameters_are_set_on_exactly_the_owned_table(path, table):
    statements = _storage_statements(path)
    assert len(statements) == 1, f"{path.name} sets {len(statements)} storage parameters"

    normalised = " ".join(statements[0].split())
    assert re.search(rf"ALTER TABLE {table} SET \(", normalised), normalised
    # _parameters only matches an unquoted numeric value, so a string literal fails here.
    assert _parameters(normalised) == STORAGE_PARAMETERS, normalised


def test_the_fresh_schema_and_the_hop_set_the_same_parameters():
    for tables, hop in ((MON_TABLES, MON_HOP), (ADMIN_TABLES, ADMIN_HOP)):
        fresh = _parameters(" ".join(_storage_statements(tables)[0].split()))
        migrated = _parameters(" ".join(_storage_statements(hop)[0].split()))
        assert fresh == migrated == STORAGE_PARAMETERS, (tables.name, hop.name)


@pytest.mark.parametrize("plugin, hop, version", [
    (MONITORING, MON_HOP, "3.6"),
    (ADMIN, ADMIN_HOP, "3.5"),
])
def test_each_hop_is_the_revision_its_loader_picks(plugin, hop, version):
    """``update_v<installed>.sql``: the hop starts at the version before the declared one."""
    assert hop.exists(), f"missing hop {hop.name}"
    hop_from = hop.stem.removeprefix("update_v")
    assert hop == plugin / "db" / f"update_v{hop_from}.sql"
    assert _newest_hop(plugin) == hop_from
    major, minor = hop_from.split(".")
    assert _declared_version(plugin) == f"{major}.{int(minor) + 1}" == version


def test_the_nodestats_hop_is_guarded_by_to_regclass():
    text = ADMIN_HOP.read_text(encoding="utf-8")

    assert len(_statements(ADMIN_HOP)) == 1, "the hop is one statement"
    assert text.rstrip().endswith(";"), "the hop's statement is terminated"
    assert "to_regclass('nodestats') IS NOT NULL" in text
    assert text.index("to_regclass") < text.index("ALTER TABLE nodestats"), \
        "the guard wraps the ALTER"


def test_the_serverstats_hop_needs_no_guard():
    """``serverstats`` is created by this plugin's own tables.sql, so the hop can name it plainly."""
    text = MON_HOP.read_text(encoding="utf-8")

    assert len(_statements(MON_HOP)) == 1
    assert text.rstrip().endswith(";")
    assert "to_regclass" not in text


# ═══════════════════════════════════════════════════════════════════ 7. control: the writer


def test_the_nodestats_writer_in_the_monitoring_service_is_untouched():
    writer = " ".join((REPO / "services" / "monitoring" / "service.py").read_text(encoding="utf-8").split())

    assert ("INSERT INTO nodestats ( node, pool, pool_available, requests_queued, requests_wait_ms, "
            "dcs_queue, asyncio_queue )") in writer
