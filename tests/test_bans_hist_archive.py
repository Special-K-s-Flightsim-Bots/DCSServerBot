"""The ``bans_hist_change()`` trigger archives a ban only when the ban ENDS.

``bans_hist`` is the Ban History archive. An UPDATE that leaves the ban standing (a re-issued ban
on the same ``(ucid, server)`` row, or a console edit of reason / expiry keeping ``banned_at``)
must not write an archive row: only a real end archives the OLD row — ``unban()`` sets
``banned_until = NOW()``, an expired row is DELETEd, and a re-ban starts a new ``banned_at``.

These are source-text pins: no database is available in this environment.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DB = REPO / "plugins" / "mission" / "db"
TABLES = DB / "tables.sql"
MIGRATION = DB / "update_v3.22.sql"

FUNCTION_HEAD = "CREATE OR REPLACE FUNCTION bans_hist_change()"
FUNCTION_TAIL = "$$ LANGUAGE 'plpgsql';"


def _normalised(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def _function_body(path: Path) -> str:
    """The ``bans_hist_change()`` definition from its CREATE to its closing ``$$ LANGUAGE``."""
    text = path.read_text(encoding="utf-8")
    start = text.index(FUNCTION_HEAD)
    end = text.index(FUNCTION_TAIL, start) + len(FUNCTION_TAIL)
    return text[start:end]


def _guard(path: Path) -> str:
    """The guard's ``IF ... THEN RETURN NEW; END IF;`` block inside the function body."""
    body = _function_body(path)
    match = re.search(r"IF\b.*?\bEND IF;", body, re.S)
    assert match, f"{path} has no IF ... END IF guard in bans_hist_change()"
    return match.group(0)


def test_tables_and_migration_carry_the_guard_naming_its_condition():
    for path in (TABLES, MIGRATION):
        guard = _guard(path)
        assert "TG_OP = 'UPDATE'" in guard, path
        assert "OLD.banned_at = NEW.banned_at" in guard, path
        assert "NEW.banned_until > (NOW() AT TIME ZONE 'utc')" in guard, path
        assert "RETURN NEW;" in guard, path


def test_the_guard_runs_before_the_archive_insert_in_both_files():
    for path in (TABLES, MIGRATION):
        body = _function_body(path)
        guard_at = body.index("TG_OP = 'UPDATE'")
        insert_at = body.index("INSERT INTO bans_hist")
        assert guard_at < insert_at, f"{path}: the guard must precede INSERT INTO bans_hist"
        assert "END IF;" in body[guard_at:insert_at], f"{path}: guard must close before the INSERT"


def test_the_function_body_is_identical_in_tables_and_the_migration():
    assert _normalised(_function_body(TABLES)) == _normalised(_function_body(MIGRATION))


def test_the_migration_removes_ghost_rows_whose_ban_is_still_live():
    sql = MIGRATION.read_text(encoding="utf-8")
    match = re.search(r"DELETE FROM bans_hist\b.*?;", sql, re.S)
    assert match, "update_v3.22.sql carries no DELETE FROM bans_hist cleanup"
    delete = _normalised(match.group(0))
    assert "DELETE FROM bans_hist h" in delete
    assert "WHERE EXISTS (" in delete
    assert "FROM bans b" in delete
    assert "b.ucid = h.ucid" in delete
    assert "b.banned_at = h.banned_at" in delete
    assert "COALESCE(b.server_name, '') = COALESCE(h.server_name, '')" in delete
    # the cleanup runs before the trigger is replaced
    assert sql.index("DELETE FROM bans_hist") < sql.index(FUNCTION_HEAD)


def test_the_archiving_insert_is_still_present_and_still_reads_old_server_name():
    """Positive control: the trigger still archives an ended ban with its scope column."""
    for path in (TABLES, MIGRATION):
        body = _function_body(path)
        assert (
            "INSERT INTO bans_hist(ucid, banned_by, reason, banned_at, banned_until, auto_unban, "
            "server_name)" in body
        ), path
        assert "OLD.server_name" in body, path
        assert "ON CONFLICT DO NOTHING;" in body, path
