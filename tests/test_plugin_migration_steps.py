"""The schema version walker in ``core/plugin.py::_init_db`` terminates on every bump.

A plugin whose row holds an older version is walked hop by hop to ``__version__``. These pins drive
the walker against a stub connection: the exact ordered ``migrate(new_version)`` calls, the SQL files
applied before them, and the version values written to the plugins row. A major bump must never loop
on the minor number, and the optional ``SCHEMA_PREVIOUS_TOP`` declaration decides the last hop of
the previous major.
"""
from __future__ import annotations

import asyncio
import logging
import re
import sys
import types
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

import core.plugin as core_plugin
from core.plugin import MAX_MIGRATION_HOPS, Plugin

PLUGIN = "probe"
MODULE = f"plugins.{PLUGIN}"


class _StubCursor:
    def __init__(self, conn: "_StubConnection"):
        self._conn = conn
        self._rows: list[tuple] = []
        self.rowcount = -1

    async def execute(self, statement: str, params=None):
        self._rows = await self._conn.run(statement, params)
        if self._conn.is_version_select(statement):
            self.rowcount = len(self._rows)
        elif self._conn.is_row_update(statement):
            self.rowcount = 1

    async def fetchone(self):
        return self._rows[0] if self._rows else None

    async def fetchall(self):
        return list(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False


class _StubConnection:
    """Answers the version SELECT, records row UPDATEs and every other statement in call order."""

    def __init__(self, *, installed: str | None = None):
        self.installed = installed
        self.events: list[tuple[str, str]] = []
        self.row_updates: list[str] = []
        self.plugin_inserts: list[tuple] = []

    @staticmethod
    def is_version_select(statement: str) -> bool:
        return "FROM plugins WHERE plugin" in " ".join(statement.split())

    @staticmethod
    def is_row_update(statement: str) -> bool:
        return " ".join(statement.split()).upper().startswith("UPDATE PLUGINS SET VERSION")

    @staticmethod
    def is_plugin_insert(statement: str) -> bool:
        return " ".join(statement.split()).upper().startswith("INSERT INTO PLUGINS")

    async def run(self, statement: str, params=None) -> list[tuple]:
        normalized = " ".join(statement.split())
        if self.is_version_select(statement):
            return [(self.installed,)] if self.installed is not None else []
        if self.is_row_update(statement):
            version = params[0]
            self.row_updates.append(version)
            self.events.append(("row", version))
            return []
        if self.is_plugin_insert(statement) and params is not None:
            self.plugin_inserts.append(params)
            self.events.append(("insert", params[1]))
            return []
        if normalized.upper().startswith("SET LOCAL LOCK_TIMEOUT"):
            return []
        self.events.append(("sql", statement))
        return []

    async def execute(self, statement: str, params=None):
        cursor = _StubCursor(self)
        await cursor.execute(statement, params)
        return cursor

    def cursor(self):
        return _StubCursor(self)

    async def rollback(self):
        pass


class _StubPool:
    def __init__(self, conn: _StubConnection):
        self._conn = conn

    @asynccontextmanager
    async def connection(self):
        yield self._conn


def _plugin(conn: _StubConnection, target: str) -> Plugin:
    plugin = object.__new__(Plugin)
    plugin.plugin_name = PLUGIN
    plugin.plugin_version = target
    plugin.log = logging.getLogger(f"test.{PLUGIN}")
    plugin.apool = _StubPool(conn)

    async def migrate(new_version: str, db_conn=None) -> None:
        conn.events.append(("migrate", new_version))

    plugin.migrate = migrate
    return plugin


def _declare(monkeypatch, target: str, previous_top=None) -> None:
    module = types.ModuleType(MODULE)
    module.__version__ = target
    if previous_top is not None:
        module.SCHEMA_PREVIOUS_TOP = previous_top
    monkeypatch.setitem(sys.modules, MODULE, module)


def _write_update(tmp_path, version: str) -> None:
    db = tmp_path / "plugins" / PLUGIN / "db"
    db.mkdir(parents=True, exist_ok=True)
    (db / f"update_v{version}.sql").write_text(
        f"SELECT 'update_v{version}';\n", encoding="utf-8")


def _labels(conn: _StubConnection) -> list[str]:
    labels: list[str] = []
    for kind, value in conn.events:
        if kind == "sql":
            marker = value.split("'")[1] if "update_v" in value else value
            labels.append(f"sql:{marker}")
        else:
            labels.append(f"{kind}:{value}")
    return labels


def _migrations(conn: _StubConnection) -> list[str]:
    return [value for kind, value in conn.events if kind == "migrate"]


def _run(conn: _StubConnection, target: str) -> bool:
    return asyncio.run(_plugin(conn, target)._init_db())


# --- pin 1: a declared major bump with no declaration reaches the target in one hop -----------------

def test_a_major_bump_with_no_declaration_takes_one_hop(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "1.0")
    conn = _StubConnection(installed="0.1")

    assert _run(conn, "1.0") is False

    assert _labels(conn) == ["migrate:1.0", "row:1.0"]


# --- pin 2: same-major walk (CONTROL) ---------------------------------------------------------------

def test_a_same_major_walk_visits_every_minor_with_its_update_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "3.4")
    for version in ("3.0", "3.1", "3.2", "3.3"):
        _write_update(tmp_path, version)
    conn = _StubConnection(installed="3.0")

    assert _run(conn, "3.4") is False

    assert _migrations(conn) == ["3.1", "3.2", "3.3", "3.4"]
    assert _labels(conn) == [
        "sql:update_v3.0", "migrate:3.1", "row:3.1",
        "sql:update_v3.1", "migrate:3.2", "row:3.2",
        "sql:update_v3.2", "migrate:3.3", "row:3.3",
        "sql:update_v3.3", "migrate:3.4", "row:3.4",
    ]
    assert conn.row_updates == ["3.1", "3.2", "3.3", "3.4"]


# --- pin 3: declared major bump walks the previous major up to SCHEMA_PREVIOUS_TOP ----------------

def test_a_declared_major_bump_walks_to_the_previous_top_then_jumps(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0", previous_top="3.5")
    conn = _StubConnection(installed="3.2")

    assert _run(conn, "4.0") is False

    assert _labels(conn) == [
        "migrate:3.3", "row:3.3",
        "migrate:3.4", "row:3.4",
        "migrate:3.5", "row:3.5",
        "migrate:4.0", "row:4.0",
    ]
    assert conn.row_updates[-1] == "4.0"


# --- pin 4: a major bump with no declaration walks the shipped old-major hop files ---------------

def test_a_major_bump_without_a_declaration_walks_the_shipped_old_major_hop_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0")
    _write_update(tmp_path, "3.2")
    _write_update(tmp_path, "3.3")
    conn = _StubConnection(installed="3.2")

    assert _run(conn, "4.0") is False

    assert _migrations(conn) == ["3.3", "3.4", "4.0"]
    assert _labels(conn) == [
        "sql:update_v3.2", "migrate:3.3", "row:3.3",
        "sql:update_v3.3", "migrate:3.4", "row:3.4",
        "migrate:4.0", "row:4.0",
    ]
    assert conn.row_updates[-1] == "4.0"


def test_a_major_bump_without_a_declaration_or_old_major_file_jumps_directly(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0")
    conn = _StubConnection(installed="3.2")

    assert _run(conn, "4.0") is False

    assert _labels(conn) == ["migrate:4.0", "row:4.0"]


def test_a_declared_previous_top_wins_over_shipped_old_major_files(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0", previous_top="3.3")
    _write_update(tmp_path, "3.2")
    _write_update(tmp_path, "3.3")
    _write_update(tmp_path, "3.4")
    conn = _StubConnection(installed="3.2")

    assert _run(conn, "4.0") is False

    assert _labels(conn) == [
        "sql:update_v3.2", "migrate:3.3", "row:3.3",
        "sql:update_v3.3", "migrate:4.0", "row:4.0",
    ]


# --- pin 5: legacy pre-3.0 collapse (CONTROL) -----------------------------------------------------

def test_a_pre_3_install_collapses_to_the_3_0_baseline(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "3.1")
    conn = _StubConnection(installed="2.1")

    assert _run(conn, "3.1") is False

    assert _labels(conn) == ["migrate:3.0", "row:3.0", "migrate:3.1", "row:3.1"]


# --- pin 6: pre-3.0 -> major 4 with a declared previous top ----------------------------------------

def test_a_pre_3_install_heading_for_a_major_bump_collapses_then_walks(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0", previous_top="3.5")
    conn = _StubConnection(installed="2.1")

    assert _run(conn, "4.0") is False

    assert _migrations(conn) == ["3.0", "3.1", "3.2", "3.3", "3.4", "3.5", "4.0"]
    assert conn.row_updates == ["3.0", "3.1", "3.2", "3.3", "3.4", "3.5", "4.0"]


# --- pin 7: the update file of the jump hop is applied before the jump -----------------------------

def test_the_update_file_of_the_jump_hop_runs_before_the_jump(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0", previous_top="3.5")
    _write_update(tmp_path, "3.5")
    conn = _StubConnection(installed="3.5")

    assert _run(conn, "4.0") is False

    assert _labels(conn) == ["sql:update_v3.5", "migrate:4.0", "row:4.0"]


# --- pin 8: an invalid SCHEMA_PREVIOUS_TOP warns once and is ignored --------------------------------

@pytest.mark.parametrize("bad_top", ["not-a-version", 3, "4.2", "1!3.5"])
def test_an_invalid_previous_top_warns_once_and_the_fallback_terminates(
        tmp_path, monkeypatch, caplog, bad_top):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0", previous_top=bad_top)
    conn = _StubConnection(installed="3.2")

    with caplog.at_level(logging.WARNING, logger=f"test.{PLUGIN}"):
        assert _run(conn, "4.0") is False

    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    message = warnings[0]
    assert PLUGIN in message
    assert repr(bad_top) in message
    assert "SCHEMA_PREVIOUS_TOP" in message
    assert _labels(conn) == ["migrate:4.0", "row:4.0"]


# --- pin 9: the walk is guarded against a non-advancing or unbounded chain -------------------------

def test_the_hop_cap_stops_the_walk_with_an_error_and_no_target_write(
        tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(core_plugin, "MAX_MIGRATION_HOPS", 1)
    _declare(monkeypatch, "4.0", previous_top="3.5")
    conn = _StubConnection(installed="3.2")

    with caplog.at_level(logging.ERROR, logger=f"test.{PLUGIN}"):
        assert _run(conn, "4.0") is False

    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1, errors
    assert PLUGIN in errors[0]
    assert _labels(conn) == ["migrate:3.3", "row:3.3"]
    assert "4.0" not in conn.row_updates


def test_a_non_advancing_hop_stops_the_walk_with_an_error(tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0", previous_top="3.5")
    monkeypatch.setattr(core_plugin, "_next_schema_version", lambda installed, target, top: installed)
    conn = _StubConnection(installed="3.2")

    with caplog.at_level(logging.ERROR, logger=f"test.{PLUGIN}"):
        assert _run(conn, "4.0") is False

    errors = [record.getMessage() for record in caplog.records if record.levelno == logging.ERROR]
    assert len(errors) == 1, errors
    message = errors[0]
    assert PLUGIN in message
    assert "3.2" in message
    assert conn.events == []


def test_the_default_hop_cap_is_a_bounded_positive_constant():
    assert isinstance(MAX_MIGRATION_HOPS, int)
    assert 0 < MAX_MIGRATION_HOPS <= 10000


# --- pin 10: the no-op cases ----------------------------------------------------------------------

@pytest.mark.parametrize("installed,target", [("3.1", "3.1"), ("3.2", "3.1"), ("2.0", "1.0")])
def test_an_installed_version_at_or_above_the_target_is_a_no_op(
        tmp_path, monkeypatch, installed, target):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, target)
    conn = _StubConnection(installed=installed)

    assert _run(conn, target) is False

    assert conn.events == []
    assert conn.row_updates == []


# --- a 1.x install walks its own-major update files before the jump to 3.0 ---------------------

def test_a_1_x_install_walks_its_own_major_update_files_then_3_x_files(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "3.6")
    for version in ("1.0", "1.1", "1.2", "3.0", "3.1", "3.2", "3.3", "3.4", "3.5"):
        _write_update(tmp_path, version)
    conn = _StubConnection(installed="1.0")

    assert _run(conn, "3.6") is False

    assert _migrations(conn) == [
        "1.1", "1.2", "1.3", "3.0", "3.1", "3.2", "3.3", "3.4", "3.5", "3.6",
    ]
    labels = _labels(conn)
    assert labels.index("sql:update_v1.0") < labels.index("migrate:1.1")
    assert labels.index("sql:update_v1.1") < labels.index("migrate:1.2")
    assert labels.index("sql:update_v1.2") < labels.index("migrate:1.3")
    assert labels.index("sql:update_v3.0") < labels.index("migrate:3.1")


def test_a_1_x_install_without_old_major_files_jumps_straight_to_3_0(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "3.6")
    for version in ("3.0", "3.1", "3.2", "3.3", "3.4", "3.5"):
        _write_update(tmp_path, version)
    conn = _StubConnection(installed="1.0")

    assert _run(conn, "3.6") is False

    assert _migrations(conn) == ["3.0", "3.1", "3.2", "3.3", "3.4", "3.5", "3.6"]
    assert not [m for m in _migrations(conn) if m.startswith("1.")]


def test_a_2_x_install_still_collapses_to_3_0_first(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "3.1")
    _write_update(tmp_path, "2.1")
    conn = _StubConnection(installed="2.1")

    assert _run(conn, "3.1") is False

    assert _migrations(conn) == ["3.0", "3.1"]


# --- SCHEMA_PREVIOUS_TOP validation: wrong major and wrong-major declaration --------------------

def test_a_wrong_major_previous_top_warns_once_and_is_ignored(
        tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.0", previous_top="2.5")
    conn = _StubConnection(installed="3.2")

    with caplog.at_level(logging.WARNING, logger=f"test.{PLUGIN}"):
        assert _run(conn, "4.0") is False

    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    assert PLUGIN in warnings[0]
    assert "not one major below the target major" in warnings[0]
    assert _labels(conn) == ["migrate:4.0", "row:4.0"]


def test_a_leftover_same_major_declaration_is_silent_and_the_walk_runs(
        tmp_path, monkeypatch, caplog):
    # "4.1" is not one major below the target major 4: validating it on a same-major walk
    # would emit a WARNING, so a silent run proves the declaration is not read at all.
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.2", previous_top="4.1")
    conn = _StubConnection(installed="4.0")

    with caplog.at_level(logging.WARNING, logger=f"test.{PLUGIN}"):
        assert _run(conn, "4.2") is False

    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING]
    assert warnings == []
    assert _migrations(conn) == ["4.1", "4.2"]
    assert conn.row_updates == ["4.1", "4.2"]


def test_a_leftover_previous_major_declaration_is_silent_and_the_walk_runs(
        tmp_path, monkeypatch, caplog):
    # A valid previous-major top stays silent on a same-major walk and is never consulted.
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "4.2", previous_top="3.22")
    conn = _StubConnection(installed="4.0")

    with caplog.at_level(logging.WARNING, logger=f"test.{PLUGIN}"):
        assert _run(conn, "4.2") is False

    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING]
    assert warnings == []
    assert _migrations(conn) == ["4.1", "4.2"]
    assert conn.row_updates == ["4.1", "4.2"]


def test_a_declaration_for_an_older_major_warns_once_and_falls_back_to_the_sql_hop(
        tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "5.0", previous_top="3.22")
    _write_update(tmp_path, "4.0")
    _write_update(tmp_path, "4.1")
    conn = _StubConnection(installed="4.0")

    with caplog.at_level(logging.WARNING, logger=f"test.{PLUGIN}"):
        assert _run(conn, "5.0") is False

    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    message = warnings[0]
    assert PLUGIN in message
    assert repr("3.22") in message
    assert "SCHEMA_PREVIOUS_TOP" in message
    assert _labels(conn) == [
        "sql:update_v4.0", "migrate:4.1", "row:4.1",
        "sql:update_v4.1", "migrate:4.2", "row:4.2",
        "migrate:5.0", "row:5.0",
    ]


def test_a_missing_plugin_module_warns_that_the_declaration_cannot_be_read(
        tmp_path, monkeypatch, caplog):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delitem(sys.modules, MODULE, raising=False)
    conn = _StubConnection(installed="3.2")

    with caplog.at_level(logging.WARNING, logger=f"test.{PLUGIN}"):
        assert _run(conn, "4.0") is False

    warnings = [record.getMessage() for record in caplog.records
                if record.levelno == logging.WARNING]
    assert len(warnings) == 1, warnings
    message = warnings[0]
    assert PLUGIN in message
    assert "not loaded" in message
    assert "SCHEMA_PREVIOUS_TOP" in message
    assert _labels(conn) == ["migrate:4.0", "row:4.0"]


# --- unchanged paths: leading v strip and first install -----------------------------------------

def test_a_stored_version_with_a_leading_v_migrates_from_the_stripped_version(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "3.1")
    conn = _StubConnection(installed="v3.0")

    assert _run(conn, "3.1") is False

    assert _labels(conn) == ["migrate:3.1", "row:3.1"]


def test_a_first_install_applies_tables_sql_and_inserts_the_plugin_version(
        tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    _declare(monkeypatch, "3.1")
    db = tmp_path / "plugins" / PLUGIN / "db"
    db.mkdir(parents=True, exist_ok=True)
    (db / "tables.sql").write_text("CREATE TABLE probe (id INT);\n", encoding="utf-8")
    conn = _StubConnection(installed=None)

    assert _run(conn, "3.1") is True

    applied = [value for kind, value in conn.events if kind == "sql"]
    assert any("CREATE TABLE probe" in statement for statement in applied), applied
    assert conn.plugin_inserts == [(PLUGIN, "3.1")]
    assert conn.row_updates == []


# --- the package module of every declared plugin re-exports SCHEMA_PREVIOUS_TOP ------------------

def test_every_declared_schema_previous_top_is_re_exported_by_the_plugin_package():
    import importlib

    root = Path(core_plugin.__file__).resolve().parents[1]
    declared: dict[str, str] = {}
    for version_file in sorted((root / "plugins").glob("*/version.py")):
        text = version_file.read_text(encoding="utf-8")
        top_match = re.search(
            r"""^SCHEMA_PREVIOUS_TOP\s*=\s*['"]([^'"]+)['"]""", text, re.MULTILINE)
        if top_match is None:
            continue
        declared[version_file.parent.name] = top_match.group(1)
    for name, top in declared.items():
        module = importlib.import_module(f"plugins.{name}")
        assert hasattr(module, "SCHEMA_PREVIOUS_TOP"), f"plugins.{name} does not re-export SCHEMA_PREVIOUS_TOP"
        assert module.SCHEMA_PREVIOUS_TOP == top, f"plugins.{name}"
