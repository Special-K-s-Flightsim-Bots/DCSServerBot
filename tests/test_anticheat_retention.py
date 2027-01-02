"""Pins for the anticheat retention cleanup: confirmed evidence is kept permanently.

No PostgreSQL is reached: the cursor double applies the semantics the purge statements state
(server scope, cutoff, the statuses named in each ``f.status`` predicate, cascades to sessions).
"""
from __future__ import annotations

import logging
import re
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from plugins.anticheat import listener as listener_mod
from plugins.anticheat import writes
from plugins.anticheat.listener import AnticheatEventListener, retention_days

REPO = Path(__file__).resolve().parent.parent

_STATUS_PREDICATE = re.compile(
    r"f\.status\s*(?:=\s*'([a-z]+)'|IN\s*\(([^)]*)\))", re.IGNORECASE)


def _predicate_statuses(statement: str) -> set[str]:
    """The flag statuses named by the statement's single ``f.status`` predicate."""
    match = _STATUS_PREDICATE.search(statement)
    if not match:
        return set()
    if match.group(1):
        return {match.group(1)}
    return {part.strip().strip("'") for part in match.group(2).split(",") if part.strip()}


class _Store:
    def __init__(self):
        self.sessions: dict[int, dict] = {}
        self.flags: list[dict] = []
        self.screenshots: list[dict] = []
        self.clips: list[dict] = []
        self.statements: list[tuple[str, tuple]] = []

    def add_session(self, session_id: int, server_name: str, ended: datetime | None) -> None:
        self.sessions[session_id] = {"server_name": server_name, "ended": ended}

    def add_flag(self, session_id: int, status: str) -> None:
        self.flags.append({"session_id": session_id, "status": status})

    def add_screenshot(self, session_id: int, path: str, created: datetime) -> None:
        self.screenshots.append({"id": len(self.screenshots) + 1, "session_id": session_id,
                                 "path": path, "created": created})

    def add_clip(self, session_id: int, path: str, created: datetime) -> None:
        self.clips.append({"id": len(self.clips) + 1, "session_id": session_id,
                           "path": path, "created": created})

    def has_flag(self, session_id: int, statuses: set[str]) -> bool:
        return any(flag["session_id"] == session_id and flag["status"] in statuses
                   for flag in self.flags)

    def count_protected(self, kind: str, statement: str, server_name: str,
                        cutoff: datetime) -> int:
        statuses = _predicate_statuses(statement)
        if kind == "sessions":
            return sum(1 for sid, session in self.sessions.items()
                       if session["server_name"] == server_name
                       and session["ended"] is not None and session["ended"] < cutoff
                       and self.has_flag(sid, statuses))
        rows = self.screenshots if kind == "screenshots" else self.clips
        return sum(1 for row in rows
                   if self._media_matches(row, server_name, cutoff)
                   and self.has_flag(row["session_id"], statuses))

    def _media_matches(self, row: dict, server_name: str, cutoff: datetime) -> bool:
        session = self.sessions.get(row["session_id"])
        return bool(session and session["server_name"] == server_name
                    and row["created"] < cutoff)

    def delete_media(self, kind: str, statement: str, server_name: str,
                     cutoff: datetime) -> list[str]:
        protected = _predicate_statuses(statement)
        rows = self.screenshots if kind == "screenshots" else self.clips
        kept: list[dict] = []
        removed: list[str] = []
        for row in rows:
            session = self.sessions.get(row["session_id"])
            expired = (session is not None and session["server_name"] == server_name
                       and row["created"] < cutoff)
            if expired and not self.has_flag(row["session_id"], protected):
                removed.append(row["path"])
            else:
                kept.append(row)
        if kind == "screenshots":
            self.screenshots = kept
        else:
            self.clips = kept
        return removed


class _Cursor:
    def __init__(self, store: _Store):
        self.store = store
        self.rows: list[tuple] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, statement, params=None):
        text = " ".join(statement.split())
        params = tuple(params or ())
        self.store.statements.append((text, params))
        if text.startswith("SELECT COUNT(*) FROM ac_screenshots"):
            self.rows = [(self.store.count_protected("screenshots", text, *params),)]
        elif text.startswith("SELECT COUNT(*) FROM ac_clips"):
            self.rows = [(self.store.count_protected("clips", text, *params),)]
        elif text.startswith("SELECT COUNT(*) FROM ac_sessions"):
            self.rows = [(self.store.count_protected("sessions", text, *params),)]
        elif text.startswith("SELECT sc.id, sc.path FROM ac_screenshots"):
            server_name, cutoff = params
            statuses = _predicate_statuses(text)
            self.rows = [(row["id"], row["path"]) for row in self.store.screenshots
                         if self.store._media_matches(row, server_name, cutoff)
                         and not self.store.has_flag(row["session_id"], statuses)]
        elif text.startswith("SELECT cl.id, cl.path FROM ac_clips"):
            server_name, cutoff = params
            statuses = _predicate_statuses(text)
            self.rows = [(row["id"], row["path"]) for row in self.store.clips
                         if self.store._media_matches(row, server_name, cutoff)
                         and not self.store.has_flag(row["session_id"], statuses)]
        elif text.startswith("DELETE FROM ac_screenshots WHERE id = ANY"):
            wanted = set(params[0])
            removed = [row for row in self.store.screenshots if row["id"] in wanted]
            self.store.screenshots = [row for row in self.store.screenshots
                                      if row["id"] not in wanted]
            self.rows = [(row["path"],) for row in removed]
        elif text.startswith("DELETE FROM ac_clips WHERE id = ANY"):
            wanted = set(params[0])
            removed = [row for row in self.store.clips if row["id"] in wanted]
            self.store.clips = [row for row in self.store.clips if row["id"] not in wanted]
            self.rows = [(row["path"],) for row in removed]
        elif text.startswith("SELECT s.id FROM ac_sessions"):
            server_name, cutoff = params
            protected = _predicate_statuses(text)
            self.rows = [(sid,) for sid, session in sorted(self.store.sessions.items())
                         if session["server_name"] == server_name
                         and session["ended"] is not None and session["ended"] < cutoff
                         and not self.store.has_flag(sid, protected)]
        elif text.startswith("SELECT sc.session_id AS id, sc.path AS path FROM ac_screenshots"):
            session_ids = set(params[0])
            self.rows = ([(row["session_id"], row["path"]) for row in self.store.screenshots
                          if row["session_id"] in session_ids]
                         + [(row["session_id"], row["path"]) for row in self.store.clips
                            if row["session_id"] in session_ids])
        elif text.startswith("SELECT sc.path FROM ac_screenshots"):
            session_ids = set(params[0])
            self.rows = [(row["path"],) for row in self.store.screenshots
                         if row["session_id"] in session_ids]
        elif text.startswith("SELECT cl.path FROM ac_clips"):
            session_ids = set(params[0])
            self.rows = [(row["path"],) for row in self.store.clips
                         if row["session_id"] in session_ids]
        elif text.startswith("DELETE FROM ac_sessions WHERE id = ANY"):
            session_ids = set(params[0])
            for session_id in session_ids:
                self.store.sessions.pop(session_id, None)
            self.store.flags = [flag for flag in self.store.flags
                                if flag["session_id"] not in session_ids]
            self.store.screenshots = [row for row in self.store.screenshots
                                      if row["session_id"] not in session_ids]
            self.store.clips = [row for row in self.store.clips
                                if row["session_id"] not in session_ids]
            self.rows = []
        else:
            self.rows = []

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.rows[0] if self.rows else None


class _Conn:
    def __init__(self, store: _Store):
        self.store = store

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    def cursor(self):
        return _Cursor(self.store)


class _Pool:
    def __init__(self, store: _Store):
        self.store = store

    def connection(self):
        return _Conn(self.store)


@pytest.fixture
def store():
    return _Store()


@pytest.fixture
def pool(store):
    return _Pool(store)


def test_retention_days_defaults_to_30_and_zero_keeps_forever():
    assert retention_days(None) == 30
    assert retention_days({}) == 30
    assert retention_days({"retention_days": 7}) == 7
    assert retention_days({"retention_days": 0}) == 0
    # invalid values fall back to the default rather than deleting everything
    assert retention_days({"retention_days": -1}) == 30
    assert retention_days({"retention_days": True}) == 30
    assert retention_days({"retention_days": "nope"}) == 30


CUTOFF = datetime(2027, 1, 1, 12, 0, 0)
OLD = CUTOFF - timedelta(days=1)
FRESH = CUTOFF + timedelta(days=1)


def _seed(store: _Store) -> None:
    """Five expired closed sessions on Gotland, one per review status plus one unconfirmed."""
    labels = {
        1: "confirmed",   # status 'confirm' (protected)
        2: "dismissed",   # status 'dismiss'
        3: "open",        # status 'open'
        4: "watched",     # status 'watch'
        5: "no-flag",     # no flag at all
    }
    for session_id in labels:
        store.add_session(session_id, "Gotland", OLD)
        store.add_screenshot(session_id, f"/srv/ac-{session_id}.png", OLD)
        store.add_clip(session_id, f"/srv/ac-{session_id}.acmi", OLD)
    store.add_flag(1, "confirm")
    store.add_flag(2, "dismiss")
    store.add_flag(3, "open")
    store.add_flag(4, "watch")


@pytest.mark.asyncio
async def test_purge_retention_keeps_confirmed_evidence_and_removes_the_rest(store, pool):
    _seed(store)
    removed = await writes.purge_retention(pool, "Gotland", CUTOFF)

    # Confirmed session: rows survive, session survives.
    remaining_sessions = {row["session_id"] for row in store.screenshots}
    assert 1 in remaining_sessions
    assert "ac-1.png" in {Path(row["path"]).name for row in store.screenshots}
    assert "ac-1.acmi" in {Path(row["path"]).name for row in store.clips}
    assert 1 in store.sessions

    # Dismissed, watched and unconfirmed sessions: rows, media and session row are gone.
    for session_id in (2, 4, 5):
        assert session_id not in store.sessions
        assert session_id not in remaining_sessions
        assert session_id not in {row["session_id"] for row in store.clips}

    # Open flag keeps its session row as before, but not its media.
    assert 3 in store.sessions
    assert 3 not in remaining_sessions
    assert 3 not in {row["session_id"] for row in store.clips}

    assert removed["protected"] == {"screenshots": 1, "clips": 1, "sessions": 1}
    assert removed["sessions"] == 3  # sessions 2, 4 and 5
    assert sorted(Path(path).name for path in removed["screenshots"]) == [
        "ac-2.png", "ac-3.png", "ac-4.png", "ac-5.png"]
    assert sorted(Path(path).name for path in removed["clips"]) == [
        "ac-2.acmi", "ac-3.acmi", "ac-4.acmi", "ac-5.acmi"]


@pytest.mark.asyncio
async def test_confirmed_session_with_no_open_flag_is_not_deleted(store, pool):
    _seed(store)
    await writes.purge_retention(pool, "Gotland", CUTOFF)
    session = store.sessions[1]
    assert session["server_name"] == "Gotland"
    assert store.has_flag(1, {"confirm"})


@pytest.mark.asyncio
async def test_watched_session_matches_the_documented_choice(store, pool):
    # Only confirmed is protected: a watched finding expires like noise.
    _seed(store)
    await writes.purge_retention(pool, "Gotland", CUTOFF)
    assert 4 not in store.sessions
    assert not any(row["session_id"] == 4 for row in store.screenshots)
    assert not any(row["session_id"] == 4 for row in store.clips)


@pytest.mark.asyncio
async def test_fresh_evidence_survives_any_status(store, pool):
    store.add_session(1, "Gotland", None)
    store.add_screenshot(1, "/srv/ac-fresh.png", FRESH)
    store.add_clip(1, "/srv/ac-fresh.acmi", FRESH)
    removed = await writes.purge_retention(pool, "Gotland", CUTOFF)
    assert removed["screenshots"] == []
    assert removed["clips"] == []
    assert removed["sessions"] == 0
    assert len(store.screenshots) == 1
    assert len(store.clips) == 1


@pytest.mark.asyncio
async def test_other_servers_are_untouched(store, pool):
    store.add_session(1, "Gotland", OLD)
    store.add_screenshot(1, "/srv/gotland.png", OLD)
    store.add_clip(1, "/srv/gotland.acmi", OLD)
    store.add_session(2, "Caucasus", OLD)
    store.add_screenshot(2, "/srv/caucasus.png", OLD)
    store.add_clip(2, "/srv/caucasus.acmi", OLD)
    removed = await writes.purge_retention(pool, "Gotland", CUTOFF)
    assert removed["sessions"] == 1
    assert 2 in store.sessions
    assert any(row["path"] == "/srv/caucasus.png" for row in store.screenshots)
    assert any(row["path"] == "/srv/caucasus.acmi" for row in store.clips)


class _Node:
    def __init__(self, missing: set[str] | None = None):
        self.removed: list[str] = []
        self.missing = missing or set()

    async def remove_file(self, path):
        self.removed.append(path)
        if path in self.missing:
            raise FileNotFoundError(path)


class _Server:
    def __init__(self, name: str, node: _Node):
        self.name = name
        self.node = node


def _cleanup_listener(config: dict, servers: dict, apool=None):
    listener = object.__new__(AnticheatEventListener)
    listener.log = logging.getLogger("tests.anticheat_retention")
    listener.apool = apool if apool is not None else object()
    listener.bot = types.SimpleNamespace(servers=servers)
    listener.get_config = lambda server=None, **kwargs: config
    return listener


@pytest.mark.asyncio
async def test_cleanup_pass_removes_noise_files_and_keeps_confirmed_files(store, pool):
    _seed(store)
    node = _Node()
    listener = _cleanup_listener({"retention_days": 30}, {"Gotland": _Server("Gotland", node)},
                                 apool=pool)
    now = CUTOFF + timedelta(days=30)

    totals = await listener.run_retention_cleanup(now=now)
    assert totals == {"screenshots": 4, "clips": 4, "sessions": 3}
    removed_names = sorted(Path(path).name for path in node.removed)
    assert "ac-1.png" not in removed_names
    assert "ac-1.acmi" not in removed_names
    assert removed_names == ["ac-2.acmi", "ac-2.png", "ac-3.acmi", "ac-3.png",
                             "ac-4.acmi", "ac-4.png", "ac-5.acmi", "ac-5.png"]
    assert 1 in store.sessions


@pytest.mark.asyncio
async def test_cleanup_log_reports_kept_confirmed_counts(store, pool, caplog):
    _seed(store)
    node = _Node()
    listener = _cleanup_listener({"retention_days": 30}, {"Gotland": _Server("Gotland", node)},
                                 apool=pool)
    now = CUTOFF + timedelta(days=30)
    with caplog.at_level(logging.INFO, logger="tests.anticheat_retention"):
        await listener.run_retention_cleanup(now=now)
    lines = [record.getMessage() for record in caplog.records]
    assert any("kept 1 screenshots, 1 clips and 1 sessions of confirmed findings" in line
               for line in lines), lines


@pytest.mark.asyncio
async def test_cleanup_pass_cutoff_and_missing_file_tolerated(monkeypatch):
    calls = []

    async def purge_retention(apool, server_name, cutoff):
        calls.append((server_name, cutoff))
        return {"screenshots": ["/gone/ac-1.png", "/srv/ac-2.png"],
                "clips": ["/gone/ac-1.acmi"],
                "sessions": 2}

    monkeypatch.setattr(writes, "purge_retention", purge_retention)
    node = _Node(missing={"/gone/ac-1.png", "/gone/ac-1.acmi"})
    server = _Server("Gotland", node)
    listener = _cleanup_listener({"retention_days": 30}, {"Gotland": server})
    now = datetime(2027, 1, 31, 12, 0, 0)

    totals = await listener.run_retention_cleanup(now=now)
    assert calls == [("Gotland", now - timedelta(days=30))]
    assert totals == {"screenshots": 2, "clips": 1, "sessions": 2}
    assert node.removed == ["/gone/ac-1.png", "/srv/ac-2.png", "/gone/ac-1.acmi"]


@pytest.mark.asyncio
async def test_retention_zero_disables_the_cleanup(monkeypatch, store, pool):
    async def purge_retention(*args, **kwargs):
        raise AssertionError("retention_days = 0 must not touch the database")

    _seed(store)
    monkeypatch.setattr(writes, "purge_retention", purge_retention)
    node = _Node()
    listener = _cleanup_listener({"retention_days": 0}, {"Gotland": _Server("Gotland", node)},
                                 apool=pool)
    totals = await listener.run_retention_cleanup(now=datetime(2027, 1, 31, 12, 0, 0))
    assert totals == {"screenshots": 0, "clips": 0, "sessions": 0}
    assert node.removed == []
    assert len(store.screenshots) == 5
    assert len(store.clips) == 5
    assert len(store.sessions) == 5


@pytest.mark.asyncio
async def test_retention_missing_config_uses_default_30_days(monkeypatch):
    calls = []

    async def purge_retention(apool, server_name, cutoff):
        calls.append((server_name, cutoff))
        return {"screenshots": [], "clips": [], "sessions": 0}

    monkeypatch.setattr(writes, "purge_retention", purge_retention)
    listener = _cleanup_listener({}, {"Gotland": _Server("Gotland", _Node())})
    now = datetime(2027, 1, 31, 12, 0, 0)
    await listener.run_retention_cleanup(now=now)
    assert calls == [("Gotland", now - timedelta(days=30))]


def test_schema_sample_and_readme_document_retention_days():
    from ruamel.yaml import YAML

    schema = YAML(typ="safe").load(
        (REPO / "plugins/anticheat/schemas/anticheat_schema.yaml").read_text(encoding="utf-8"))
    block = schema["schema;element_schema"]["mapping"]["retention_days"]
    assert block["type"] == "int"
    assert block["range"] == {"min": 0, "max": 3650}
    assert block["example"] == "30"
    assert "confirmed findings" in block["desc"]
    sample = YAML(typ="safe").load(
        (REPO / "samples/plugins/anticheat.yaml").read_text(encoding="utf-8"))
    assert sample["DEFAULT"]["retention_days"] == 30
    readme = (REPO / "plugins/anticheat/README.md").read_text(encoding="utf-8")
    assert "retention_days: 30" in readme
    assert "Retention cleanup" in readme
    assert "Screenshots/evidences" in readme
    assert "Confirmed evidence is moved to Screenshots/evidences" in readme
    assert "Evidence tied to a confirmed finding is kept permanently" in readme


def test_retention_sql_protects_confirm_only():
    source = Path(writes.__file__).read_text(encoding="utf-8")
    body = " ".join(source[source.index("async def purge_retention"):].split())
    # Screenshot and clip deletes exclude confirmed sessions; watches are not protected.
    assert body.count("f.status = 'confirm')") == 5
    assert body.count("f.status IN ('open', 'confirm'))") == 1
    assert "f.status = 'watch'" not in body
    assert "f.status = 'dismiss'" not in body


def test_retention_cleanup_is_wired_to_the_daily_loop():
    source = Path(listener_mod.__file__).read_text(encoding="utf-8")
    assert "RETENTION_INTERVAL_S = 86400" in source
    assert "start_retention_cleanup()" in source


# ------------------------------------------------------------ Screenshots/evidences guard

@pytest.mark.parametrize("path", [
    "/srv/inst/Screenshots/evidences/ac-1-42.0.png",
    "C:\\DCS\\Screenshots\\evidences\\ac-1-42.0.png",
    "D:/DCS/Screenshots/evidences/nested/ac-1-42.0.png",
    "/srv/inst/screenshots/EVIDENCES/ac-1-42.0.png",
    "Screenshots/evidences/ac-1-42.0.png",
])
def test_the_evidence_path_guard_matches_every_separator_and_case(path):
    assert writes.is_archived_evidence_path(path) is True


@pytest.mark.parametrize("path", [
    "/srv/inst/Screenshots/anticheat/ac-1-42.0.png",
    "C:\\DCS\\Screenshots\\anticheat\\ac-1-42.0.png",
    "/srv/inst/evidences/ac-1-42.0.png",
    "/srv/inst/Screenshots/evidences-old/ac-1-42.0.png",
    "/srv/inst/Screenshots/my-evidence/ac-1-42.0.png",
    "", None,
])
def test_the_evidence_path_guard_rejects_other_directories(path):
    assert writes.is_archived_evidence_path(path) is False


@pytest.mark.asyncio
async def test_retention_leaves_unconfirmed_evidence_under_evidences_untouched(store, pool):
    store.add_session(1, "Gotland", OLD)
    store.add_screenshot(1, "/srv/inst/Screenshots/evidences/ac-1.png", OLD)
    store.add_clip(1, "C:\\DCS\\Screenshots\\evidences\\ac-1.acmi", OLD)
    store.add_screenshot(1, "/srv/inst/Screenshots/anticheat/ac-old.png", OLD)
    store.add_clip(1, "/srv/inst/Tacview/evidence/ac-old.acmi", OLD)

    removed = await writes.purge_retention(pool, "Gotland", CUTOFF)

    # rows under Screenshots/evidences survive with their files, whatever the separators
    assert [row["path"] for row in store.screenshots] == [
        "/srv/inst/Screenshots/evidences/ac-1.png"]
    assert [row["path"] for row in store.clips] == [
        "C:\\DCS\\Screenshots\\evidences\\ac-1.acmi"]
    assert removed["screenshots"] == ["/srv/inst/Screenshots/anticheat/ac-old.png"]
    assert removed["clips"] == ["/srv/inst/Tacview/evidence/ac-old.acmi"]
    # the archived evidence keeps its session row as well
    assert 1 in store.sessions


@pytest.mark.asyncio
async def test_listener_never_removes_a_file_under_evidences(store, pool):
    node = _Node()
    listener = _cleanup_listener({"retention_days": 30},
                                 {"Gotland": _Server("Gotland", node)}, apool=pool)
    await listener._remove_retention_files(
        listener.bot.servers["Gotland"], "screenshots",
        ["/srv/inst/Screenshots/evidences/ac-1.png",
         "C:\\DCS\\Screenshots\\evidences\\ac-1.png",
         "/srv/inst/Screenshots/anticheat/ac-2.png"])
    assert node.removed == ["/srv/inst/Screenshots/anticheat/ac-2.png"]
