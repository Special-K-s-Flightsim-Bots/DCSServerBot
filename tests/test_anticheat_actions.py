"""Pins for the anticheat review actions, the schema columns and their registry entries.

No PostgreSQL is reached: the actions run against an in-memory double of the driver's shape that
parses every statement through psycopg's own placeholder reader and applies the semantics the
statements state (filters, LIKE escape, ordering, the conditional flag UPDATE and the watchlist
INSERT). The ``watch`` decision drives the real ``plugins.mission.actions.watch_player`` action
through ``call_action`` against the same double.
"""
from __future__ import annotations

import re
import sys
import types
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from psycopg._queries import PostgresQuery
from psycopg.adapt import Transformer

from core import UploadStatus
from core import actions as seam
from core.action_results import NOT_FOUND
from core.actions import ACTION_KIND_READ, ACTION_KIND_WRITE, ActionContext, kind_of
from core.tacview import scan
from plugins.anticheat import clips
from plugins.anticheat.actions import (
    anticheat_decide, anticheat_finding, anticheat_incident, anticheat_incidents,
    anticheat_queue, anticheat_screenshot, anticheat_servers,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 12, 27, 20, 0, 0)
PNG = b"\x89PNG\r\n\x1a\nframe"
SCREENSHOT_PATH = "/srv/inst/Screenshots/anticheat/ac-1-42.0.png"
RECORDING_ROOT = "/export"
RECORDING_PATH = "2026-12-27/rec.acmi"
RECORDING_FULL = f"{RECORDING_ROOT}/{RECORDING_PATH}"
CLIP_TARGET = "/srv/inst/Tacview/evidence/ac-10-7.acmi"
ACMI = (
    "FileType=text/acmi/tacview\n"
    "FileVersion=2.2\n"
    "0,ReferenceTime=2026-12-27T19:59:00Z\n"
    "#0\n"
    "3,Type=Ground+Structure,Name=Building\n"
    "#20\n"
    "1,Type=Air+FixedWing,Name=FA-18C_hornet,Pilot=Falcon-7,Group=Blue\n"
    "#80\n"
    "-1\n"
    "#100\n"
    "3,T=1|2|3\n"
).encode("utf-8")

READ_ACTIONS = ("anticheat_queue", "anticheat_finding", "anticheat_incidents",
                "anticheat_incident", "anticheat_servers", "anticheat_screenshot")
WRITE_ACTIONS = ("anticheat_decide",)


# ------------------------------------------------------------------ driver-shape double

def _driver_query(statement: str, params=None) -> PostgresQuery:
    """Parse *statement* with psycopg's placeholder reader, as a real execute does first."""
    query = PostgresQuery(Transformer())
    query.convert(statement, tuple(params) if params is not None else None)
    return query


def _like(statement: str, pattern: str, value: str) -> bool:
    """``ILIKE`` with the statement's own ESCAPE character (``%`` and ``_`` stay wildcards)."""
    found = re.search(r"ESCAPE\s+'([^'])'", statement, re.IGNORECASE)
    escape = found.group(1) if found else "\\"
    body: list[str] = []
    index = 0
    while index < len(pattern):
        char = pattern[index]
        if char == escape and index + 1 < len(pattern):
            body.append(re.escape(pattern[index + 1]))
            index += 2
            continue
        if char == "%":
            body.append(".*")
        elif char == "_":
            body.append(".")
        else:
            body.append(re.escape(char))
        index += 1
    return bool(re.match("^" + "".join(body) + "$", str(value or ""),
                         re.IGNORECASE | re.DOTALL))


class _Store:
    def __init__(self):
        self.sessions: dict[int, dict] = {}
        self.evidence: list[dict] = []
        self.flags: dict[int, dict] = {}
        self.incidents: dict[int, dict] = {}
        self.screenshots: dict[int, dict] = {}
        self.players: dict[str, dict] = {}
        self.watchlist: dict[str, dict] = {}
        self.clips: list[dict] = []
        self.tacview_tables: set[str] = set()
        self.tacview_recordings: list[dict] = []
        self.tacview_aircraft: list[dict] = []
        self.tacview_checkpoints: list[dict] = []
        self.statements: list[str] = []
        self.calls: list[tuple[str, tuple]] = []
        self.now = NOW
        self._evidence_id = 0
        self._clip_id = 0

    def add_player(self, ucid: str, name: str) -> None:
        self.players[ucid] = {"ucid": ucid, "name": name}

    def add_session(self, session_id: int, ucid: str, server_name: str,
                    mission_name: str | None = "Foothold v3.2", **kwargs) -> None:
        self.sessions[session_id] = {
            "id": session_id, "ucid": ucid, "server_name": server_name,
            "mission_name": mission_name, "started": NOW, "ended": None, "samples": 0,
            "agent_state": None, "agent_version": None, **kwargs,
        }

    def add_flag(self, flag_id: int, ucid: str, session_id: int, *, severity: str = "critical",
                 score: float = 1.0, status: str = "open", opened: datetime = NOW,
                 note: str = "finding detail", **kwargs) -> None:
        self.flags[flag_id] = {
            "id": flag_id, "ucid": ucid, "session_id": session_id, "severity": severity,
            "score": score, "status": status, "opened": opened, "closed": None,
            "reviewer": None, "decision": None, "note": note, "review_note": None, **kwargs,
        }

    def add_evidence(self, session_id: int, detector: str, *, severity: str = "critical",
                     mission_time: float = 100.0, created: datetime | None = None,
                     detail: str = "", measured: dict | None = None,
                     expected: dict | None = None, evidence_ref: str | None = None) -> None:
        self._evidence_id += 1
        self.evidence.append({
            "id": self._evidence_id, "session_id": session_id, "detector": detector,
            "severity": severity, "mission_time": mission_time,
            "created": created or NOW, "measured": measured or {},
            "expected": expected or {}, "detail": detail, "evidence_ref": evidence_ref,
        })

    def add_screenshot(self, screenshot_id: int, session_id: int, ucid: str,
                       path: str | None = SCREENSHOT_PATH,
                       mission_time: float | None = 42.0, kind: str | None = None,
                       evidence_id: int | None = None) -> None:
        self.screenshots[screenshot_id] = {
            "id": screenshot_id, "session_id": session_id, "ucid": ucid, "path": path,
            "mission_time": mission_time, "created": NOW, "kind": kind,
            "evidence_id": evidence_id,
        }

    def add_recording(self, recording_id: int, *, server_name: str | None = None,
                      root: str = RECORDING_ROOT, path: str = RECORDING_PATH,
                      duration: float = 100.0, reference_time: datetime | None = None,
                      recording_time: datetime | None = None, title: str | None = None,
                      node_name: str = "node-1") -> None:
        self.tacview_recordings.append({
            "id": recording_id, "node_name": node_name, "server_name": server_name,
            "root": root, "path": path, "duration": duration,
            "reference_time": reference_time or NOW - timedelta(seconds=60),
            "recording_time": recording_time, "title": title,
        })

    def add_aircraft(self, recording_id: int, pilot: str, *, player_ucid: str | None = None,
                     object_id: int = 1, created_offset: float = 20.0,
                     deleted_offset: float = 80.0) -> None:
        self.tacview_aircraft.append({
            "recording_id": recording_id, "object_id": object_id, "pilot": pilot,
            "player_ucid": player_ucid, "created_offset": created_offset,
            "deleted_offset": deleted_offset,
        })

    def add_checkpoint(self, recording_id: int, offset_seconds: float, state: bytes,
                       source_size: int, source_fingerprint: str, marker: str = "#0") -> None:
        self.tacview_checkpoints.append({
            "recording_id": recording_id, "offset_seconds": offset_seconds, "marker": marker,
            "state": state, "source_size": source_size,
            "source_fingerprint": source_fingerprint,
        })

    def match_rows(self, params: tuple) -> list[dict]:
        server_name, ended, started, ucid, player_name, pilot_name = params
        rows: list[dict] = []
        for rec in self.tacview_recordings:
            if rec["server_name"] not in (None, server_name):
                continue
            rec_start = rec["recording_time"] or rec["reference_time"]
            rec_end = rec_start + timedelta(seconds=float(rec["duration"] or 0))
            if not (rec_start < ended and rec_end > started):
                continue
            for aircraft in self.tacview_aircraft:
                if aircraft["recording_id"] != rec["id"]:
                    continue
                matched = aircraft["player_ucid"] == ucid or (
                    aircraft["player_ucid"] is None and pilot_name != ""
                    and (aircraft["pilot"] or "").lower() == pilot_name.lower())
                if not matched:
                    continue
                rows.append({
                    "id": rec["id"], "node_name": rec["node_name"], "root": rec["root"],
                    "path": rec["path"], "duration": rec["duration"],
                    "object_id": aircraft["object_id"], "pilot": aircraft["pilot"],
                    "player_ucid": aircraft["player_ucid"],
                    "created_offset": aircraft["created_offset"],
                    "deleted_offset": aircraft["deleted_offset"],
                })
        rows.sort(key=lambda row: (row["id"], row["created_offset"], row["object_id"]))
        return rows

    def add_incident(self, incident_id: int, server_name: str, *, mission_name: str | None = None,
                     detector: str = "injected_spawn", severity: str = "critical",
                     mission_time: float | None = 1832.4, created: datetime | None = None,
                     payload: dict | None = None, detail: str = "", status: str = "open") -> None:
        self.incidents[incident_id] = {
            "id": incident_id, "server_name": server_name, "mission_name": mission_name,
            "detector": detector, "severity": severity, "mission_time": mission_time,
            "created": created or NOW, "payload": payload or {}, "detail": detail,
            "status": status,
        }

    # -- reads

    def queue_rows(self, statement: str, params: tuple) -> list[dict]:
        index = 0
        server = severity = status = None
        patterns = None
        if "s.server_name = %s" in statement:
            server = params[index]
            index += 1
        if "f.severity = %s" in statement:
            severity = params[index]
            index += 1
        if "f.status = %s" in statement:
            status = params[index]
            index += 1
        if "p.name ILIKE %s" in statement:
            patterns = (params[index], params[index + 1])
            index += 2
        assert index == len(params), f"unconsumed parameters for the queue: {statement}"
        rows: list[dict] = []
        for flag in self.flags.values():
            session = self.sessions[flag["session_id"]]
            player = self.players.get(flag["ucid"])
            if server is not None and session["server_name"] != server:
                continue
            if severity is not None and flag["severity"] != severity:
                continue
            if status is not None and flag["status"] != status:
                continue
            if patterns is not None:
                name_match = player is not None and _like(statement, patterns[0],
                                                          player["name"] or "")
                ucid_match = _like(statement, patterns[1], flag["ucid"])
                if not (name_match or ucid_match):
                    continue
            detectors = sorted({row["detector"] for row in self.evidence
                                if row["session_id"] == flag["session_id"]})
            screenshots = sum(1 for shot in self.screenshots.values()
                              if shot["session_id"] == flag["session_id"])
            rows.append({
                "id": flag["id"], "ucid": flag["ucid"],
                "player_name": player["name"] if player else None,
                "server_name": session["server_name"], "mission_name": session["mission_name"],
                "severity": ("critical" if flag["severity"] == "critical" or any(
                    row["severity"] == "critical"
                    and row["session_id"] == flag["session_id"] for row in self.evidence)
                    else flag["severity"]),
                "score": flag["score"], "status": flag["status"],
                "opened": flag["opened"], "detectors": detectors, "screenshots": screenshots,
            })
        compound = re.search(r"ORDER BY f\.severity (ASC|DESC), f\.opened DESC, f\.id DESC",
                             statement)
        if compound:
            direction = compound.group(1)
            rows.sort(key=lambda row: row["id"], reverse=True)
            rows.sort(key=lambda row: row["opened"] or datetime.min, reverse=True)
            rows.sort(key=lambda row: row["severity"], reverse=(direction == "DESC"))
            return rows
        match = re.search(r"ORDER BY (\S+) (ASC|DESC), f\.id (ASC|DESC)", statement)
        if not match:
            raise AssertionError(f"unmodelled queue order: {statement}")
        expression, direction, id_direction = match.groups()
        keys = {
            "f.score": lambda row: row["score"],
            "p.name": lambda row: row["player_name"] or "",
            "f.severity": lambda row: row["severity"],
            "s.server_name": lambda row: row["server_name"],
            "s.mission_name": lambda row: row["mission_name"] or "",
            "f.opened": lambda row: row["opened"],
            "screenshots": lambda row: row["screenshots"],
            "detectors": lambda row: tuple(row["detectors"]),
        }
        if expression not in keys:
            raise AssertionError(f"unmodelled queue order column: {expression}")
        rows.sort(key=lambda row: row["id"], reverse=(id_direction == "DESC"))
        rows.sort(key=keys[expression], reverse=(direction == "DESC"))
        return rows

    def read(self, statement: str, params: tuple) -> list[dict]:
        if statement.startswith("SELECT f.id, f.ucid, p.name AS player_name"):
            return self.queue_rows(statement, params)
        if statement.startswith(
                "SELECT f.id, f.ucid, f.session_id, f.status, f.note, s.server_name"):
            flag = self.flags.get(int(params[0]))
            if flag is None:
                return []
            session = self.sessions.get(flag["session_id"])
            return [{"id": flag["id"], "ucid": flag["ucid"],
                     "session_id": flag["session_id"], "status": flag["status"],
                     "note": flag["note"],
                     "server_name": session["server_name"] if session else None}]
        if statement.startswith("SELECT id, ucid, session_id, severity, score, status, opened"):
            flag = self.flags.get(int(params[0]))
            return [dict(flag)] if flag else []
        if statement.startswith("SELECT id, ucid, server_name, mission_name, started, ended"):
            session = self.sessions.get(int(params[0]))
            return [dict(session)] if session else []
        if statement.startswith("SELECT ucid, name FROM players WHERE ucid = %s"):
            player = self.players.get(params[0])
            return [dict(player)] if player else []
        if statement.startswith("SELECT id, detector, severity, mission_time, created, measured"):
            assert "ORDER BY created DESC, id DESC" in statement
            rows = [dict(row) for row in self.evidence if row["session_id"] == int(params[0])]
            rows.sort(key=lambda row: (row["created"], row["id"]), reverse=True)
            return rows
        if statement.startswith("SELECT id, path, mission_time, created, kind, evidence_id FROM ac_screenshots"):
            assert "ORDER BY mission_time ASC NULLS LAST, id ASC" in statement
            rows = [dict(row) for row in self.screenshots.values()
                    if row["session_id"] == int(params[0])]
            rows.sort(key=lambda row: (row["mission_time"] is None,
                                       row["mission_time"] if row["mission_time"] is not None
                                       else 0, row["id"]))
            return rows
        if statement.startswith("SELECT id, server_name, mission_name, detector, severity"):
            if "WHERE id = %s" in statement:
                row = self.incidents.get(int(params[0]))
                return [dict(row)] if row else []
            rows = [dict(row) for row in self.incidents.values()]
            if "WHERE server_name = %s" in statement:
                rows = [row for row in rows if row["server_name"] == params[0]]
            rows.sort(key=lambda row: (row["created"], row["id"]), reverse=True)
            return rows
        if statement.startswith("SELECT server_name FROM ac_sessions UNION"):
            names = ({session["server_name"] for session in self.sessions.values()}
                     | {incident["server_name"] for incident in self.incidents.values()})
            return [{"server_name": name} for name in sorted(names)]
        if statement.startswith("SELECT sc.id, sc.path, sc.session_id, s.server_name"):
            shot = self.screenshots.get(int(params[0]))
            if shot is None:
                return []
            session = self.sessions[shot["session_id"]]
            return [{"id": shot["id"], "path": shot["path"], "session_id": shot["session_id"],
                     "server_name": session["server_name"]}]
        if statement.startswith(
                "SELECT id, path FROM ac_screenshots WHERE session_id = %s ORDER BY id"):
            return [{"id": row["id"], "path": row["path"]}
                    for row in sorted(self.screenshots.values(), key=lambda item: item["id"])
                    if row["session_id"] == int(params[0])]
        if statement.startswith(
                "SELECT id, path FROM ac_clips WHERE session_id = %s ORDER BY id"):
            return [{"id": clip["id"], "path": clip["path"]}
                    for clip in sorted(self.clips, key=lambda item: item["id"])
                    if clip["session_id"] == int(params[0])]
        if statement.startswith("SELECT 1 AS present FROM watchlist WHERE player_ucid = %s"):
            return [{"present": 1}] if params[0] in self.watchlist else []
        if statement.startswith("SELECT to_regclass(%s) AS present"):
            return [{"present": params[0] if params[0] in self.tacview_tables else None}]
        if statement.startswith("SELECT 1 AS present FROM ac_clips WHERE flag_id = %s LIMIT 1"):
            found = any(clip["flag_id"] == int(params[0]) for clip in self.clips)
            return [{"present": 1}] if found else []
        if statement.startswith("SELECT server_name, started, ended FROM ac_sessions WHERE id = %s"):
            session = self.sessions.get(int(params[0]))
            if session is None:
                return []
            return [{"server_name": session["server_name"], "started": session["started"],
                     "ended": session["ended"]}]
        if statement.startswith("SELECT name FROM players WHERE ucid = %s"):
            player = self.players.get(params[0])
            return [{"name": player["name"]}] if player else []
        if statement.startswith("SELECT r.id, r.node_name, r.root, r.path, r.duration"):
            return self.match_rows(params)
        if statement.startswith(
                "SELECT state, source_size, source_fingerprint FROM tacview_checkpoints"):
            recording_id, start = int(params[0]), float(params[1])
            rows = [dict(row) for row in self.tacview_checkpoints
                    if row["recording_id"] == recording_id
                    and row["offset_seconds"] <= start]
            rows.sort(key=lambda row: row["offset_seconds"], reverse=True)
            return rows[:1]
        if statement.startswith(
                "SELECT id, path, recording_id, start_s, end_s, created FROM ac_clips"):
            assert "ORDER BY id ASC" in statement
            return [{"id": clip["id"], "path": clip["path"],
                     "recording_id": clip["recording_id"], "start_s": clip["start_s"],
                     "end_s": clip["end_s"], "created": clip["created"]}
                    for clip in sorted(self.clips, key=lambda item: item["id"])
                    if clip["flag_id"] == int(params[0])]
        raise AssertionError(f"unmodelled read: {statement}")

    # -- writes

    def write(self, statement: str, params: tuple, cursor: "_Cursor") -> None:
        if statement.startswith("INSERT INTO watchlist"):
            assert statement.endswith("ON CONFLICT (player_ucid) DO NOTHING")
            ucid, reason, created_by = params
            if ucid in self.watchlist:
                cursor.rowcount = 0
                return
            self.watchlist[ucid] = {"player_ucid": ucid, "reason": reason,
                                    "created_by": created_by, "created_at": self.now}
            cursor.rowcount = 1
            return
        if statement.startswith("UPDATE ac_flags SET status"):
            assert statement.endswith("WHERE id = %s AND status = 'open' RETURNING id")
            status, decision, reviewer, review_note, flag_id = params
            flag = self.flags.get(int(flag_id))
            if flag is None or flag["status"] != "open":
                cursor._one = None
                cursor.rowcount = 0
                return
            flag.update({"status": status, "decision": decision, "reviewer": reviewer,
                         "closed": self.now, "review_note": review_note})
            cursor._one = {"id": flag["id"]}
            cursor.rowcount = 1
            return
        if statement.startswith("UPDATE ac_screenshots SET path = %s WHERE id = %s"):
            path, screenshot_id = params
            shot = self.screenshots.get(int(screenshot_id))
            if shot is None:
                cursor.rowcount = 0
                return
            shot["path"] = path
            cursor.rowcount = 1
            return
        if statement.startswith("UPDATE ac_clips SET path = %s WHERE id = %s"):
            path, clip_id = params
            for clip in self.clips:
                if clip["id"] == int(clip_id):
                    clip["path"] = path
                    cursor.rowcount = 1
                    return
            cursor.rowcount = 0
            return
        if statement.startswith("INSERT INTO ac_clips"):
            assert statement.endswith("RETURNING id")
            assert "ON CONFLICT (flag_id, recording_id) DO NOTHING" in statement
            flag_id, session_id, ucid, recording_id, path, start_s, end_s = params
            if any(clip["flag_id"] == flag_id and clip["recording_id"] == recording_id
                   for clip in self.clips):
                cursor._one = None
                cursor.rowcount = 0
                return
            self._clip_id += 1
            self.clips.append({
                "id": self._clip_id, "flag_id": flag_id, "session_id": session_id,
                "ucid": ucid, "recording_id": recording_id, "path": path,
                "start_s": start_s, "end_s": end_s, "created": self.now,
            })
            cursor._one = {"id": self._clip_id}
            cursor.rowcount = 1
            return
        raise AssertionError(f"unmodelled write: {statement}")


class _Cursor:
    def __init__(self, store: _Store):
        self.store = store
        self._rows: list = []
        self._one = None
        self._is_select = False
        self.rowcount = 0

    async def execute(self, sql, params=None):
        statement = " ".join(str(sql).split())
        self.store.statements.append(statement)
        params = tuple(params or ())
        self.store.calls.append((statement, params))
        _driver_query(statement, params)
        self._rows = []
        self._one = None
        self.rowcount = 0
        self._is_select = statement.upper().startswith("SELECT")
        if self._is_select:
            self._rows = self.store.read(statement, params)
            self._one = self._rows[0] if self._rows else None
        else:
            self.store.write(statement, params, self)
        return self

    async def fetchone(self):
        return self._one

    async def fetchall(self):
        assert self._is_select, "the last operation didn't produce records"
        return list(self._rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Connection:
    def __init__(self, store: _Store):
        self.store = store

    def cursor(self, row_factory=None):
        return _Cursor(self.store)

    async def execute(self, sql, params=None):
        return await _Cursor(self.store).execute(sql, params)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Pool:
    def __init__(self, store: _Store):
        self.store = store

    def connection(self):
        return _Connection(self.store)


class _Node:
    apool = None


class _Bus:
    def __init__(self, servers: dict | None = None):
        self.servers = dict(servers or {})


class _AuditBot:
    def __init__(self):
        self.entries: list[tuple] = []

    async def audit(self, event, server=None, actor=None):
        self.entries.append((event, server, actor))


class _FakeNode:
    def __init__(self, content=PNG, error: Exception | None = None):
        self.content = content
        self.error = error
        self.calls: list[str] = []
        self.files: dict[str, bytes] = {}
        self.window_calls: list[tuple] = []
        self.write_calls: list[tuple] = []
        self.write_status = UploadStatus.OK
        self.write_error: Exception | None = None
        self.window_error: Exception | None = None

    async def read_file(self, path: str):
        self.calls.append(path)
        if self.error is not None:
            raise self.error
        return self.content

    async def read_file_window(self, path: str, *, length: int, offset: int | None = None,
                               behind: int | None = None):
        self.window_calls.append((path, length, offset))
        if self.window_error is not None:
            raise self.window_error
        if path not in self.files:
            raise FileNotFoundError(path)
        data = self.files[path]
        start = int(offset or 0)
        return data[start:start + length], len(data), 0

    async def write_file(self, target: str, source: str, overwrite: bool = False):
        self.write_calls.append((target, source, overwrite))
        if self.write_error is not None:
            raise self.write_error
        if self.write_status != UploadStatus.OK:
            return self.write_status
        with open(source, "rb") as handle:
            data = handle.read()
        if target in self.files and not overwrite:
            return UploadStatus.FILE_EXISTS
        self.files[target] = data
        return UploadStatus.OK

    async def create_directory(self, path: str):
        self.created_directories = getattr(self, "created_directories", [])
        self.created_directories.append(path)

    async def list_files(self, path: str, *, pattern: str = '*'):
        prefix = path.rstrip("/\\") + "/"
        return [(key, len(data), 0.0) for key, data in sorted(self.files.items())
                if key.startswith(prefix)]

    async def rename_file(self, old_name: str, new_name: str, *, force: bool | None = False):
        self.renames = getattr(self, "renames", [])
        if old_name not in self.files:
            raise FileNotFoundError(old_name)
        if new_name in self.files and not force:
            raise FileExistsError(new_name)
        self.renames.append((old_name, new_name))
        self.files[new_name] = self.files.pop(old_name)


class _FakeServer:
    def __init__(self, name: str = "Gotland", node: _FakeNode | None = None):
        self.name = name
        self.node = node if node is not None else _FakeNode()
        self.instance = types.SimpleNamespace(home="/srv/inst")


@pytest.fixture
def store() -> _Store:
    return _Store()


@pytest.fixture
def pool(store) -> _Pool:
    return _Pool(store)


@pytest.fixture(autouse=True)
def bot(monkeypatch) -> _AuditBot:
    stub = _AuditBot()
    monkeypatch.setattr("core.actions._resolve_bot", lambda ctx: stub)
    return stub


@pytest.fixture(autouse=True)
def _watch_action_registered():
    """Make the mission plugin's ``watch_player`` action resolvable by qualname."""
    if "watch_player" not in seam.action_registry():
        sys.modules.pop("plugins.mission.actions", None)
        seam.discover_actions(["mission"])
    yield


def make_ctx(pool, *, servers: dict | None = None, display: str = "Special K") -> ActionContext:
    ctx = ActionContext(node=_Node(), bus=_Bus(servers))
    ctx._transport = "web"
    ctx._audit_backend = "local"
    ctx._audit_subject = "specialk"
    ctx._audit_user = display
    ctx._db_pool = pool
    return ctx


def _seed_one_finding(store: _Store) -> None:
    store.add_player("ucid-1", "Falcon-7")
    store.add_session(1, "ucid-1", "5th Guards | Caucasus", "Foothold v3.2")
    store.add_flag(10, "ucid-1", 1, note="Peak 11.4 g implied by turn rate.")


def _seed_clip_source(store: _Store, *, server_name: str | None = "5th Guards | Caucasus",
                      player_ucid: str | None = "ucid-1", pilot: str = "Falcon-7",
                      recording_id: int = 7) -> _FakeNode:
    """A matching recording on the server's node beside a closed session and its ACMI file."""
    store.tacview_tables = {"tacview_recordings", "tacview_aircraft"}
    store.sessions[1]["ended"] = NOW + timedelta(minutes=5)
    store.add_recording(recording_id, server_name=server_name)
    store.add_aircraft(recording_id, pilot, player_ucid=player_ucid)
    node = _FakeNode()
    node.files[RECORDING_FULL] = ACMI
    return node


def _clip_ctx(pool, node: _FakeNode) -> ActionContext:
    return make_ctx(pool, servers={"5th Guards | Caucasus": _FakeServer(
        "5th Guards | Caucasus", node)})


# ------------------------------------------------------------------ schema and version

def _table_block(tables: str, name: str) -> str:
    start = tables.index(f"CREATE TABLE IF NOT EXISTS {name}")
    end = tables.find("CREATE ", start + 1)
    return tables[start:end if end != -1 else len(tables)]


def test_schema_and_version_carry_the_review_columns():
    db_dir = REPO_ROOT / "plugins/anticheat/db"
    tables = (db_dir / "tables.sql").read_text(encoding="utf-8")
    assert "review_note TEXT" in _table_block(tables, "ac_flags")
    assert "mission_name TEXT" in _table_block(tables, "ac_incidents")
    screenshots = _table_block(tables, "ac_screenshots")
    for column in ("session_id INTEGER", "ucid TEXT", "path TEXT",
                   "mission_time DOUBLE PRECISION", "created TIMESTAMP"):
        assert column in screenshots
    clips_block = _table_block(tables, "ac_clips")
    for column in ("flag_id INTEGER NOT NULL", "session_id INTEGER NOT NULL",
                   "ucid TEXT NOT NULL", "recording_id INTEGER", "path TEXT NOT NULL",
                   "start_s DOUBLE PRECISION", "end_s DOUBLE PRECISION",
                   "created TIMESTAMP NOT NULL DEFAULT (now() AT TIME ZONE 'utc')"):
        assert column in clips_block
    assert "UNIQUE (flag_id, recording_id)" in clips_block
    assert "REFERENCES ac_flags(id) ON UPDATE CASCADE ON DELETE CASCADE" in clips_block
    assert "REFERENCES ac_sessions(id) ON UPDATE CASCADE ON DELETE CASCADE" in clips_block
    assert "idx_ac_clips_flag ON ac_clips(flag_id)" in tables
    update_files = sorted(db_dir.glob("update_v*.sql"))
    assert [path.name for path in update_files] == ["update_v1.0.sql", "update_v1.1.sql"]
    update = next(path for path in update_files if path.name == "update_v1.0.sql").read_text(
        encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS ac_clips" in update
    assert "UNIQUE (flag_id, recording_id)" in update
    assert "idx_ac_clips_flag ON ac_clips(flag_id)" in update
    from plugins.anticheat.version import __version__
    assert __version__ == "1.2"


# ------------------------------------------------------------------ registry

def test_the_anticheat_actions_are_discoverable_with_their_kinds():
    saved = dict(seam.action_registry())
    saved_kinds = dict(seam._ACTION_KINDS)
    seam._ACTIONS.clear()
    seam._ACTION_KINDS.clear()
    sys.modules.pop("plugins.anticheat.actions", None)
    try:
        registry = seam.discover_actions(["anticheat"])
        for name in READ_ACTIONS:
            assert name in registry, f"{name} was not registered"
            assert kind_of(name) == ACTION_KIND_READ
        for name in WRITE_ACTIONS:
            assert name in registry, f"{name} was not registered"
            assert kind_of(name) == ACTION_KIND_WRITE
    finally:
        seam._ACTIONS.clear()
        seam._ACTION_KINDS.clear()
        seam._ACTIONS.update(saved)
        seam._ACTION_KINDS.update(saved_kinds)
        sys.modules.pop("plugins.anticheat.actions", None)


# ------------------------------------------------------------------ anticheat_decide

@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["dismiss", "watch", "confirm"])
async def test_decide_updates_the_flag_for_each_decision(store, pool, bot, decision):
    _seed_one_finding(store)
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, decision, note="checked the recording")
    assert result.success
    flag = store.flags[10]
    assert flag["status"] == decision
    assert flag["decision"] == decision
    assert flag["reviewer"] == "Special K"
    assert flag["closed"] == store.now
    assert flag["review_note"] == "checked the recording"
    assert flag["note"] == "Peak 11.4 g implied by turn rate."
    assert any("anticheat" in entry[0].lower() or "finding" in entry[0].lower()
               for entry in bot.entries)
    await clips.drain()


@pytest.mark.asyncio
async def test_watch_adds_the_player_to_the_watchlist_with_the_note_as_reason(store, pool):
    _seed_one_finding(store)
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "watch", note="watchlist reason")
    assert result.success
    assert result.data["watchlist_added"] is True
    row = store.watchlist["ucid-1"]
    assert row["reason"] == "watchlist reason"
    assert row["created_by"] == "Special K"
    assert any(statement.startswith("INSERT INTO watchlist") for statement in store.statements)


@pytest.mark.asyncio
async def test_watch_uses_the_finding_as_reason_when_no_note_is_given(store, pool):
    _seed_one_finding(store)
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "watch")
    assert result.success
    assert store.watchlist["ucid-1"]["reason"] == "Peak 11.4 g implied by turn rate."
    assert store.flags[10]["review_note"] is None


@pytest.mark.asyncio
async def test_watch_leaves_an_existing_watchlist_row_untouched(store, pool):
    _seed_one_finding(store)
    store.watchlist["ucid-1"] = {"player_ucid": "ucid-1", "reason": "earlier reason",
                                 "created_by": "someone", "created_at": NOW}
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "watch", note="new reason")
    assert result.success
    assert result.data["watchlist_added"] is False
    assert store.watchlist["ucid-1"]["reason"] == "earlier reason"
    assert not any(statement.startswith("INSERT INTO watchlist")
                   for statement in store.statements)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["dismiss", "confirm"])
async def test_dismiss_and_confirm_write_nothing_to_the_watchlist(store, pool, decision):
    _seed_one_finding(store)
    store.add_evidence(1, "fuel")
    store.add_screenshot(1, 1, "ucid-1")
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, decision, note="no action")
    assert result.success
    assert store.watchlist == {}
    assert not any("watchlist" in statement for statement in store.statements)
    assert len(store.evidence) == 1
    assert len(store.screenshots) == 1
    await clips.drain()


@pytest.mark.asyncio
async def test_a_non_open_flag_is_refused_without_writing(store, pool):
    _seed_one_finding(store)
    store.flags[10]["status"] = "dismiss"
    before = dict(store.flags[10])
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "confirm", note="late review")
    assert result.success is False
    assert store.flags[10] == before
    assert store.watchlist == {}


@pytest.mark.asyncio
async def test_an_unknown_decision_is_refused_without_writing(store, pool):
    _seed_one_finding(store)
    before = dict(store.flags[10])
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "ban", note="not a decision")
    assert result.success is False
    assert store.flags[10] == before
    assert store.watchlist == {}


@pytest.mark.asyncio
async def test_a_missing_flag_is_refused_with_not_found(store, pool):
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 999, "dismiss")
    assert result.success is False
    assert result.code == NOT_FOUND
    assert store.watchlist == {}


@pytest.mark.asyncio
async def test_watch_without_any_reason_is_refused(store, pool):
    _seed_one_finding(store)
    store.flags[10]["note"] = ""
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "watch")
    assert result.success is False
    assert store.flags[10]["status"] == "open"
    assert store.watchlist == {}


@pytest.mark.asyncio
async def test_an_explicit_actor_is_recorded_as_reviewer_and_watch_creator(store, pool):
    _seed_one_finding(store)
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "watch", note="seen", actor="Reviewer One")
    assert result.success
    assert store.flags[10]["reviewer"] == "Reviewer One"
    assert store.watchlist["ucid-1"]["created_by"] == "Reviewer One"


# ------------------------------------------------------------------ confirmed clips

@pytest.mark.asyncio
async def test_confirm_stores_the_flight_clip_and_its_row(store, pool, tmp_path):
    _seed_one_finding(store)
    node = _seed_clip_source(store)
    ctx = _clip_ctx(pool, node)
    result = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert result.success
    await clips.drain()
    assert len(store.clips) == 1
    clip = store.clips[0]
    assert clip["flag_id"] == 10 and clip["session_id"] == 1 and clip["ucid"] == "ucid-1"
    assert clip["recording_id"] == 7
    assert clip["path"] == CLIP_TARGET
    assert clip["start_s"] == 15.0 and clip["end_s"] == 85.0
    assert node.write_calls and node.write_calls[0][0] == CLIP_TARGET
    assert node.write_calls[0][2] is True
    clip_file = tmp_path / "stored.acmi"
    clip_file.write_bytes(node.files[CLIP_TARGET])
    recording = scan(clip_file)
    flights = [track for track in recording.tracks if track.pilot == "Falcon-7"]
    assert len(flights) == 1
    assert (flights[0].created_offset, flights[0].deleted_offset) == (5.0, 65.0)
    assert recording.header.reference_time == datetime(2026, 12, 27, 19, 59, 15)
    # the stored clip opens with its ReferenceTime advanced by the window start
    assert b"#5.000000" in node.files[CLIP_TARGET]


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["dismiss", "watch"])
async def test_dismiss_and_watch_create_no_clip_and_start_no_task(store, pool, decision):
    _seed_one_finding(store)
    node = _seed_clip_source(store)
    ctx = _clip_ctx(pool, node)
    result = await anticheat_decide(ctx, 10, decision, note="not confirmed")
    assert result.success
    assert clips.task_for(10) is None
    await clips.drain()
    assert store.clips == []
    assert node.write_calls == []


@pytest.mark.asyncio
async def test_confirm_without_tacview_tables_writes_no_clip_and_still_succeeds(store, pool):
    _seed_one_finding(store)
    ctx = make_ctx(pool)
    result = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert result.success
    await clips.drain()
    assert store.clips == []
    assert store.flags[10]["status"] == "confirm"


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["no_recording", "no_aircraft", "wrong_server"])
async def test_confirm_without_a_matching_recording_or_aircraft_is_a_quiet_skip(
        store, pool, variant):
    _seed_one_finding(store)
    store.tacview_tables = {"tacview_recordings", "tacview_aircraft"}
    store.sessions[1]["ended"] = NOW + timedelta(minutes=5)
    if variant != "no_recording":
        store.add_recording(7, server_name="91st | Syria" if variant == "wrong_server"
                            else "5th Guards | Caucasus")
    if variant != "no_aircraft":
        store.add_aircraft(7, "Someone-Else", player_ucid="ucid-other")
    node = _FakeNode()
    node.files[RECORDING_FULL] = ACMI
    ctx = _clip_ctx(pool, node)
    result = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert result.success
    await clips.drain()
    assert store.clips == []
    assert node.write_calls == []
    assert store.flags[10]["status"] == "confirm"


@pytest.mark.asyncio
async def test_a_failed_clip_store_leaves_no_row_and_a_later_confirm_retries(store, pool):
    _seed_one_finding(store)
    node = _seed_clip_source(store)
    node.write_status = UploadStatus.WRITE_ERROR
    ctx = _clip_ctx(pool, node)
    first = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert first.success
    await clips.drain()
    assert store.clips == []
    store.flags[10]["status"] = "open"
    node.write_status = UploadStatus.OK
    second = await anticheat_decide(ctx, 10, "confirm", note="confirmed again")
    assert second.success
    await clips.drain()
    assert len(store.clips) == 1
    assert store.clips[0]["path"] == CLIP_TARGET


@pytest.mark.asyncio
async def test_a_failed_clip_trim_leaves_no_row_and_a_later_confirm_retries(store, pool):
    _seed_one_finding(store)
    node = _seed_clip_source(store)
    node.window_error = FileNotFoundError(RECORDING_FULL)
    ctx = _clip_ctx(pool, node)
    first = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert first.success
    await clips.drain()
    assert store.clips == []
    store.flags[10]["status"] = "open"
    node.window_error = None
    second = await anticheat_decide(ctx, 10, "confirm", note="confirmed again")
    assert second.success
    await clips.drain()
    assert len(store.clips) == 1


# ------------------------------------------------------------------ confirmed evidence archive

EVIDENCE_DIR = "/srv/inst/Screenshots/evidences"


def _seed_confirm_evidence(store: _Store) -> None:
    _seed_one_finding(store)
    store.add_screenshot(1, 1, "ucid-1")
    store.clips.append({
        "id": 1, "flag_id": 9, "session_id": 1, "ucid": "ucid-1", "recording_id": 7,
        "path": CLIP_TARGET, "start_s": 15.0, "end_s": 85.0, "created": NOW,
    })


@pytest.mark.asyncio
async def test_confirm_moves_screenshot_and_clip_into_evidences_and_updates_paths(store, pool):
    _seed_confirm_evidence(store)
    node = _FakeNode()
    node.files[SCREENSHOT_PATH] = PNG
    node.files[CLIP_TARGET] = b"ACMI"
    ctx = _clip_ctx(pool, node)
    result = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert result.success
    await clips.drain()
    assert store.screenshots[1]["path"] == f"{EVIDENCE_DIR}/ac-1-42.0.png"
    assert store.clips[0]["path"] == f"{EVIDENCE_DIR}/ac-10-7.acmi"
    assert node.files[f"{EVIDENCE_DIR}/ac-1-42.0.png"] == PNG
    assert node.files[f"{EVIDENCE_DIR}/ac-10-7.acmi"] == b"ACMI"
    assert SCREENSHOT_PATH not in node.files
    assert CLIP_TARGET not in node.files
    assert node.created_directories == [EVIDENCE_DIR]


@pytest.mark.asyncio
async def test_a_second_confirm_moves_nothing(store, pool):
    _seed_confirm_evidence(store)
    node = _FakeNode()
    node.files[SCREENSHOT_PATH] = PNG
    node.files[CLIP_TARGET] = b"ACMI"
    ctx = _clip_ctx(pool, node)
    first = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert first.success
    await clips.drain()
    renames = list(node.renames)
    store.flags[10]["status"] = "open"
    second = await anticheat_decide(ctx, 10, "confirm", note="confirmed again")
    assert second.success
    await clips.drain()
    assert node.renames == renames
    assert store.screenshots[1]["path"] == f"{EVIDENCE_DIR}/ac-1-42.0.png"
    assert store.clips[0]["path"] == f"{EVIDENCE_DIR}/ac-10-7.acmi"


@pytest.mark.asyncio
async def test_a_missing_evidence_file_is_tolerated_and_keeps_its_path(store, pool):
    _seed_confirm_evidence(store)
    node = _FakeNode()
    ctx = _clip_ctx(pool, node)
    result = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert result.success
    await clips.drain()
    assert store.screenshots[1]["path"] == SCREENSHOT_PATH
    assert store.clips[0]["path"] == CLIP_TARGET
    assert getattr(node, "renames", []) == []
    assert store.flags[10]["status"] == "confirm"


@pytest.mark.asyncio
async def test_a_destination_name_collision_keeps_the_existing_evidence(store, pool):
    _seed_confirm_evidence(store)
    node = _FakeNode()
    node.files[SCREENSHOT_PATH] = PNG
    node.files[CLIP_TARGET] = b"ACMI"
    node.files[f"{EVIDENCE_DIR}/ac-1-42.0.png"] = b"older evidence"
    ctx = _clip_ctx(pool, node)
    result = await anticheat_decide(ctx, 10, "confirm", note="confirmed")
    assert result.success
    await clips.drain()
    assert store.screenshots[1]["path"] == f"{EVIDENCE_DIR}/ac-1-42.0-2.png"
    assert node.files[f"{EVIDENCE_DIR}/ac-1-42.0.png"] == b"older evidence"
    assert node.files[f"{EVIDENCE_DIR}/ac-1-42.0-2.png"] == PNG


# ------------------------------------------------------------------ queue

def _seed_queue(store: _Store) -> None:
    store.add_player("ucid-a", "Falcon-7")
    store.add_player("ucid-b", "Hawkeye")
    store.add_session(1, "ucid-a", "5th Guards | Caucasus", "Foothold v3.2")
    store.add_session(2, "ucid-a", "91st | Syria", "Red Flag 1-1")
    store.add_session(3, "ucid-b", "91st | Syria", "Red Flag 1-1")
    store.add_flag(11, "ucid-a", 1, severity="critical", score=3.0, opened=datetime(2026, 12, 27, 19, 42))
    store.add_flag(12, "ucid-a", 2, severity="statistical", score=1.5, opened=datetime(2026, 12, 26, 21, 8))
    store.add_flag(13, "ucid-b", 3, severity="critical", score=5.0, status="dismiss",
                   opened=datetime(2026, 12, 27, 17, 22))
    store.add_evidence(1, "fuel")
    store.add_evidence(1, "envelope")
    store.add_evidence(1, "fuel")
    store.add_evidence(2, "gun_range", severity="statistical")
    for shot_id in (1, 2, 3):
        store.add_screenshot(shot_id, 1, "ucid-a", mission_time=float(shot_id))


@pytest.mark.asyncio
async def test_queue_defaults_to_open_flags_severity_then_newest_with_screen_fields(store, pool):
    _seed_queue(store)
    ctx = make_ctx(pool)
    result = await anticheat_queue(ctx)
    assert result.success
    assert result.data["order"] == "severity"
    assert result.data["direction"] == "asc"
    rows = result.data["flags"]
    assert [row["id"] for row in rows] == [11, 12]
    first = rows[0]
    assert first["ucid"] == "ucid-a"
    assert first["player_name"] == "Falcon-7"
    assert first["server_name"] == "5th Guards | Caucasus"
    assert first["mission_name"] == "Foothold v3.2"
    assert first["severity"] == "critical"
    assert first["score"] == 3.0
    assert first["status"] == "open"
    assert first["opened"] == datetime(2026, 12, 27, 19, 42)
    assert first["detectors"] == ["envelope", "fuel"]
    assert first["screenshots"] == 3
    second = rows[1]
    assert second["detectors"] == ["gun_range"]
    assert second["screenshots"] == 0


@pytest.mark.asyncio
async def test_queue_filters_by_server_severity_status_and_player_text(store, pool):
    _seed_queue(store)
    ctx = make_ctx(pool)

    by_server = await anticheat_queue(ctx, server="91st | Syria", status="")
    assert [row["id"] for row in by_server.data["flags"]] == [13, 12]

    by_severity = await anticheat_queue(ctx, severity="statistical")
    assert [row["id"] for row in by_severity.data["flags"]] == [12]

    by_status = await anticheat_queue(ctx, status="dismiss")
    assert [row["id"] for row in by_status.data["flags"]] == [13]

    any_status = await anticheat_queue(ctx, status="any")
    assert [row["id"] for row in any_status.data["flags"]] == [11, 13, 12]

    by_name = await anticheat_queue(ctx, q="hawk", status="")
    assert [row["id"] for row in by_name.data["flags"]] == [13]

    by_ucid = await anticheat_queue(ctx, q="Ucid-A", status="")
    assert [row["id"] for row in by_ucid.data["flags"]] == [11, 12]


@pytest.mark.asyncio
async def test_queue_treats_like_wildcards_as_literal_text(store, pool):
    _seed_queue(store)
    ctx = make_ctx(pool)
    result = await anticheat_queue(ctx, q="%", status="")
    assert result.data["flags"] == []
    result = await anticheat_queue(ctx, q="_", status="")
    assert result.data["flags"] == []


@pytest.mark.asyncio
async def test_queue_order_newest_and_server(store, pool):
    _seed_queue(store)
    ctx = make_ctx(pool)
    newest = await anticheat_queue(ctx, status="any", order="newest")
    assert [row["id"] for row in newest.data["flags"]] == [11, 13, 12]
    by_server = await anticheat_queue(ctx, status="any", order="server")
    assert [row["id"] for row in by_server.data["flags"]] == [11, 12, 13]


@pytest.mark.asyncio
@pytest.mark.parametrize("order, expression, direction, expected", [
    ("score", "f.score", "DESC", [13, 11, 12]),
    ("player", "p.name", "ASC", [11, 12, 13]),
    ("severity", "f.severity", "ASC", [11, 13, 12]),
    ("server", "s.server_name", "ASC", [11, 12, 13]),
    ("mission", "s.mission_name", "ASC", [11, 12, 13]),
    ("opened", "f.opened", "DESC", [11, 13, 12]),
    ("screenshots", "screenshots", "DESC", [11, 13, 12]),
    ("detectors", "detectors", "ASC", [13, 11, 12]),
])
async def test_queue_orders_by_every_column_with_a_stable_id_tiebreaker(
        store, pool, order, expression, direction, expected):
    _seed_queue(store)
    ctx = make_ctx(pool)
    result = await anticheat_queue(ctx, status="any", order=order)
    assert result.success
    assert [row["id"] for row in result.data["flags"]] == expected
    assert result.data["order"] == order
    assert result.data["direction"] == direction.lower()
    if order == "severity":
        assert any(f"ORDER BY f.severity {direction}, f.opened DESC, f.id DESC" in statement
                   for statement in store.statements)
    else:
        assert any(f"ORDER BY {expression} {direction}, f.id {direction}" in statement
                   for statement in store.statements)


@pytest.mark.asyncio
async def test_queue_direction_is_accepted_checked_and_refused_when_unknown(store, pool):
    _seed_queue(store)
    ctx = make_ctx(pool)
    ascending = await anticheat_queue(ctx, status="any", order="score", direction="asc")
    assert ascending.success
    assert [row["id"] for row in ascending.data["flags"]] == [12, 11, 13]
    assert ascending.data["direction"] == "asc"
    descending = await anticheat_queue(ctx, status="any", order="player", direction="desc")
    assert [row["id"] for row in descending.data["flags"]] == [13, 12, 11]
    refused = await anticheat_queue(ctx, status="any", order="score", direction="sideways")
    assert refused.success is False
    assert "direction" in refused.message.lower()


@pytest.mark.asyncio
async def test_queue_newest_stays_an_alias_of_opened(store, pool):
    _seed_queue(store)
    ctx = make_ctx(pool)
    newest = await anticheat_queue(ctx, status="any", order="newest")
    opened = await anticheat_queue(ctx, status="any", order="opened")
    assert [row["id"] for row in newest.data["flags"]] == [11, 13, 12]
    assert newest.data["flags"] == opened.data["flags"]
    assert newest.data["order"] == "opened"
    assert newest.data["direction"] == "desc"


@pytest.mark.asyncio
async def test_queue_refuses_unknown_filter_values(store, pool):
    _seed_queue(store)
    ctx = make_ctx(pool)
    assert (await anticheat_queue(ctx, severity="weird")).success is False
    assert (await anticheat_queue(ctx, status="weird")).success is False
    assert (await anticheat_queue(ctx, order="weird")).success is False
    assert (await anticheat_queue(ctx, direction="weird")).success is False


# ------------------------------------------------------------------ finding detail

@pytest.mark.asyncio
async def test_finding_returns_flag_session_player_evidence_and_screenshots(store, pool):
    _seed_one_finding(store)
    store.add_session(9, "ucid-other", "Other", "Other mission")
    store.add_evidence(1, "fuel", severity="critical", mission_time=742.0,
                       created=datetime(2026, 12, 27, 19, 40), detail="fuel rose",
                       measured={"rise": 0.16}, expected={"max_rise": 0.02},
                       evidence_ref="ref-1")
    store.add_evidence(1, "envelope", severity="critical", mission_time=755.5,
                       created=datetime(2026, 12, 27, 19, 41), detail="peak g",
                       measured={"load_factor_g": 11.4}, expected={"limit_g": 9.0},
                       evidence_ref="ref-2")
    store.add_evidence(9, "gun_range", detail="other session")
    store.add_screenshot(2, 1, "ucid-1", mission_time=53.0)
    store.add_screenshot(1, 1, "ucid-1", mission_time=42.0)
    store.add_screenshot(3, 1, "ucid-1", path=None, mission_time=None)

    ctx = make_ctx(pool)
    result = await anticheat_finding(ctx, 10)
    assert result.success
    data = result.data

    flag = data["flag"]
    assert flag["id"] == 10 and flag["status"] == "open"
    assert "review_note" in flag
    assert flag["note"] == "Peak 11.4 g implied by turn rate."

    assert data["session"]["id"] == 1
    assert data["session"]["server_name"] == "5th Guards | Caucasus"
    assert data["session"]["mission_name"] == "Foothold v3.2"
    assert data["player"] == {"ucid": "ucid-1", "name": "Falcon-7"}

    evidence = data["evidence"]
    assert [row["detector"] for row in evidence] == ["envelope", "fuel"]
    for key in ("detector", "severity", "mission_time", "measured", "expected", "detail",
                "evidence_ref"):
        assert key in evidence[0]

    screenshots = data["screenshots"]
    assert [row["id"] for row in screenshots] == [1, 2, 3]
    for key in ("id", "path", "mission_time", "created"):
        assert key in screenshots[0]
    assert data["clips"] == []


@pytest.mark.asyncio
async def test_finding_returns_the_clip_list_with_titles(store, pool):
    _seed_one_finding(store)
    store.clips.extend([
        {"id": 4, "flag_id": 10, "session_id": 1, "ucid": "ucid-1", "recording_id": 7,
         "path": "/srv/inst/Tacview/evidence/ac-10-7.acmi", "start_s": 15.0, "end_s": 85.0,
         "created": NOW},
        {"id": 5, "flag_id": 10, "session_id": 1, "ucid": "ucid-1", "recording_id": None,
         "path": "/srv/inst/Tacview/evidence/ac-10-8.acmi", "start_s": 0.0, "end_s": 60.0,
         "created": NOW},
        {"id": 6, "flag_id": 99, "session_id": 1, "ucid": "ucid-1", "recording_id": 9,
         "path": "/srv/inst/Tacview/evidence/ac-99-9.acmi", "start_s": 0.0, "end_s": 10.0,
         "created": NOW},
    ])
    ctx = make_ctx(pool)
    result = await anticheat_finding(ctx, 10)
    assert result.success
    clips_data = result.data["clips"]
    assert [clip["id"] for clip in clips_data] == [4, 5]
    for key in ("id", "path", "recording_id", "start_s", "end_s", "created", "title"):
        assert key in clips_data[0]
    assert clips_data[0]["title"] == "ac-10-7"
    assert clips_data[1]["title"] == "ac-10-8"
    assert clips_data[0]["recording_id"] == 7
    assert clips_data[0]["start_s"] == 15.0 and clips_data[0]["end_s"] == 85.0


@pytest.mark.asyncio
async def test_finding_missing_flag_is_not_found(store, pool):
    ctx = make_ctx(pool)
    result = await anticheat_finding(ctx, 999)
    assert result.success is False
    assert result.code == NOT_FOUND


# ------------------------------------------------------------------ incidents

@pytest.mark.asyncio
async def test_incidents_are_newest_first_with_candidates_and_server_filter(store, pool):
    store.add_incident(2, "91st | Syria", mission_name="Red Flag 1-1",
                       created=datetime(2026, 12, 26, 22, 40), detail="second",
                       payload={"mission_time": 412.0, "candidates": []})
    store.add_incident(1, "5th Guards | Caucasus", mission_name="Foothold v3.2",
                       created=datetime(2026, 12, 27, 20, 5), detail="first",
                       payload={"mission_time": 1832.4,
                                "candidates": [{"name": "Viper", "ucid": "u-2"}]})
    ctx = make_ctx(pool)

    result = await anticheat_incidents(ctx)
    assert result.success
    rows = result.data["incidents"]
    assert [row["id"] for row in rows] == [1, 2]
    first = rows[0]
    for key in ("id", "server_name", "mission_name", "detector", "severity", "mission_time",
                "created", "status", "detail", "payload"):
        assert key in first
    assert first["mission_name"] == "Foothold v3.2"
    assert first["candidates"] == [{"name": "Viper", "ucid": "u-2"}]
    assert rows[1]["candidates"] == []
    assert rows[1]["payload"]["mission_time"] == 412.0

    filtered = await anticheat_incidents(ctx, server="91st | Syria")
    assert [row["id"] for row in filtered.data["incidents"]] == [2]


@pytest.mark.asyncio
async def test_incident_returns_the_row_with_its_payload_round_tripped(store, pool):
    payload = {
        "mission_time": 1832.4,
        "event": {"eventName": "S_EVENT_BIRTH", "time": 1832.4,
                  "initiator": {"type": "UNIT", "unit_name": "Bandit-1",
                                "unit_type": "Su-27", "category": 0}},
        "candidates": [{"name": "Viper", "ucid": "u-2", "ipaddr": "10.0.0.5"}],
    }
    store.add_incident(7, "5th Guards | Caucasus", mission_name="Foothold v3.2",
                       created=datetime(2026, 12, 27, 20, 5), detail="seven objects",
                       payload=payload)
    ctx = make_ctx(pool)

    result = await anticheat_incident(ctx, 7)
    assert result.success
    incident = result.data["incident"]
    for key in ("id", "server_name", "mission_name", "detector", "severity", "mission_time",
                "created", "status", "detail", "payload"):
        assert key in incident
    assert incident["id"] == 7
    assert incident["server_name"] == "5th Guards | Caucasus"
    assert incident["mission_name"] == "Foothold v3.2"
    assert incident["detector"] == "injected_spawn"
    assert incident["severity"] == "critical"
    assert incident["mission_time"] == 1832.4
    assert incident["status"] == "open"
    assert incident["detail"] == "seven objects"
    assert incident["payload"] == payload
    assert incident["candidates"] == [{"name": "Viper", "ucid": "u-2", "ipaddr": "10.0.0.5"}]


@pytest.mark.asyncio
async def test_incident_missing_or_invalid_id_fails_cleanly(store, pool):
    store.add_incident(1, "Gotland")
    ctx = make_ctx(pool)

    missing = await anticheat_incident(ctx, 999)
    assert missing.success is False
    assert missing.code == NOT_FOUND
    assert "999" in missing.message

    invalid = await anticheat_incident(ctx, "not-an-id")
    assert invalid.success is False
    assert invalid.code == NOT_FOUND
    assert "id" in invalid.message


@pytest.mark.asyncio
async def test_incident_without_a_database_is_refused(pool):
    result = await anticheat_incident(make_ctx(None), 1)
    assert result.success is False
    assert result.message == "The database is not available."


# ------------------------------------------------------------------ servers

@pytest.mark.asyncio
async def test_servers_lists_session_and_incident_servers_once(store, pool):
    store.add_session(1, "ucid-a", "5th Guards | Caucasus")
    store.add_session(2, "ucid-b", "5th Guards | Caucasus")
    store.add_session(3, "ucid-c", "91st | Syria")
    store.add_incident(1, "Gotland")
    ctx = make_ctx(pool)
    result = await anticheat_servers(ctx)
    assert result.success
    assert result.data["servers"] == ["5th Guards | Caucasus", "91st | Syria", "Gotland"]


# ------------------------------------------------------------------ screenshot read

@pytest.mark.asyncio
async def test_screenshot_reads_the_row_path_from_its_server_node(store, pool):
    store.add_player("ucid-1", "Falcon-7")
    store.add_session(1, "ucid-1", "Gotland")
    store.add_screenshot(1, 1, "ucid-1")
    node = _FakeNode(PNG)
    ctx = make_ctx(pool, servers={"Gotland": _FakeServer("Gotland", node)})

    result = await anticheat_screenshot(ctx, 1)
    assert result.success
    assert result.content == PNG
    assert result.content_type == "image/png"
    assert node.calls == [SCREENSHOT_PATH]
    select = [(sql, params) for sql, params in store.calls
              if sql.startswith("SELECT sc.id, sc.path")]
    assert len(select) == 1 and select[0][1] == (1,)


@pytest.mark.asyncio
async def test_screenshot_non_image_suffix_is_served_as_octet_stream(store, pool):
    store.add_session(1, "ucid-1", "Gotland")
    store.add_screenshot(1, 1, "ucid-1", path="/srv/inst/Screenshots/anticheat/page.html")
    node = _FakeNode(b"<html>not an image</html>")
    ctx = make_ctx(pool, servers={"Gotland": _FakeServer("Gotland", node)})

    result = await anticheat_screenshot(ctx, 1)
    assert result.success
    assert result.content_type == "application/octet-stream"


@pytest.mark.asyncio
async def test_screenshot_missing_row_is_not_found_and_reads_no_file(store, pool):
    node = _FakeNode(PNG)
    ctx = make_ctx(pool, servers={"Gotland": _FakeServer("Gotland", node)})
    result = await anticheat_screenshot(ctx, 999)
    assert result.success is False
    assert result.code == NOT_FOUND
    assert result.content == b""
    assert node.calls == []


@pytest.mark.asyncio
async def test_screenshot_missing_file_is_not_found(store, pool):
    store.add_session(1, "ucid-1", "Gotland")
    store.add_screenshot(1, 1, "ucid-1")
    node = _FakeNode(None)
    ctx = make_ctx(pool, servers={"Gotland": _FakeServer("Gotland", node)})
    result = await anticheat_screenshot(ctx, 1)
    assert result.success is False
    assert result.code == NOT_FOUND
    assert result.content == b""
    assert node.calls == [SCREENSHOT_PATH]


@pytest.mark.asyncio
async def test_screenshot_read_failure_is_not_found(store, pool):
    store.add_session(1, "ucid-1", "Gotland")
    store.add_screenshot(1, 1, "ucid-1")
    node = _FakeNode(error=FileNotFoundError(SCREENSHOT_PATH))
    ctx = make_ctx(pool, servers={"Gotland": _FakeServer("Gotland", node)})
    result = await anticheat_screenshot(ctx, 1)
    assert result.success is False
    assert result.code == NOT_FOUND
    assert result.content == b""


@pytest.mark.asyncio
async def test_screenshot_only_ever_reads_the_path_of_the_requested_row(store, pool):
    store.add_session(1, "ucid-1", "Gotland")
    store.add_screenshot(1, 1, "ucid-1", path="/srv/one.png")
    store.add_screenshot(2, 1, "ucid-1", path="/srv/two.png")
    node = _FakeNode(PNG)
    ctx = make_ctx(pool, servers={"Gotland": _FakeServer("Gotland", node)})
    result = await anticheat_screenshot(ctx, 2)
    assert result.success
    assert node.calls == ["/srv/two.png"]


@pytest.mark.asyncio
async def test_screenshot_unknown_server_is_not_found(store, pool):
    store.add_session(1, "ucid-1", "Offline Server")
    store.add_screenshot(1, 1, "ucid-1")
    ctx = make_ctx(pool, servers={})
    result = await anticheat_screenshot(ctx, 1)
    assert result.success is False
    assert result.code == NOT_FOUND
    assert result.content == b""


# ------------------------------------------------- severity follows the highest evidence

@pytest.mark.asyncio
async def test_queue_severity_reflects_a_session_s_critical_evidence(store, pool):
    store.add_player("ucid-a", "Falcon-7")
    store.add_session(1, "ucid-a", "5th Guards | Caucasus")
    store.add_flag(11, "ucid-a", 1, severity="statistical", score=1.0)
    store.add_evidence(1, "fuel_flatline", severity="statistical")
    store.add_evidence(1, "envelope", severity="critical")
    ctx = make_ctx(pool)
    result = await anticheat_queue(ctx)
    assert result.success
    assert [row["severity"] for row in result.data["flags"]] == ["critical"]


@pytest.mark.asyncio
async def test_queue_severity_stays_statistical_without_critical_evidence(store, pool):
    store.add_player("ucid-a", "Falcon-7")
    store.add_session(1, "ucid-a", "5th Guards | Caucasus")
    store.add_flag(11, "ucid-a", 1, severity="statistical", score=1.0)
    store.add_evidence(1, "fuel_flatline", severity="statistical")
    ctx = make_ctx(pool)
    result = await anticheat_queue(ctx)
    assert result.success
    assert [row["severity"] for row in result.data["flags"]] == ["statistical"]


@pytest.mark.asyncio
async def test_finding_flag_severity_reflects_a_session_s_critical_evidence(store, pool):
    _seed_one_finding(store)
    store.flags[10]["severity"] = "statistical"
    store.add_evidence(1, "envelope", severity="critical", mission_time=755.5)
    ctx = make_ctx(pool)
    result = await anticheat_finding(ctx, 10)
    assert result.success
    assert result.data["flag"]["severity"] == "critical"


@pytest.mark.asyncio
async def test_finding_screenshots_carry_their_kind_and_evidence_id(store, pool):
    _seed_one_finding(store)
    evidence_id = None
    store.add_evidence(1, "fuel", severity="critical", mission_time=742.0)
    evidence_id = max(row["id"] for row in store.evidence)
    store.add_screenshot(1, 1, "ucid-1", mission_time=42.0, kind="takeoff")
    store.add_screenshot(2, 1, "ucid-1", mission_time=742.0, kind="detector",
                         evidence_id=evidence_id)
    ctx = make_ctx(pool)
    result = await anticheat_finding(ctx, 10)
    assert result.success
    shots = result.data["screenshots"]
    assert [(shot["id"], shot["kind"], shot["evidence_id"]) for shot in shots] == [
        (1, "takeoff", None), (2, "detector", evidence_id)]
