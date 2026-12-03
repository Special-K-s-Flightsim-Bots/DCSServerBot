"""The tacview plugin's own schema: a fresh install, and every migration that carries an old one.

The page's scope and the service's write path are pinned beside their own modules; what is pinned here
is the DATABASE side — the column shapes, which migration runs for which installed version, and the
one rule the plugin's files must never break: they may only name the tables the plugin creates.
"""
from __future__ import annotations

from pathlib import Path

import sqlparse

REPO = Path(__file__).resolve().parent.parent
DB = REPO / "plugins" / "tacview" / "db"
TABLES = DB / "tables.sql"
VERSION_FILE = REPO / "plugins" / "tacview" / "version.py"

#: tables this plugin creates; a statement may name no other
OWN_TABLES = {"tacview_recordings", "tacview_aircraft"}


def migrations() -> dict[str, Path]:
    return {path.stem: path for path in DB.glob("update_v*.sql")}


def statements(path: Path) -> list[str]:
    """Every statement of a file, comments stripped — prose mentioning a table is not a statement."""
    text = sqlparse.format(path.read_text(encoding="utf-8"), strip_comments=True)
    return [stmt.strip() for stmt in sqlparse.split(text, encoding="utf-8") if stmt.strip()]


def version() -> str:
    return VERSION_FILE.read_text(encoding="utf-8").split('"')[1]


def test_a_recording_may_name_no_server_in_a_fresh_install():
    """An export directory several instances share cannot be attributed, so the column takes NULL."""
    text = TABLES.read_text(encoding="utf-8")
    assert "server_name TEXT," in text
    assert "server_name TEXT NOT NULL" not in text


def test_an_install_that_has_the_constraint_gets_the_migration_that_drops_it():
    """The loader runs ``update_v<installed>.sql``: 3.2 installed must find a file named after it."""
    assert version() == "3.4"
    migration = migrations()["update_v3.2"]
    assert "ALTER TABLE tacview_recordings ALTER COLUMN server_name DROP NOT NULL" in \
        migration.read_text(encoding="utf-8")


def test_an_install_without_the_ordering_index_gets_the_migration_that_adds_it():
    """The replay list orders by the moment a recording was made, so the expression index travels."""
    assert version() == "3.4"
    assert "idx_tacview_recordings_recorded" in (DB / "update_v3.3.sql").read_text(encoding="utf-8")


def test_every_installed_version_has_its_migration_file():
    """The loader runs ``update_v<installed>.sql``: 3.3 needs the file that turns a 3.2 install."""
    major, minor = version().split(".")
    expected = f"update_v{major}.{int(minor) - 1}"
    assert expected in migrations(), f"version {version()} needs {expected}.sql"


def test_the_column_that_resolves_a_pilot_name_arrives_with_its_migration():
    assert "player_ucid TEXT" in TABLES.read_text(encoding="utf-8")
    assert "ADD COLUMN IF NOT EXISTS player_ucid" in (DB / "update_v3.1.sql").read_text(encoding="utf-8")


def test_no_migration_names_a_table_this_plugin_does_not_create():
    """``players_hist`` belongs to the mission plugin and is absent on an install without it: an
    unwrapped statement naming it fails the migration, which is never retried to a new version."""
    for path in sorted(DB.glob("*.sql")):
        for stmt in statements(path):
            for foreign in ("players_hist", "statistics", "missions"):
                assert foreign not in stmt.lower(), f"{path.name} names {foreign}: {stmt[:80]}"


def test_every_statement_of_a_migration_is_rerunnable():
    """The loader re-runs a file whose version was never stored, so each statement must tolerate it."""
    for name in ("update_v3.0", "update_v3.1", "update_v3.2"):
        for stmt in statements(migrations()[name]):
            lowered = " ".join(stmt.lower().split())
            assert "if not exists" in lowered or lowered.startswith("alter table tacview_recordings "
                                                                    "alter column server_name drop not null"), \
                f"{name}: {stmt[:80]}"
