"""The anti-cheat review page contributed by the anticheat plugin.

Routes (all mounted by the console registrar, all built through ``mount.url``):

* ``/anticheat`` — the review queue: filter band, findings grouped per player (one row per flagged
  session), and the compact server-incidents card.
* ``/anticheat/finding/{flag_id}`` — one finding: evidence newest first with measured/expected,
  the takeoff screenshot viewer and thumbnail strip, and the decision form.
* ``/anticheat/incidents`` — the server incidents view.
* ``/anticheat/incidents/{incident_id}`` — one incident: its header, detail text, the spawned
  units, the connected accounts at the time and the raw payload.
* ``/anticheat/finding/{flag_id}/decision`` (POST) — record dismiss/watch/confirm through the
  plugin's ``anticheat_decide`` action and return to the finding with a one-shot notice.
* ``/anticheat/screenshot/{screenshot_id}`` — one stored screenshot, resolved from the row by the
  plugin's ``anticheat_screenshot`` action; the path always comes from the row, never the client.
* ``/anticheat/finding/{flag_id}/clip`` (POST) — schedule the finding's Tacview clip on demand
  through the plugin's ``clips.request_clip`` helper, before any decision is recorded, audited
  through ``core.actions.audit_action`` and gated by ``anticheat.decide``.
* ``/anticheat/finding/{flag_id}/clip/{clip_id}`` — one stored Tacview clip, resolved from the
  finding's ``clips`` list by the plugin's ``anticheat_finding`` action and read from the server's
  node at the row's path; the path always comes from the row, never the client.
* ``/anticheat/review.css`` — the page's own stylesheet.
* ``/anticheat/review.js`` — the finding page's screenshot modal script.

Every read and write goes through ``core.actions`` by qualname; this module holds no SQL. The clip
file itself is read off the server's node at the path the finding's clip row carries. Nothing
here bans, kicks or messages a player: Dismiss and Confirm record the review, Watch also adds the
player to the bot's watchlist inside the action.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, RedirectResponse, StreamingResponse)

from core.action_results import NOT_FOUND
from core.actions import action_available, call_action, read_action
from services.webservice import i18n, mount, permissions, readmodels, session
from services.webservice.notices import build_notice, store_notice
from services.webservice.pages import actions as actions_page
from services.webservice.pages import dashboard as dashboard_page
from services.webservice.pages import settings as settings_page
from services.webservice.registry import NavItem

from plugins.anticheat import clips

__all__ = [
    "OWNER", "TEMPLATE_DIR", "STATIC_DIR", "QUEUE_PATH", "FINDING_PATH", "INCIDENTS_PATH",
    "INCIDENT_PATH", "DECIDE_PATH", "SCREENSHOT_PATH", "CLIP_PATH", "CLIP_COLLECT_PATH",
    "STYLE_PATH", "SCRIPT_PATH", "QUEUE_TEMPLATE",
    "FINDING_TEMPLATE", "INCIDENTS_TEMPLATE", "INCIDENT_TEMPLATE", "CAPABILITY_VIEW",
    "CAPABILITY_DECIDE", "PAGE_ROLES", "NAV_GROUP",
    "NAV_GLYPH", "NAV_LABEL", "DECISION_FIELD", "NOTE_FIELD", "SERVER_PARAM", "SEVERITY_PARAM",
    "STATUS_PARAM", "QUERY_PARAM", "ORDER_PARAM", "DIRECTION_PARAM", "SHOT_PARAM", "QUEUE_ACTION",
    "FINDING_ACTION", "INCIDENTS_ACTION", "INCIDENT_ACTION", "SERVERS_ACTION", "SCREENSHOT_ACTION",
    "DECIDE_ACTION", "declare",
    "capabilities", "nav_items", "add_routes", "register_pages", "incident_context",
]

log = logging.getLogger(__name__)

#: the registrar owner of these paths
OWNER = "anticheat"
TEMPLATE_DIR = Path(__file__).parent / "templates" / "anticheat"
STATIC_DIR = Path(__file__).parent / "static"

QUEUE_PATH = "/anticheat"
FINDING_PATH = "/anticheat/finding/{flag_id}"
INCIDENTS_PATH = "/anticheat/incidents"
INCIDENT_PATH = "/anticheat/incidents/{incident_id}"
DECIDE_PATH = "/anticheat/finding/{flag_id}/decision"
SCREENSHOT_PATH = "/anticheat/screenshot/{screenshot_id}"
CLIP_PATH = "/anticheat/finding/{flag_id}/clip/{clip_id}"
CLIP_COLLECT_PATH = "/anticheat/finding/{flag_id}/clip"
STYLE_PATH = "/anticheat/review.css"
SCRIPT_PATH = "/anticheat/review.js"

QUEUE_TEMPLATE = "anticheat/queue.html"
FINDING_TEMPLATE = "anticheat/finding.html"
INCIDENTS_TEMPLATE = "anticheat/incidents.html"
INCIDENT_TEMPLATE = "anticheat/incident.html"

CAPABILITY_VIEW = "anticheat.view"
CAPABILITY_DECIDE = "anticheat.decide"
PAGE_ROLES: tuple[str, ...] = ("Admin", "DCS Admin")
NAV_GROUP = "Control"
NAV_GLYPH = "shield"

SERVER_PARAM = "server"
SEVERITY_PARAM = "severity"
STATUS_PARAM = "status"
QUERY_PARAM = "q"
ORDER_PARAM = "order"
DIRECTION_PARAM = "direction"
SHOT_PARAM = "shot"
DECISION_FIELD = "decision"
NOTE_FIELD = "note"

QUEUE_ACTION = "anticheat_queue"
FINDING_ACTION = "anticheat_finding"
INCIDENTS_ACTION = "anticheat_incidents"
INCIDENT_ACTION = "anticheat_incident"
SERVERS_ACTION = "anticheat_servers"
SCREENSHOT_ACTION = "anticheat_screenshot"
DECIDE_ACTION = "anticheat_decide"

PLAYER_PATH = "/players/{ucid}"
SERVER_CONFIG_PATH = "/fleet/{server}?tab=configuration"
PLUGIN_SETTINGS_NAME = "anticheat"

STATUS_VALUES = ("open", "dismiss", "watch", "confirm")
STATUS_ANY = "any"
QUEUE_ORDER_CHOICES = ("score", "player", "severity", "server", "mission", "opened",
                       "screenshots", "detectors")
ORDER_VALUES = (*QUEUE_ORDER_CHOICES, "newest")
DIRECTION_VALUES = ("asc", "desc")
DEFAULT_DIRECTIONS = {
    "score": "desc",
    "player": "asc",
    "severity": "asc",
    "server": "asc",
    "mission": "asc",
    "opened": "desc",
    "screenshots": "desc",
    "detectors": "asc",
}
QUEUE_COLUMNS = ("score", "severity", "server", "mission", "detectors", "opened", "screenshots")
SEVERITY_VALUES = ("critical", "statistical")

# ── copy ──────────────────────────────────────────────────────────────────
NAV_LABEL = i18n._("Anti-cheat")
PAGE_TITLE = i18n._("Anti-cheat review")
INCIDENTS_TITLE = i18n._("Server incidents")
QUEUE_TITLE = i18n._("Review queue")
LEAD = i18n._("Behavioural findings recorded by the anti-cheat plugin. A finding is evidence, never a verdict — every decision is a person's.")
INCIDENT_LEAD = i18n._("Incidents that name no player. An incident records that objects appeared in the mission outside its own script; it does not attribute them to anyone.")

READ_FAILED = i18n._("The findings could not be read.")
DECIDE_FAILED = i18n._("The decision could not be recorded.")
UNKNOWN_FINDING = i18n._("Finding not found.")
UNKNOWN_SCREENSHOT = i18n._("Screenshot not found.")
UNKNOWN_CLIP = i18n._("Clip not found.")
UNKNOWN_INCIDENT = i18n._("Incident not found.")
UNKNOWN_ASSET = i18n._("Not found.")

SUMMARY_LINE = i18n._("%(findings)s open findings across %(players)s players and "
                      "%(servers)s servers, %(order)s.")
SUMMARY_EMPTY = i18n._("%(findings)s open findings.")
ORDER_SCORE = i18n._("highest score first")
ORDER_NEWEST = i18n._("newest first")
ORDER_SEVERITY = i18n._("severity, then newest first")
ORDER_SERVER = i18n._("by server")
ORDER_LABELS = {"severity": ORDER_SEVERITY, "score": ORDER_SCORE, "opened": ORDER_NEWEST,
                "server": ORDER_SERVER}
ASCENDING = i18n._("ascending")
DESCENDING = i18n._("descending")
COLUMN_LABELS = {
    "score": i18n._("Score"),
    "severity": i18n._("Severity"),
    "server": i18n._("Server"),
    "mission": i18n._("Mission"),
    "detectors": i18n._("Detectors"),
    "opened": i18n._("Opened"),
    "screenshots": i18n._("Screenshots"),
    "player": i18n._("Player"),
}
ORDER_OPTION_LABELS = {
    "score": i18n._("Highest score first"),
    "player": i18n._("Player"),
    "severity": i18n._("Severity"),
    "server": i18n._("Server"),
    "mission": i18n._("Mission"),
    "opened": i18n._("Newest first"),
    "screenshots": i18n._("Screenshots"),
    "detectors": i18n._("Detectors"),
}

TOP_SCORE = i18n._("top score %(score)s")
SCORE_LINE = i18n._("score %(score)s")
FINDING_HEAD = i18n._("Finding %(id)s")
INCIDENT_HEAD = i18n._("Incident %(id)s")
FINDING_SUB = i18n._("Finding %(flag)s · session %(session)s · one connection on %(server)s. "
                     "Evidence is listed newest first.")
EVIDENCE_TIME = i18n._("T+%(clock)s · mission time %(seconds)s s")
REF_LINE = i18n._("ref %(ref)s")
ALLOWED_LINE = i18n._("Allowed: %(value)s.")
CONNECTION_RANGE = i18n._("%(start)s → %(end)s UTC")
SHOT_TAKEOFF = i18n._("Takeoff")
SHOT_ENTRY = i18n._("Entry %(index)s")
SHOT_TITLE = i18n._("%(label)s — mission time %(seconds)s s")
SHOT_ALT = i18n._("%(label)s, mission time %(seconds)s s")
SHOT_CAPTION = i18n._("%(label)s · mission time %(seconds)s s")
SETTINGS_LEAD = i18n._("Anti-cheat settings — which detectors run, their thresholds and whether alerts are sent — live in the plugin settings, not on the server.")
SETTINGS_LINK = i18n._("Open the anti-cheat settings")
EVENT_COLUMNS = (
    ("time", i18n._("Time")),
    ("event", i18n._("Event")),
    ("actor", i18n._("Actor")),
    ("weapon", i18n._("Weapon")),
    ("target", i18n._("Target")),
)
EVENT_DISTANCE_LABEL = i18n._("Distance (NM)")
EVENT_PLUMBING = frozenset({"eventName", "event_name", "time", "t", "initiator",
                            "weapon", "target", "command", "id"})
EVENT_HIDDEN = frozenset({"channel", "server"})
#: kilometres in one nautical mile
KM_PER_NM = 1.852
FRAME_ONLY = i18n._("Frame %(index)s")
FRAME_TITLE = i18n._("Frame %(index)s — mission time %(seconds)s s")
FRAME_ALT = i18n._("Frame %(index)s, mission time %(seconds)s s")
FRAME_OF = i18n._("Frame %(index)s of %(count)s · mission time %(seconds)s s")
FRAME_OF_NO_TIME = i18n._("Frame %(index)s of %(count)s")
MISSION_TIME = i18n._("mission time %(clock)s")
INCIDENT_MISSION = i18n._("%(detail)s Mission time %(clock)s (%(seconds)s s), recorded during "
                          "%(mission)s.")
INCIDENT_NO_MISSION = i18n._("%(detail)s Mission time %(clock)s (%(seconds)s s).")
ALREADY_DECIDED = i18n._("This finding is already %(status)s.")
CLIP_RECORDING = i18n._("Recording %(recording)s")
CLIP_WINDOW = i18n._("%(start)s → %(end)s")
NO_CLIP_CONFIRMED = i18n._("No Tacview clip is stored for this finding.")
CLIP_REQUEST_FAILED = i18n._("The Tacview clip could not be requested.")
STATUS_WORDS = {
    "open": i18n._("Open"),
    "watch": i18n._("Watch"),
    "confirm": i18n._("Confirmed"),
    "dismiss": i18n._("Dismissed"),
}


def _text(value: Any) -> str:
    """*value* as text (``None`` -> ``""``)."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _int(value: Any) -> int | None:
    """*value* as a whole number, or ``None`` when it is not one."""
    if isinstance(value, bool) or value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _ready(qualname: str) -> bool:
    return action_available(qualname)


def _severity_kind(severity: Any) -> str:
    return "crit" if _text(severity).strip().lower() == "critical" else "stat"


def _status_kind(status: Any) -> str:
    value = _text(status).strip().lower()
    return {"confirm": "confirmed", "dismiss": "dismissed"}.get(value, value or "open")


def _as_datetime(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _when(value: Any, *, full: bool = False) -> str:
    """A row timestamp: ``27 Dec, 19:42`` or ``27 Dec 2026, 19:42 UTC``."""
    parsed = _as_datetime(value)
    if parsed is None:
        return _text(value)
    if full:
        return parsed.strftime("%d %b %Y, %H:%M UTC")
    return parsed.strftime("%d %b, %H:%M")


def _clock(value: Any) -> str:
    """A mission time as ``mm:ss`` (or ``hh:mm:ss`` past an hour)."""
    seconds = _float(value)
    if seconds is None:
        return ""
    total = int(seconds)
    hours, remainder = divmod(total, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours:d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def _seconds(value: Any) -> str:
    seconds = _float(value)
    return f"{seconds:.1f}" if seconds is not None else ""


def _weight_pct(score: float) -> int:
    """The weight bar beside a score, as a percentage of a 4.0 ceiling."""
    return max(0, min(100, int(round(score / 4.0 * 100))))


def _initials(name: str) -> str:
    parts = [part for part in re.split(r"[^0-9A-Za-z]+", name or "") if part]
    if not parts:
        return "?"
    if len(parts) >= 2:
        return (parts[0][0] + parts[1][0]).upper()
    return parts[0][:2].upper()


def _value_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple)):
        return ", ".join(_value_text(item) for item in value) or "—"
    if isinstance(value, dict):
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if value is None:
        return "—"
    if isinstance(value, float):
        return str(value)
    return str(value)


def _expected_pairs(raw: Any) -> tuple[list[tuple[str, str]], str]:
    """Expected rows plus the separate ``allowed`` note value when the detector stored one."""
    if not isinstance(raw, dict):
        return [], ""
    allowed = _value_text(raw["allowed"]) if "allowed" in raw and raw["allowed"] is not None else ""
    pairs = [(str(key), _value_text(raw[key])) for key in sorted(raw) if key != "allowed"]
    return pairs, allowed


def _event_like(value: Any) -> bool:
    return isinstance(value, dict) and (
        "eventName" in value or "event_name" in value
        or ("initiator" in value and "time" in value))


def _event_records(value: Any) -> list[dict] | None:
    """The event dicts a measured value holds, or ``None`` when it holds none."""
    if _event_like(value):
        return [value]
    if isinstance(value, list) and value and all(_event_like(item) for item in value):
        return list(value)
    return None


def _measurement_parts(raw: Any) -> tuple[list[tuple[str, str]], list[dict], list[str]]:
    """Split one measured dict into scalar rows, event records and discovered event columns.

    An event-shaped dict (or a list of them, or a wrapper carrying one under ``payload``) becomes
    an event record instead of a JSON-encoded measured value. Every other key stays a measured row.
    """
    if not isinstance(raw, dict):
        return [], [], []
    pairs: list[tuple[str, str]] = []
    events: list[dict] = []
    for key in sorted(raw):
        value = raw[key]
        records = _event_records(value)
        if records is not None:
            events.extend(records)
            continue
        if isinstance(value, dict):
            wrapped = _event_records(value.get("payload"))
            if wrapped is not None:
                for sub_key, sub_value in value.items():
                    if sub_key != "payload":
                        pairs.append((f"{key}.{sub_key}", _value_text(sub_value)))
                events.extend(wrapped)
                continue
        pairs.append((str(key), _value_text(value)))
    events.sort(key=_event_time_key)
    extras = sorted({key for event in events for key in event
                     if key not in EVENT_PLUMBING and key not in EVENT_HIDDEN
                     and not isinstance(event[key], (dict, list))})
    return pairs, events, extras


def _event_time_key(event: dict) -> tuple[bool, float]:
    """Chronological order key: events without a numeric time sort last."""
    seconds = _float(event.get("time", event.get("t")))
    return (seconds is None, seconds if seconds is not None else 0.0)


def _event_name(value: Any) -> str:
    if isinstance(value, dict):
        for key in ("name", "unit_name", "unit_type", "type"):
            text = _text(value.get(key))
            if text:
                return text
        return ""
    return _value_text(value)


def _event_row(event: dict, extra_keys: list[str]) -> dict[str, str]:
    """One event dict reduced to the table columns plus any discovered scalar key."""
    time_value = event.get("time", event.get("t"))
    seconds = _float(time_value)
    row = {
        "time": _clock(time_value) if seconds is not None else _value_text(time_value),
        "event": _event_label(_text(event.get("eventName") or event.get("event_name")
                                    or event.get("event"))),
        "actor": _event_name(event.get("initiator")),
        "weapon": _event_name(event.get("weapon")),
        "target": _event_name(event.get("target")),
    }
    for key in extra_keys:
        if key == "distance":
            row[key] = _distance_nm(event.get(key))
        else:
            row[key] = _value_text(event.get(key))
    return row


def _event_label(name: str) -> str:
    """The event name without DCS's ``S_EVENT_`` prefix (``"S_EVENT_HIT"`` -> ``"HIT"``)."""
    return name[len("S_EVENT_"):] if name.startswith("S_EVENT_") else name


def _distance_nm(value: Any) -> str:
    """A distance in kilometres rendered in nautical miles, rounded to two decimals."""
    km = _float(value)
    if km is None:
        return _value_text(value)
    return f"{km / KM_PER_NM:.2f}"


def _event_columns(request: Request, extra_keys: list[str]) -> list[dict[str, str]]:
    columns = [{"key": key, "label": i18n.translate(request, label)}
               for key, label in EVENT_COLUMNS]
    for key in extra_keys:
        label = (i18n.translate(request, EVENT_DISTANCE_LABEL)
                 if key == "distance" else key)
        columns.append({"key": key, "label": label})
    return columns


def _player_href(ucid: str, app) -> str | None:
    return mount.url(PLAYER_PATH.format(ucid=quote(ucid, safe="")), app=app) if ucid else None


def _server_config_href(server: str, app) -> str | None:
    return (mount.url(SERVER_CONFIG_PATH.format(server=quote(server, safe="")), app=app)
            if server else None)


def _plugin_settings_href(app) -> str:
    """The anti-cheat plugin settings page (``/settings/plugin/anticheat``)."""
    return mount.url(settings_page.SETTINGS_FILE_PATH.format(
        kind=settings_page.KIND_PLUGIN, name=PLUGIN_SETTINGS_NAME), app=app)


def _finding_404(request: Request) -> HTTPException:
    return HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_FINDING))


def _incident_404(request: Request) -> HTTPException:
    return HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_INCIDENT))


def _screenshot_404(request: Request) -> HTTPException:
    return HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_SCREENSHOT))


def _clip_404(request: Request) -> HTTPException:
    return HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_CLIP))


def _clip_filename(ucid: Any, recording_id: Any, clip_id: int) -> str:
    """The download name of one clip: ``<ucid8>-<recording>.acmi``, printable ASCII only."""
    head = re.sub(r"[^0-9A-Za-z]", "", _text(ucid))[:8] or "clip"
    recording = _int(recording_id)
    return f"{head}-{recording if recording is not None else clip_id}.acmi"


def _identity(request: Request):
    manager = getattr(request.app.state, "webui_auth", None)
    return manager.authenticate(request) if manager is not None else None


def _write_context(request: Request):
    from dataclasses import replace

    from core.actions import ActionContext

    identity = _identity(request)
    if identity is None:
        raise HTTPException(status_code=403, detail=actions_page.REFUSAL_NO_IDENTITY)
    base = actions_page.context_for(request)
    ctx = ActionContext.from_web(identity, base.node, base.bus)
    return replace(ctx, _scope=base._scope, _roles=base._roles, _db_pool=base._db_pool)


def _audit(result: Any) -> str:
    data = getattr(result, "data", None) or {}
    return readmodels.text(data.get("audit")) if isinstance(data, dict) else ""


def _chrome(request: Request, *, title: str, lead: str, crumb: tuple,
            notice: dict | None) -> dict[str, Any]:
    state = readmodels.overview(dashboard_page.request_source(request),
                                level=dashboard_page.log_level(request))
    registrar = getattr(request.app.state, "webui_registrar", None)
    return {
        "title": title,
        "page_title": title,
        "lead": lead,
        "crumb": crumb,
        "nav_groups": dashboard_page.nav_groups(
            registrar, permissions.role_names_for(request), current=QUEUE_PATH,
            manager=permissions.manages_console(request)),
        "user": dashboard_page.identity_summary(request),
        "env": dashboard_page.environment_marker(state),
        "pills": dashboard_page.status_pills(state),
        "notice": notice,
        "style_url": mount.url(STYLE_PATH, app=request.app),
    }


def _incident_rows(request: Request, incidents: list[dict], *, detailed: bool) -> list[dict]:
    rows: list[dict] = []
    for item in incidents:
        if not isinstance(item, dict):
            continue
        detector = _text(item.get("detector"))
        kind = _severity_kind(item.get("severity"))
        status = _text(item.get("status")).strip().lower() or "open"
        server = _text(item.get("server_name"))
        mission = _text(item.get("mission_name"))
        clock = _clock(item.get("mission_time"))
        secs = _seconds(item.get("mission_time"))
        detail = _text(item.get("detail"))
        if detailed and clock:
            if mission:
                detail_line = i18n.translate(request, INCIDENT_MISSION, detail=detail,
                                             clock=clock, seconds=secs, mission=mission)
            else:
                detail_line = i18n.translate(request, INCIDENT_NO_MISSION, detail=detail,
                                             clock=clock, seconds=secs)
        else:
            detail_line = detail
        head_line = server if detailed else (
            f"{server} · {i18n.translate(request, MISSION_TIME, clock=clock)}"
            if clock else server)
        candidates: list[dict] = []
        for candidate in item.get("candidates") or ():
            if not isinstance(candidate, dict):
                continue
            ucid = _text(candidate.get("ucid"))
            candidates.append({
                "name": _text(candidate.get("name")) or ucid,
                "ucid_short": (ucid[:6] + "…") if ucid else "",
            })
        payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
        incident_id = _int(item.get("id"))
        rows.append({
            "detector": detector,
            "kind": kind,
            "status_kind": _status_kind(status),
            "head_line": head_line,
            "when": _when(item.get("created"), full=detailed),
            "detail_line": detail_line,
            "candidates": candidates,
            "payload_json": json.dumps(payload, indent=2, ensure_ascii=False) if detailed else "",
            "href": (mount.url(INCIDENT_PATH.format(incident_id=incident_id), app=request.app)
                     if incident_id is not None else ""),
        })
    return rows


def _unit_entry(raw: Any) -> dict[str, Any] | None:
    """One ``units`` payload entry normalised to name, typeName and category."""
    if isinstance(raw, (list, tuple)):
        name = _text(raw[0]) if len(raw) > 0 else ""
        type_name = _text(raw[1]) if len(raw) > 1 else ""
        category = raw[2] if len(raw) > 2 else None
    elif isinstance(raw, dict):
        name = _text(raw.get("name") or raw.get("unit_name"))
        type_name = _text(raw.get("typeName") or raw.get("unit_type") or raw.get("type"))
        category = raw.get("category")
    else:
        return None
    if not (name or type_name or category is not None):
        return None
    return {"name": name, "typeName": type_name, "category": category}


def _birth_unit(event: Any) -> dict[str, Any] | None:
    """The spawned unit a stored ``S_EVENT_BIRTH`` event names, when it names one."""
    if not isinstance(event, dict):
        return None
    initiator = event.get("initiator") if isinstance(event.get("initiator"), dict) else {}
    name = _text(initiator.get("unit_name") or initiator.get("name")
                 or event.get("unit_name") or event.get("name"))
    type_name = _text(initiator.get("unit_type") or initiator.get("typeName")
                      or event.get("unit_type") or event.get("typeName"))
    category = initiator.get("category", event.get("category"))
    if not (name or type_name or category is not None):
        return None
    return {"name": name, "typeName": type_name, "category": category}


def _unit_row(type_name: Any, category: Any, count: int, names: list[str]) -> dict[str, Any]:
    return {
        "typeName": _text(type_name) or "—",
        "category": _value_text(category),
        "count": count,
        "names": ", ".join(name for name in names if name) or "—",
    }


def _incident_units(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """The spawned units an incident payload carries, as typeName/category/count/names rows.

    Two payload shapes are read: a spawn-watch payload with a ``counts`` map and/or a ``units``
    list, and the birth-event payload the listener stores (``event`` with one ``S_EVENT_BIRTH``).
    """
    raw_units = payload.get("units") if isinstance(payload.get("units"), list) else []
    entries = [entry for entry in (_unit_entry(raw) for raw in raw_units) if entry is not None]
    names_by_type: dict[str, list[str]] = {}
    for entry in entries:
        names = names_by_type.setdefault(entry["typeName"], [])
        if entry["name"] and entry["name"] not in names:
            names.append(entry["name"])
    raw_counts = payload.get("counts")
    if isinstance(raw_counts, dict) and raw_counts:
        rows: list[dict[str, Any]] = []
        seen_types: set[str] = set()
        for key, raw in raw_counts.items():
            if not isinstance(raw, dict):
                continue
            type_name = _text(raw.get("typeName") or raw.get("type") or key)
            count = _int(raw.get("count"))
            rows.append(_unit_row(type_name, raw.get("category"), count if count is not None else 0,
                                  names_by_type.get(type_name, [])))
            seen_types.add(type_name)
        for entry in entries:
            if entry["typeName"] in seen_types:
                continue
            rows.append(_unit_row(entry["typeName"], entry["category"], 1,
                                  [entry["name"]] if entry["name"] else []))
        return rows
    if entries:
        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        order: list[tuple[str, str]] = []
        for entry in entries:
            group_key = (entry["typeName"], _value_text(entry["category"]))
            if group_key not in grouped:
                order.append(group_key)
                grouped[group_key] = {"typeName": entry["typeName"],
                                      "category": entry["category"], "count": 0, "names": []}
            grouped[group_key]["count"] += 1
            if entry["name"] and entry["name"] not in grouped[group_key]["names"]:
                grouped[group_key]["names"].append(entry["name"])
        return [_unit_row(grouped[key]["typeName"], grouped[key]["category"],
                          grouped[key]["count"], grouped[key]["names"]) for key in order]
    birth = _birth_unit(payload.get("event"))
    if birth is not None:
        return [_unit_row(birth["typeName"], birth["category"], 1,
                          [birth["name"]] if birth["name"] else [])]
    return []


def _open_incident_count(incidents: list[dict]) -> int:
    return sum(1 for item in incidents if isinstance(item, dict)
               and (_text(item.get("status")).strip().lower() or "open") == "open")


# ── the review queue ─────────────────────────────────────────────────────

def _canonical_order(order: str) -> str:
    """The column key an order names: ``newest`` is the ``opened`` column."""
    return "opened" if order == "newest" else order


def queue_filters(request: Request) -> dict[str, str]:
    params = request.query_params
    server = _text(params.get(SERVER_PARAM)).strip()
    severity = _text(params.get(SEVERITY_PARAM)).strip().lower()
    if severity not in SEVERITY_VALUES:
        severity = ""
    status = _text(params.get(STATUS_PARAM)).strip().lower()
    if status not in STATUS_VALUES and status != STATUS_ANY:
        status = "open"
    order = _text(params.get(ORDER_PARAM)).strip().lower()
    if order not in ORDER_VALUES:
        order = "severity"
    direction = _text(params.get(DIRECTION_PARAM)).strip().lower()
    if direction not in DIRECTION_VALUES:
        direction = DEFAULT_DIRECTIONS[_canonical_order(order)]
    return {
        "server": server,
        "severity": severity,
        "status": status,
        "q": _text(params.get(QUERY_PARAM)).strip(),
        "order": order,
        "direction": direction,
    }


def _queue_column_views(request: Request, filters: dict[str, str]) -> list[dict]:
    """The queue's sortable headers: link, arrow, direction and validated ``aria-sort``."""
    path = mount.url(QUEUE_PATH, app=request.app)
    carried: dict[str, str] = {}
    for key in (SERVER_PARAM, SEVERITY_PARAM, STATUS_PARAM, QUERY_PARAM):
        value = filters.get("q" if key == QUERY_PARAM else key, "")
        if value:
            carried[key] = value
    active_key = _canonical_order(filters["order"])
    active_direction = filters["direction"]
    columns: list[dict] = []
    for key in QUEUE_COLUMNS:
        active = key == active_key
        if active:
            wanted = "asc" if active_direction == "desc" else "desc"
            arrow = "▼" if active_direction == "desc" else "▲"
            aria_sort = "descending" if active_direction == "desc" else "ascending"
        else:
            wanted = DEFAULT_DIRECTIONS[key]
            arrow = "↕"
            aria_sort = "none"
        params = {**carried, ORDER_PARAM: key, DIRECTION_PARAM: wanted}
        columns.append({
            "key": key,
            "label": COLUMN_LABELS[key],
            "link": f"{path}?{urlencode(params)}",
            "active": active,
            "direction": wanted,
            "arrow": arrow,
            "aria_sort": aria_sort,
        })
    return columns


def _queue_order_label(request: Request, filters: dict[str, str]) -> str:
    active_key = _canonical_order(filters["order"])
    direction = filters["direction"]
    if active_key in ORDER_LABELS and direction == DEFAULT_DIRECTIONS[active_key]:
        return i18n.translate(request, ORDER_LABELS[active_key])
    label = i18n.translate(request, COLUMN_LABELS[active_key])
    word = i18n.translate(request, ASCENDING if direction == "asc" else DESCENDING)
    return f"{label}, {word}"


def _queue_groups(request: Request, flags: list[dict]) -> list[dict]:
    grouped: dict[str, dict] = {}
    order: list[str] = []
    for item in flags:
        if not isinstance(item, dict):
            continue
        ucid = _text(item.get("ucid"))
        if ucid not in grouped:
            order.append(ucid)
            grouped[ucid] = {
                "ucid": ucid,
                "name": _text(item.get("player_name")) or ucid,
                "rows": [],
                "top": 0.0,
            }
        score = _float(item.get("score")) or 0.0
        group = grouped[ucid]
        group["top"] = max(group["top"], score)
        group["rows"].append({
            "id": _int(item.get("id")),
            "kind": _severity_kind(item.get("severity")),
            "score_text": f"{score:.2f}",
            "weight_pct": _weight_pct(score),
            "server": _text(item.get("server_name")),
            "mission": _text(item.get("mission_name")),
            "detectors": [_text(name) for name in (item.get("detectors") or ()) if _text(name)],
            "opened": _when(item.get("opened")),
            "screenshots": int(item.get("screenshots") or 0),
            "href": (mount.url(FINDING_PATH.format(flag_id=item.get("id")), app=request.app)
                     if _int(item.get("id")) is not None else ""),
        })
    groups: list[dict] = []
    for ucid in order:
        group = grouped[ucid]
        rows = group["rows"]
        top = float(group["top"])
        groups.append({
            "ucid": ucid,
            "name": group["name"],
            "initials": _initials(group["name"]),
            "player_href": _player_href(ucid, request.app),
            "count": len(rows),
            "top_label": i18n.translate(request, TOP_SCORE, score=f"{top:.2f}"),
            "rows": rows,
        })
    return groups


async def queue_context(request: Request) -> dict[str, Any]:
    filters = queue_filters(request)
    ctx = actions_page.context_for(request)
    failure = ""
    flags: list[dict] = []
    servers: list[str] = []
    incidents: list[dict] = []
    if _ready(QUEUE_ACTION):
        result = await read_action(QUEUE_ACTION, ctx, server=filters["server"],
                                   severity=filters["severity"], status=filters["status"],
                                   q=filters["q"], order=filters["order"],
                                   direction=filters["direction"])
        if getattr(result, "success", False):
            flags = list((getattr(result, "data", None) or {}).get("flags") or ())
        else:
            failure = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)
    else:
        failure = i18n.translate(request, READ_FAILED)
    if _ready(SERVERS_ACTION):
        result = await read_action(SERVERS_ACTION, ctx)
        if getattr(result, "success", False):
            servers = [_text(name) for name in
                       ((getattr(result, "data", None) or {}).get("servers") or ()) if _text(name)]
    if _ready(INCIDENTS_ACTION):
        result = await read_action(INCIDENTS_ACTION, ctx, server=filters["server"])
        if getattr(result, "success", False):
            incidents = list((getattr(result, "data", None) or {}).get("incidents") or ())
        elif not failure:
            failure = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)

    groups = _queue_groups(request, flags)
    findings = sum(group["count"] for group in groups)
    players = len(groups)
    servers_seen = len({row["server"] for group in groups for row in group["rows"]})
    if findings:
        order_label = _queue_order_label(request, filters)
        summary = i18n.translate(request, SUMMARY_LINE, findings=findings, players=players,
                                 servers=servers_seen, order=order_label)
    else:
        summary = i18n.translate(request, SUMMARY_EMPTY, findings=0)

    popped = actions_page.pop_notice(request)
    notice = popped
    if failure:
        if popped:
            log.warning("anticheat: the write's notice %r is not shown beside the read's failure: %s",
                        popped.get("message"), failure)
        notice = build_notice(failure, ok=False)

    context = _chrome(
        request, title=PAGE_TITLE, lead=LEAD,
        crumb=dashboard_page.crumb(NAV_LABEL, QUEUE_TITLE), notice=notice)
    context.update({
        "page_path": mount.url(QUEUE_PATH, app=request.app),
        "resolved_path": mount.url(QUEUE_PATH, app=request.app) + "?status=any",
        "incidents_path": mount.url(INCIDENTS_PATH, app=request.app),
        "groups": groups,
        "summary": summary,
        "filters": filters,
        "server_param": SERVER_PARAM,
        "severity_param": SEVERITY_PARAM,
        "status_param": STATUS_PARAM,
        "query_param": QUERY_PARAM,
        "order_param": ORDER_PARAM,
        "direction_param": DIRECTION_PARAM,
        "queue_columns": _queue_column_views(request, filters),
        "order_options": [
            {"value": key, "label": ORDER_OPTION_LABELS[key],
             "active": key == _canonical_order(filters["order"])}
            for key in QUEUE_ORDER_CHOICES
        ],
        "server_options": servers,
        "open_incident_count": _open_incident_count(incidents),
        "incidents": _incident_rows(request, incidents, detailed=False),
    })
    return context


# ── one finding ──────────────────────────────────────────────────────────

async def finding_context(request: Request) -> dict[str, Any]:
    key = _int(request.path_params.get("flag_id"))
    if key is None or not _ready(FINDING_ACTION):
        raise _finding_404(request)
    ctx = actions_page.context_for(request)
    result = await read_action(FINDING_ACTION, ctx, flag_id=key)
    if not getattr(result, "success", False):
        code = getattr(result, "code", None)
        if code == NOT_FOUND:
            raise _finding_404(request)
        message = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)
        raise HTTPException(status_code=503, detail=message)

    data = getattr(result, "data", None) or {}
    flag = data.get("flag") if isinstance(data.get("flag"), dict) else {}
    session_row = data.get("session") if isinstance(data.get("session"), dict) else {}
    player = data.get("player") if isinstance(data.get("player"), dict) else {}
    ucid = _text(flag.get("ucid") or session_row.get("ucid"))
    player_name = _text(player.get("name")) or ucid
    server = _text(session_row.get("server_name"))
    mission = _text(session_row.get("mission_name")) or "—"
    flag_id = _int(flag.get("id")) or key
    session_id = _int(flag.get("session_id") or session_row.get("id")) or 0
    score = _float(flag.get("score")) or 0.0
    status = _text(flag.get("status")).strip().lower() or "open"
    is_open = status == "open"

    evidence_rows: list[dict] = []
    evidence_numbers: dict[int, int] = {}
    for entry in data.get("evidence") or ():
        if not isinstance(entry, dict):
            continue
        evidence_id = _int(entry.get("id"))
        if evidence_id is not None:
            evidence_numbers.setdefault(evidence_id, len(evidence_rows) + 1)
        measured, events, event_keys = _measurement_parts(entry.get("measured"))
        expected, allowed = _expected_pairs(entry.get("expected"))
        clock = _clock(entry.get("mission_time"))
        secs = _seconds(entry.get("mission_time"))
        time_line = (i18n.translate(request, EVIDENCE_TIME, clock=clock, seconds=secs)
                     if clock else "")
        ref = _text(entry.get("evidence_ref"))
        evidence_rows.append({
            "number": len(evidence_rows) + 1,
            "evidence_id": evidence_id,
            "detector": _text(entry.get("detector")),
            "kind": _severity_kind(entry.get("severity")),
            "time_line": time_line,
            "ref_line": i18n.translate(request, REF_LINE, ref=ref) if ref else "",
            "detail": _text(entry.get("detail")),
            "measured": measured,
            "expected": expected,
            "allowed_line": i18n.translate(request, ALLOWED_LINE, value=allowed) if allowed else "",
            "events": [_event_row(event, event_keys) for event in events],
            "event_columns": _event_columns(request, event_keys) if events else [],
        })

    raw_shots = [shot for shot in (data.get("screenshots") or ()) if isinstance(shot, dict)]
    requested_id = _int(request.query_params.get(SHOT_PARAM))
    selected_index = 0
    for index, shot in enumerate(raw_shots):
        if requested_id is not None and _int(shot.get("id")) == requested_id:
            selected_index = index
            break
    shots: list[dict] = []
    selected_view: dict | None = None
    count = len(raw_shots)
    for index, shot in enumerate(raw_shots, start=1):
        shot_id = _int(shot.get("id"))
        if shot_id is None:
            continue
        url = mount.url(SCREENSHOT_PATH.format(screenshot_id=shot_id), app=request.app)
        secs = _seconds(shot.get("mission_time"))
        on = (index - 1) == selected_index
        kind = _text(shot.get("kind")).strip().lower()
        evidence_id = _int(shot.get("evidence_id"))
        entry_number = evidence_numbers.get(evidence_id) if evidence_id is not None else None
        label = ""
        if kind == "takeoff":
            label = i18n.translate(request, SHOT_TAKEOFF)
        elif kind == "detector" and entry_number is not None:
            label = i18n.translate(request, SHOT_ENTRY, index=entry_number)
        if label:
            if secs:
                title = i18n.translate(request, SHOT_TITLE, label=label, seconds=secs)
                alt = i18n.translate(request, SHOT_ALT, label=label, seconds=secs)
                caption = i18n.translate(request, SHOT_CAPTION, label=label, seconds=secs)
            else:
                title = alt = caption = label
        elif secs:
            title = i18n.translate(request, FRAME_TITLE, index=index, seconds=secs)
            alt = i18n.translate(request, FRAME_ALT, index=index, seconds=secs)
            caption = i18n.translate(request, FRAME_OF, index=index, count=count, seconds=secs)
        else:
            title = i18n.translate(request, FRAME_ONLY, index=index)
            alt = title
            caption = i18n.translate(request, FRAME_OF_NO_TIME, index=index, count=count)
        link = mount.url(FINDING_PATH.format(flag_id=flag_id), app=request.app)
        shots.append({
            "id": shot_id,
            "url": url,
            "label": label,
            "title": title,
            "alt": alt,
            "on": on,
            "href": f"{link}?{SHOT_PARAM}={shot_id}",
        })
        if on:
            selected_view = {"url": url, "alt": alt, "caption": caption,
                             "path": _text(shot.get("path"))}

    raw_clips = [clip for clip in (data.get("clips") or ()) if isinstance(clip, dict)]
    clip_rows: list[dict] = []
    for clip in raw_clips:
        clip_id = _int(clip.get("id"))
        if clip_id is None:
            continue
        recording = _int(clip.get("recording_id"))
        label = _text(clip.get("title")) or (
            i18n.translate(request, CLIP_RECORDING, recording=recording)
            if recording is not None else "")
        start_clock = _clock(clip.get("start_s"))
        end_clock = _clock(clip.get("end_s"))
        window = (i18n.translate(request, CLIP_WINDOW, start=start_clock, end=end_clock)
                  if start_clock and end_clock else "")
        clip_rows.append({
            "id": clip_id,
            "label": label,
            "recording": str(recording) if recording is not None else "—",
            "window": window or "—",
            "created": _when(clip.get("created"), full=True) or "—",
            "url": mount.url(CLIP_PATH.format(flag_id=flag_id, clip_id=clip_id),
                             app=request.app),
        })

    started = _as_datetime(session_row.get("started"))
    ended = _as_datetime(session_row.get("ended"))
    connection = ""
    if started is not None:
        start_text = started.strftime("%d %b %Y, %H:%M")
        if ended is not None:
            end_text = (ended.strftime("%H:%M") if ended.date() == started.date()
                        else ended.strftime("%d %b %Y, %H:%M"))
            connection = i18n.translate(request, CONNECTION_RANGE, start=start_text, end=end_text)
        else:
            connection = start_text + " UTC"

    samples = session_row.get("samples")
    samples_text = (f"{int(samples):,}".replace(",", " ") if isinstance(samples, (int, float))
                    and not isinstance(samples, bool) else "—")

    status_word = i18n.translate(request, STATUS_WORDS.get(status, STATUS_WORDS["open"]))
    task = clips.task_for(flag_id)
    clip_collecting = task is not None and not task.done()
    fact_connection = connection or "—"
    sub_line = i18n.translate(request, FINDING_SUB, flag=flag_id,
                              session=session_id if session_id else "—", server=server or "—")
    decided = {
        "line": i18n.translate(request, ALREADY_DECIDED, status=status_word),
        "reviewer": _text(flag.get("reviewer")),
        "note": _text(flag.get("review_note")),
    }
    flag_kind = _severity_kind(flag.get("severity"))
    if any(row["kind"] == "crit" for row in evidence_rows):
        flag_kind = "crit"

    notice = actions_page.pop_notice(request)
    context = _chrome(
        request, title=PAGE_TITLE, lead=LEAD,
        crumb=dashboard_page.crumb(NAV_LABEL, QUEUE_TITLE, target=player_name), notice=notice)
    context.update({
        "player_name": player_name,
        "player_href": _player_href(ucid, request.app),
        "ucid": ucid,
        "sub_line": sub_line,
        "flag_id": flag_id,
        "flag_kind": flag_kind,
        "status_kind": _status_kind(status),
        "score_text": f"{score:.2f}",
        "weight_pct": _weight_pct(score),
        "score_line": i18n.translate(request, SCORE_LINE, score=f"{score:.2f}"),
        "finding_head": i18n.translate(request, FINDING_HEAD, id=flag_id),
        "server": server or "—",
        "mission": mission,
        "connection": fact_connection,
        "samples": samples_text,
        "opened": _when(flag.get("opened"), full=True) or "—",
        "evidence": evidence_rows,
        "evidence_count": len(evidence_rows),
        "screenshots": shots,
        "shot_count": len(shots),
        "shot": selected_view,
        "clips": clip_rows,
        "clip_count": len(clip_rows),
        "clip_collecting": clip_collecting,
        "clip_collect_url": mount.url(CLIP_COLLECT_PATH.format(flag_id=flag_id),
                                      app=request.app),
        "no_clip_confirmed": (i18n.translate(request, NO_CLIP_CONFIRMED)
                              if status == "confirm" and not clip_rows else ""),
        "is_open": is_open,
        "decided": decided,
        "decide_url": mount.url(DECIDE_PATH.format(flag_id=flag_id), app=request.app),
        "decision_field": DECISION_FIELD,
        "note_field": NOTE_FIELD,
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request) if is_open else "",
        "settings_href": _plugin_settings_href(request.app),
        "settings_lead": i18n.translate(request, SETTINGS_LEAD),
        "settings_link": i18n.translate(request, SETTINGS_LINK),
        "script_url": mount.url(SCRIPT_PATH, app=request.app),
        "back_path": mount.url(QUEUE_PATH, app=request.app),
    })
    return context


# ── the server incidents view ────────────────────────────────────────────

async def incidents_context(request: Request) -> dict[str, Any]:
    server = _text(request.query_params.get(SERVER_PARAM)).strip()
    ctx = actions_page.context_for(request)
    incidents: list[dict] = []
    failure = ""
    if _ready(INCIDENTS_ACTION):
        result = await read_action(INCIDENTS_ACTION, ctx, server=server)
        if getattr(result, "success", False):
            incidents = list((getattr(result, "data", None) or {}).get("incidents") or ())
        else:
            failure = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)
    else:
        failure = i18n.translate(request, READ_FAILED)

    popped = actions_page.pop_notice(request)
    notice = popped
    if failure:
        if popped:
            log.warning("anticheat: the write's notice %r is not shown beside the read's failure: %s",
                        popped.get("message"), failure)
        notice = build_notice(failure, ok=False)

    context = _chrome(
        request, title=INCIDENTS_TITLE, lead=INCIDENT_LEAD,
        crumb=dashboard_page.crumb(NAV_LABEL, INCIDENTS_TITLE), notice=notice)
    context.update({
        "incidents": _incident_rows(request, incidents, detailed=True),
        "open_incident_count": _open_incident_count(incidents),
        "back_path": mount.url(QUEUE_PATH, app=request.app),
    })
    return context


# ── one incident ─────────────────────────────────────────────────────────

async def incident_context(request: Request) -> dict[str, Any]:
    key = _int(request.path_params.get("incident_id"))
    if key is None or not _ready(INCIDENT_ACTION):
        raise _incident_404(request)
    ctx = actions_page.context_for(request)
    result = await read_action(INCIDENT_ACTION, ctx, id=key)
    if not getattr(result, "success", False):
        if getattr(result, "code", None) == NOT_FOUND:
            raise _incident_404(request)
        message = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)
        raise HTTPException(status_code=503, detail=message)

    data = getattr(result, "data", None) or {}
    incident = data.get("incident") if isinstance(data.get("incident"), dict) else {}
    incident_id = _int(incident.get("id")) or key
    server = _text(incident.get("server_name"))
    mission = _text(incident.get("mission_name")) or "—"
    clock = _clock(incident.get("mission_time"))
    seconds = _seconds(incident.get("mission_time"))
    payload = incident.get("payload") if isinstance(incident.get("payload"), dict) else {}
    units = _incident_units(payload)
    raw_candidates = payload.get("candidates")
    if not isinstance(raw_candidates, list):
        raw_candidates = incident.get("candidates")
    candidate_rows: list[dict[str, Any]] = []
    for candidate in raw_candidates if isinstance(raw_candidates, list) else ():
        if not isinstance(candidate, dict):
            continue
        ucid = _text(candidate.get("ucid"))
        candidate_rows.append({
            "name": _text(candidate.get("name")) or ucid or "—",
            "ucid": ucid or "—",
            "player_href": _player_href(ucid, request.app),
            "ipaddr": _text(candidate.get("ipaddr")) or "—",
        })

    status = _text(incident.get("status")).strip().lower() or "open"
    incident_head = i18n.translate(request, INCIDENT_HEAD, id=incident_id)
    notice = actions_page.pop_notice(request)
    context = _chrome(
        request, title=INCIDENTS_TITLE, lead=INCIDENT_LEAD,
        crumb=dashboard_page.crumb(NAV_LABEL, INCIDENTS_TITLE, target=f"#{incident_id}"),
        notice=notice)
    context.update({
        "incident_head": incident_head,
        "incident_id": incident_id,
        "server": server or "—",
        "server_config_href": _server_config_href(server, request.app),
        "mission": mission,
        "mission_time_line": f"{clock} ({seconds} s)" if clock else "—",
        "logged": _when(incident.get("created"), full=True) or "—",
        "detector": _text(incident.get("detector")) or "—",
        "kind": _severity_kind(incident.get("severity")),
        "status_kind": _status_kind(status),
        "detail": _text(incident.get("detail")),
        "units": units,
        "unit_count": sum(row["count"] for row in units),
        "candidates": candidate_rows,
        "candidate_count": len(candidate_rows),
        "payload_json": json.dumps(payload, indent=2, ensure_ascii=False),
        "back_path": mount.url(INCIDENTS_PATH, app=request.app),
    })
    return context


# ── the write and the bytes ──────────────────────────────────────────────

async def _decide(request: Request) -> RedirectResponse:
    key = _int(request.path_params.get("flag_id"))
    if key is None:
        raise _finding_404(request)
    form = await request.form()
    decision = _text(form.get(DECISION_FIELD)).strip().lower()
    note = _text(form.get(NOTE_FIELD)).strip()
    result = await call_action(DECIDE_ACTION, _write_context(request), flag_id=key,
                               decision=decision, note=note)
    ok = bool(getattr(result, "success", False))
    message = (_text(getattr(result, "message", ""))
               or i18n.translate(request, DECIDE_FAILED))
    store_notice(request, message, ok=ok, refusal=False, audit=_audit(result))
    return RedirectResponse(mount.url(FINDING_PATH.format(flag_id=key), app=request.app),
                            status_code=303)


async def _collect_clip(request: Request) -> RedirectResponse:
    """Schedule the finding's Tacview clip on demand and return to the finding with a notice."""
    key = _int(request.path_params.get("flag_id"))
    if key is None:
        raise _finding_404(request)
    ctx = _write_context(request)
    result = await read_action(FINDING_ACTION, ctx, flag_id=key)
    if not getattr(result, "success", False):
        code = getattr(result, "code", None)
        if code == NOT_FOUND:
            raise _finding_404(request)
        message = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)
        store_notice(request, message, ok=False, refusal=False, audit=_audit(result))
        return RedirectResponse(mount.url(FINDING_PATH.format(flag_id=key), app=request.app),
                                status_code=303)
    data = getattr(result, "data", None) or {}
    flag = data.get("flag") if isinstance(data.get("flag"), dict) else {}
    session_row = data.get("session") if isinstance(data.get("session"), dict) else {}
    ucid = _text(flag.get("ucid") or session_row.get("ucid"))
    session_id = _int(flag.get("session_id") or session_row.get("id")) or 0
    outcome = await clips.request_clip(ctx, key, session_id, ucid)
    ok = bool(getattr(outcome, "success", False))
    message = (_text(getattr(outcome, "message", ""))
               or i18n.translate(request, CLIP_REQUEST_FAILED))
    store_notice(request, message, ok=ok, refusal=False, audit=_audit(outcome))
    return RedirectResponse(mount.url(FINDING_PATH.format(flag_id=key), app=request.app),
                            status_code=303)


async def _screenshot(request: Request) -> StreamingResponse:
    key = _int(request.path_params.get("screenshot_id"))
    if key is None or not _ready(SCREENSHOT_ACTION):
        raise _screenshot_404(request)
    try:
        result = await read_action(SCREENSHOT_ACTION, actions_page.context_for(request),
                                   screenshot_id=key)
    except Exception:
        log.exception("anticheat: the screenshot read failed")
        raise HTTPException(status_code=503,
                            detail=i18n.translate(request, READ_FAILED)) from None
    if not getattr(result, "success", False):
        if getattr(result, "code", None) == NOT_FOUND:
            raise _screenshot_404(request)
        message = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)
        raise HTTPException(status_code=503, detail=message)
    content = getattr(result, "content", b"")
    if not isinstance(content, bytes) or not content:
        raise _screenshot_404(request)
    media_type = _text(getattr(result, "content_type", ""))
    if not media_type.startswith("image/"):
        media_type = "application/octet-stream"
    return StreamingResponse(
        iter([content]), media_type=media_type,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


#: one read-off-the-node window of a clip; the node clamps to its own ceiling (1 MiB today)
CLIP_WINDOW_BYTES = 1024 * 1024


async def _clip_windows(node: Any, path: str, first: bytes):
    """Yield a clip in node windows; *first* is the window already read at offset 0.

    Each following window starts where the previous one ended, and the iteration stops on an
    empty or short window, so the bytes arrive complete and in order without ever holding the
    whole clip in memory.
    """
    yield first
    offset = len(first)
    while len(first) == CLIP_WINDOW_BYTES:
        window, _size, _identity = await node.read_file_window(
            path, length=CLIP_WINDOW_BYTES, offset=offset)
        data = bytes(window) if isinstance(window, (bytes, bytearray)) else b""
        if not data:
            return
        yield data
        first = data
        offset += len(data)


async def _clip(request: Request) -> StreamingResponse:
    flag_key = _int(request.path_params.get("flag_id"))
    clip_key = _int(request.path_params.get("clip_id"))
    if flag_key is None or clip_key is None or not _ready(FINDING_ACTION):
        raise _clip_404(request)
    ctx = actions_page.context_for(request)
    try:
        result = await read_action(FINDING_ACTION, ctx, flag_id=flag_key)
    except Exception:
        log.exception("anticheat: the finding read failed while resolving a clip")
        raise HTTPException(status_code=503,
                            detail=i18n.translate(request, READ_FAILED)) from None
    if not getattr(result, "success", False):
        if getattr(result, "code", None) == NOT_FOUND:
            raise _clip_404(request)
        message = _text(getattr(result, "message", "")) or i18n.translate(request, READ_FAILED)
        raise HTTPException(status_code=503, detail=message)
    data = getattr(result, "data", None) or {}
    flag = data.get("flag") if isinstance(data.get("flag"), dict) else {}
    session_row = data.get("session") if isinstance(data.get("session"), dict) else {}
    ucid = _text(flag.get("ucid") or session_row.get("ucid"))
    server_name = _text(session_row.get("server_name"))
    clip = None
    for row in data.get("clips") or ():
        if isinstance(row, dict) and _int(row.get("id")) == clip_key:
            clip = row
            break
    if clip is None:
        raise _clip_404(request)
    path = _text(clip.get("path")).strip()
    if not path or not server_name:
        raise _clip_404(request)
    server = ctx.resolve_server(server_name)
    node = getattr(server, "node", None) if server is not None else None
    if node is None:
        raise _clip_404(request)
    try:
        prefetched, _size, _identity = await node.read_file_window(
            path, length=CLIP_WINDOW_BYTES, offset=0)
    except Exception:
        log.exception("anticheat: reading the clip file from %s failed", server_name)
        prefetched = None
    first = bytes(prefetched) if isinstance(prefetched, (bytes, bytearray)) else b""
    if not first:
        raise _clip_404(request)
    filename = _clip_filename(ucid, clip.get("recording_id"), clip_key)
    return StreamingResponse(
        _clip_windows(node, path, first), media_type="application/octet-stream",
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
                 "Content-Disposition": f'attachment; filename="{filename}"'})


def _style(request: Request) -> FileResponse:
    path = STATIC_DIR / "review.css"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_ASSET))
    return FileResponse(path, media_type="text/css", headers={"Cache-Control": "no-store"})


def _script(request: Request) -> FileResponse:
    path = STATIC_DIR / "review.js"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=i18n.translate(request, UNKNOWN_ASSET))
    return FileResponse(path, media_type="text/javascript", headers={"Cache-Control": "no-store"})


# ── the registration ─────────────────────────────────────────────────────

def declare() -> None:
    """Declare each capability not yet declared; an installed override is left untouched."""
    for capability in (CAPABILITY_VIEW, CAPABILITY_DECIDE):
        if permissions.base_declaration(capability) is None:
            permissions.declare_capability(capability, PAGE_ROLES)


def capabilities() -> dict[str, str]:
    declare()
    return {
        QUEUE_PATH: CAPABILITY_VIEW,
        FINDING_PATH: CAPABILITY_VIEW,
        INCIDENTS_PATH: CAPABILITY_VIEW,
        INCIDENT_PATH: CAPABILITY_VIEW,
        DECIDE_PATH: CAPABILITY_DECIDE,
        CLIP_COLLECT_PATH: CAPABILITY_DECIDE,
        SCREENSHOT_PATH: CAPABILITY_VIEW,
        STYLE_PATH: CAPABILITY_VIEW,
        SCRIPT_PATH: CAPABILITY_VIEW,
        CLIP_PATH: CAPABILITY_VIEW,
    }


def nav_items() -> tuple:
    declare()
    return (NavItem(label=NAV_LABEL, url=QUEUE_PATH, capability=CAPABILITY_VIEW,
                    group=NAV_GROUP, glyph=NAV_GLYPH,
                    available=lambda: action_available(QUEUE_ACTION)),)


def add_routes(router: APIRouter) -> APIRouter:
    declare()

    @router.get(QUEUE_PATH, response_class=HTMLResponse, name="page-anticheat")
    async def _queue(request: Request):
        return HTMLResponse(i18n.render(request, QUEUE_TEMPLATE, **await queue_context(request)),
                            headers={"Cache-Control": "no-store"})

    @router.get(FINDING_PATH, response_class=HTMLResponse, name="page-anticheat-finding")
    async def _finding(request: Request):
        return HTMLResponse(i18n.render(request, FINDING_TEMPLATE, **await finding_context(request)),
                            headers={"Cache-Control": "no-store"})

    @router.get(INCIDENTS_PATH, response_class=HTMLResponse, name="page-anticheat-incidents")
    async def _incidents(request: Request):
        return HTMLResponse(
            i18n.render(request, INCIDENTS_TEMPLATE, **await incidents_context(request)),
            headers={"Cache-Control": "no-store"})

    @router.get(INCIDENT_PATH, response_class=HTMLResponse, name="page-anticheat-incident")
    async def _incident(request: Request):
        return HTMLResponse(
            i18n.render(request, INCIDENT_TEMPLATE, **await incident_context(request)),
            headers={"Cache-Control": "no-store"})

    @router.post(DECIDE_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="anticheat-decide")
    async def _post_decision(request: Request):
        return await _decide(request)

    @router.get(SCREENSHOT_PATH, name="anticheat-screenshot")
    async def _get_screenshot(request: Request):
        return await _screenshot(request)

    @router.post(CLIP_COLLECT_PATH, dependencies=[Depends(session.csrf_protect)],
                 name="anticheat-clip-collect")
    async def _post_collect_clip(request: Request):
        return await _collect_clip(request)

    @router.get(CLIP_PATH, name="anticheat-clip")
    async def _get_clip(request: Request):
        return await _clip(request)

    @router.get(STYLE_PATH, name="anticheat-style")
    async def _get_style(request: Request):
        return _style(request)

    @router.get(SCRIPT_PATH, name="anticheat-script")
    async def _get_script(request: Request):
        return _script(request)

    return router


def _router() -> APIRouter:
    return add_routes(APIRouter())


def register_pages(ui) -> None:
    declare()
    ui.register_pages(OWNER, _router(), nav=nav_items(), capabilities=capabilities(),
                      templates=TEMPLATE_DIR)


declare()
