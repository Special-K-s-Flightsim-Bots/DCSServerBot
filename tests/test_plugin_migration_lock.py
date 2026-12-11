"""The loader bounds a schema statement's lock wait and names the session that blocks it.

``core/plugin.py::_init_db`` runs a plugin's ``tables.sql`` / ``update_v<version>.sql`` statement by
statement. A statement that waits for another session's lock used to eat the whole boot silently.
These pins run the loader against a stub connection: the timeout is set before the first statement of
a file, a ``lock_timeout`` failure logs an ERROR naming the plugin, the file, the statement and the
holder, and a file that did not complete never records its version.
"""
from __future__ import annotations

import logging
import types
from contextlib import asynccontextmanager

import psycopg
import pytest

from core.plugin import MIGRATION_LOCK_TIMEOUT_S, Plugin

PLUGIN = "probe"
FILE = f"./plugins/{PLUGIN}/db/update_v3.0.sql"
HOLDERS = [(4321, "dcsserverbot", "idle in transaction", "Lock", "transactionid",
            "tacview_recordings")]


class _StubCursor:
    def __init__(self, conn: "_StubConnection"):
        self._conn = conn
        self._rows: list[tuple] = []
        self.rowcount = -1

    async def execute(self, statement: str, params=None):
        self._rows = await self._conn.run(statement, params)
        if self._conn.is_version_select(statement):
            self.rowcount = len(self._rows)

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _StubConnection:
    """Answers the version SELECT and the lock diagnostic; raises on a DDL statement when blocked."""

    def __init__(self, *, installed: str | None = None, holders=(), blocked: bool = False,
                 diagnostic_raises: bool = False):
        self.installed = installed
        self.holders = list(holders)
        self.blocked = blocked
        self.diagnostic_raises = diagnostic_raises
        self.statements: list[str] = []
        self.rollbacks = 0

    @staticmethod
    def is_version_select(statement: str) -> bool:
        return "FROM plugins WHERE plugin" in " ".join(statement.split())

    @staticmethod
    def _is_ddl(statement: str) -> bool:
        head = statement.strip().split(None, 1)[0].upper()
        return head in {"CREATE", "ALTER", "DROP", "COMMENT"}

    async def run(self, statement: str, params=None) -> list[tuple]:
        self.statements.append(statement)
        if "pg_locks" in statement:
            if self.diagnostic_raises:
                raise psycopg.errors.OperationalError("diagnostic refused")
            return list(self.holders)
        if self.is_version_select(statement):
            return [(self.installed,)] if self.installed else []
        if self.blocked and self._is_ddl(statement):
            raise psycopg.errors.LockNotAvailable("canceling statement due to lock timeout")
        return []

    async def execute(self, statement: str, params=None):
        cursor = _StubCursor(self)
        await cursor.execute(statement, params)
        return cursor

    def cursor(self):
        return _StubCursor(self)

    async def rollback(self):
        self.rollbacks += 1


class _StubPool:
    def __init__(self, conn: _StubConnection):
        self._conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self._conn


def _plugin(conn: _StubConnection) -> Plugin:
    plugin = object.__new__(Plugin)
    plugin.plugin_name = PLUGIN
    plugin.plugin_version = "3.1"
    plugin.log = logging.getLogger(f"test.{PLUGIN}")
    plugin.apool = _StubPool(conn)
    return plugin


def _migration(tmp_path, body: str) -> None:
    db = tmp_path / "plugins" / PLUGIN / "db"
    db.mkdir(parents=True)
    (db / "update_v3.0.sql").write_text(body, encoding="utf-8")


MIGRATION_SQL = """
CREATE TABLE IF NOT EXISTS probe_thing (id INT);
CREATE INDEX IF NOT EXISTS probe_thing_id ON probe_thing (id);
"""


def _ddl_indices(conn: _StubConnection) -> list[int]:
    return [index for index, statement in enumerate(conn.statements)
            if _StubConnection._is_ddl(statement)]


def test_the_lock_timeout_is_set_before_the_first_statement_of_a_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _migration(tmp_path, MIGRATION_SQL)
    conn = _StubConnection(installed="3.0")

    import asyncio
    asyncio.run(_plugin(conn)._init_db())

    set_local = [index for index, statement in enumerate(conn.statements)
                 if statement.strip().upper().startswith("SET LOCAL LOCK_TIMEOUT")]
    assert len(set_local) == 1
    assert set_local[0] < _ddl_indices(conn)[0]
    assert f"'{MIGRATION_LOCK_TIMEOUT_S}s'" in conn.statements[set_local[0]]


def test_a_blocked_statement_logs_the_plugin_file_and_statement_and_records_no_version(
        tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _migration(tmp_path, MIGRATION_SQL)
    conn = _StubConnection(installed="3.0", blocked=True)

    import asyncio
    with caplog.at_level(logging.ERROR, logger=f"test.{PLUGIN}"):
        with pytest.raises(psycopg.errors.LockNotAvailable):
            asyncio.run(_plugin(conn)._init_db())

    assert "UPDATE plugins SET version" not in " ".join(conn.statements), \
        "a file that did not complete must not advance the version"
    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1, errors
    message = errors[0]
    assert PLUGIN in message
    assert FILE in message
    assert "CREATE TABLE IF NOT EXISTS probe_thing" in message
    assert f"{MIGRATION_LOCK_TIMEOUT_S}s" in message
    assert "another session" in message.lower()


def test_the_blocking_session_is_named_in_the_same_error(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _migration(tmp_path, MIGRATION_SQL)
    conn = _StubConnection(installed="3.0", blocked=True, holders=HOLDERS)

    import asyncio
    with caplog.at_level(logging.ERROR, logger=f"test.{PLUGIN}"):
        with pytest.raises(psycopg.errors.LockNotAvailable):
            asyncio.run(_plugin(conn)._init_db())

    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1, errors
    assert "4321" in errors[0]
    assert "tacview_recordings" in errors[0]
    assert "dcsserverbot" in errors[0]


def test_a_broken_diagnostic_still_logs_the_migration_error(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _migration(tmp_path, MIGRATION_SQL)
    conn = _StubConnection(installed="3.0", blocked=True, diagnostic_raises=True)

    import asyncio
    with caplog.at_level(logging.ERROR, logger=f"test.{PLUGIN}"):
        with pytest.raises(psycopg.errors.LockNotAvailable) as raised:
            asyncio.run(_plugin(conn)._init_db())

    # the diagnostic's own failure never replaces the lock error
    assert isinstance(raised.value, psycopg.errors.LockNotAvailable)
    assert "diagnostic refused" not in str(raised.value)
    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1, errors
    assert FILE in errors[0]
    assert "No blocking session was readable" in errors[0]


def test_a_normal_run_writes_the_version_after_the_last_statement(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _migration(tmp_path, MIGRATION_SQL)
    conn = _StubConnection(installed="3.0")

    import asyncio
    with caplog.at_level(logging.ERROR, logger=f"test.{PLUGIN}"):
        assert asyncio.run(_plugin(conn)._init_db()) is False

    updates = [index for index, statement in enumerate(conn.statements)
               if "UPDATE plugins SET version" in statement]
    assert len(updates) == 1
    assert updates[0] > _ddl_indices(conn)[-1]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


def test_the_fresh_install_path_sets_the_timeout_too(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    db = tmp_path / "plugins" / PLUGIN / "db"
    db.mkdir(parents=True)
    (db / "tables.sql").write_text(MIGRATION_SQL, encoding="utf-8")
    conn = _StubConnection()

    import asyncio
    assert asyncio.run(_plugin(conn)._init_db()) is True

    set_local = [index for index, statement in enumerate(conn.statements)
                 if statement.strip().upper().startswith("SET LOCAL LOCK_TIMEOUT")]
    assert len(set_local) == 1
    assert set_local[0] < _ddl_indices(conn)[0]
    assert any("INSERT INTO plugins" in statement for statement in conn.statements)
