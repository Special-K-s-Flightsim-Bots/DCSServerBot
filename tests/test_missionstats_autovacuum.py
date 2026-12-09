"""``missionstats`` must be analysed after 2% of its rows change, not autovacuum's default 10%.

Autovacuum analyses a table once ``autovacuum_analyze_threshold + autovacuum_analyze_scale_factor *
reltuples`` rows have changed. At the default scale factor 0.02 is the value the reports need: on a
34.1M-row table 2% is ~680k new events instead of 3.4M, so the planner's row count tracks the data the
report queries plan on.

The setting reaches two places and they must not drift: ``db/tables.sql`` for a fresh install, and the
``update_v3.8.sql`` hop the loader runs for an install already registered at 3.8. The hop is named
after the version it starts from: ``core/plugin.py::_init_db`` reads ``db/update_v<installed>.sql``,
then bumps ``installed`` one revision, looping while ``installed < plugin_version``.

The pins: both files carry the same statement and it sets ``0.02``; the hop is the one the loader
picks for an installed 3.8 and ``version.py`` is the next revision above it; the hop is a single
statement, terminated, with no transaction control (the loader runs it on the connection it already
holds, statement by statement); and no other table gains a storage parameter.
"""
from __future__ import annotations

import re
from pathlib import Path

import sqlparse

_PLUGIN = Path(__file__).resolve().parents[1] / "plugins" / "missionstats"
_TABLES = _PLUGIN / "db" / "tables.sql"
_HOP = _PLUGIN / "db" / "update_v3.8.sql"
_VERSION_PY = _PLUGIN / "version.py"

#: The one statement both the fresh schema and the hop must carry.
_EXPECTED = "ALTER TABLE missionstats SET (autovacuum_analyze_scale_factor = 0.02);"

#: Any statement that sets a storage parameter, i.e. ``... SET (param = value)`` / ``... SET (...)``.
_STORAGE_PARAM = re.compile(
    r"\bALTER\s+TABLE\s+(?:IF\s+EXISTS\s+)?(?P<table>[\w.\"]+)\s+SET\s*\(",
    re.IGNORECASE,
)


def _normalised(statement: str) -> str:
    return " ".join(statement.split())


def _statements(path: Path) -> list[str]:
    return [stmt.strip() for stmt in sqlparse.split(path.read_text(encoding="utf-8"), encoding="utf-8")
            if stmt.strip()]


def _declared_version() -> str:
    text = _VERSION_PY.read_text(encoding="utf-8")
    match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
    assert match, f'{_VERSION_PY} declares no __version__'
    return match.group(1)


def _newest_hop() -> str:
    hops = [p.stem.removeprefix("update_v") for p in (_PLUGIN / "db").glob("update_v*.sql")]
    assert hops, "no update hop in the plugin's db/ directory"
    return max(hops, key=lambda v: tuple(int(part) for part in v.split(".")))


def _next_revision(version: str) -> str:
    major, minor = version.split(".")
    return f"{major}.{int(minor) + 1}"


# ----------------------------------------------------------------------------- statement in both files

def test_fresh_schema_carries_the_analyse_threshold() -> None:
    assert _EXPECTED in [_normalised(stmt) for stmt in _statements(_TABLES)]


def test_hop_carries_the_same_statement_as_the_fresh_schema() -> None:
    in_schema = [stmt for stmt in _statements(_TABLES) if "autovacuum_analyze_scale_factor" in stmt]
    in_hop = [stmt for stmt in _statements(_HOP) if "autovacuum_analyze_scale_factor" in stmt]
    assert len(in_schema) == 1
    assert len(in_hop) == 1
    assert _normalised(in_hop[0]) == _normalised(in_schema[0])


def test_threshold_value_is_two_percent() -> None:
    for path in (_TABLES, _HOP):
        statements = [stmt for stmt in _statements(path) if "autovacuum_analyze_scale_factor" in stmt]
        assert statements, f"{path.name} sets no autovacuum_analyze_scale_factor"
        for statement in statements:
            match = re.search(r"autovacuum_analyze_scale_factor\s*=\s*([\d.]+)", statement)
            assert match, statement
            assert match.group(1) == "0.02", f"{path.name} sets {match.group(1)}"
            # A quoted value would be a string literal; the parameter is numeric.
            assert "'" not in statement and '"' not in statement, statement


def test_hop_statement_is_single_terminated_and_transaction_free() -> None:
    statements = _statements(_HOP)
    assert len(statements) == 1, statements
    raw = _HOP.read_text(encoding="utf-8")
    assert raw.rstrip().endswith(";"), "the hop's last statement is not terminated"
    upper = raw.upper()
    for keyword in ("BEGIN", "COMMIT", "ROLLBACK"):
        assert not re.search(rf"\b{keyword}\b", upper), f"the hop carries {keyword}"


# ----------------------------------------------------------------------------------- version pairing

def test_hop_is_the_revision_the_loader_picks_for_an_installed_3_8() -> None:
    # core/plugin.py::_init_db: updates_file = f'./plugins/{name}/db/update_v{installed}.sql'
    assert _HOP.name == "update_v3.8.sql"
    installed = "3.8"
    assert _HOP == _PLUGIN / "db" / f"update_v{installed}.sql"


def test_declared_version_is_the_next_revision_above_the_newest_hop() -> None:
    version = _declared_version()
    assert version == "3.9"
    assert version == _next_revision(_newest_hop()), f"newest hop is {_newest_hop()}"


def test_declared_version_is_above_the_hop_it_ships_with() -> None:
    # The loader only runs the hop while parse(installed) < plugin_version.
    hop_from = _HOP.stem.removeprefix("update_v")
    assert tuple(int(p) for p in hop_from.split(".")) < tuple(int(p) for p in _declared_version().split("."))


# --------------------------------------------------------------------------- no other table touched

def test_no_other_table_gains_a_storage_parameter() -> None:
    for path in (_TABLES, _HOP):
        for statement in _statements(path):
            for match in _STORAGE_PARAM.finditer(statement):
                assert match.group("table").strip('"') == "missionstats", \
                    f"{path.name} sets a storage parameter on {match.group('table')}"
