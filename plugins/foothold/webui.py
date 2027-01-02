"""The Foothold manager console page: instance Config picker, mission tools and editor.

Registers ``/foothold`` (picker), ``/foothold/editor`` (editor) and the POST actions
``open``, ``create``, ``validate`` and ``save`` on the console registrar. Reads run through
``pages.dashboard.request_source`` and are re-checked against ``permissions.scope_for`` on every
route and POST. A save writes only ``Missions/Saves/Foothold Config*.lua`` through
:func:`plugins.foothold.missions.write_target`; the embedded Config in a ``.miz`` is read only.

Editor view contract (templates and tests rely on these names):

* Field kinds: ``check``, ``select``, ``number``, ``text``, ``textarea``, ``raw``, ``hint``,
  ``checktable``, ``fieldtable``, ``valuetable``, ``bucket``, ``tuple``, ``nested_numbers``,
  ``callsigns``, ``escorts`` and ``locations``.
* POST names: ``f.<key>`` (dotted keys allowed), ``f.<key>.<rowindex>`` for a ``tuple`` row,
  ``tv.<key>.<rowindex>[.<cell>]`` for a value-table cell, ``t.<key>.<rowindex>`` for a
  checkbox-table row, ``tf.<key>.<rowindex>.<spec>`` for a field-table cell, ``sl.<key>.deactivate``
  / ``sl.<key>.activate`` / ``sl.<key>.add`` / ``sl.<key>.remove`` for bucket tables,
  ``rm.<key>`` for removals, ``add.<key>.*`` for new rows. A flattened record table posts its
  children as ``f.<key>.<child>``. ``nested.<key>.*`` addresses stage and callsign values,
  ``escort.<row>.<column>`` addresses escort tuples and each ``location`` carries one
  JSON array of mission, weapon ID and allowed warehouse names.
* Bucket rows carry ``value, line, commented, input_name``; value-table rows carry
  ``cells=[{name, kind, value, input_name}]`` and field-table rows carry
  ``cells=[{name, label, kind, value}]``.
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import json
import logging
import math
import posixpath
import re
import secrets
import sys
import zipfile
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterable, NamedTuple

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from services.webservice import i18n, mount, permissions, session
from services.webservice.notices import store_notice
from services.webservice.pages import actions as actions_page
from services.webservice.pages import dashboard as dashboard_page
from services.webservice.pages import presets as presets_page
from services.webservice.pages import settings as settings_page
from services.webservice.registry import NavItem
from services.webservice import scope as scope_module
from services.webservice.readmodels import model as readmodel

from . import configdoc, configimport, configrules, filesupdate, guimetadata, missionoptions, missions, releases, weaponcatalog
from . import actions as foothold_actions
from . import missionbatch, missionprofiles, missionwarehouse, missionweather
from .missionwaypoints import WaypointReviewError

__all__ = [
    "OWNER", "TEMPLATE_DIR", "STATIC_DIR", "PICKER_PATH", "EDITOR_PATH", "OPEN_PATH",
    "BATCH_PATH", "CREATE_PATH", "VALIDATE_PATH", "SAVE_PATH", "RESTORE_PATH", "SCRIPT_PATH", "CAPABILITY_VIEW",
    "CAPABILITY_WRITE", "NAV_GROUP", "NAV_GLYPH", "TITLE", "declare", "capabilities",
    "nav_items", "add_routes", "register_pages",
]

UC = "\u2014"
OWNER = "foothold"
TEMPLATE_DIR = Path(__file__).parent / "templates"
STATIC_DIR = Path(__file__).parent / "static"

PICKER_PATH = "/foothold"
LATEST_PATH = "/foothold/latest"
REMOVE_PATH = "/foothold/remove"
EDITOR_PATH = "/foothold/editor"
OPEN_PATH = "/foothold/open"
CREATE_PATH = "/foothold/create"
VALIDATE_PATH = "/foothold/validate"
SAVE_PATH = "/foothold/save"
RESTORE_PATH = "/foothold/restore"
UPDATES_PATH = "/foothold/updates"
BATCH_PATH = "/foothold/update-missions"
LOAD_STATUS_PATH = "/foothold/load-status"
UPLOAD_PATH = "/foothold/upload"
PRESETS_PATH = "/foothold/presets"
IMPORT_PATH = "/foothold/import"
STALE_CONFIG = "This Config changed after you opened it. Reload it before applying your edits."
SCRIPT_PATH = "/foothold/foothold.js"
REVIEW_SCRIPT = "/foothold/review.js"
PROFILES_PATH = "/foothold/mission-profiles"

PICKER_TEMPLATE = "foothold/picker.html"
EDITOR_TEMPLATE = "foothold/editor.html"
RESTORE_TEMPLATE = "foothold/restore.html"
UPDATES_TEMPLATE = "foothold/updates.html"
UPLOAD_TEMPLATE = "foothold/upload.html"
PRESETS_TEMPLATE = "foothold/presets.html"
IMPORT_TEMPLATE = "foothold/import.html"

CAPABILITY_VIEW = "foothold.view"
CAPABILITY_WRITE = "foothold.write"
PAGE_ROLES: tuple[str, ...] = ("Admin", "DCS Admin")
NAV_GROUP = "Setup"
NAV_GLYPH = "foothold"

SERVER_PARAM = "server"
MISSION_PARAM = "mission"
CONFIG_PARAM = "config"

# ── copy ─────────────────────────────────────────────────────────────────
NAV_LABEL = i18n._("Foothold")
TITLE = i18n._("Foothold manager")
PICKER_LEAD = i18n._("Choose a server, then open its Normal or WW2 Config.")
EDITOR_LEAD = i18n._("Edit the Config shared by missions of this type on the selected instance.")
SERVERS_HEAD = i18n._("Servers")
MISSIONS_HEAD = i18n._("Missions in {server}")
NO_MISSIONS = i18n._("No Foothold mission in this server's Missions/ folder.")
MISSION_LIST_FAILED = i18n._("The mission list could not be read.")
ON_WORD = i18n._("On")
OFF_WORD = i18n._("Off")
SERVERS_EMPTY = i18n._("No server is assigned to this account.")
OPEN_EDITOR = i18n._("Open the editor")
CHANGE_TARGET = i18n._("Change server or Config")
FIELD_SERVER = i18n._("Server")
FIELD_MISSION = i18n._("Mission")
FIELD_CONFIG = i18n._("Config file")
DCS_INSTANCE = i18n._("DCS instance")
CONFIG_RULE = i18n._("The config inside the .miz is never written; this file is the mission's "
                     "external config.")
MISSION_FACT = i18n._("Missions/ · map {map} · Foothold {release} · mission {version}")
ACTIVE_NOW = i18n._("active now")
OLDER_RELEASE = i18n._("older release")
NOT_CREATED = i18n._("not created yet")
FOOTHOLD_COUNT = i18n._("{count} Foothold mission(s)")
NODE_COUNT = i18n._("{nodes} node(s) · {servers} server(s)")
NODE_COUNT_SCOPED = i18n._("{nodes} node(s) · {servers} server(s) in your scope")
SCOPED_BY = i18n._("Scoped by managed_by · only servers naming {tokens} are offered.")
TABLE_MISSION = i18n._("Mission file")
TABLE_RELEASE = i18n._("Foothold release")
TABLE_VERSION = i18n._("Mission version")
TABLE_MAP = i18n._("Map")
SECTION_COUNT = i18n._("{sections} sections · {settings} settings")
VALIDATE = i18n._("Validate")
RESTORE = i18n._("Restore defaults")
RESTORE_LEAD = i18n._("Choose settings to reset using the defaults embedded in {mission}.")
RESTORE_EMPTY = i18n._("The embedded Config has no different values this editor can restore.")
RESTORE_PENDING = i18n._("Save or discard your pending Config changes first.")
RESTORE_STALE_SOURCE = i18n._("The mission defaults changed. Open Restore defaults again.")
RESTORE_READ_FAILED = i18n._("The selected mission's embedded Config could not be read.")
RESTORE_SELECT = i18n._("Choose at least one setting to restore.")
RESTORE_OK = i18n._("Restored {count} value(s) from the mission's embedded Config.")
RESTORE_DEFAULT = i18n._("Mission default")
RESTORE_CURRENT = i18n._("Current value")
RESTORE_CANCEL = i18n._("Back to editor")
IMPORT = i18n._("Update Config")
IMPORT_LEAD = i18n._("Choose a source and the instances to update. Review the changes before saving.")
IMPORT_SERVER = i18n._("Source server")
IMPORT_MISSION = i18n._("Source mission")
IMPORT_EMBEDDED = i18n._("Embedded Config")
IMPORT_DESTINATION = i18n._("Destination Config")
IMPORT_STATUS = i18n._("Status")
IMPORT_KEEP = i18n._("Keep each instance's values")
IMPORT_REPLACE = i18n._("Use mission defaults")
IMPORT_SELECT = i18n._("Choose one or more instances and how to import their Config.")
IMPORT_STALE_SOURCE = i18n._("The embedded Config changed. Open the import page again.")
IMPORT_READY = i18n._("Updated")
IMPORT_EXISTS = i18n._("Config exists")
IMPORT_CREATE = i18n._("Will create Config")
IMPORT_TARGET_UNAVAILABLE = i18n._("This instance's Config could not be read.")
IMPORT_STALE = i18n._("Skipped because the Config changed")
IMPORT_UNCHANGED = i18n._("Already matches")
IMPORT_FAILED = i18n._("Could not import: {error}")
IMPORT_NO_VALUES = i18n._("No values selected")
IMPORT_SELECT_ALL = i18n._("Select all")
IMPORT_CLEAR = i18n._("Clear")
PRESETS = i18n._("Presets")
PRESET_LEAD = i18n._("Save up to three presets for this Config. Applying a preset saves it to this instance.")
PRESET_EMPTY = i18n._("This Config has no saved presets.")
PRESET_SAVE = i18n._("Save new preset")
PRESET_APPLY = i18n._("Apply")
PRESET_REMOVE = i18n._("Remove preset")
PRESET_CONFIRM = i18n._("Confirm removal")
PRESET_REMOVING = i18n._("Remove the saved preset {name}?")
PRESET_NAME = i18n._("Preset name")
PRESET_SAVED = i18n._("Saved preset {name}.")
PRESET_APPLIED = i18n._("Applied preset {name}.")
PRESET_UNCHANGED = i18n._("Preset {name} already matches the saved Config.")
PRESET_MATCHED = i18n._("Applied matching scalar values from older preset {name}.")
PRESET_REMOVED = i18n._("Removed preset {name}.")
PRESET_CHANGED = i18n._("The preset is missing or changed. Open Presets again.")
PRESET_FAILED = i18n._("Preset action failed: {error}")
UPDATES = i18n._("Mission updates")
UPDATES_FILES = i18n._("Files-only update")
UPDATES_FULL = i18n._("Full mission download")
UPDATES_PICK_ZIP = i18n._("Choose a mission ZIP")
UPDATES_BACK = i18n._("Back to Foothold manager")
UPDATES_CATALOG = i18n._("Open the release on GitHub")
UPDATES_READY = i18n._("The selected {family} mission matches the published {version} source.")
UPDATES_UNKNOWN = i18n._("This mission does not match a source listed in foothold-files.json.")
UPDATES_PICK_MISSION = i18n._("Choose an installed mission in Mission management to check files-only compatibility.")
UPDATES_NO_MANIFEST = i18n._("The release has no verified files-only package.")
UPDATES_FAILED = i18n._("Mission update failed: {error}")
UPDATES_CHANGED = i18n._("The release or source mission changed. Review Mission updates again.")
# Babel cannot see the dynamic entry.message in batch.html or its source in missionbatch.py.
i18n._("Mission changed after review.")
i18n._("Cannot use the new warehouses. Clear the warehouse option and try again.")
i18n._("The new warehouses need aircraft {aircraft} in group {group}. Clear the warehouse option and try again.")
i18n._("Source changed while making the copy.")
i18n._("Selected missions have different defaults for the same Config.")
i18n._("Check the existing Config before updating this mission.")
i18n._("The existing Config is newer than this release.")
i18n._("Could not review the instance Config.")
i18n._("Invalid mission Config.")
i18n._("This Config update would change the current era.")
i18n._("New groups · {added} · Other release edits · {changed} · Reassigned IDs · {remapped}")
i18n._("Kept local changes ({count}) · {names}")
i18n._("Missing Config stamps. The original settings match. The new copy restores the release stamps.")
i18n._("{script} — runs once after {seconds} s")
i18n._("Invalid ground unit addition.")
i18n._("Reassigned zone identity.")
i18n._("Zone removals require the manual mission updater.")
i18n._("Waypoint changes require the manual mission updater.")
i18n._("Invalid custom formation table.")
i18n._("Invalid custom formation record.")
i18n._("Invalid or duplicate custom formation name.")
i18n._("Invalid custom formation positions.")
i18n._("Removed custom formation definition.")
i18n._("Unreferenced custom formation change.")
i18n._("Missing custom formation definition.")
i18n._("Ground waypoint group identity differs: {group}")
i18n._("Ground waypoint position or type differs: {group}")
i18n._("Ground waypoint conflict: {group} / {field}")
i18n._("Custom formation conflict: {formation}")
i18n._("Custom formation index exhausted.")
i18n._("Overlapping ground waypoint edits.")
i18n._("Ground waypoint merge changed unexpected mission data.")
UPDATES_WRITTEN = i18n._("Added {name} to the server's Missions folder.")
UPDATES_EXISTS = i18n._("A mission with that name already exists.")
UPDATES_COPY = i18n._("Create updated copy")
UPDATES_REVIEW = i18n._("Review installation")
UPDATES_DOWNLOAD_NOTE = i18n._("Review the mission, era and Config before installing. Nothing is written during review.")
UPDATES_INSTALL = i18n._("Install mission")
UPDATES_CANCEL = i18n._("Cancel")
UPDATES_PACKAGE = i18n._("Mission ZIP")
UPDATES_OUTPUT = i18n._("Mission destination")
UPDATES_NAME = i18n._("Name your mission")
UPDATES_NAME_HINT = i18n._("Enter a filename only. The .miz extension is added automatically.")
UPDATES_INVALID_NAME = i18n._("Choose a valid mission filename. Start with a letter or number and use only "
                              "A–Z, 0–9, spaces, dots, underscores, hyphens and parentheses (up to 186 characters before .miz).")
UPDATES_ERA = i18n._("Era")
UPDATES_ERA_SAVED = i18n._("From this instance’s saved Config")
UPDATES_ERA_DEFAULT = i18n._("From the embedded Config")
UPDATES_ERA_WW2 = i18n._("Normandy uses the WW2 Config")
UPDATES_NO_ERA = i18n._("No era set")
UPDATES_CONFIG = i18n._("Update Config after download")
UPDATES_CONFIG_KEEP = i18n._("Carry compatible settings forward into the mission's Config. New settings use mission defaults.")
UPDATES_CONFIG_CREATE = i18n._("Create the missing Config from this mission’s defaults.")
UPDATES_CONFIG_NOTE = i18n._("Leave unchecked to skip writing the Config. Missions of this type share the same Config on this instance.")
UPDATES_CONFIRM = i18n._("Review the installation again. The package, destination or Config may have changed.")
UPDATES_PARTIAL = i18n._("Installed {name}. Config update failed. {error}")
UPDATES_BOTH = i18n._("Installed {name} and updated {config}.")
SAVE = i18n._("Save")
SECTIONS_LABEL = i18n._("Sections")
MODIFIED = i18n._("modified")
ROW_CHANGED = i18n._("Changed")
ROW_NEW = i18n._("New")
STAGE_PLAYERS = i18n._("Up to players")
STAGE_FLIGHTS = i18n._("Amount")
CALLSIGN_NAME = i18n._("Callsign")
UNSAVED = i18n._("unsaved")
UNSAVED_CHANGES = i18n._("{count} unsaved change(s)")
NO_PENDING = i18n._("No pending changes.")
DISCARD = i18n._("Discard changes")
DISABLED_NOTE = i18n._("Disabled: {reason}.")
NOT_IN_ROUND = i18n._("Read only")
STAGE_HINT = i18n._("This Config has no supported difficulty levels with player and amount rows.")
TWO_LEVEL_HINT = i18n._("This Config uses a different callsign or escort format, or lacks its template sources.")
LINKED_HINT = i18n._("This Config does not describe the linked columns needed to edit this table.")
ERA_DEFAULTS_PROMPT = i18n._("Apply template and Shop defaults for this Era?")
ERA_DEFAULTS_APPLY = i18n._("Apply Era defaults")
ERA_DEFAULTS_KEEP = i18n._("Keep current rows")
LINKED_CELL_UNAVAILABLE = i18n._("No Config entry")
WAREHOUSE_HINT = i18n._("The warehouse picker needs the mission catalog and location rules.")
AI_LIMIT_HINT = i18n._("This Config does not specify an editor for this flight table.")
BUCKET_ACTIVE = i18n._("Active")
BUCKET_CANDIDATES = i18n._("Commented out")
BUCKET_SELECT_ALL = i18n._("Select all")
BUCKET_DEACTIVATE = i18n._("Comment out selected")
BUCKET_ACTIVATE = i18n._("Enable selected")
BUCKET_FILTER = i18n._("Filter ids")
BUCKET_COMMENTED_WORD = i18n._("commented")
BUCKET_ADD = i18n._("Add")
BUCKET_SEARCH = i18n._("Search or type an id")
BUCKET_ITEMS = i18n._("{count} items")
BUCKET_COMMENTED_COUNT = i18n._("{count} commented")
BUCKET_SELECTED = i18n._("{n} selected")
BUCKET_NONE_ACTIVE = i18n._("Nothing in this list yet — search or type an id below.")
BUCKET_NONE_COMMENTED = i18n._("No commented-out candidates.")
BUCKET_HELPER = i18n._('not in the list — the file holds each as -- "id",')
BUCKET_NOTE_IN_LIST = i18n._("{value} is already in this list.")
BUCKET_NOTE_COMMENTED = i18n._("{value} is commented out — enable it from the list below.")
BUCKET_NOTE_NO_CATALOG = i18n._("No catalog match — Add takes the id as typed.")
BUCKET_SELECT = i18n._("Select {value}")
BUCKET_SELECT_COMMENTED = i18n._("Select {value} (commented out)")
TABLE_TEMPLATE = i18n._("Template")
TABLE_ITEM = i18n._("Item")
TABLE_ENABLED = i18n._("Enabled")
TABLE_NAME = i18n._("Name")
TABLE_VALUE = "Value"
TABLE_ADD = i18n._("+ Add row")
TABLE_REMOVE = i18n._("Remove selected")
SELECT_ROW = i18n._("Select row {name}")
HELP_TITLE = i18n._("Help")
MISSING_LINE_TAIL = i18n._("is not created yet.")
MISSING_SUB = i18n._("Created from the Config embedded in {mission}.")
CREATE_BUTTON = i18n._("Create from the mission's Config")
NOT_FOUND = i18n._("That server or mission was not found.")
VALID_OK = i18n._("Lua syntax is valid.")
VALID_FAILED = i18n._("Validate found a problem: {error}")
SAVED_OK = i18n._("Saved — wrote {path}.")
SAVE_FAILED = i18n._("Could not save: {error}")
CONFIG_WRITE_LOCKED = i18n._(
    "Another process is writing this Config. Retry in a moment (database.lock_timeout, default 30 s).")
CREATED_OK = i18n._("Created {path} from the mission's Config.")
CREATE_FAILED = i18n._("The Saves config could not be created: {error}")
ALREADY_PRESENT = i18n._("The Saves config already exists.")
NEW_ROW = i18n._("New row")
NEW_ROW_KEY = i18n._("Key")
NOT_AVAILABLE = i18n._("Not available in this round")

PVP_SECTION = "pvp settings"
_INTERNAL_SETTINGS = configdoc.INTERNAL_SETTINGS

_FLIGHT_ROLES = {
    "CAP": ("RedCapPlaneEnabled", "BlueCapPlaneEnabled"),
    "CAS planes": ("RedCasPlaneEnabled", "BlueCasPlaneEnabled"),
    "SEAD": ("RedSeadPlaneEnabled", "BlueSeadPlaneEnabled"),
    "Runway strike": ("RedRunwayStrikePlaneEnabled",),
    "Enemy strike": ("RedEnemyStrikePlaneEnabled",),
    "CAS helicopters": ("RedCasHeloEnabled", "BlueCasHeloEnabled"),
    "Supply helicopters": ("RedSupplyHeloEnabled", "BlueSupplyHeloEnabled"),
}
_STAGE_ROLES = {
    "CAP": ("CapLimitStages", "BlueCapSupportStages"),
    "CAS": ("RedCasLimitStages", "BlueCasSupportStages"),
    "SEAD": ("RedSeadLimitStages", "BlueSeadSupportStages"),
    "Runway strike": ("RedRunwayStrikeLimitStages",),
}
_STAGE_KEYS = frozenset(key for keys in _STAGE_ROLES.values() for key in keys)
_IGNORED_AIRCRAFT = ("CapCountIgnoreTypes", "RedCasCountIgnoreTypes", "BlueCasCountIgnoreTypes")
_SECTION_ROLES = {
    "AI Flights": _FLIGHT_ROLES,
    "Difficulty advanced": {
        **_STAGE_ROLES,
        "Ignored aircraft": _IGNORED_AIRCRAFT,
    },
    "Ground Units": {"SAM": ("RedTemplateEnabled", "BlueTemplateEnabled")},
}
_HINT_KEYS = {
    "CallsignOverrides": TWO_LEVEL_HINT,
    "EscortTypeByPlayerType": TWO_LEVEL_HINT,
    "AvailableShopItems": LINKED_HINT,
    "WarehouseWeaponsAllowedAtAirbases": WAREHOUSE_HINT,
    "WarehouseWeaponLocationAirbases": WAREHOUSE_HINT,
}
_LINKED_SCALAR_SOURCES = {
    "CarrierNavigationRadios": {"CarrierNavigationICLS", "CarrierNavigationLink4"},
    "CTLDPrices": {"MAX_AT_SPAWN"},
    "AvailableShopItems": {"ShopPrices", "ShopRankRequirements"},
}
_LINKED_TABLES = frozenset().union(*_LINKED_SCALAR_SOURCES.values())
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _slug(text: Any) -> str:
    value = _SLUG_RE.sub("-", str(text).lower()).strip("-")
    return value or "x"


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _display_path(path: str) -> str:
    name = posixpath.basename(str(path).replace("\\", "/"))
    return f"Missions/Saves/{name}"


def _display_directory(path: str) -> str:
    """The missions folder name without the node's absolute prefix."""
    name = posixpath.basename(str(path).replace("\\", "/").rstrip("/\\"))
    return name or "Missions"


#: Seconds an upload or local-MIZ review stays pending before its timer evicts it.
REVIEW_SECONDS = 600


def _cancel_eviction(timers: dict, key) -> None:
    handle = timers.pop(key, None)
    if handle is not None:
        handle.cancel()


def _schedule_eviction(store: dict, timers: dict, key) -> None:
    """Evict *key* after REVIEW_SECONDS; replacing a key cancels the previous timer."""
    _cancel_eviction(timers, key)

    def evict() -> None:
        timers.pop(key, None)
        store.pop(key, None)

    timers[key] = asyncio.get_running_loop().call_later(REVIEW_SECONDS, evict)


def _status(server) -> tuple[str, str]:
    view = readmodel.status_view(getattr(server, "status", None))
    word = view.word.title() if view.word else "Unknown"
    return view.dot or "stop", word


def _server_name(server) -> str:
    return _text(getattr(server, "name", ""))


def _node_name(server) -> str:
    node = getattr(server, "node", None)
    return _text(getattr(node, "name", "")) or "?"


def _instance_name(server) -> str:
    instance = getattr(server, "instance", None)
    if instance is not None:
        return _text(getattr(instance, "name", "")) or "?"
    return "?"


def _sentence(msgid: str, **params: Any) -> dict:
    return {"msgid": msgid, "params": params}


def _not_found(request: Request) -> HTTPException:
    return HTTPException(status_code=404, detail=i18n.translate(request, NOT_FOUND))


def _allowed(request: Request, capability: str) -> bool:
    return permissions.allows(capability, permissions.role_names_for(request),
                              manager=permissions.manages_console(request))


def _say_translate(request: Request, message: str, **params: Any) -> str:
    """Translate a brace-placeholder msgid and fill its holes after translation."""
    try:
        translated = i18n.translate(request, message)
        return translated.format(**params)
    except (KeyError, IndexError, ValueError):
        return str(message).format(**params)


def _chrome(request: Request, *, crumb: Any, **extra: Any) -> dict:
    source = dashboard_page.request_source(request)
    state = readmodels_overview(source, request)
    registrar = getattr(request.app.state, "webui_registrar", None)
    context = {
        "nav_groups": dashboard_page.nav_groups(
            registrar, permissions.role_names_for(request), current=PICKER_PATH,
            manager=permissions.manages_console(request)),
        "user": dashboard_page.identity_summary(request),
        "env": dashboard_page.environment_marker(state),
        "pills": dashboard_page.status_pills(state),
        "crumb": crumb,
        "notice": actions_page.pop_notice(request),
        "csrf_field": session.CSRF_FIELD,
        "csrf_token": session.get_csrf_token(request),
        "can_write": _allowed(request, CAPABILITY_WRITE),
        "script_src": mount.url(SCRIPT_PATH, app=request.app),
        "batch_url": mount.url(BATCH_PATH, app=request.app),
    }
    context.update(extra)
    return context


def readmodels_overview(source, request):
    """The shell chrome's read model for this request's scoped source."""
    from services.webservice import readmodels

    return readmodels.overview(source, level=dashboard_page.log_level(request))


# ── request data: servers, scope, missions ───────────────────────────────

def _scoped_servers(request: Request) -> list:
    source = dashboard_page.request_source(request)
    scope = permissions.scope_for(request)
    servers = []
    for server in getattr(source, "servers", ()) or ():
        if scope_module.server_in_scope(scope, server):
            servers.append(server)
    return servers


def _find_server(request: Request, name: Any):
    wanted = _text(name)
    if not wanted:
        raise _not_found(request)
    for server in _scoped_servers(request):
        if _server_name(server) == wanted:
            return server
    raise _not_found(request)


async def _read_mission_list(server) -> tuple[list[missions.MissionInfo], str | None]:
    """Read one server's Foothold missions; a failed read returns the failure msgid, not empty."""
    try:
        return list(await missions.list_foothold_missions(server)), None
    except Exception:
        return [], MISSION_LIST_FAILED


def _find_mission(items: Iterable[missions.MissionInfo], ref: Any) -> missions.MissionInfo | None:
    return missions.find_mission(items, _text(ref))


async def _resolve_mission(request: Request, server, ref: Any) -> missions.MissionInfo:
    items, _error = await _read_mission_list(server)
    found = _find_mission(items, ref)
    if found is None:
        raise _not_found(request)
    return found


# ── picker context ───────────────────────────────────────────────────────

# Manager filename prefixes and aliases. SY alone identifies the theatre, not a variant.
_FILENAME_MAPS = {
    "foothold_ca_": "Caucasus", "foothold_caucasus_": "Caucasus",
    "foothold_af_": "Afghanistan", "foothold_afghanistan_": "Afghanistan",
    "foothold_gcw_": "Germany Cold War", "foothold_germany_": "Germany Cold War",
    "foothold_iraq_": "Iraq", "foothold_ko_": "Kola", "foothold_kola_": "Kola",
    "foothold_pg_": "Persian Gulf", "foothold_persiangulf_": "Persian Gulf",
    "foothold_si_extended_": "Sinai Extended", "foothold_sinai_extended_": "Sinai Extended",
    "foothold_si_north_": "Sinai North", "foothold_sinai_north_": "Sinai North",
    "foothold_sa_": "South Atlantic",
    "foothold_sy_": "Syria", "foothold_syria_": "Syria",
    "wwii_normandy_foothold_": "Normandy WWII", "foothold_normandy_": "Normandy WWII",
}
_FILENAME_VERSION = re.compile(r"(?:^|[_ -])v?([0-9]{1,3}(?:\.[0-9]{1,3}){2,3})(?=$|[_ -])")


def _mission_display(item: missions.MissionInfo) -> tuple[str, str, str]:
    """Keep filename hints out of mission identity, catalog selection and update checks."""
    release, version, map_name = item.release, item.mission_version, item.map
    if release and version and map_name:
        return release, version, map_name
    stem = posixpath.splitext(item.name)[0].casefold()
    if not map_name:
        map_name = next((label for prefix, label in _FILENAME_MAPS.items() if stem.startswith(prefix)), UC)
    if not release or not version:
        # A files-only copy can carry both the original and the new tag.
        matches = _FILENAME_VERSION.findall(stem)
        hint = f"v{matches[0]}" if len(matches) == 1 else UC
        release, version = release or hint, version or hint
    return release, version, map_name


async def _picker_tree(servers: list) -> tuple[list[dict], dict[str, set[str]], dict[str, str]]:
    grouped: dict[str, dict[str, list]] = {}
    for server in servers:
        node = _node_name(server)
        instance = _instance_name(server)
        grouped.setdefault(node, {}).setdefault(instance, []).append(server)
    nodes: list[dict] = []
    config_cache: dict[str, set[str]] = {}
    config_errors: dict[str, str] = {}
    for node_name in sorted(grouped):
        instances = []
        node_host = ""
        for inst_name in sorted(grouped[node_name]):
            rows = []
            for server in sorted(grouped[node_name][inst_name], key=_server_name):
                name = _server_name(server)
                try:
                    found = await missions.list_configs(server)
                except Exception:
                    count = config_errors[name] = i18n._("Could not read the Saves folder.")
                else:
                    config_cache[name] = found
                    count = (i18n._("No Config files"), i18n._("1 Config file"), i18n._("2 Config files"))[len(found)]
                dot, word = _status(server)
                rows.append({"name": name, "dot": dot, "word": word, "count": count})
                if not node_host:
                    node_obj = getattr(server, "node", None)
                    node_host = _text(getattr(node_obj, "public_ip", "")) or ""
            instances.append({"name": inst_name, "servers": rows})
        nodes.append({"name": node_name, "host": node_host, "instances": instances})
    return nodes, config_cache, config_errors


def _removal_target(server, name, index, revision):
    target = (_node_name(server), _instance_name(server), _server_name(server), name, index, revision)
    return sha256(json.dumps(target).encode()).hexdigest()


async def _removal_choices(request, server, items):
    """Use the Missions tab's logical names, including .dcssb entries and nested folders."""
    if not items or not _allowed(request, CAPABILITY_WRITE):
        return {}
    action = _mission_action(request, "mission_delete_bulk")
    if not action or actions_page.state_of(server.status) not in action.statuses:
        return {}
    result = await actions_page.mission_list(request, _server_name(server))
    if not result or not result.success:
        return {}
    rotation = {}
    for entry in result.data["missions"]:
        key = missions._logical_key(entry["name"])
        # A duplicate in the rotation could leave a dangling reference after disk deletion.
        rotation[key] = None if entry["current"] or key in rotation else entry["index"]
    choices = {}
    for item in items:
        index = rotation.get(missions._logical_key(item.relative_path), 0)
        if index is not None and foothold_actions.removable_file(item):
            choices[item.relative_path] = index
    return choices


async def picker_context(request: Request) -> dict[str, Any]:
    servers = _scoped_servers(request)
    name_param = _text(request.query_params.get(SERVER_PARAM)).strip()
    selected = _find_server(request, name_param) if name_param else None
    nodes, config_cache, config_errors = await _picker_tree(servers)
    if not name_param and servers:
        def priority(server):
            name = _server_name(server)
            return (len(config_cache[name]) if name in config_cache else -1, "foothold" in name.casefold())
        selected = max(servers, key=priority)
    configs = []
    missions_selected = []
    missions_error = None
    mission_ref = _text(request.query_params.get(MISSION_PARAM)).strip()
    config = _config_selection(request, request.query_params)
    managed = bool(mission_ref or request.query_params.get("manage") == "1")
    picker = _picker_url(request, selected) if selected else ""
    if selected is not None:
        present = config_cache.get(_server_name(selected), set())
        for variant, filename in missions.CONFIG_FILES.items():
            target = missions.ConfigTarget(variant)
            configs.append({
                "variant": variant, "filename": filename, "present": variant in present,
                "open_url": _editor_url(request, selected, target),
                "create_url": _updates_url(request, selected, target),
                "import_url": _editor_url(request, selected, target, path=IMPORT_PATH),
            })
        if managed:
            missions_selected, missions_error = await _read_mission_list(selected)
            if mission_ref and _find_mission(missions_selected, mission_ref) is None:
                raise _not_found(request)
            if config:
                missions_selected = [item for item in missions_selected
                                     if missions.config_variant(item.config_entry, item.map) == config.variant]
    server_count = len(servers)
    node_count = len(nodes)
    scope = permissions.scope_for(request)
    unrestricted = bool(getattr(scope, "unrestricted", False))
    caption = (_sentence(NODE_COUNT, nodes=node_count, servers=server_count) if unrestricted
               else _sentence(NODE_COUNT_SCOPED, nodes=node_count, servers=server_count))
    scope_line = None
    if not unrestricted and getattr(scope, "tokens", None):
        tokens = ", ".join(sorted(str(token) for token in scope.tokens))
        scope_line = _sentence(SCOPED_BY, tokens=tokens)

    choices = await _removal_choices(request, selected, missions_selected)
    remove_name = request.query_params.get("remove")
    removal = None
    if remove_name:
        item = _find_mission(missions_selected, remove_name)
        if not item or remove_name not in choices:
            raise _not_found(request)
        index = choices[remove_name]
        try:
            revision = await foothold_actions.mission_revision(selected, item)
        except OSError:
            revision = ""
        if not revision:
            raise HTTPException(status_code=409, detail=MISSION_LIST_FAILED)
        target = _removal_target(selected, remove_name, index, revision)
        removal = dict(name=remove_name, index=index, revision=revision,
                       token=actions_page.mint_confirm_token(request, REMOVE_PATH, target),
                       path=mount.url(REMOVE_PATH, app=request.app))

    installed = [item.release for item in missions_selected if item.release]
    newest = _release_key(max(installed, key=_release_key)) if installed else None
    # The latest tag arrives asynchronously. Index stamped copies already listed for this instance.
    copies = {}
    for item in missions_selected:
        if item.release == item.mission_version and releases._TAG.fullmatch(item.release or ""):
            key = (item.map, missions.config_variant(item.config_entry, item.map))
            copies.setdefault(key, {}).setdefault(item.release, set()).add(item.relative_path.casefold())
    rows = []
    for item in missions_selected:
        older = bool(newest and item.release and _release_key(item.release) < newest)
        release, version, map_name = _mission_display(item)
        variant = missions.config_variant(item.config_entry, item.map)
        copy_releases = []
        if older and item.release == item.mission_version:
            for tag, paths in copies.get((item.map, variant), {}).items():
                if _release_key(tag) <= _release_key(item.release):
                    continue
                try:
                    output = missionbatch.destination(item.relative_path, item.release, tag)
                except ValueError:
                    continue
                if output.casefold() in paths:
                    copy_releases.append(tag)
        rows.append({
            "name": item.relative_path or item.name,
            "selected": (item.relative_path or item.name) == mission_ref,
            "variant": variant,
            "copy_releases": " ".join(copy_releases),
            "updates_url": _updates_url(request, selected, item),
            "restore_url": _editor_url(request, selected, item, path=RESTORE_PATH),
            "import_url": _editor_url(request, selected, item, path=IMPORT_PATH),
            "create_url": _editor_url(request, selected, item),
            "active": item.active,
            "older": older and not item.active,
            "update_release": item.release if item.map and releases._TAG.fullmatch(item.release or "") else "",
            "update_map": item.map if item.release == item.mission_version else "",
            "rotated": bool(choices.get(item.relative_path)),
            "remove_url": (picker + "&manage=1&remove=" + _query_quote(item.relative_path)
                           if item.relative_path in choices else ""),
            "release": release,
            "mission_version": version,
            "map": map_name,
            "saves_present": item.saves_present,
            "hidden": False,
        })

    text = {
        "servers_head": SERVERS_HEAD,
        "missions_head": MISSIONS_HEAD,
        "empty": SERVERS_EMPTY,
        "open_editor": OPEN_EDITOR,
        "updates": UPDATES,
        "mission": TABLE_MISSION,
        "release": TABLE_RELEASE,
        "version": TABLE_VERSION,
        "map": TABLE_MAP,
        "active_now": ACTIVE_NOW,
        "older_release": OLDER_RELEASE,
        "not_created": NOT_CREATED,
        "no_missions": NO_MISSIONS,
        "missions_head_sentence": _sentence(
            MISSIONS_HEAD, server=_server_name(selected) if selected is not None else UC),
        "foothold_count_sentence": _sentence(FOOTHOLD_COUNT, count=len(rows)),
        "dcs_instance": DCS_INSTANCE,
        "not_in_round": NOT_IN_ROUND,
        "new_row": NEW_ROW,
        "new_row_key": NEW_ROW_KEY,
    }
    context = _chrome(
        request,
        crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
        title=TITLE, page_title=TITLE, lead=PICKER_LEAD,
        text=text,
        tree=nodes,
        caption=caption,
        scope_line=scope_line,
        scoped=not unrestricted,
        servers_empty=not servers,
        selected_server=_server_name(selected) if selected is not None else "",
        selected_name=_server_name(selected) if selected is not None else "",
        updates_url=_updates_url(request, selected) if selected is not None else "",
        upload_url=(mount.url(UPLOAD_PATH, app=request.app)
                    if selected and _mission_action(request, "mission_upload") else ""),
        missions=rows,
        missions_error=missions_error,
        configs=configs, config_error=config_errors.get(_server_name(selected)) if selected else None,
        removal=removal, latest_path=mount.url(LATEST_PATH, app=request.app),
        active_release=next((item.release for item in missions_selected if item.active), ""),
        managed=managed, manage_url=picker + "&manage=1", close_url=picker,
        variant=config.variant if config else "", restore_task=request.query_params.get("task") == "restore",
        open_path=mount.url(OPEN_PATH, app=request.app),
        picker_path=mount.url(PICKER_PATH, app=request.app),
        editor_path=mount.url(EDITOR_PATH, app=request.app),
        server_param=SERVER_PARAM,
        mission_param=MISSION_PARAM,
        mount_prefix=mount.url(PICKER_PATH, app=request.app).rsplit(PICKER_PATH, 1)[0],
    )
    return context


def _release_key(value: str) -> tuple[int, ...]:
    numbers = [int(part) for part in re.findall(r"\d+", value or "")]
    return tuple(numbers) if numbers else (0,)


# ── editor data ──────────────────────────────────────────────────────────

def _help_prose(setting) -> str:
    lines: list[str] = []
    for raw in (*setting.comments, setting.inline_comment or ""):
        body = raw.strip()
        if body.startswith("--"):
            body = body[2:].strip()
        if not body or body.casefold().startswith("@gui"):
            continue
        lines.append(body)
    return "\n".join(lines).strip()


def _format_value(setting) -> str:
    if setting.value_type == "boolean":
        return "true" if setting.value else "false"
    if setting.value_type == "number":
        value = setting.value
        if isinstance(value, float) and value.is_integer():
            return str(int(value))
        return str(value)
    if setting.value_type == "string":
        return _text(setting.value)
    return setting.raw_value


def _value_text(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return _text(value)


def _values_map(doc) -> dict[str, str]:
    """Flat setting keys, dotted keys and every nested table-row key (``Table.Row``)."""
    values = {setting.key: _format_value(setting) for setting in doc.settings}
    for setting in doc.settings:
        if setting.table is None:
            continue
        for row in setting.table.rows:
            if row.value_type in ("boolean", "number", "string"):
                values[f"{setting.key}.{row.key}"] = _value_text(row.value)
    return values


def _is_disabled(setting, values: dict[str, str]) -> bool:
    return bool(configrules.matching_locks(setting.gui, values, setting_key=setting.key))


def _is_visible(setting, values: dict[str, str]) -> bool:
    return configrules.is_visible(setting.gui, values)


def _disable_note(locks: list[tuple[str, tuple[str, ...]]]) -> dict | None:
    if not locks:
        return None
    boolean_labels = {"true": "on", "false": "off"}
    parts = [f"{source} is {' or '.join(boolean_labels.get(value.casefold(), value) for value in expected)}"
             for source, expected in locks]
    return _sentence(DISABLED_NOTE, reason=" and ".join(parts))


def _row_hidden(row, values: dict[str, str]) -> bool:
    return not configrules.is_visible(row.gui, values)


def _row_disabled(row, values: dict[str, str]) -> bool:
    return bool(configrules.matching_locks(row.gui, values))


def _row_allowed(row, values: dict[str, str]) -> bool:
    return not _row_hidden(row, values) and not _row_disabled(row, values)


def _row_flags(row, values: dict[str, str]) -> dict[str, Any]:
    locks = configrules.matching_locks(row.gui, values)
    return {
        "disabled": bool(locks),
        "disabled_attr": " disabled" if locks else "",
        "disabled_note": _disable_note(locks),
    }


def _choice_selected(choice, setting, displayed: bool | None = None) -> bool:
    try:
        value = configdoc._value_from_valid_literal(choice.literal, setting.value_type or "string")
    except ValueError:
        value = choice.literal
    current = _format_value(setting) if displayed is None else _value_text(displayed)
    return _value_text(value) == current


def _local_linked_specs(setting, known_keys: set[str] | None) -> list | None:
    """The specs of a linked table that resolve inside the row's inline table, or None.

    ``self.<name>`` and plain names present in a row's inline table are local columns; a plain
    name that only names another top-level setting is a cross-table column and is dropped. With
    no local column at all the linked table stays a hint.
    """
    if setting.table is None:
        return None
    raw = setting.gui.get("fields")
    if not raw:
        return None
    rows = setting.table.rows
    field_map = setting.gui.field_map
    included = []
    seen: set[str] = set()
    for part in raw.split("|"):
        part = part.strip()
        if not part:
            continue
        pieces = part.split(":")
        raw_name = pieces[0].strip() if pieces else ""
        if not raw_name:
            continue
        if raw_name == "self" or raw_name.startswith("self."):
            bare = raw_name[5:] if raw_name.startswith("self.") else raw_name
            spec = field_map.get(bare)
            if spec is None:
                kind = pieces[2].strip() if len(pieces) > 2 else "string"
                label = pieces[1].strip() if len(pieces) > 1 else bare
                spec = configdoc.FieldSpec(bare, label or bare, kind or "string")
            if bare not in seen:
                seen.add(bare)
                included.append(spec)
            continue
        in_row = any(
            raw_name in row.cells
            or (isinstance(row.value, dict) and raw_name in row.value)
            for row in rows)
        if in_row or not (known_keys and raw_name in known_keys):
            spec = field_map.get(raw_name)
            if spec is not None and spec.name not in seen:
                seen.add(spec.name)
                included.append(spec)
    return included or None


def _editable_shop_table(setting) -> bool:
    if setting.key != "AvailableShopItems" or setting.gui.editor != "linkedTable" or setting.table is None:
        return False
    spec = setting.gui.field_map.get("self")
    return spec is not None and spec.type == "boolean" and all(row.value_type == "boolean" for row in setting.table.rows)


def _linked_scalar_specs(setting) -> dict:
    allowed = _LINKED_SCALAR_SOURCES.get(setting.key)
    if not allowed or setting.gui.editor != "linkedTable":
        return {}
    fields = setting.gui.get("fields") or ""
    names = {part.split(":", 1)[0].strip() for part in fields.split("|")}
    return {spec.name: spec for spec in setting.gui.fields
            if spec.name in allowed and spec.name in names and spec.type == "number"}


def _linked_scalar_key(row, source_name):
    return next((alias.row_key for alias in reversed(row.gui.linked_keys)
                 if alias.setting == source_name), row.key)


def _linked_scalar_rows(source, values=None):
    if source is None or source.table is None or values is not None and not _is_visible(source, values):
        return {}
    return {row.key: row for row in source.table.rows
            if row.value_type == "number" and (values is None or not _row_hidden(row, values))}


def _represented_linked_rows(doc, values, known_keys: set[str] | None = None, *, blocked_only=False) -> dict[str, set]:
    """The desktop shows linked source rows in their owner's grid only."""
    represented = {}
    known_keys = set(doc.settings_by_key) if known_keys is None else known_keys
    for key in _LINKED_SCALAR_SOURCES:
        owner = doc.settings_by_key.get(key)
        if owner is None or owner.table is None or not _is_visible(owner, values):
            continue
        if _hint_view(owner, known_keys) is not None:
            continue
        for source_name in _linked_scalar_specs(owner):
            source = doc.settings_by_key.get(source_name)
            if source is None or source.table is None:
                continue
            keys = {_linked_scalar_key(row, source_name) for row in owner.table.rows}
            if blocked_only and not _is_disabled(owner, values):
                # One editable alias is enough to expose a shared price or limit.
                keys.difference_update(_linked_scalar_key(row, source_name) for row in owner.table.rows
                                       if _row_allowed(row, values))
            represented.setdefault(source_name, set()).update(
                row.key for row in source.table.rows if row.value_type == "number" and row.key in keys
            )
    return represented


def _hint_view(setting, known_keys: set[str] | None = None, *,
               has_local_columns: bool | None = None) -> dict[str, Any] | None:
    if setting.key in _STAGE_KEYS:
        return {"kind": "hint", "key": setting.key, "text": STAGE_HINT, "badge": NOT_IN_ROUND}
    if setting.key in _HINT_KEYS and not _editable_shop_table(setting):
        return {"kind": "hint", "key": setting.key, "text": _HINT_KEYS[setting.key],
                "badge": NOT_IN_ROUND}
    editor = setting.gui.editor
    if editor in ("linkedTable", "linkedTableMulti"):
        if has_local_columns is None:
            has_local_columns = bool(_local_linked_specs(setting, known_keys))
        if not has_local_columns:
            return {"kind": "hint", "key": setting.key, "text": LINKED_HINT, "badge": NOT_IN_ROUND}
    elif setting.gui.linked_keys or setting.gui.tuple_choices or (setting.gui.required_sets and editor != "bucket"):
        return {"kind": "hint", "key": setting.key, "text": LINKED_HINT, "badge": NOT_IN_ROUND}
    if setting.section == "AI Flights" and editor is None and setting.table:
        return {"kind": "hint", "key": setting.key, "text": AI_LIMIT_HINT, "badge": NOT_IN_ROUND}
    return None


def _table_columns(setting, rows) -> list[dict[str, str]]:
    specs = list(setting.gui.fields)
    if specs:
        return [{"name": spec.name, "label": spec.label} for spec in specs]
    if rows:
        first = rows[0]
        if first.cells:
            return [{"name": name, "label": cell.label or name, "kind": _cell_kind(cell.type)}
                    for name, cell in first.cells.items()]
        if isinstance(first.value, dict):
            return [{"name": name, "label": str(name)} for name in first.value]
    return [{"name": "value", "label": TABLE_VALUE}]


def _cell_kind(value_type: str) -> str:
    lowered = (value_type or "string").lower()
    if lowered == "boolean":
        return "check"
    if lowered == "number":
        return "num"
    return "text"


def _row_cell(row, name: str) -> tuple[Any, str]:
    """Return (value, declared type) for *name* in a table row."""
    if row.cells and name in row.cells:
        cell = row.cells[name]
        return cell.value, cell.type or "string"
    if isinstance(row.value, dict):
        if name not in row.value:
            return None, "string"
        value = row.value[name]
        if isinstance(value, bool):
            return value, "boolean"
        if isinstance(value, (int, float)):
            return value, "number"
        return value, "string"
    return None, row.value_type


def _checkbox_mode_values(doc, values: dict[str, str]) -> dict[str, dict[str, str]]:
    eras = [values.get("Era", "")]
    if "Era" in doc and doc.setting("Era").value_type == "string":
        setting = doc.setting("Era")
        eras.extend(configdoc._value_from_valid_literal(choice.literal, "string")
                    for choice in setting.effective_choices)
    pvp = ("false", "true") if "PvP" in doc and doc.setting("PvP").value_type == "boolean" else ("",)
    return {f"{era.casefold()}|{value}": {**values, **({"Era": era} if "Era" in values else {}),
                                          **({"PvP": value} if "PvP" in values else {})}
            for era in eras for value in pvp}


def _depends_on_checkbox_mode(gui) -> bool:
    return any(key in ("Era", "PvP") for condition in gui.visible_when + gui.disabled_when
               for key in condition.alternatives)


def _table_field_view(setting, section_id: str, values: dict[str, str], *,
                      specs: list | None = None, locked: bool = False,
                      linked_columns: dict | None = None,
                      checkbox_modes: dict | None = None, omit_rows: set = frozenset()) -> dict[str, Any]:
    table = setting.table
    rows = [row for row in table.rows if row.key not in omit_rows] if table else []
    specs = list(setting.gui.fields) if specs is None else list(specs)
    linked_columns = linked_columns or {}
    editor = setting.gui.editor
    # WW2 ships these three tables empty, without a checkboxTable hint.
    is_check = editor == "checkboxTable" or (not rows and setting.key in _IGNORED_AIRCRAFT) or (
        rows and all(row.value_type == "boolean" for row in rows)
        and editor not in ("fieldTable", "linkedTable") and not specs)
    field = {
        "key": setting.key,
        "section_id": section_id,
        "help": _help_prose(setting),
        "editor": editor,
        "rows": [],
        "specs": specs,
        "linked_columns": tuple(linked_columns),
        "kind": "checktable" if is_check else ("fieldtable" if specs else "valuetable"),
        "is_array": bool(table and table.kind == "array"),
        "template_rows": setting.section == "AI Flights" and setting.gui.row_label == "comment",
        "step": setting.gui.step,
    }
    visible = [] if field["kind"] == "checktable" else rows
    if field["kind"] == "checktable":
        modes = checkbox_modes or {}
        live_table = modes and _depends_on_checkbox_mode(setting.gui)
        table_locks = {mode: _is_disabled(setting, scenario) for mode, scenario in modes.items()} if live_table else {}
        field["mode_locks"] = table_locks
        for row in rows:
            live_row = modes and (live_table or _depends_on_checkbox_mode(row.gui))
            hidden = _row_hidden(row, values)
            if hidden and not live_row:
                continue
            flags = _row_flags(row, values)
            flags["disabled"] = locked or flags["disabled"]
            states = {}
            if live_row:
                for mode, scenario in modes.items():
                    disabled = table_locks.get(mode, locked) or _row_disabled(row, scenario)
                    states[mode] = [
                        _row_hidden(row, scenario), disabled,
                        configrules.displayed_boolean(True, row.gui, locked=disabled, row=True) is False,
                    ]
                if all(state[0] for state in states.values()):
                    continue
            field["rows"].append({
                "index": row.index,
                "key": str(row.key),
                "label": row.label or str(row.key),
                "saved_checked": bool(row.value),
                "hidden": hidden,
                "mode_states": states,
                "rule": configrules.editor_rule(row.gui, values) if row.gui.disabled_when else {},
                "checked": configrules.displayed_boolean(bool(row.value), row.gui, locked=flags["disabled"], row=True),
                **flags,
            })
    elif field["kind"] == "fieldtable":
        for row in visible:
            flags = _row_flags(row, values)
            cells = []
            for spec in specs:
                if spec.name in linked_columns:
                    targets, source = linked_columns[spec.name]
                    target = targets.get(_linked_scalar_key(row, spec.name))
                    linked = {"name": spec.name, "kind": "num", "unavailable": target is None}
                    if target is not None:
                        linked.update(value=_value_text(target.value), required=True,
                                      hidden=not _is_visible(source, values) or _row_hidden(target, values),
                                      disabled=_is_disabled(source, values) or _row_disabled(target, values),
                                      rules=(configrules.editor_rule(source.gui, values, setting_key=source.key),
                                             configrules.editor_rule(target.gui, values)))
                        linked["rules"] = tuple(rule for rule in linked["rules"] if rule)
                    cells.append(linked)
                    continue
                cell = row.cells.get(spec.name)
                if editor == "linkedTable" and spec.name == "self" and row.value_type == "boolean":
                    value = configrules.displayed_boolean(row.value, row.gui,
                                                          locked=locked or flags["disabled"], row=True)
                    cell_type = "boolean"
                elif cell is not None:
                    value = cell.value
                    cell_type = cell.type
                elif isinstance(row.value, dict):
                    value = row.value.get(spec.name)
                    cell_type = spec.type
                else:
                    value = None
                    cell_type = spec.type
                lowered = (cell_type or spec.type or "string").lower()
                cells.append({
                    "name": spec.name,
                    "label": spec.label,
                    "kind": _cell_kind(lowered),
                    "value": _value_text(value if value is not None else ""),
                })
            field["rows"].append({
                "index": row.index,
                "key": str(row.key),
                "label": row.label or str(row.key),
                "cells": cells,
                "hidden": _row_hidden(row, values),
                "rule": configrules.editor_rule(row.gui, values),
                **flags,
            })
    else:
        columns = _table_columns(setting, rows)
        multi = len(columns) > 1 or columns[0]["name"] != "value"
        field["columns"] = columns
        for row in visible:
            cells = []
            for column in columns:
                name = column["name"]
                if multi:
                    value, cell_type = _row_cell(row, name)
                    kind = _cell_kind(cell_type)
                    input_name = f"tv.{setting.key}.{row.index}.{name}"
                else:
                    value = row.value
                    kind = _cell_kind(row.value_type)
                    input_name = f"tv.{setting.key}.{row.index}"
                cells.append({
                    "name": name,
                    "kind": kind,
                    "value": _value_text(value if value is not None else ""),
                    "input_name": input_name,
                })
            field["rows"].append({
                "index": row.index,
                "key": str(row.key),
                "label": row.label or str(row.key),
                "cells": cells,
                "hidden": _row_hidden(row, values),
                "rule": configrules.editor_rule(row.gui, values),
                **_row_flags(row, values),
            })
    return field


_WEAPON_LISTS = {
    "WarehouseWeaponCaps": "Capped", "restrictedWeapons": "Restricted",
    "restrictedWeaponsVietnam": "Restricted", "ForbiddWeaponsInAllEra": "Forbidden",
}


def _bucket_field_view(setting, section_id: str, values: dict[str, str],
                       catalog: tuple[str, ...]) -> dict[str, Any]:
    aircraft = setting.key.startswith("allowedPlanes") or setting.key in (
        "restockAircraft", "AllowedWW2Planes", "AllowedWW2RedPlanes")
    if aircraft:
        catalog = ()
    string_list = setting.string_list
    active_items = list(string_list.active) if string_list else []
    commented_items = list(string_list.commented) if string_list else []
    weapon = _WEAPON_LISTS.get(setting.key)
    if aircraft or weapon:
        # A stock Vietnam list contains repeated IDs. Show each membership just once.
        active = {item.value: item for item in active_items}
        active_items = list(active.values())
        commented_items = list({item.value: item for item in commented_items if item.value not in active}.values())
        for items in (active_items, commented_items):
            items.sort(key=lambda item: (item.value.upper(), item.value))
    known = {item.value for item in active_items} | {item.value for item in commented_items}
    suggestions = list(catalog) + sorted(known - set(catalog))
    field = {
        "kind": "bucket",
        "aircraft": aircraft,
        "weapon": weapon,
        "key": setting.key,
        "section_id": section_id,
        "help": _help_prose(setting),
        "editor": setting.gui.editor,
        "active_label": weapon or setting.gui.get("activeLabel") or (i18n._("Allowed aircraft") if aircraft else BUCKET_ACTIVE),
        "commented_label": BUCKET_CANDIDATES,
        "candidates_label": BUCKET_CANDIDATES,
        "counts": {"active": len(active_items), "commented": len(commented_items)},
        "add_name": f"sl.{setting.key}.add",
        "suggestions": suggestions,
        "catalog": suggestions,
        "has_catalog": bool(catalog),
        "active": [
            {
                "value": item.value,
                "line": item.line,
                "commented": False,
                "input_name": f"sl.{setting.key}.deactivate",
            }
            for item in active_items
        ],
        "candidates": [
            {
                "value": item.value,
                "line": item.line,
                "commented": True,
                "input_name": f"sl.{setting.key}.activate",
            }
            for item in commented_items
        ],
    }
    return field


def _tuple_field_view(setting, section_id: str, values: dict[str, str]) -> dict[str, Any]:
    rows = []
    labels = {1: "RED", 2: "BLUE"}
    shared = setting.gui.get("timePreview")
    when = setting.gui.get("timePreviewSharedWhen")
    shared_rule = configrules.editor_rule(configdoc.GuiAttributes({"visibleWhen": when}), values) if when else {}
    for row in setting.table.rows:
        if _row_hidden(row, values):
            continue
        rows.append({
            "index": row.index,
            "key": str(row.key),
            "label": labels.get(row.index, str(row.key)),
            "value": f"{row.value:.2f}" if isinstance(row.value, (int, float)) and round(row.value, 2) == row.value
                     else _value_text(row.value),
            "preview": setting.gui.get("timePreview" + labels.get(row.index, "").title()) or shared,
            "min": setting.gui.min,
            "max": setting.gui.max,
            "step": setting.gui.step,
            **_row_flags(row, values),
        })
    return {
        "kind": "tuple",
        "shared_preview": shared,
        "shared_rule": shared_rule,
        "key": setting.key,
        "section_id": section_id,
        "help": _help_prose(setting),
        "editor": setting.gui.editor,
        "rows": rows,
        "min": setting.gui.min,
        "max": setting.gui.max,
        "step": setting.gui.step,
    }


def _nested_numbers(doc, setting):
    stages = setting.key in _STAGE_KEYS
    if not stages and setting.key != "CallsignOverrides":
        return []
    return [cell for cell in doc.nested_numbers(setting.key) if isinstance(cell.path[0], str)
            and ((stages and isinstance(cell.path[1], int) and cell.path[2] in ("player", "amount"))
                 or (not stages and isinstance(cell.path[1], str) and isinstance(cell.path[2], int)))]


def _nested_number_view(cells, key):
    groups = {}
    stages = key in _STAGE_KEYS
    for index, number in enumerate(cells, start=1):
        parent, row, column = number.path
        group = groups.setdefault(parent, {})
        columns = group.setdefault(row, [])
        cell = {
            "name": f"nested.{key}.{index}", "value": _value_text(number.value),
            "label": (STAGE_PLAYERS if column == "player" else STAGE_FLIGHTS) if stages else f"IFF {column}",
        }
        # The display order is fixed, but each name still addresses its original Lua value.
        if stages and column == "player":
            columns.insert(0, cell)
        else:
            columns.append(cell)
    return {
        "kind": "nested_numbers",
        "groups": groups,
        "row_label": CALLSIGN_NAME if not stages else "",
        "step": "any" if stages else "1",
    }


def _apply_callsigns(doc, form, rows):
    prefix = "nested.CallsignOverrides."
    removed = {int(value) for value in _form_values(form, prefix + "remove")}
    if not removed.issubset(range(1, len(rows) + 1)):
        raise ValueError("Unknown callsign row.")
    changes, additions = {}, {}
    for index, (_, row, cells) in enumerate(rows, 1):
        name = _form_value(form, prefix + f"name.{index}", row.key).strip()
        codes = [_form_value(form, prefix + str(4 * (index - 1) + j), cell.raw_value).strip()
                 for j, cell in enumerate(cells, 1)]
        changes[index] = (name, codes)
    columns = [_form_values(form, prefix + "new." + part) for part in ("aircraft", "name", "1", "2", "3", "4")]
    for aircraft, name, *codes in zip(*columns, strict=True):
        stripped = [code.strip() for code in codes]
        if any(not re.fullmatch(r"[0-7]{1,4}", code) for code in stripped):
            raise ValueError("An IFF code must be one to four digits from 0 to 7.")
        additions.setdefault(aircraft, []).append((name.strip(), stripped))
    return doc.edit_callsigns(rows, changes, removed, additions)


def _apply_nested_numbers(doc, setting, form):
    if setting.key == "CallsignOverrides":
        rows = doc.callsign_rows()
        if rows is not None:
            return _apply_callsigns(doc, form, rows)
    stages = setting.key in _STAGE_KEYS
    changes = []
    thresholds = {}
    removals = {}
    additions = {}
    if stages:
        for group in setting.rows:
            prefix = f"nested.{setting.key}.{group.key}."
            removed = {int(index) for index in _form_values(form, prefix + "remove")}
            if removed:
                removals[group.key] = removed
            players = _form_values(form, prefix + "player")
            amounts = _form_values(form, prefix + "amount")
            if len(players) != len(amounts):
                raise ValueError("Each stage needs a player threshold and an amount.")
            for player, amount in zip(players, amounts):
                pair = (_coerce_scalar("number", player), _coerce_scalar("number", amount))
                if any(not math.isfinite(value) or value < 0 for value in pair):
                    raise ValueError("Enter a non-negative number.")
                additions.setdefault(group.key, []).append(pair)
    for index, cell in enumerate(_nested_numbers(doc, setting), start=1):
        if cell.path[1] in removals.get(cell.path[0], ()):
            continue
        raw = _form_value(form, f"nested.{setting.key}.{index}").strip()
        if raw and not stages and not re.fullmatch(r"[0-7]{1,4}", raw):
            raise ValueError("An IFF code must be one to four digits from 0 to 7.")
        value = _coerce_scalar("number", raw) if raw else cell.value
        if not math.isfinite(value) or value < 0:
            raise ValueError("Enter a non-negative number.")
        if stages and cell.path[2] == "player":
            thresholds.setdefault(cell.path[0], []).append(value)
        if value != cell.value:
            changes.append((cell, value))
    for name, rows in additions.items():
        thresholds.setdefault(name, []).extend(player for player, amount in rows)
    if (changes or additions or removals) and any(
            a >= b for group in thresholds.values() for a, b in zip(group, group[1:])):
        raise ValueError("Player thresholds must increase within each difficulty.")
    if additions or removals:
        return doc.edit_stage_rows(setting.key, changes, removals, additions)
    return doc.set_nested_numbers(changes) if changes else doc.text


def _field_view(request: Request, setting, values: dict[str, str], section_id: str, *,
                known_keys: set[str] | None = None, catalog: tuple[str, ...] = (),
                doc: configdoc.ConfigDocument | None = None, checkbox_modes: dict | None = None,
                omit_rows: set = frozenset(), live_rule: dict | None = None,
                label_override: str | None = None, parent_key: str = "") -> dict[str, Any]:
    editor = setting.gui.editor
    local_specs = _local_linked_specs(setting, known_keys) if editor in ("linkedTable", "linkedTableMulti") else None
    callsigns = doc.callsign_rows() if doc and setting.key == "CallsignOverrides" and setting.rows else None
    numeric_cells = _nested_numbers(doc, setting) if doc is not None and callsigns is None else []
    escorts = configrules.escort_columns(doc, values) if doc and setting.key == "EscortTypeByPlayerType" else []
    empty_stages = (setting.key in _STAGE_KEYS and setting.rows and
                    all(row.key in ("easy", "medium", "hard") and row.value == {} for row in setting.rows))
    hint = None if callsigns is not None or numeric_cells or empty_stages or escorts else _hint_view(
        setting, known_keys, has_local_columns=bool(local_specs))
    if hint is not None:
        return hint
    help_text = _help_prose(setting)
    locks = configrules.matching_locks(setting.gui, values, setting_key=setting.key)
    disabled = bool(locks) and not live_rule
    disabled_note = _disable_note(locks)
    field: dict[str, Any] = {
        "key": setting.key,
        "label": guimetadata.setting_label(setting.key, setting.gui.label,
                                            override=label_override, parent=parent_key),
        "help": help_text,
        "help_id": f"h-{section_id}-{_slug(setting.key)}",
        "field_id": f"f-{section_id}-{_slug(setting.key)}",
        "disabled": disabled,
        "disabled_note": disabled_note,
        "disabled_attr": " disabled" if disabled else "",
        "hint": None,
        "example_format": setting.gui.get("exampleFormat"),
        "rule": live_rule,
        "rule_hidden": bool(live_rule) and not _is_visible(setting, values),
        "rule_locked": bool(live_rule and locks),
        "forced_checked": configrules.displayed_boolean(bool(setting.value), setting.gui, locked=bool(locks))
                          if live_rule and setting.value_type == "boolean" else None,
    }
    choices = setting.effective_choices
    shown_boolean = (configrules.displayed_boolean(bool(setting.value), setting.gui, locked=disabled)
                     if setting.value_type == "boolean" else None)
    if escorts:
        field.update(kind="escorts", columns=escorts, rows=[
            {"index": row.index, "key": row.key, "enabled": row.value[0],
             "templates": [item if isinstance(item, str) else "" for item in (row.value[1:] + [None])[:2]]}
            for row in setting.rows
        ])
    elif callsigns is not None:
        rows = [{"index": index, "aircraft": aircraft, "name": row.key,
                 "codes": [cell.raw_value for cell in cells]}
                for index, (aircraft, row, cells) in enumerate(callsigns, 1)]
        rows.sort(key=lambda item: (item["aircraft"].casefold(), item["name"].casefold()))
        field.update(kind="callsigns", rows=rows, row_label=CALLSIGN_NAME,
                     aircraft_ids=sorted((group.key for group in setting.rows), key=str.casefold))
    elif numeric_cells or empty_stages:
        field.update(_nested_number_view(numeric_cells, setting.key))
    elif setting.table is not None:
        if setting.gui.editor == "bucket" and setting.string_list is not None:
            field.update(_bucket_field_view(setting, section_id, values, catalog))
        elif setting.gui.editor == "sideMultiplier":
            field.update(_tuple_field_view(setting, section_id, values))
        elif editor is None and any(isinstance(row.value, list) and not row.cells for row in setting.rows):
            # Unknown or incomplete positional layouts must not become editable Python list strings.
            field.update({"kind": "raw", "raw": setting.raw_value})
        elif editor in ("linkedTable", "linkedTableMulti"):
            linked_specs = _linked_scalar_specs(setting)
            shop = _editable_shop_table(setting)
            specs = [spec for spec in local_specs or () if spec.name not in linked_specs
                     and (not shop or spec.name == "self")]
            linked_columns = {}
            if specs and doc is not None:
                for name, spec in linked_specs.items():
                    source = doc.settings_by_key.get(name)
                    linked_columns[name] = (
                        _linked_scalar_rows(source),
                        source,
                    )
                    specs.append(spec)
            field.update(_table_field_view(setting, section_id, values, specs=specs,
                                           locked=disabled, linked_columns=linked_columns))
            field["linked_rows_only"] = shop
        else:
            field.update(_table_field_view(setting, section_id, values, locked=disabled,
                                           checkbox_modes=checkbox_modes, omit_rows=omit_rows))
    elif setting.raw_fallback:
        field.update({"kind": "raw", "raw": setting.raw_value})
    elif choices:
        field.update({
            "kind": "select",
            "options": [{"display": choice.display, "literal": choice.literal,
                         "selected": _choice_selected(choice, setting, shown_boolean)} for choice in choices],
        })
    elif setting.value_type == "boolean":
        field.update({"kind": "check", "checked": shown_boolean})
    elif setting.value_type == "number":
        field.update({
            "kind": "number",
            "value": f"{setting.value:.2f}" if isinstance(setting.value, float)
                     and round(setting.value, 2) == setting.value else _format_value(setting),
            "min": setting.gui.min,
            "max": setting.gui.max,
            "step": setting.gui.step or ("0.01" if isinstance(setting.value, float) else "any"),
        })
    elif setting.value_type == "string":
        value = _text(setting.value)
        big = "\n" in value or len(value) > 110
        field.update({"kind": "textarea" if big else "text", "value": value,
                      "rows": max(3, min(12, value.count("\n") + 2))})
    else:
        field.update({"kind": "raw", "raw": setting.raw_value})
    return field


def _literal_matches(literal: str, setting) -> bool:
    current = _format_value(setting).strip()
    if current == str(literal).strip():
        return True
    try:
        return float(current) == float(str(literal).strip())
    except (TypeError, ValueError):
        return False


# CategoryOrder in the Manager's EmbeddedGuiMetadata.json, normalized like a server override.
_DEFAULT_CATEGORY_ORDER = (
    "mission options", "ground units", "ai flights", "difficulty", "difficulty advanced",
    "message of the day", "callsigns", "escort", "logistics / warehouse", "shop / rewards",
    "ctld", "csar", "flight time", "tankers", "ewrs", "aien", "aircraft / weapons",
    "f10 map", "pvp settings", "frequencies", "testing", "admin commands",
)


def _display_metadata(raw: bytes) -> dict:
    """Read display overrides once, keeping the Lua names as rule and layout keys."""
    if not isinstance(raw, (bytes, bytearray)) or len(raw) > 1024 * 1024:
        return {}
    metadata = json.loads(raw)
    if not isinstance(metadata, dict):
        return {}
    order = metadata.get("CategoryOrder")
    names = tuple(name.strip().casefold() for name in order
                  if isinstance(name, str) and name.strip()) if isinstance(order, list) else _DEFAULT_CATEGORY_ORDER
    entries = metadata.get("Entries")
    labels = {}
    if isinstance(entries, dict):
        for key, entry in entries.items():
            label = entry.get("Label") if isinstance(entry, dict) else None
            if isinstance(label, str) and label.strip():
                labels[key] = label.strip()
    hidden = metadata.get("HiddenCategories")
    categories = metadata.get("CategoryLabels")
    return dict(category_order=names, label_overrides=labels,
                hidden_categories=frozenset(s.strip().casefold() for s in hidden if isinstance(s, str))
                if isinstance(hidden, list) else frozenset(),
                category_labels={k.strip().casefold(): v.strip() for k, v in categories.items()
                                 if isinstance(v, str) and v.strip()} if isinstance(categories, dict) else {})


async def _read_display_metadata(node, config_path: str) -> dict:
    path = config_path.removesuffix(".lua") + ".gui.json"
    try:
        return _display_metadata(await node.read_file(path))
    except (OSError, ValueError, RecursionError):
        return {}


def _ordered_sections(doc, category_order: tuple[str, ...]) -> list:
    sections = [section for section in doc.sections if section.keys]
    if not category_order:
        return sections
    ranks = {name: index for index, name in enumerate(dict.fromkeys(category_order))}
    return sorted(sections, key=lambda section: ranks.get(section.name.strip().casefold(), len(ranks)))


def _era_preview(doc, values):
    era = doc.settings_by_key.get("Era")
    choices = []
    rows = {}
    if era is not None and era.value_type == "string" and not _is_disabled(era, values):
        for option in era.effective_choices:
            if _choice_selected(option, era):
                continue
            changes = configrules.era_default_changes(doc, option.literal)
            if changes:
                choices.append(option.literal)
                for (key, row), enabled in changes.items():
                    rows.setdefault((key, str(row)), {})[option.literal] = enabled
    return choices, rows


def _section_headings(section, fields):
    """Match the desktop headings for consecutive settings between tables."""
    previous = None
    for index, field in enumerate(fields):
        if field["kind"] not in ("check", "select", "text", "textarea", "number", "tuple"):
            previous = None
            continue
        key = field["key"]
        if section == "Mission options":
            if key in ("Era", "PvP", "FootholdLocale"):
                heading = "General"
            elif key in ("StartNormal", "StartFromIncirlik", "RemoveSouthSyria"):
                heading = "Starting conditions"
            else:
                heading = "Mission rules"
        elif previous:
            continue
        elif section == "Ground Units":
            heading = "Air defense behavior" if index else "Ground groups and targets"
        elif section == "AI Flights":
            heading = "Flight behavior"
        elif section == "CSAR":
            heading = "Rescue settings"
        else:
            heading = "Additional settings" if index else "General settings"
        if heading != previous:
            field["heading"] = heading
        previous = heading


def _section_roles(section, fields, doc, label_overrides):
    """Use only the desktop roles and sides represented by this Config."""
    roles = {}
    tables = {field["key"]: field for field in fields
              if field["kind"] in ("nested_numbers", "checktable", "valuetable")}
    for role, keys in _SECTION_ROLES.get(section, {}).items():
        names = ("CAP", "Red CAS", "Blue CAS") if role == "Ignored aircraft" else ("Red", "Blue")
        choices = {key: name for key, name in zip(keys, names) if key in tables}
        if not choices:
            continue
        roles[role] = choices
        for key in choices:
            field = tables[key]
            field["role"] = role
            if key in _STAGE_KEYS:
                for group in doc.setting(key).rows:
                    if group.key in ("easy", "medium", "hard"):
                        field["groups"].setdefault(group.key, {})
                field["groups"] = dict(sorted(field["groups"].items(),
                                            key=lambda pair: {"easy": 0, "medium": 1, "hard": 2}.get(pair[0], 3)))
                linked = doc.setting(key).gui.linked_setting
                source = doc.setting(linked) if linked and linked in doc else None
                field["linked"] = linked or ""
                field["linked_label"] = guimetadata.setting_label(
                    linked, source.gui.label, override=label_overrides.get(linked)) if source else ""
                field["used"] = str(source.value).casefold() if source else ""
    if roles and section != "Ground Units":
        fields.sort(key=lambda field: "role" not in field)
    return roles


_LOCATION_RULES = "WarehouseWeaponsAllowedAtAirbases"
_LOCATION_CATALOG = "WarehouseWeaponLocationAirbases"


def _equipment_tabs(fields, doc, values, locations: bool, catalog: tuple[str, ...]) -> list[str]:
    tabs = ("Aircraft", "Inventory caps", "Restrictions", "Locations")
    weapons = set()
    for field in fields:
        key = field["key"]
        if key in ("StrictSmartWeaponsInventory", "WarehouseWeaponCaps"):
            field["equipment"] = "Inventory caps"
        elif key in ("restrictedWeapons", "restrictedWeaponsVietnam", "ForbiddWeaponsInAllEra"):
            field["equipment"] = "Restrictions"
        else:
            field["equipment"] = "Aircraft"
        if field["equipment"] != "Aircraft":
            weapons.update(field.get("suggestions", ()))
    # Offer published and sibling list IDs without adding them to the destination Config.
    buckets = [f for f in fields if f.get("weapon")]
    for bucket in buckets:
        existing = {item["value"] for item in bucket["active"] + bucket["candidates"]}
        bucket["candidates"].extend({"value": value, "suggested": True} for value in weapons - existing)
        bucket["candidates"].sort(key=lambda item: (item["value"].upper(), item["value"]))
        bucket["counts"]["commented"] = len(bucket["candidates"])
    if locations:
        lock = configdoc.GuiAttributes({"disabledWhen": "PvP:true"})
        fields.append({
            "key": _LOCATION_RULES, "kind": "locations", "equipment": "Locations",
            "label": "Allowed warehouses", "help": None, "hint": None, "disabled": False,
            "warehouses": doc.warehouse_catalog(),
            "rules": doc.setting(_LOCATION_RULES).value, "weapons": sorted(weapons or catalog),
            "rule": configrules.editor_rule(lock, values), "rule_hidden": False,
            "rule_locked": values.get("PvP", "").casefold() == "true",
        })
    return [tab for tab in tabs if any(field["equipment"] == tab for field in fields)]


def _build_sections(request: Request, doc, *, catalog: tuple[str, ...] = (),
                    release_tag: str = "", category_order: tuple[str, ...] = _DEFAULT_CATEGORY_ORDER,
                    hidden_categories=(), category_labels=None,
                    label_overrides: dict[str, str] | None = None) -> tuple[list[dict], int]:
    label_overrides = label_overrides or {}
    values = _values_map(doc)
    untick_prompts = configrules.untick_confirmation(doc, values)
    requirements = configrules.aircraft_rules(doc, values)
    checkbox_modes = _checkbox_mode_values(doc, values)
    known_keys = set(doc.settings_by_key)
    locations = (any(section.name == "Aircraft / Weapons" for section in doc.sections)
                 and all(key in doc and isinstance(doc.setting(key).value, dict)
                         for key in (_LOCATION_RULES, _LOCATION_CATALOG)))
    represented = _represented_linked_rows(doc, values, known_keys)
    era_choices, era_rows = _era_preview(doc, values)
    rendered: list[dict] = []
    total = 0
    pvp_values = checkbox_modes.get(values.get("Era", "").casefold() + "|true")
    for section in _ordered_sections(doc, category_order):
        category = section.name.strip().casefold()
        if category in hidden_categories:
            continue
        pvp_only = category == PVP_SECTION
        if pvp_only and pvp_values is None:
            continue
        section_values = pvp_values if pvp_only else values
        section_id = f"sec-{_slug(section.name)}"
        fields: list[dict] = []
        for key in section.keys:
            if key not in doc:
                continue
            setting = doc.setting(key)
            if locations and key in (_LOCATION_RULES, _LOCATION_CATALOG):
                continue
            if setting.gui.testing or key in _INTERNAL_SETTINGS:
                continue
            if setting.raw_fallback and re.fullmatch(
                    re.escape(key) + r"\s+or\s+\{\s*\}", setting.raw_value.strip()):
                continue
            omit_rows = represented.get(key, frozenset())
            if omit_rows and all(row.key in omit_rows for row in setting.table.rows):
                continue
            visible_now = _is_visible(setting, section_values)
            live_rule = configrules.editor_rule(setting.gui, section_values, setting_key=key)
            if not visible_now and not live_rule:
                continue
            if setting.flatten_as_entries and _hint_view(setting, known_keys) is None:
                for child in setting.children:
                    view = _field_view(request, child, section_values, section_id,
                                       known_keys=known_keys, catalog=catalog, live_rule=live_rule,
                                       label_override=label_overrides.get(child.key), parent_key=key)
                    if live_rule:
                        view["rule_hidden"] = not visible_now
                        view["rule_locked"] = _is_disabled(setting, section_values)
                    fields.append(view)
                    if view["kind"] not in ("hint",):
                        total += 1
                continue
            view = _field_view(request, setting, section_values, section_id,
                               known_keys=known_keys, catalog=catalog, doc=doc, checkbox_modes=checkbox_modes,
                               omit_rows=omit_rows, live_rule=live_rule, label_override=label_overrides.get(key))
            if view["kind"] == "hint" and not visible_now:
                continue
            if key in requirements and view["kind"] == "bucket":
                view["requirements"] = requirements[key]
            if key in untick_prompts and view["kind"] in ("check", "select", "text", "number"):
                view["untick_prompts"] = untick_prompts[key]
            if key == "Era" and view["kind"] == "select":
                view["era_bulk_choices"] = era_choices
            if view["kind"] in ("checktable", "fieldtable"):
                for row in view["rows"]:
                    identity = (key, row["key"])
                    defaults = era_rows.get(identity)
                    if defaults:
                        row["era_identity"] = identity
                        row["era_defaults"] = defaults
            fields.append(view)
            if view["kind"] not in ("hint",):
                total += 1
        if not fields:
            continue
        roles = _section_roles(section.name, fields, doc, label_overrides)
        equipment = []
        if section.name == "Aircraft / Weapons":
            equipment = _equipment_tabs(fields, doc, values, locations, catalog)
            total += int(locations)
        else:
            _section_headings(section.name, fields)
        rendered.append({
            "id": section_id,
            "name": (category_labels or {}).get(category, section.name),
            "category": section.name,
            "roles": roles,
            "equipment": equipment,
            "fields": fields,
            "settings": sum(1 for field in fields if field["kind"] != "hint"),
            "anchor": f"#{section_id}",
            "pvp_only": pvp_only,
            "pvp_hidden": pvp_only and values.get("PvP", "").casefold() != "true",
        })
    return rendered, total


def _server_context(server) -> dict[str, str]:
    dot, word = _status(server)
    return {
        "name": _server_name(server),
        "dot": dot,
        "word": word,
        "instance": _instance_name(server),
        "node": _node_name(server),
    }


async def _instance_choices(request, server, variant):
    # Reuse the picker's scoped Saves listing. No mission scans or Config reads.
    current = (_node_name(server), _instance_name(server))
    others = [s for s in _scoped_servers(request) if (_node_name(s), _instance_name(s)) != current]
    if not others:
        return []
    _, configs, _ = await _picker_tree(others)
    choices = [
        dict(**_server_context(candidate), variant=kind,
             url=_editor_url(request, candidate, missions.ConfigTarget(kind)))
        for candidate in sorted(others, key=lambda s: (_node_name(s), _instance_name(s), _server_name(s)))
        for kind in missions.CONFIG_FILES if kind in configs.get(_server_name(candidate), ())
    ]
    if choices:
        choices.insert(0, dict(**_server_context(server), variant=variant, url=""))
    return choices


async def editor_context(request: Request) -> dict[str, Any]:
    server, mission = await _load_post_target(request, request.query_params, allow_config=True)
    direct = isinstance(mission, missions.ConfigTarget)
    target = await missions.read_target(server, mission)
    display_path = _display_path(target.path)
    if not direct:
        release, version, map_name = _mission_display(mission)
        mission_facts = _sentence(MISSION_FACT, map=map_name, release=release, version=version)
    text = _editor_text()
    context = _chrome(
        request,
        crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
        title=TITLE, page_title=TITLE, lead=EDITOR_LEAD,
        text=text,
        mission=None if direct else {
            "name": mission.name,
            "ref": mission.relative_path or mission.name,
            "active": mission.active,
            "map": mission.map,
            "release": mission.release,
            "mission_version": mission.mission_version,
            "facts": mission_facts,
        },
        target=target,
        config_file=display_path,
        missing=not target.present,
        missing_sub_sentence=(_sentence(i18n._("Choose a source in Foothold manager to create this Config."))
                              if direct else _sentence(MISSING_SUB, mission=mission.name)),
        create_path=mount.url(CREATE_PATH, app=request.app),
        open_path=mount.url(OPEN_PATH, app=request.app),
    )
    await _editor_form_context(request, context, server, mission, target)
    if target.present:
        variant = mission.variant if direct else missions.config_variant(mission.config_entry, mission.map)
        context["instance_choices"] = await _instance_choices(request, server, variant)
    return context


async def _editor_form_context(request, context, server, mission, target, *, metadata=None):
    server_ctx = _server_context(server)
    param, value = _target_pair(mission)
    direct = param == CONFIG_PARAM
    manage = _picker_url(request, server) + f"&manage=1&config={value}" if direct else ""
    context.update(
        sections=[],
        settings_total=0,
        server=server_ctx,
        server_param=SERVER_PARAM,
        mission_param=param,
        server_value=server_ctx["name"],
        mission_value=value,
        picker_path=_picker_url(request, server),
        editor_path=mount.url(EDITOR_PATH, app=request.app),
        validate_path=mount.url(VALIDATE_PATH, app=request.app),
        save_path=mount.url(SAVE_PATH, app=request.app),
        restore_url=manage + "&task=restore" if direct else _editor_url(request, server, mission, path=RESTORE_PATH),
        updates_url=manage if direct else _updates_url(request, server, mission),
        presets_url=_editor_url(request, server, mission, path=PRESETS_PATH),
        import_url=_editor_url(request, server, missions.ConfigTarget(
            value if direct else missions.config_variant(mission.config_entry, mission.map)), path=IMPORT_PATH),
    )
    if target.present:
        doc = configdoc.parse(target.text)
        has_weapons = any(key in doc for key in _WEAPON_LISTS) or _LOCATION_RULES in doc
        catalog = ()
        if has_weapons:
            known = request.headers.get("x-foothold-weapon-catalog") if context.get("form_only") else None
            catalog, digest, search, mods = await weaponcatalog.editor_snapshot(known)
            if search is not None:
                context.update(weapon_digest=digest, weapon_search=search, weapon_mods=mods)
        if metadata is None:
            metadata = await _read_display_metadata(server.node, target.path)
        sections, total = _build_sections(request, doc, catalog=catalog, **metadata)
        additions = await missions.config_additions(server, target)
        context["has_additions"] = bool(additions)
        if additions:
            for section in sections:
                for field in section["fields"]:
                    if field.get("key") in additions:
                        field["new_items"] = additions[field["key"]]
        context["sections"] = sections
        context["settings_total"] = total
        context["section_count"] = len(sections)
        context["toolbar_sentence"] = _sentence(SECTION_COUNT, sections=len(sections),
                                                settings=total)
    else:
        context["section_count"] = 0
        context["toolbar_sentence"] = _sentence(SECTION_COUNT, sections=0, settings=0)


def _saved_editor_response(request, context):
    # The full set of aircraft and weapon controls can be several MB. Keep rendering
    # and compression off the bot's event loop, with no change to other web pages.
    fragment = i18n.render_fragment(request, EDITOR_TEMPLATE, **context)
    headers = {"Cache-Control": "no-store", "Vary": "Accept-Encoding"}
    response = JSONResponse({"ok": True, "form": fragment}, headers=headers)
    encodings = request.headers.get("accept-encoding", "").lower().split(",")
    if any(encoding.strip() == "gzip" for encoding in encodings):
        headers["Content-Encoding"] = "gzip"
        return Response(gzip.compress(response.body, compresslevel=1), media_type="application/json", headers=headers)
    return response


def _editor_text() -> dict[str, str]:
    return {
        "change_target": CHANGE_TARGET,
        "server": FIELD_SERVER,
        "mission": FIELD_MISSION,
        "config_file": FIELD_CONFIG,
        "config_rule": CONFIG_RULE,
        "active_now": ACTIVE_NOW,
        "sections_label": SECTIONS_LABEL,
        "validate": VALIDATE,
        "era_defaults_prompt": ERA_DEFAULTS_PROMPT,
        "era_defaults_apply": ERA_DEFAULTS_APPLY,
        "era_defaults_keep": ERA_DEFAULTS_KEEP,
        "linked_cell_unavailable": LINKED_CELL_UNAVAILABLE,
        "restore": RESTORE,
        "updates": UPDATES,
        "presets": PRESETS,
        "import": IMPORT,
        "restore_pending": RESTORE_PENDING,
        "save": SAVE,
        "modified": MODIFIED,
        "row_changed": ROW_CHANGED,
        "row_new": ROW_NEW,
        "unsaved": UNSAVED,
        "unsaved_changes": UNSAVED_CHANGES,
        "no_pending": NO_PENDING,
        "discard": DISCARD,
        "help_title": HELP_TITLE,
        "missing_line_tail": MISSING_LINE_TAIL,
        "missing_sub": MISSING_SUB,
        "create_button": CREATE_BUTTON,
        "on": ON_WORD,
        "off": OFF_WORD,
        "template": TABLE_TEMPLATE,
        "item": TABLE_ITEM,
        "enabled": TABLE_ENABLED,
        "name": TABLE_NAME,
        "add": TABLE_ADD,
        "search_templates": i18n._("Search by aircraft or template ID"),
        "add_template": i18n._("+ Add template"),
        "used": i18n._("used"),
        "players": STAGE_PLAYERS,
        "amount": STAGE_FLIGHTS,
        "remove_stage": i18n._("Remove the selected stage row?"),
        "stage_link": i18n._("Linked setting: {label}. Controls amount by active player count."),
        "stage_help": i18n._("Rows are read from top to bottom. The first row where active players is less "
                              "than or equal to Up to players controls the amount."),
        "remove": TABLE_REMOVE,
        "select_row": SELECT_ROW,
        "new_row": NEW_ROW,
        "new_row_key": NEW_ROW_KEY,
        "disabled_note": DISABLED_NOTE,
        "not_in_round": NOT_IN_ROUND,
        "not_available": NOT_AVAILABLE,
        "bucket_select_all": BUCKET_SELECT_ALL,
        "bucket_deactivate": BUCKET_DEACTIVATE,
        "bucket_activate": BUCKET_ACTIVATE,
        "bucket_filter": BUCKET_FILTER,
        "bucket_commented_word": BUCKET_COMMENTED_WORD,
        "bucket_add": BUCKET_ADD,
        "bucket_search": BUCKET_SEARCH,
        "bucket_items": BUCKET_ITEMS,
        "bucket_commented_count": BUCKET_COMMENTED_COUNT,
        "bucket_selected": BUCKET_SELECTED,
        "bucket_none_active": BUCKET_NONE_ACTIVE,
        "bucket_none_commented": BUCKET_NONE_COMMENTED,
        "bucket_helper": BUCKET_HELPER,
        "bucket_note_in_list": BUCKET_NOTE_IN_LIST,
        "bucket_note_commented": BUCKET_NOTE_COMMENTED,
        "bucket_note_no_catalog": BUCKET_NOTE_NO_CATALOG,
        "bucket_select": BUCKET_SELECT,
        "bucket_select_commented": BUCKET_SELECT_COMMENTED,
    }


# ── form editing ─────────────────────────────────────────────────────────

def _form_values(form, name: str) -> list[str]:
    try:
        values = form.getlist(name)
    except Exception:
        value = form.get(name)
        values = [value] if value is not None else []
    return [item for item in values if isinstance(item, str)]


def _form_value(form, name: str, default: str = "") -> str:
    values = _form_values(form, name)
    return values[-1] if values else default


def _form_bool(form, name: str, default: bool = False) -> bool:
    values = _form_values(form, name)
    if not values:
        return default
    return values[-1].strip().casefold() in ("1", "true", "on", "yes")


def _coerce_scalar(kind: str, raw: str):
    """Coerce posted text by the declared Lua type: strings stay text, numbers numbers, booleans booleans."""
    if kind == "boolean":
        return raw.strip().casefold() in ("1", "true", "on", "yes")
    if kind == "number":
        text = raw.strip()
        number = float(text)
        return int(number) if number.is_integer() and "." not in text and "e" not in text.lower() else number
    return raw.replace("\r\n", "\n") if kind == "string" else raw


def _check_bounds(gui, value) -> None:
    """Refuse a number outside the ``@gui min``/``max`` range declared for the field."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return
    low = gui.min
    high = gui.max
    if low is not None and value < low:
        raise ValueError(f"{value} is below the minimum {gui.get('min')}")
    if high is not None and value > high:
        raise ValueError(f"{value} is above the maximum {gui.get('max')}")


def _grid_bounds_gui(row, setting):
    """Bounds of a table row's cell: the row's own ``@gui min``/``max`` win, else the table's."""
    if "min" in row.gui or "max" in row.gui:
        return row.gui
    return setting.gui


def _added_row_bounds_gui(setting):
    """Bounds for a new row: its table's first row ``@gui min``/``max``, else the table's."""
    rows = setting.table.rows if setting.table is not None else []
    return _grid_bounds_gui(rows[0], setting) if rows else setting.gui


def _config_choices(doc, source, hidden_categories=(), *, rules=None):
    """Only offer values the destination accepts. Uploaded metadata never defines the rules."""
    values = rules if rules is not None else _values_map(doc)
    blocked = _represented_linked_rows(doc, values, blocked_only=True)

    def eligible(setting, row, value):
        category = setting.section.strip().casefold()
        if (category in hidden_categories or (category == PVP_SECTION and values.get("PvP") != "true")
                or not _is_visible(setting, values) or _is_disabled(setting, values)
                or (row is not None and (row.gui.testing or not _row_allowed(row, values)
                                         or row.key in blocked.get(setting.key, ())))):
            return False
        choices = setting.effective_choices if row is None else ()
        if choices:
            if not any(configdoc._value_from_valid_literal(choice.literal, setting.value_type) == value
                       for choice in choices):
                return False
        try:
            _check_bounds(_grid_bounds_gui(row, setting) if row else setting.gui, value)
        except ValueError:
            return False
        return True

    return doc.default_values(source, eligible=eligible)


def _restore_selection(doc, source, selected, hidden, *, skipped=None):
    # File imports may change a controller and its dependents together. Recheck
    # the remaining choices after removing a locked controller. Only shrink the
    # original selection, never enable a previously unavailable value.
    while selected:
        text = doc.restore_default_values(selected, validate=False)
        final = _values_map(configdoc.parse(text))
        allowed = set(_config_choices(doc, source, hidden, rules=final))
        blocked = [item for item in selected if item not in allowed]
        if not blocked:
            return text
        if skipped is None:
            raise ValueError(f"{blocked[0].label} would be hidden or locked. Leave it unchecked or apply the controlling setting first.")
        skipped.extend(item.label for item in blocked)
        selected = [item for item in selected if item in allowed]
    return doc.text


def _apply_linked_scalars(original, working, posted, values):
    """Apply shared cells after direct edits so an unchanged alias can't overwrite an edit."""
    changes = {}
    for (owner_key, spec), edits in posted.items():
        owner = working.setting(owner_key)
        source = working.settings_by_key.get(spec.name)
        if source is None or _is_disabled(source, values) or not _is_visible(owner, values) or _is_disabled(owner, values):
            continue
        targets = _linked_scalar_rows(source, values)
        baseline_targets = _linked_scalar_rows(original.setting(spec.name))
        for row in owner.table.rows:
            raw = edits.get(row.key)
            if not raw or not _row_allowed(row, values):
                continue
            key = _linked_scalar_key(row, spec.name)
            target = targets.get(key)
            baseline = baseline_targets.get(key)
            if target is None or baseline is None or _row_disabled(target, values):
                continue
            value = _coerce_scalar(spec.type, raw)
            if value == baseline.value:
                continue
            _check_bounds(_grid_bounds_gui(target, source), value)
            identity = (source.key, target.key)
            if target.value not in (baseline.value, value) or changes.get(identity, value) != value:
                raise ValueError(f"{row.key} shares its {spec.label} entry with another edited value")
            if value != target.value:
                changes[identity] = value
    return working.set_table_row_values(changes) if changes else working.text


def _form_setting_order(settings, posted_names):
    """Apply posted scalar rule sources before the fields or rows they govern."""
    sources = {setting.key: setting for setting in settings
               if setting.value_type in ("boolean", "string", "number", "nil")
               and f"f.{setting.key}" in posted_names}
    seen = set()
    ordered = []

    def visit(setting):
        identity = id(setting)
        if identity in seen:
            return
        seen.add(identity)
        rules = setting.gui.visible_when + setting.gui.disabled_when
        if setting.table is not None:
            rules += [rule for row in setting.table.rows
                      for rule in row.gui.visible_when + row.gui.disabled_when]
        for rule in rules:
            for name in rule.alternatives:
                if name in sources:
                    visit(sources[name])
        ordered.append(setting)

    for setting in settings:
        visit(setting)
    return ordered


def _apply_escorts(original, doc, form, values):
    # Eligibility depends on the final CAP checkboxes and aircraft lists, including Era defaults.
    key = "EscortTypeByPlayerType"
    setting = doc.setting(key)
    if _is_disabled(setting, values) or not _is_visible(setting, values):
        return doc.text
    columns = configrules.escort_columns(doc, values)
    if not columns:
        return doc.text
    era_changed = "Era" in original and values.get("Era") != _format_value(original.setting("Era"))
    removals = set(_form_values(form, f"rm.{key}"))
    changes = {}
    remove = []
    new_key = _form_value(form, "escort.new.key").strip()
    rows = [(str(row.index), row.key, row.value) for row in setting.rows]
    if new_key:
        rows.append(("new", new_key, [False, None, None]))
    for index, aircraft, stored in rows:
        allowed = [col for col in columns if col["visible"] and
                   (col["active"] is None or aircraft in col["active"])]
        if not allowed:
            if index == "new":
                raise ValueError("Choose an aircraft from the active lists.")
            continue
        if index in removals and index != "new":
            remove.append(aircraft)
            continue
        row = list(stored)
        row[0] = _form_bool(form, f"escort.{index}.1", row[0])
        for column in allowed:
            pos = column["index"] - 1
            old = stored[pos] if pos < len(stored) else None
            name = f"escort.{index}.{pos + 1}"
            chosen = _form_value(form, name, old if isinstance(old, str) else "")
            options = {item["id"] for item in column["options"] if item["checked"]}
            if chosen and chosen != old and chosen not in options:
                raise ValueError(f"{aircraft}: select an enabled {column['label']} template.")
            if chosen not in options:
                if not (era_changed or index == "new") or not column["default"]:
                    continue
                chosen = column["default"]
            while len(row) <= pos:
                row.append(None)
            row[pos] = chosen
        if index == "new":
            added = row
        elif row != stored:
            changes[aircraft] = row
    if changes:
        doc = configdoc.parse(doc.set_escort_rows(changes))
    for aircraft in remove:
        doc = configdoc.parse(doc.remove_row(key, aircraft))
    return doc.add_row(key, new_key, added) if new_key else doc.text


def _apply_form(doc, form, *, hidden_categories=()) -> tuple[str, list[str]]:
    text = doc.text
    errors: list[str] = []
    original = doc
    working = doc
    posted_names = set(form.keys())
    linked_edits = {}
    # Each successful edit produces a new parsed document. Share the rule inputs until then.
    original_values = _values_map(original)
    snapshot, rule_values = original, original_values

    def current_values():
        nonlocal snapshot, rule_values
        if snapshot is not working:
            snapshot, rule_values = working, _values_map(working)
        return rule_values

    current_key = ""
    try:
        # Each guard sees the posted values of its scalar rule sources.
        for setting in _form_setting_order(original.settings, posted_names):
            key = setting.key
            current_key = key
            field_name = f"f.{key}"
            dot_prefix = f"{field_name}."
            has_scalar = field_name in posted_names
            has_flat = (setting.table is not None and setting.flatten_as_entries
                        and any(name.startswith(dot_prefix) for name in posted_names))
            has_tuple = (setting.table is not None
                         and setting.gui.editor == "sideMultiplier"
                         and any(name.startswith(dot_prefix) for name in posted_names))
            tv_prefix = f"tv.{key}."
            has_tv = any(name.startswith(tv_prefix) for name in posted_names)
            has_nested = (key in _STAGE_KEYS or key == "CallsignOverrides") and any(
                name.startswith(f"nested.{key}.") for name in posted_names)
            sl_prefix = f"sl.{key}."
            has_sl = (setting.gui.editor == "bucket" and setting.string_list is not None
                      and any(name.startswith(sl_prefix) for name in posted_names))
            prefixes = (f"t.{key}.", f"tf.{key}.", f"add.{key}.")
            has_table = (f"rm.{key}" in posted_names
                         or any(name.startswith(prefixes) for name in posted_names)
                         or has_tv)
            if not (has_scalar or has_flat or has_tuple or has_sl or has_table or has_nested):
                continue
            current = working.setting(key)
            values_now = current_values()
            category = (current.section or "").strip().casefold()
            if category in hidden_categories or (category == PVP_SECTION and values_now.get("PvP") != "true"):
                continue
            if current.gui.testing or key in _INTERNAL_SETTINGS or key in (
                    "EscortTypeByPlayerType", _LOCATION_RULES, _LOCATION_CATALOG):
                continue
            if not _is_visible(current, values_now) or _is_disabled(current, values_now):
                continue

            if has_nested:
                text = _apply_nested_numbers(working, current, form)
                if text != working.text:
                    working = configdoc.parse(text)
                continue

            # scalar values (dotted keys included)
            if (setting.table is None and has_scalar
                    and setting.value_type in ("boolean", "string", "number", "nil")):
                values = _form_values(form, field_name)
                choices = setting.effective_choices
                if choices:
                    if values:
                        raw = values[-1]
                        literals = [choice.literal for choice in choices]
                        if raw not in literals:
                            raise ValueError(f"{raw!r} is not a valid choice for {key}")
                        match = next(c for c in choices if c.literal == raw)
                        if not _choice_selected(match, current):
                            text = working.pick_valid_value(key, raw)
                            working = configdoc.parse(text)
                elif setting.value_type == "boolean":
                    posted = (values[-1].strip().casefold() in ("1", "true", "on", "yes")
                              if values else bool(current.value))
                    if posted != bool(current.value):
                        text = working.set_scalar(key, posted)
                        working = configdoc.parse(text)
                elif values:
                    value = _coerce_scalar(setting.value_type, values[-1])
                    if _value_text(value) != _format_value(current):
                        _check_bounds(current.gui, value)
                        text = working.set_scalar(key, value)
                        working = configdoc.parse(text)

            # flattened record table: `f.<Parent>.<child>`
            if has_flat:
                count = len(current.table.rows) if current.table is not None else 0
                for index in range(1, count + 1):
                    table_now = working.setting(key).table
                    if table_now is None or index > len(table_now.rows):
                        break
                    row = table_now.rows[index - 1]
                    child_name = f"{dot_prefix}{row.key}"
                    if child_name not in posted_names:
                        continue
                    child = working.setting(key).child(row.key)
                    child_values = current_values()
                    if not _is_visible(child, child_values) or _is_disabled(child, child_values):
                        continue
                    values = _form_values(form, child_name)
                    if child.value_type == "boolean":
                        posted = (values[-1].strip().casefold() in ("1", "true", "on", "yes")
                                  if values else bool(child.value))
                        if posted != bool(child.value):
                            text = working.set_table_row_value(key, row.key, posted)
                            working = configdoc.parse(text)
                    elif values:
                        value = _coerce_scalar(child.value_type, values[-1])
                        if _value_text(value) != _value_text(child.value):
                            _check_bounds(child.gui, value)
                            text = working.set_table_row_value(key, row.key, value)
                            working = configdoc.parse(text)
                continue

            # sideMultiplier tuple: `f.<key>.<rowindex>`
            if has_tuple:
                count = len(current.table.rows) if current.table is not None else 0
                for index in range(1, count + 1):
                    name = f"{dot_prefix}{index}"
                    if name not in posted_names:
                        continue
                    table_now = working.setting(key).table
                    if table_now is None or index > len(table_now.rows):
                        break
                    row = table_now.rows[index - 1]
                    if not _row_allowed(row, current_values()):
                        continue
                    value = _coerce_scalar(row.value_type, _form_value(form, name))
                    if _value_text(value) != _value_text(row.value):
                        _check_bounds(_grid_bounds_gui(row, working.setting(key)), value)
                        text = working.set_table_row_value(key, row.key, value)
                        working = configdoc.parse(text)
                continue

            # bucket string-list ops: `sl.<key>.add|deactivate|activate|remove`
            if has_sl:
                for value in _form_values(form, f"{sl_prefix}add"):
                    value = value.strip()
                    if not value:
                        continue
                    string_list = working.setting(key).string_list
                    if string_list is None:
                        break
                    if string_list.find(value, active=True) is not None:
                        continue
                    if string_list.find(value, active=False) is not None:
                        text = working.set_string_list_item_active(key, value, True)
                    else:
                        text = working.add_string_list_item(key, value, active=True)
                    working = configdoc.parse(text)
                for value in _form_values(form, f"{sl_prefix}deactivate"):
                    string_list = working.setting(key).string_list
                    if string_list is None:
                        break
                    while string_list.find(value, active=True) is not None:
                        text = working.set_string_list_item_active(key, value, False)
                        working = configdoc.parse(text)
                        string_list = working.setting(key).string_list
                for value in _form_values(form, f"{sl_prefix}activate"):
                    string_list = working.setting(key).string_list
                    if string_list is None:
                        break
                    if string_list.find(value, active=False) is not None:
                        text = working.set_string_list_item_active(key, value, True)
                        working = configdoc.parse(text)
                for value in _form_values(form, f"{sl_prefix}remove"):
                    string_list = working.setting(key).string_list
                    if string_list is None:
                        break
                    while (string_list.find(value, active=True) is not None
                           or string_list.find(value, active=False) is not None):
                        text = working.remove_string_list_item(key, value)
                        working = configdoc.parse(text)
                        string_list = working.setting(key).string_list
                continue

            if setting.table is not None and has_table:
                current = working.setting(key)
                if current.table is None:
                    continue
                # Linked cells are posted through the owner grid. Only unrepresented
                # rows may be edited directly in a separate source table.
                represented = ()
                if key in _LINKED_TABLES:
                    represented = _represented_linked_rows(working, values_now).get(key, ())
                    if represented and all(row.key in represented for row in current.table.rows):
                        continue
                field_values_doc = working
                linked_specs = _linked_scalar_specs(setting)
                shop = _editable_shop_table(setting)
                # value-table cell edits first (`tv.`), before add/remove
                if has_tv and not shop:
                    rows_snapshot = list(current.table.rows)
                    columns = _table_columns(setting, rows_snapshot)
                    multi = len(columns) > 1 or columns[0]["name"] != "value"
                    for row_info in rows_snapshot:
                        table_now = working.setting(key).table
                        if table_now is None or row_info.index > len(table_now.rows):
                            continue
                        row = table_now.rows[row_info.index - 1]
                        if row.key in represented or not _row_allowed(row, current_values()):
                            continue
                        if not multi:
                            name = f"tv.{key}.{row_info.index}"
                            if name not in posted_names:
                                continue
                            value = _coerce_scalar(row.value_type, _form_value(form, name))
                            if _value_text(value) != _value_text(row.value):
                                _check_bounds(_grid_bounds_gui(row, working.setting(key)), value)
                                text = working.set_table_row_value(key, row.key, value)
                                working = configdoc.parse(text)
                        else:
                            for column in columns:
                                if column["name"] in linked_specs:
                                    continue
                                name = f"tv.{key}.{row_info.index}.{column['name']}"
                                if name not in posted_names:
                                    continue
                                table_now = working.setting(key).table
                                if table_now is None:
                                    break
                                row = table_now.rows[row_info.index - 1]
                                existing, cell_type = _row_cell(row, column["name"])
                                value = _coerce_scalar(cell_type, _form_value(form, name))
                                if _value_text(value) != _value_text(existing):
                                    _check_bounds(_grid_bounds_gui(row, working.setting(key)), value)
                                    text = working.edit_field_table_cell(
                                        key, row.key, column["name"], value)
                                    working = configdoc.parse(text)
                check_table = setting.gui.editor == "checkboxTable" or (
                    current.table.rows and all(row.value_type == "boolean" for row in current.table.rows)
                    and not setting.gui.fields)
                if check_table and not shop:
                    for row_info in list(current.table.rows):
                        values = _form_values(form, f"t.{key}.{row_info.index}")
                        if not values:
                            continue
                        table_now = working.setting(key).table
                        if table_now is None or row_info.index > len(table_now.rows):
                            continue
                        row = table_now.rows[row_info.index - 1]
                        if not _row_allowed(row, current_values()):
                            continue
                        posted = values[-1].strip().casefold() in ("1", "true", "on", "yes")
                        if posted != bool(row.value):
                            text = working.toggle_table_row(key, row.key)
                            working = configdoc.parse(text)
                specs = setting.gui.fields
                if specs:
                    for row_info in list(current.table.rows):
                        for spec in specs:
                            values = _form_values(form, f"tf.{key}.{row_info.index}.{spec.name}")
                            if not values:
                                continue
                            table_now = working.setting(key).table
                            if table_now is None or row_info.index > len(table_now.rows):
                                continue
                            row = table_now.rows[row_info.index - 1]
                            if field_values_doc is not working:
                                values_now = current_values()
                                field_values_doc = working
                            if not _row_allowed(row, values_now):
                                continue
                            raw = values[-1]
                            if spec.name in linked_specs:
                                linked_edits.setdefault((key, spec), {})[row.key] = raw.strip()
                                continue
                            if shop:
                                if spec.name != "self":
                                    continue
                                value = _coerce_scalar(spec.type, raw)
                                if value != row.value:
                                    text = working.set_table_row_value(key, row.key, value)
                                    working = configdoc.parse(text)
                                continue
                            existing, cell_type = _row_cell(row, spec.name)
                            value = _coerce_scalar(spec.type or cell_type, raw)
                            if _value_text(value) == _value_text(existing):
                                continue
                            _check_bounds(_grid_bounds_gui(row, working.setting(key)), value)
                            text = working.edit_field_table_cell(key, row.key, spec.name, value)
                            working = configdoc.parse(text)
                if shop:
                    continue
                removals = []
                for raw_index in _form_values(form, f"rm.{key}"):
                    try:
                        removals.append(int(raw_index))
                    except (TypeError, ValueError):
                        continue
                for index in sorted(set(removals), reverse=True):
                    table_now = working.setting(key).table
                    if table_now is None or not (1 <= index <= len(table_now.rows)):
                        continue
                    row = table_now.rows[index - 1]
                    if row.key in represented or not _row_allowed(row, current_values()):
                        continue
                    text = working.remove_row(key, row.key)
                    working = configdoc.parse(text)
                if key in _IGNORED_AIRCRAFT and f"add.{key}.aircraft" in posted_names:
                    aircraft = _form_values(form, f"add.{key}.aircraft")
                    checked = set(_form_values(form, f"add.{key}.checked"))
                    target = working.setting(key)
                    known = {str(row.key).casefold() for row in target.rows}
                    # Reuse the row writer on just this assignment. Validate the full Config once.
                    start = working.line_offsets[target.line]
                    block = working.text[start:target.value_end]
                    for name in aircraft:
                        if not name.strip() or name.strip() != name or name.casefold() in known:
                            raise ValueError(f"Invalid or duplicate aircraft ID: {name}")
                        known.add(name.casefold())
                        block = configdoc.parse(block).add_row(key, name, name in checked, validate=False)
                    text = working._finish(working._replace_span(start, target.value_end, block), True)
                    working = configdoc.parse(text)
                    continue
                added = _form_value(form, f"add.{key}.key").strip()
                added_values = [value for value in _form_values(form, f"add.{key}.value") if value != ""]
                added_fields = {}
                if specs:
                    for spec in specs:
                        if spec.name in linked_specs:
                            continue
                        values = _form_values(form, f"add.{key}.{spec.name}")
                        if (spec.type or "").lower() == "boolean":
                            if values and values[-1].strip().casefold() in ("1", "true", "on", "yes"):
                                added_fields[spec.name] = True
                        elif values and values[-1] != "":
                            added_fields[spec.name] = _coerce_scalar(spec.type, values[-1])
                elif not added_values:
                    columns = _table_columns(setting, current.table.rows)
                    if len(columns) > 1 or columns[0]["name"] != "value":
                        for column in columns:
                            values = _form_values(form, f"add.{key}.{column['name']}")
                            if values and values[-1] != "":
                                existing, cell_type = (
                                    _row_cell(current.table.rows[0], column["name"])
                                    if current.table.rows else (None, "string"))
                                added_fields[column["name"]] = _coerce_scalar(
                                    cell_type, values[-1])
                added_enabled = _form_bool(form, f"add.{key}.enabled")
                has_add = bool(added) or bool(added_values) or bool(added_fields) or added_enabled
                if has_add:
                    current = working.setting(key)
                    is_array = current.table.kind == "array"
                    row_key = None if is_array else (added or None)
                    if not is_array and not row_key:
                        raise ValueError(f"a new row of {key} needs a key")
                    if current.rows and isinstance(current.rows[0].value, list):
                        members = current.rows[0].cells
                        if not members or set(added_fields) != members.keys():
                            raise ValueError(f"a new row of {key} needs all {len(members)} values")
                        value = [added_fields[name] for name in members]
                    elif specs:
                        value = dict(added_fields)
                    elif added_fields:
                        value = dict(added_fields)
                    elif added_values:
                        scalar = added_values[-1]
                        if current.table.rows:
                            row_type = current.table.rows[0].value_type
                            value = _coerce_scalar(row_type, scalar)
                        else:
                            value = _coerce_scalar("string", scalar)
                    else:
                        value = bool(added_enabled)
                    bounds = _added_row_bounds_gui(current)
                    for item in (value if isinstance(value, list) else
                                 value.values() if isinstance(value, dict) else (value,)):
                        _check_bounds(bounds, item)
                    text = working.add_row(key, row_key, value)
                    working = configdoc.parse(text)
        if linked_edits:
            current_key = "Linked settings"
            linked_text = _apply_linked_scalars(original, working, linked_edits, current_values())
            if linked_text != text:
                text = linked_text
                working = configdoc.parse(text)
        changes = {}
        if (_form_value(form, "era_defaults") == "apply" and "Era" in working
                and working.setting("Era").value_type == "string"
                and working.setting("Era").value != original.setting("Era").value):
            changes = configrules.era_default_changes(working, working.setting("Era").value, original=original)
            overrides = set(_form_values(form, "era_override"))
            if overrides:
                changes = {identity: value for identity, value in changes.items()
                           if json.dumps((identity[0], str(identity[1])), ensure_ascii=False,
                                         separators=(",", ":")) not in overrides}
        if working is not original and any(setting.gui.get("untickRowsWhen") for setting in original.settings):
            changes.update(configrules.untick_changes(working, original_values, current_values(),
                                                      set(_form_values(form, "untick_table")), changes))
        if changes:
            current_key = "Config rules"
            text = working.set_table_row_values(changes)
            working = configdoc.parse(text)
        if ("location" in posted_names and "aircraft / weapons" not in hidden_categories
                and current_values().get("PvP", "").casefold() != "true"):
            current_key = _LOCATION_RULES
            locations = {}
            for entry in _form_values(form, "location"):
                row = json.loads(entry)
                if not (isinstance(row, list) and len(row) == 3 and isinstance(row[0], str)
                        and isinstance(row[1], str) and isinstance(row[2], list)
                        and all(isinstance(name, str) for name in row[2])):
                    raise ValueError("Invalid warehouse rule.")
                mission, weapon, names = row
                weapons = locations.setdefault(mission, {})
                if weapon in weapons:
                    raise ValueError("Duplicate warehouse rule.")
                weapons[weapon] = names
            text = working.edit_weapon_locations(locations)
            working = configdoc.parse(text)
        if working is not original and any(s.gui.required_sets for s in working.settings):
            values = current_values()
            for key, rules in configrules.aircraft_rules(working, values).items():
                current_key = key
                target = working.setting(key)
                if not _is_visible(target, values) or _is_disabled(target, values):
                    continue
                required = configrules.required_aircraft(rules)
                removed = set(_form_values(form, f"sl.{key}.remove") + _form_values(form, f"sl.{key}.deactivate"))
                if required & removed:
                    raise ValueError("Required aircraft: " + ", ".join(sorted(required & removed)))
                for item in sorted(required - {row.value for row in target.string_list.active}):
                    if target.string_list.find(item, active=False):
                        text = working.set_string_list_item_active(key, item, True)
                    else:
                        text = working.add_string_list_item(key, item, active=True)
                    working = configdoc.parse(text)
        if "EscortTypeByPlayerType" in working and "escort" not in hidden_categories:
            current_key = "EscortTypeByPlayerType"
            text = _apply_escorts(original, working, form, current_values())
    except Exception as ex:
        errors.append(f"{current_key}: {ex}" if current_key else str(ex))
    return text, errors


def _apply_posted_form(text: str, form, *, hidden_categories=()) -> tuple[str, list[str]]:
    """Parse the edited Config and apply one posted form; runs in a worker thread."""
    return _apply_form(configdoc.parse(text), form, hidden_categories=hidden_categories)


def _config_selection(request, form):
    variant = _form_value(form, CONFIG_PARAM)
    if not variant:
        return None
    if variant not in missions.CONFIG_FILES or _form_value(form, MISSION_PARAM):
        raise _not_found(request)
    return missions.ConfigTarget(variant)


async def _load_post_target(request: Request, form, *, allow_config=False):
    server = _find_server(request, _form_value(form, SERVER_PARAM))
    config = _config_selection(request, form)
    if config:
        if not allow_config:
            raise _not_found(request)
        return server, config
    return server, await _resolve_mission(request, server, _form_value(form, MISSION_PARAM))


def _target_pair(target):
    if isinstance(target, missions.ConfigTarget):
        return CONFIG_PARAM, target.variant
    return MISSION_PARAM, target.relative_path or target.name


def _picker_url(request, server):
    return mount.url(PICKER_PATH, app=request.app) + f"?{SERVER_PARAM}={_query_quote(_server_name(server))}"


def _notice(request: Request, message: str, *, ok: bool) -> None:
    try:
        store_notice(request, message, ok=ok)
    except Exception:
        pass


def _editor_url(request: Request, server, mission, *, path: str = EDITOR_PATH) -> str:
    url = mount.url(path, app=request.app)
    param, value = _target_pair(mission)
    params = f"?{SERVER_PARAM}={_query_quote(_server_name(server))}&{param}={_query_quote(value)}"
    return url + params


def _redirect_editor(request: Request, server, mission) -> RedirectResponse:
    url = _editor_url(request, server, mission)
    if token := request.query_params.get("load_id"):
        url += "&load_id=" + _query_quote(token)
    return RedirectResponse(url, status_code=303)


def _updates_url(request: Request, server, mission: missions.MissionInfo | None = None) -> str:
    if mission is not None:
        return _editor_url(request, server, mission, path=UPDATES_PATH)
    return mount.url(UPDATES_PATH, app=request.app) + f"?{SERVER_PARAM}={_query_quote(_server_name(server))}"


async def _update_selection(request: Request, form) -> tuple[Any, missions.MissionInfo | None]:
    server = _find_server(request, _form_value(form, SERVER_PARAM))
    ref = _form_value(form, MISSION_PARAM).strip()
    return server, await _resolve_mission(request, server, ref) if ref else None


def _mission_assets(release, config):
    if not release:
        return ()
    if not config:
        return release.mission_assets
    return tuple(asset for asset in release.mission_assets
                 if asset.name.casefold().startswith("wwii_normandy_foothold_") == (config.variant == "WW2"))


async def _installed_sources(request, server, config):
    items, error = await _read_mission_list(server)
    return [{"ref": item.relative_path or item.name, "url": _editor_url(request, server, item)}
            for item in items if missions.config_variant(item.config_entry, item.map) == config.variant], error


async def _review_package(server, release, name, config):
    asset = next((item for item in _mission_assets(release, config) if item.name == name), None)
    if asset is None:
        raise ValueError("Choose a matching mission ZIP from the published release.")
    plan = await missions.review_download(server, asset, release.tag)
    if config:
        if missions.config_variant(plan.entry) != config.variant:
            raise ValueError("This mission contains a different Config type.")
        if plan.current.present:
            raise ValueError(ALREADY_PRESENT)
    return asset, plan


async def _update_envelope(release: releases.Release) -> tuple[filesupdate.Envelope, releases.ReleaseAsset] | None:
    manifest = release.assets.get("foothold-files.json")
    package = release.assets.get(f"Foothold-files-{release.tag}.zip")
    if manifest is None or package is None:
        return None
    data = await releases.download(manifest, max_bytes=filesupdate.MAX_ENVELOPE_BYTES)
    envelope = filesupdate.parse_envelope(data, release.tag)
    if (envelope.payload.name, envelope.payload.length, envelope.payload.digest) != (
            package.name, package.size, package.digest):
        raise ValueError("The files-only manifest and release payload metadata disagree.")
    return envelope, package


def _mission_action(request, key):
    """Offer the same registered and permitted action as the server's Missions tab."""
    for action in getattr(actions_page, "MISSION_ACTIONS", ()):
        if action.key == key and _allowed(request, action.capability) and actions_page.action_available(action.qualname):
            return action
    return None


def _rotation_action(request):
    return _mission_action(request, "mission_add")


def _load_options(form):
    if _form_value(form, "add_rotation") != "1":
        return False, False
    return _form_value(form, "autostart") == "1", _form_value(form, "load") == "1"


def _scheduler():
    from core.services.registry import ServiceRegistry

    bot = getattr(ServiceRegistry.get("BotService"), "bot", None)
    return bot.get_cog("Scheduler") if bot else None


def _load_review(request, server):
    available = actions_page.mission_load_allowed(request, server)
    populated = available and server.is_populated()
    return dict(available=available, populated=populated,
                pending=available and bool(server.restart_pending or server.on_empty),
                later=populated and _mission_action(request, "mission_activate") and _scheduler() is not None,
                extensions=actions_page.MODIFY_MISSION_OPTION)


class _LoadPreferences(NamedTuple):
    choice: str = ""
    extensions: bool = True
    replace_pending: bool = False


CONFIRM_LOAD = i18n._("Confirm the selected immediate loads before continuing.")
PENDING_LOAD = i18n._("Load skipped. Another server action is pending.")


def _load_preferences(form, prefix=""):
    option = actions_page.MODIFY_MISSION_OPTION
    choice = _form_value(form, prefix + "load_choice")
    if choice not in ("", "yes", "later"):
        raise ValueError(CONFIRM_LOAD)
    extensions = actions_page.option_value(option, {option.field: _form_value(form, prefix + option.field)})
    return _LoadPreferences(choice, extensions, _form_value(form, prefix + "replace_pending") == "1")


async def _resolve_rotation(request, form, server):
    rotate = _rotation_action(request)
    if not rotate:
        raise HTTPException(status_code=403, detail="Add to rotation is unavailable.")
    resolved = await actions_page._resolve_mission_write(request, form, rotate)
    if isinstance(resolved, RedirectResponse):
        return resolved
    ctx, canonical, _ = resolved
    if canonical != _server_name(server):
        raise _not_found(request)
    autostart, load = _load_options(form)
    if not load:
        return rotate, ctx, canonical, (autostart, None)
    action = _mission_action(request, "mission_load")
    if not action:
        raise HTTPException(status_code=403, detail="Mission load is unavailable.")
    return rotate, ctx, canonical, (autostart, _load_preferences(form))


async def _load_installed(request, ctx, canonical, name, added, options):
    """Recheck the live server after all copies, Config writes and rotation changes."""
    action = _mission_action(request, "mission_load")
    server = ctx.resolve_server(canonical)
    index = (added.data or {}).get("index")
    if not action or server is None or not index or actions_page.state_of(server.status) not in action.statuses:
        return i18n.translate(request, i18n._("The mission was not loaded. Check server status.")), False
    if (server.restart_pending or server.on_empty) and not options.replace_pending:
        return i18n.translate(request, PENDING_LOAD), False
    if options.choice == "later":
        activate = _mission_action(request, "mission_activate")
        scheduler = _scheduler()
        if not activate or not scheduler:
            return i18n.translate(request, i18n._("Load skipped. Loading when empty is unavailable.")), False
        # Like Discord's Later, also set the start mission in case the server restarts first.
        start = await actions_page.call_action(
            activate.qualname, ctx, audit_result=True, server_name=canonical, mission=index, expected_name=name)
        if not start.success:
            return start.message, False
        if (server.restart_pending or server.on_empty) and not options.replace_pending:
            return start.message + " " + i18n.translate(request, PENDING_LOAD), False
        if server.is_populated():
            # /mission load hands this one-based index to Scheduler.onServerEmpty.
            # handle_action would also mark a scheduled restart as pending.
            server.on_empty = {"method": "load", "mission_id": index,
                               "run_extensions": options.extensions, "use_orig": True}
            return _say_translate(request, i18n._("{name} will load when the server is empty or on the next restart."),
                                  name=name), True
        # If the last player left during installation, there is no future empty event to wait for.
    elif server.is_populated() and options.choice != "yes":
        return i18n.translate(request, i18n._("Load skipped. Players joined during the review.")), False
    # add_mission returns a one-based index. The Missions tab's load action uses zero-based
    # indices and checks the expected name again against the current rotation.
    pending = server.on_empty
    if pending:
        server.on_empty = {}
    result = await actions_page.call_action(
        action.qualname, ctx, audit_result=True, server_name=canonical, mission=index - 1,
        expected_name=name, modify_mission=options.extensions, use_orig=True)
    if not result.success and pending and not server.on_empty:
        server.on_empty = pending
    return result.message, result.success


async def _installation_notice(request, result, config, rotation, *, upload=False, copies=(), launch="", notify=True,
                               start_load=None):
    load_id = None
    installed = ", ".join(copies) or posixpath.basename(result.path.replace("\\", "/"))
    ok = config is None or config.ok
    if config is None:
        message = _say_translate(request, UPDATES_WRITTEN, name=installed)
    elif config.ok:
        message = _say_translate(request, UPDATES_BOTH, name=installed,
                                 config=_display_path(config.path))
    else:
        error = IMPORT_STALE if config.status in ("stale", "already_present") else config.error or config.status
        message = _say_translate(request, UPDATES_PARTIAL, name=installed, error=error)
    if upload and ok:
        if config is None:
            message += " " + i18n.translate(request, "No Config changes.")
        elif config.created:
            message = _say_translate(request, "Installed {name} and created {config}.",
                                     name=installed, config=_display_path(config.path))
    if rotation:
        rotate, ctx, canonical, (autostart, load) = rotation
        # Never launch a mission against a Config that failed to update.
        if not ok and (load or autostart):
            message += " " + i18n.translate(request, "Load options skipped because the Config update failed.")
            autostart = load = False
        # Add the requested start mission last. A partial rotation must not trigger a load.
        for name in copies:
            if name == launch:
                continue
            added = await actions_page.call_action(
                rotate.qualname, ctx, audit_result=True, server_name=canonical, path=name,
                autostart=False, load=False)
            if not added.success:
                message += " " + _say_translate(request, "Could not add {name} to rotation. {error}",
                                                name=name, error=added.message)
                ok = False
        if not ok and (load or autostart):
            message += " " + i18n.translate(request, "Load options skipped because rotation was incomplete.")
            autostart = load = False
        added = await actions_page.call_action(
            rotate.qualname, ctx, audit_result=True, server_name=canonical, path=launch or installed,
            autostart=autostart and not (load and load.choice == "later"), load=False)
        if added.success and load:
            operation = _load_installed(request, ctx, canonical, launch or installed, added, load)
            message += " " + added.message
            if start_load and load.choice != "later":
                load_id = start_load(launch or installed, operation)
                # Let the existing live checks and action start before we redirect, without waiting for DCS.
                await asyncio.sleep(0)
            else:
                outcome, ok = await operation
                message += " " + outcome
        elif added.success and autostart:
            message += " " + added.message
        elif added.success and (not copies or ok):
            message += " " + i18n.translate(request, "Added to the rotation.")
        elif not added.success:
            ok = False
            message += " " + _say_translate(request, "Could not add to rotation. {error}",
                                            error=f"{launch} · {added.message}" if launch else added.message)
    if not notify:
        return message, ok
    _notice(request, message, ok=ok)
    return load_id


async def _upload_limit(request: Request):
    # Check the multipart envelope before the CSRF dependency parses the form.
    size = request.headers.get("content-length", "")
    if size.isdigit() and int(size) > actions_page.MISSIONS_UPLOAD_MAX_BYTES + actions_page._MULTIPART_ENVELOPE_BYTES:
        raise HTTPException(status_code=413, detail=actions_page._upload_cap_message())


async def _read_miz_upload(form):
    upload = form.get("file")
    if not getattr(upload, "filename", None):
        raise ValueError("Choose a Foothold .miz file.")
    try:
        limit = actions_page.MISSIONS_UPLOAD_MAX_BYTES
        if not upload.filename.lower().endswith(".miz"):
            raise ValueError("Choose a .miz file.")
        if (upload.size or 0) > limit:
            raise ValueError(actions_page._upload_cap_message())
        data = await actions_page._read_upload_capped(upload, limit)
        if data is None:
            raise ValueError(actions_page._upload_cap_message())
        return upload.filename, data
    finally:
        await upload.close()


async def _inspect_mission_file(server, form):
    name, data = await _read_miz_upload(form)
    return await missions.review_upload(server, name, data)


async def _weather_catalog(server):
    node = server.node
    try:
        clouds, _ = await presets_page._read_cloud_presets(node, node.name)
    except presets_page._NodeFileUnreadable:
        clouds = []
    try:
        halos, crystals, _ = await presets_page._read_halo_presets(node, node.name)
    except presets_page._NodeFileUnreadable:
        halos, crystals = [], []
    return missionweather.catalog(clouds, halos, crystals)


def _library_path(request):
    return settings_page.config_dir(request) / "foothold" / "mission-profiles.json"


async def _profile_outputs(request, server, form, choices):
    library = await asyncio.to_thread(missionprofiles.library, _library_path(request), choices)
    base = missions.download_filename(_form_value(form, "download_name"))
    selected = json.loads(_form_value(form, "profiles"))
    copies = missionprofiles.outputs(library, selected, base)
    for name in copies:
        missions.download_filename(name)
    if list(copies) != [entry.get("filename") for entry in selected]:
        raise ValueError(missionprofiles.STALE)
    return copies


async def _mission_profiles(request, form, server):
    task = _form_value(form, "task")
    kind = _form_value(form, "kind")
    if task == "warehouses":
        revision = _form_value(form, "review_revision")
        if not revision or request.session.get("foothold_download") != revision:
            raise ValueError(UPDATES_CONFIRM)
        _, plan = await _review_package(server, await releases.latest(), _form_value(form, "mission_asset"), None)
        if plan.revision != revision:
            raise ValueError(UPDATES_CONFIRM)
        try:
            return {"sources": await missionwarehouse.choices(server, plan)}
        except missionwarehouse.SOURCE_ERRORS as error:
            raise ValueError(i18n._("Could not check warehouses. Try again or use the downloaded warehouses.")) from error
    if task == "sources":
        items, error = await _read_mission_list(server)
        if error:
            raise ValueError(error)
        return {"sources": [item.relative_path or item.name for item in items]}
    choices = await _weather_catalog(server)
    path = _library_path(request)
    if task == "library":
        return {"catalog": choices, "library": await asyncio.to_thread(missionprofiles.library, path, choices)}
    if task == "check":
        copies = await _profile_outputs(request, server, form, choices)
        directory = await server.get_missions_dir()
        for name in copies:
            if await missions._saves_exists(server.node, directory, name):
                raise ValueError(f"{name} already exists. Change the mission name.")
        return {"files": list(copies)}
    if kind not in ("weather", "options"):
        raise ValueError("Choose a settings type.")
    if task in ("save", "remove"):
        saved = await asyncio.to_thread(
            missionprofiles.save, path, choices, kind, _form_value(form, "name").strip(),
            json.loads(_form_value(form, "value", "null")), _form_value(form, "original"),
            _form_value(form, "revision"), remove=task == "remove",
            imported=request.session.get("foothold_import_cloud"))
        return {"library": saved}
    if task != "import":
        raise ValueError("Choose a profile action.")
    ref = _form_value(form, "source")
    if ref:
        mission = await _resolve_mission(request, server, ref)
        data = await server.node.read_file(mission.path)
    else:
        _, data = await _read_miz_upload(form)
    if not isinstance(data, (bytes, bytearray)) or len(data) > filesupdate.MAX_MISSION_BYTES:
        raise ValueError("Could not read the mission within the size limit.")
    if kind == "weather":
        profile = await asyncio.to_thread(missionweather.from_miz, data, choices)
        request.session["foothold_import_cloud"] = missionweather.cloud_pair(profile)
        return {"value": profile}
    block = await asyncio.to_thread(missionoptions.inspect, data)
    values = missionoptions.snapshot(block)
    missionoptions._validated(values)
    return {"value": values}


def _upload_review(request, server, plan, info, *, filename=None, update=False, rotate=False,
                   conflict="", invalid=False, changes=None, unchanged=False, load_options=(False, False),
                   preferences=_LoadPreferences()):
    release, version, map_name = _mission_display(info)
    variant = missions.config_variant(plan.entry)
    context = _chrome(
        request, crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
        page_title=TITLE, selected_server=_server_name(server), server_param=SERVER_PARAM,
        status=_status(server), upload_url=mount.url(UPLOAD_PATH, app=request.app),
        plan=plan, release=release, version=version,
        plan_directory=_display_directory(plan.directory),
        config_path=_display_path(plan.current.path),
        map_name=map_name, variant=variant, config_name=missions.CONFIG_FILES[variant],
        filename=plan.name if filename is None else filename, conflict=conflict, invalid=invalid,
        hint=UPDATES_NAME_HINT, invalid_name=UPDATES_INVALID_NAME, exists=UPDATES_EXISTS,
        can_rotate=bool(_rotation_action(request)), add_rotation=rotate, update_config=update, load_options=load_options,
        load_review=_load_review(request, server), preferences=preferences,
        autoscan=bool((getattr(server, "locals", None) or {}).get("autoscan")),
        changes=changes, unchanged=unchanged,
    )
    return HTMLResponse(i18n.render(request, UPLOAD_TEMPLATE, **context), headers={"Cache-Control": "no-store"})


def _download_review(request, server, mission, release, asset, plan, *, filename=None, update_config=False,
                     invalid=False, options=None, create=None, add_rotation=False, load_options=(False, False),
                     use_options=False, preferences=_LoadPreferences(), warehouse_source=""):
    request.session["foothold_download"] = plan.revision
    changes = []
    config_error = ""
    try:
        proposed = configdoc.parse(missions.proposed_config(plan))
        before = configimport.read_config(plan.current.text) if plan.current.present else None
        changes = list(_mission_differences(before, proposed))
    except ValueError as error:
        config_error = str(error)
    conflict = "" if invalid else filename or (plan.name if plan.exists else "")
    era_source = UPDATES_ERA_SAVED if plan.current.present else UPDATES_ERA_DEFAULT
    if plan.era == "WW2":
        era_source = UPDATES_ERA_WW2
    context = _chrome(
        request, crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
        page_title=UPDATES_REVIEW, server_name=_server_name(server), mission_name="",
        updates_path=mount.url(UPDATES_PATH, app=request.app), cancel_url=_updates_url(request, server, mission or create),
        create=create, can_rotate=bool(_rotation_action(request)), add_rotation=add_rotation, load_options=load_options,
        load_review=_load_review(request, server), preferences=preferences,
        status=_status(server),
        autoscan=bool((getattr(server, "locals", None) or {}).get("autoscan")),
        server_param=SERVER_PARAM, mission_param=MISSION_PARAM,
        server_value=_server_name(server), mission_value=(mission.relative_path or mission.name) if mission else "",
        release=release, asset_name=asset.name, review=plan, update_config=update_config,
        review_directory=_display_directory(plan.directory), warehouse_source=warehouse_source,
        review_config_path=_display_path(plan.current.path),
        use_options=use_options, option_groups=missionoptions.fields(plan.options, options or {}),
        package_options=missionoptions.snapshot(plan.options),
        profiles_path=mount.url(PROFILES_PATH, app=request.app),
        review_script=mount.url(REVIEW_SCRIPT, app=request.app),
        f10_roles=missionoptions.f10_roles(plan.options, options or {}),
        filename=plan.name if filename is None else filename, conflict=conflict, invalid=invalid,
        changes=changes, config_error=config_error,
        text={"package": UPDATES_PACKAGE, "output": UPDATES_OUTPUT, "era": UPDATES_ERA,
              "era_source": era_source, "no_era": UPDATES_NO_ERA, "embedded": IMPORT_EMBEDDED,
              "destination": IMPORT_DESTINATION, "update_config": UPDATES_CONFIG, "note": UPDATES_CONFIG_NOTE,
              "config_action": UPDATES_CONFIG_KEEP if plan.current.present else UPDATES_CONFIG_CREATE,
              "name": UPDATES_NAME, "hint": UPDATES_NAME_HINT, "invalid": UPDATES_INVALID_NAME,
              "exists": UPDATES_EXISTS, "cancel": UPDATES_CANCEL, "install": UPDATES_INSTALL},
    )
    return HTMLResponse(i18n.render(request, UPDATES_TEMPLATE, **context), headers={"Cache-Control": "no-store"})


def _import_context(request, server, mission, *, choices=(), results=(), source_revision="", review=None,
                    filename="", bases=(), base="", base_error="", miz=False, entry=""):
    param, value = _target_pair(mission)
    direct = param == CONFIG_PARAM
    back_to_editor = direct and bool(source_revision) and (miz or not base)
    title = i18n._("Update from MIZ") if miz else i18n._("Update from Config File")
    return _chrome(
        request, crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
        page_title=title if direct else IMPORT, lead=IMPORT_LEAD,
        miz=miz, entry=entry, local_miz=miz and bool(_mission_action(request, "mission_upload")),
        can_install_template=bool(_mission_action(request, "mission_upload")),
        file_only=direct and not miz, direct=direct, bases=bases, base=base, base_error=base_error,
        source_config=mission.filename if direct else mission.config_entry.replace("\\", "/"),
        editor_url=_picker_url(request, server) if direct and not back_to_editor else _editor_url(request, server, mission),
        manage_url=_picker_url(request, server) + f"&manage=1&config={value}" if direct else "",
        import_url=_editor_url(request, server, mission, path=IMPORT_PATH) + ("&source=miz" if miz else ""),
        import_path=mount.url(IMPORT_PATH, app=request.app), source_revision=source_revision,
        server_param=SERVER_PARAM, mission_param=param,
        server_value=_server_name(server), mission_value=value,
        choices=choices, results=results, review=review, source_filename=filename,
        text={"import": IMPORT, "keep": IMPORT_KEEP, "replace": IMPORT_REPLACE, "back": UPDATES_BACK if direct and not back_to_editor else RESTORE_CANCEL,
              "select_all": IMPORT_SELECT_ALL, "clear": IMPORT_CLEAR, "source_server": IMPORT_SERVER,
              "source_mission": IMPORT_MISSION, "embedded": IMPORT_EMBEDDED, "destination": IMPORT_DESTINATION,
              "server": FIELD_SERVER, "status": IMPORT_STATUS},
    )


async def _file_base(request, server, config, base):
    """Uploaded Lua supplies values only. Source program text must come from this instance or a release."""
    if not base:
        current = await missions.read_saves(server, config)
        if not current.present:
            raise ValueError("Choose a mission to supply the Config defaults.")
        return current.text, current.revision
    if base.startswith("miz:"):
        item = await _resolve_mission(request, server, base[4:])
        entry, text, revision = await missions.read_mission_defaults(server, item)
        if missions.config_variant(entry, item.map) != config.variant:
            raise ValueError("This mission contains a different Config type.")
        return text, revision
    if base.startswith("zip:"):
        _, plan = await _review_package(server, await releases.latest(), base[4:], config)
        return plan.defaults, plan.revision
    raise ValueError("Choose an installed mission or a published package.")


async def _uploaded_config(form, applying, reference):
    # Installing this as a template requires the same permission as a local MIZ.
    limit = 512 * 1024
    if applying:
        filename = _form_value(form, "file_name")
        encoded = _form_value(form, "file_data")
        if len(encoded) > (limit + 2) // 3 * 4:
            raise ValueError("Config file is too large.")
        raw = base64.b64decode(encoded, validate=True)
    else:
        upload = form.get("config_file")
        if not getattr(upload, "filename", None):
            raise ValueError("Choose a Foothold Config.lua file.")
        filename = posixpath.basename(upload.filename.replace("\\", "/"))
        try:
            raw = await upload.read(limit + 1)
        finally:
            await upload.close()
    if not filename.lower().endswith(".lua") or not 0 < len(raw) <= limit or b"\x00" in raw or raw.startswith(b"\x1b"):
        raise ValueError("Choose a UTF-8 Lua Config up to 512 KB.")
    text = raw.decode("utf-8-sig")
    incoming = configimport.read_config(text)
    if isinstance(reference, missions.ConfigTarget):
        normal, ww2 = reference.variant == "Normal", reference.variant == "WW2"
    else:
        normal, ww2 = "Era" in reference, "AllowedWW2Planes" in reference
    if ("FootholdLocale" not in incoming or not incoming.sections
            or ("Era" in incoming) != normal or ("AllowedWW2Planes" in incoming) != ww2):
        raise ValueError("Choose a Foothold Config matching this mission's Normal or WW2 variant.")
    return filename, base64.b64encode(raw).decode("ascii"), incoming


def _mission_differences(previous, proposed):
    before = previous.settings_by_key if previous else {}
    after = proposed.settings_by_key
    for key in dict.fromkeys((*after, *before)):
        old, new = before.get(key), after.get(key)
        setting = new or old
        if (not setting.section or setting.gui.testing or key in _INTERNAL_SETTINGS or setting.raw_fallback
                or (old and new and old.value_type == new.value_type and old.value == new.value)):
            continue

        def display(item):
            if item is None:
                return "—"
            if item.table:
                summary = f"{len(item.rows)} rows"
                if item is new and old and old.table:
                    if isinstance(old.value, dict) and isinstance(new.value, dict):
                        changed = sum(old.value[k] != new.value[k] for k in old.value.keys() & new.value.keys())
                        added = len(new.value.keys() - old.value.keys())
                        removed = len(old.value.keys() - new.value.keys())
                        counts = ((added, "added"), (removed, "removed"), (changed, "changed"))
                        summary += "".join(f" · {n} {label}" for n, label in counts if n)
                    elif len(item.rows) == len(old.rows):
                        summary += " · contents changed"
                return summary
            return _format_value(item)
        yield dict(label=guimetadata.setting_label(key, setting.label), section=setting.section,
                   current=display(old), default=display(new), table=bool(setting.table))


def _query_quote(value: str) -> str:
    from urllib.parse import quote

    return quote(str(value), safe="")


# ── routes ───────────────────────────────────────────────────────────────

def declare() -> None:
    """Declare each capability not yet declared; an installed override is left untouched."""
    for capability in (CAPABILITY_VIEW, CAPABILITY_WRITE):
        if permissions.base_declaration(capability) is None:
            permissions.declare_capability(capability, PAGE_ROLES, scope_grants=True)


def capabilities() -> dict[str, str]:
    declare()
    return {
        PICKER_PATH: CAPABILITY_VIEW,
        LATEST_PATH: CAPABILITY_VIEW,
        REMOVE_PATH: CAPABILITY_WRITE,
        EDITOR_PATH: CAPABILITY_VIEW,
        OPEN_PATH: CAPABILITY_VIEW,
        SCRIPT_PATH: CAPABILITY_VIEW,
        REVIEW_SCRIPT: CAPABILITY_VIEW,
        PROFILES_PATH: CAPABILITY_WRITE,
        CREATE_PATH: CAPABILITY_WRITE,
        VALIDATE_PATH: CAPABILITY_WRITE,
        SAVE_PATH: CAPABILITY_WRITE,
        RESTORE_PATH: CAPABILITY_WRITE,
        UPDATES_PATH: CAPABILITY_WRITE,
        BATCH_PATH: CAPABILITY_WRITE,
        LOAD_STATUS_PATH: CAPABILITY_WRITE,
        UPLOAD_PATH: CAPABILITY_WRITE,
        PRESETS_PATH: CAPABILITY_WRITE,
        IMPORT_PATH: CAPABILITY_WRITE,
    }


def _plugin_loaded() -> bool:
    return "plugins.foothold.webui" in sys.modules


def nav_items() -> tuple:
    declare()
    return (NavItem(label=NAV_LABEL, url=PICKER_PATH, capability=CAPABILITY_VIEW,
                    group=NAV_GROUP, glyph=NAV_GLYPH, available=_plugin_loaded),)


def add_routes(router: APIRouter) -> APIRouter:
    declare()

    # One handle per verified launch. Keep the task alive across redirects and expire
    # its result after completion, never while DCS or an extension is still working.
    loads = {}
    load_timers = {}

    def load_key(request, server, token):
        return (session.get_csrf_token(request), _node_name(server), _instance_name(server), _server_name(server), token)

    def start_batch_load(request, server, group, name, operation):
        token = secrets.token_urlsafe(24)
        if group is not None:
            group.load_id = token
        key = load_key(request, server, token)
        task = asyncio.create_task(operation)
        loads[key] = (name, task)

        def finished(done):
            if not done.cancelled() and done.exception():
                logging.getLogger(__name__).error("Foothold mission load failed for %s", name, exc_info=done.exception())
            _schedule_eviction(loads, load_timers, key)

        task.add_done_callback(finished)
        return token

    def load_status(request, server_name, token):
        if not token or not _allowed(request, CAPABILITY_WRITE):
            return None
        server = _find_server(request, server_name)
        record = loads.get(load_key(request, server, token))
        if not record:
            return None
        name, task = record
        url = mount.url(LOAD_STATUS_PATH, app=request.app)
        status = dict(name=name, state="pending", message="",
                      url=f"{url}?{SERVER_PARAM}={_query_quote(server_name)}&load_id={token}")
        if task.done():
            if task.cancelled() or task.exception():
                status["state"] = "unknown"
            else:
                message, ok = task.result()
                status.update(state="loaded" if ok else "failed", message="" if ok else message)
        return status

    @router.get(LOAD_STATUS_PATH, name="foothold-load-status")
    async def batch_load_status(request: Request):
        status = load_status(request, request.query_params.get(SERVER_PARAM), request.query_params.get("load_id"))
        if not status:
            raise _not_found(request)
        return JSONResponse(status, headers={"Cache-Control": "no-store"})

    @router.post(REMOVE_PATH, dependencies=[Depends(session.csrf_protect)], name="foothold-remove")
    async def remove_mission(request: Request):
        action = _mission_action(request, "mission_delete_bulk")
        if not action or not _allowed(request, CAPABILITY_WRITE):
            raise HTTPException(status_code=403, detail="Mission removal is unavailable.")
        form = await request.form()
        resolved = await actions_page._resolve_mission_write(request, form, action)
        if isinstance(resolved, RedirectResponse):
            return resolved
        ctx, canonical, server = resolved
        name = _form_value(form, "name")
        revision = _form_value(form, "revision")
        index = _form_value(form, "index")
        disk = _form_value(form, "delete_from_disk") == "1"
        if not re.fullmatch(r"0|[1-9][0-9]{0,8}", index) or (index == "0" and not disk):
            raise HTTPException(status_code=400, detail=actions_page.REFUSAL_CONFIRM_REQUIRED)
        index = int(index)
        target = _removal_target(server, name, index, revision)
        if not actions_page.consume_confirm_token(request, REMOVE_PATH, target,
                                                  _form_value(form, actions_page.CONFIRM_FIELD)):
            raise HTTPException(status_code=403, detail=actions_page.REFUSAL_CONFIRM_REQUIRED)
        url = _picker_url(request, server) + "&manage=1"
        if index:
            item = await _resolve_mission(request, server, name)
            choices = await _removal_choices(request, server, [item])
            try:
                unchanged = (choices.get(name) == index
                             and await foothold_actions.mission_revision(server, item) == revision)
            except OSError:
                unchanged = False
            if not unchanged:
                reason = i18n._("Mission changed or in use. Refresh the mission list.")
                _notice(request, i18n.translate(request, reason), ok=False)
                return RedirectResponse(url, status_code=303)
            result = await actions_page.call_action(
                action.qualname, ctx, audit_result=True, server_name=canonical, missions=[index],
                expected_names={index: name}, delete_from_disk=disk)
        else:
            result = await actions_page.call_action(
                "delete_foothold_file", ctx, audit_result=True, server_name=canonical, name=name, revision=revision)
        _notice(request, result.message, ok=result.success)
        return RedirectResponse(url, status_code=303)

    @router.get(LATEST_PATH, name="foothold-latest")
    async def latest_release(request: Request):
        # The picker stays usable while the existing cached release lookup runs.
        active = request.query_params.get("active", "")
        try:
            release = await releases.latest()
            tag = release.tag
        except ValueError:
            return JSONResponse({"status": "unavailable"}, headers={"Cache-Control": "no-store"})
        status, label = "latest", i18n._("Latest release · {version}")
        if len(active) <= 24 and re.fullmatch(r"v?[0-9]+(?:\.[0-9]+){1,3}", active):
            if _release_key(active) < _release_key(tag):
                status, label = "available", i18n._("{version} available")
            elif _release_key(active) == _release_key(tag):
                status, label = "current", i18n._("Up to date · {version}")
        result = {"status": status, "label": _say_translate(request, label, version=tag)}
        if request.query_params.get("missions") == "1":
            result["tag"] = tag
            result["available"] = _say_translate(request, i18n._("Update available · {version}"), version=tag)
            try:
                rules = await missionbatch.release_catalog(release)
                result["matches"] = list(rules or {})
            except (ValueError, OSError, RuntimeError, RecursionError):
                result["matches"] = None
        return JSONResponse(result, headers={"Cache-Control": "no-store"})

    @router.get(PICKER_PATH, response_class=HTMLResponse, name="page-foothold")
    async def _picker(request: Request):
        context = await picker_context(request)
        context["launch_status"] = load_status(request, context["selected_name"], request.query_params.get("load_id"))
        return HTMLResponse(i18n.render(request, PICKER_TEMPLATE, **context),
                            headers={"Cache-Control": "no-store"})

    def editor_load_status(request, context):
        token = request.query_params.get("load_id")
        status = load_status(request, context["server_value"], token)
        context["launch_status"] = status
        if status and status["state"] == "pending":
            # Saving during a launch must not drop its eventual outcome on the redirect.
            context["save_path"] += "?load_id=" + token
            context["validate_path"] += "?load_id=" + token

    @router.get(EDITOR_PATH, response_class=HTMLResponse, name="page-foothold-editor")
    async def _editor(request: Request):
        context = await editor_context(request)
        editor_load_status(request, context)
        return HTMLResponse(i18n.render(request, EDITOR_TEMPLATE, **context),
                            headers={"Cache-Control": "no-store"})

    @router.get(SCRIPT_PATH, name="foothold-script")
    async def _script(request: Request):
        path = STATIC_DIR / "foothold.js"
        if not path.is_file():
            raise _not_found(request)
        return FileResponse(path, media_type="application/javascript",
                            headers={"Cache-Control": "no-cache"})

    @router.get(REVIEW_SCRIPT, name="foothold-review-script")
    async def _review_script(request: Request):
        return FileResponse(STATIC_DIR / "review.js", media_type="application/javascript",
                            headers={"Cache-Control": "no-cache"})

    @router.post(PROFILES_PATH, dependencies=[Depends(_upload_limit), Depends(session.csrf_protect)],
                 name="foothold-mission-profiles")
    async def _profiles(request: Request):
        form = await request.form()
        server = _find_server(request, _form_value(form, SERVER_PARAM))
        try:
            return JSONResponse(await _mission_profiles(request, form, server))
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, zipfile.BadZipFile, NotImplementedError) as error:
            return JSONResponse({"error": i18n.translate(request, str(error))}, status_code=400)

    @router.post(OPEN_PATH, dependencies=[Depends(session.csrf_protect)], name="foothold-open")
    async def _open(request: Request):
        form = await request.form()
        server, mission = await _load_post_target(request, form)
        return _redirect_editor(request, server, mission)

    @router.post(CREATE_PATH, dependencies=[Depends(session.csrf_protect)], name="foothold-create")
    async def _create(request: Request):
        form = await request.form()
        server, mission = await _load_post_target(request, form)
        target = await missions.read_target(server, mission)
        if target.present:
            _notice(request, i18n.translate(request, ALREADY_PRESENT), ok=True)
            return _redirect_editor(request, server, mission)
        try:
            result = await missions.write_target(server, mission, target.text, create_only=True)
        except psycopg.errors.LockNotAvailable:
            _notice(request, i18n.translate(request, CONFIG_WRITE_LOCKED), ok=False)
            return _redirect_editor(request, server, mission)
        if result.status == "already_present":
            _notice(request, i18n.translate(request, ALREADY_PRESENT), ok=True)
        elif result.ok:
            _notice(request, _say_translate(request, CREATED_OK,
                                            path=_display_path(result.path)), ok=True)
        else:
            _notice(request, _say_translate(request, CREATE_FAILED,
                                            error=_text(getattr(result, "error", ""))), ok=False)
        return _redirect_editor(request, server, mission)

    # Save and Validate post the full editor grid, including unchanged cells.
    editor_csrf = Depends(session.csrf_protect_with(settings_page.SETTINGS_FORM_MAX_FIELDS))

    @router.post(VALIDATE_PATH, dependencies=[editor_csrf], name="foothold-validate")
    async def _validate(request: Request):
        form = await request.form(max_fields=settings_page.SETTINGS_FORM_MAX_FIELDS)
        server, mission = await _load_post_target(request, form, allow_config=True)

        def respond(message, ok=False):
            if request.headers.get("accept") == "application/json":
                return JSONResponse({"ok": ok, "message": message}, headers={"Cache-Control": "no-store"})
            _notice(request, message, ok=ok)
            return _redirect_editor(request, server, mission)

        target = await missions.read_target(server, mission)
        if not target.present:
            return respond(_say_translate(request, VALID_FAILED, error=i18n.translate(request, NOT_CREATED)))
        revision = _form_value(form, "config_revision")
        if not revision or revision != target.revision:
            return respond(i18n.translate(request, STALE_CONFIG))
        metadata = await _read_display_metadata(server.node, target.path)
        text, errors = await asyncio.to_thread(
            _apply_posted_form, target.text, form,
            hidden_categories=metadata.get("hidden_categories", ()))
        if errors:
            return respond(_say_translate(request, VALID_FAILED, error=errors[0]))
        result = await asyncio.to_thread(missions.validate_text, text)
        if getattr(result, "ok", False):
            return respond(_say_translate(request, VALID_OK), ok=True)
        return respond(_say_translate(request, VALID_FAILED, error=_text(getattr(result, "error", ""))))

    @router.post(SAVE_PATH, dependencies=[editor_csrf], name="foothold-save")
    async def _save(request: Request):
        form = await request.form(max_fields=settings_page.SETTINGS_FORM_MAX_FIELDS)
        server, mission = await _load_post_target(request, form, allow_config=True)
        target = await missions.read_target(server, mission)
        revision = _form_value(form, "config_revision")
        reviewing = _form_value(form, "review_additions") == "1"
        # A category acknowledgement can arrive after a save or a switch to another instance.
        # Never submit the editor draft or redirect the background request.
        if reviewing and "review_key" in form:
            if not target.present or not revision or revision != target.revision:
                return JSONResponse({"ok": False})
            try:
                fields = set(_form_values(form, "review_key"))
                reviewed = await missions.mark_reviewed(server, target, fields=fields)
            except psycopg.errors.LockNotAvailable:
                return JSONResponse({"ok": False, "message": i18n.translate(request, CONFIG_WRITE_LOCKED)})
            except (OSError, RuntimeError):
                reviewed = False
            return JSONResponse({"ok": reviewed})

        inline = not reviewing and request.headers.get("accept") == "application/json"

        def failed(message):
            if inline:
                return JSONResponse({"ok": False, "message": message}, headers={"Cache-Control": "no-store"})
            _notice(request, message, ok=False)
            return _redirect_editor(request, server, mission)

        if not target.present:
            return failed(_say_translate(request, SAVE_FAILED, error=i18n.translate(request, NOT_CREATED)))
        if not revision or revision != target.revision:
            return failed(i18n.translate(request, STALE_CONFIG))
        if reviewing:
            try:
                if not await missions.mark_reviewed(server, target):
                    _notice(request, STALE_CONFIG, ok=False)
            except psycopg.errors.LockNotAvailable:
                _notice(request, i18n.translate(request, CONFIG_WRITE_LOCKED), ok=False)
            except (OSError, RuntimeError) as error:
                _notice(request, _say_translate(request, SAVE_FAILED, error=str(error)), ok=False)
            return _redirect_editor(request, server, mission)
        metadata = await _read_display_metadata(server.node, target.path)
        text, errors = await asyncio.to_thread(
            _apply_posted_form, target.text, form,
            hidden_categories=metadata.get("hidden_categories", ()))
        if errors:
            return failed(_say_translate(request, SAVE_FAILED, error=errors[0]))
        try:
            result = await missions.write_target(server, mission, text, expected_revision=revision)
        except psycopg.errors.LockNotAvailable:
            return failed(i18n.translate(request, CONFIG_WRITE_LOCKED))
        if result.status == "stale":
            return failed(i18n.translate(request, STALE_CONFIG))
        if not result.ok:
            return failed(_say_translate(request, SAVE_FAILED, error=_text(getattr(result, "error", ""))))
        if inline:
            # Use the exact bytes just written. A later edit must still fail the next revision check.
            saved = missions.TargetText(path=result.path, text=text, present=True,
                                        revision=sha256(text.encode("utf-8")).hexdigest())
            context = dict(form_only=True, missing=False, target=saved, text=_editor_text(),
                           csrf_field=session.CSRF_FIELD, csrf_token=session.get_csrf_token(request),
                           can_write=_allowed(request, CAPABILITY_WRITE))
            await _editor_form_context(request, context, server, mission, saved, metadata=metadata)
            editor_load_status(request, context)
            return await asyncio.to_thread(_saved_editor_response, request, context)
        _notice(request, _say_translate(request, SAVED_OK, path=_display_path(result.path)), ok=True)
        return _redirect_editor(request, server, mission)

    @router.get(RESTORE_PATH, response_class=HTMLResponse, name="foothold-restore-preview")
    async def _restore_preview(request: Request):
        server, mission = await _load_post_target(request, request.query_params)
        target = await missions.read_target(server, mission)
        if not target.present:
            return _redirect_editor(request, server, mission)
        try:
            _, defaults_text, defaults_revision = await missions.read_mission_defaults(server, mission)
        except (OSError, RuntimeError, ValueError):
            _notice(request, RESTORE_READ_FAILED, ok=False)
            return _redirect_editor(request, server, mission)
        metadata = await _read_display_metadata(server.node, target.path)
        choices = _config_choices(configdoc.parse(target.text), configdoc.parse(defaults_text),
                                  metadata.get("hidden_categories", ()))
        context = _chrome(
            request, crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
            page_title=RESTORE, lead=_sentence(RESTORE_LEAD, mission=mission.name),
            restore_path=mount.url(RESTORE_PATH, app=request.app),
            editor_url=_editor_url(request, server, mission),
            server_param=SERVER_PARAM, mission_param=MISSION_PARAM,
            server_value=_server_name(server), mission_value=mission.relative_path or mission.name,
            target=target, defaults_revision=defaults_revision, choices=choices,
            text={"empty": RESTORE_EMPTY, "current": RESTORE_CURRENT, "default": RESTORE_DEFAULT,
                  "restore": RESTORE, "back": RESTORE_CANCEL, "name": TABLE_NAME},
        )
        return HTMLResponse(i18n.render(request, RESTORE_TEMPLATE, **context),
                            headers={"Cache-Control": "no-store"})

    @router.post(RESTORE_PATH, dependencies=[Depends(session.csrf_protect)], name="foothold-restore")
    async def _restore(request: Request):
        form = await request.form()
        server, mission = await _load_post_target(request, form)
        target = await missions.read_target(server, mission)
        revision = _form_value(form, "config_revision")
        if not target.present or not revision or revision != target.revision:
            _notice(request, STALE_CONFIG, ok=False)
            return _redirect_editor(request, server, mission)
        try:
            _, defaults_text, defaults_revision = await missions.read_mission_defaults(server, mission)
        except (OSError, RuntimeError, ValueError):
            _notice(request, RESTORE_READ_FAILED, ok=False)
            return _redirect_editor(request, server, mission)
        if _form_value(form, "defaults_revision") != defaults_revision:
            _notice(request, RESTORE_STALE_SOURCE, ok=False)
            return _redirect_editor(request, server, mission)
        doc = configdoc.parse(target.text)
        source = configdoc.parse(defaults_text)
        metadata = await _read_display_metadata(server.node, target.path)
        hidden = metadata.get("hidden_categories", ())
        choices = _config_choices(doc, source, hidden)
        requested = set(_form_values(form, "restore_value"))
        selected = [choice for choice in choices if str(choice.start) in requested]
        if not selected or len(selected) != len(requested):
            _notice(request, RESTORE_SELECT, ok=False)
            return _redirect_editor(request, server, mission)
        try:
            text = _restore_selection(doc, source, selected, hidden)
        except ValueError as error:
            _notice(request, _say_translate(request, SAVE_FAILED, error=str(error)), ok=False)
            return _redirect_editor(request, server, mission)
        try:
            result = await missions.write_target(server, mission, text, expected_revision=revision)
        except psycopg.errors.LockNotAvailable:
            _notice(request, i18n.translate(request, CONFIG_WRITE_LOCKED), ok=False)
            return _redirect_editor(request, server, mission)
        if result.status == "stale":
            _notice(request, STALE_CONFIG, ok=False)
        elif result.ok:
            _notice(request, _say_translate(request, RESTORE_OK, count=len(selected)), ok=True)
        else:
            _notice(request, _say_translate(request, SAVE_FAILED, error=result.error or result.status), ok=False)
        return _redirect_editor(request, server, mission)

    # Keep one file per browsing session, at most three in this process. Only the
    # random reference travels in the session cookie. No file is staged on the node.
    pending_uploads = {}
    upload_timers = {}

    @router.post(UPLOAD_PATH, dependencies=[Depends(_upload_limit), Depends(session.csrf_protect)],
                 name="foothold-upload")
    async def _upload(request: Request):
        action = _mission_action(request, "mission_upload")
        if not action or not _allowed(request, CAPABILITY_WRITE):
            raise HTTPException(status_code=403, detail="Mission upload is unavailable.")
        form = await request.form()
        resolved = await actions_page._resolve_mission_write(request, form, action)
        if isinstance(resolved, RedirectResponse):
            return resolved
        _, canonical, server = resolved
        target = (_node_name(server), canonical, _instance_name(server))
        url = _picker_url(request, server) + "&manage=1"
        step = _form_value(form, "upload_action")
        token = _form_value(form, "upload_id")
        previous = request.session.get("foothold_upload")
        try:
            if step == "cancel":
                if token == previous:
                    pending_uploads.pop(token, None)
                    _cancel_eviction(upload_timers, token)
                    request.session.pop("foothold_upload", None)
                return RedirectResponse(url, status_code=303)
            # Stable versions predate the Missions tab's busy-state constants.
            state = actions_page.state_of(server.status)
            if state not in getattr(actions_page, "MISSIONS_UPLOAD_STATES",
                                    ("UNREGISTERED", "SHUTDOWN", "STOPPED", "PAUSED", "RUNNING")):
                raise ValueError(getattr(actions_page, "MISSIONS_UPLOAD_BUSY_REFUSAL",
                                         "Wait for the server to finish loading or shutting down."))
            if step == "inspect":
                plan, info = await _inspect_mission_file(server, form)
                pending_uploads.pop(previous, None)
                _cancel_eviction(upload_timers, previous)
                if len(pending_uploads) >= 3:
                    raise ValueError("Three mission reviews are open. Finish one or try again in a few minutes.")
                token = plan.revision
                request.session["foothold_upload"] = token
                pending_uploads[token] = (target, plan, info, None)
                _schedule_eviction(pending_uploads, upload_timers, token)
                return _upload_review(request, server, plan, info, update=True, conflict=plan.name if plan.exists else "")

            pending = pending_uploads.get(token)
            if token != previous or pending is None or pending[0] != target:
                raise ValueError("This upload review expired or the server changed. Choose the file again.")
            _, plan, info, reviewed = pending
            rotate = _form_value(form, "add_rotation") == "1"
            load_options = _load_options(form)
            preferences = _load_preferences(form) if load_options[1] else _LoadPreferences()
            update = _form_value(form, "update_config") == "1"
            raw_name = _form_value(form, "download_name")
            if step == "back":
                pending_uploads[token] = (target, plan, info, None)
                return _upload_review(request, server, plan, info, filename=raw_name, update=update, rotate=rotate,
                                      load_options=load_options, preferences=preferences)
            if step not in ("mission", "confirm"):
                raise ValueError("Choose an upload action.")
            try:
                filename = missions.download_filename(raw_name)
            except ValueError:
                return _upload_review(request, server, plan, info, filename=raw_name, update=update,
                                      rotate=rotate, invalid=True, load_options=load_options, preferences=preferences)
            if step == "confirm" and (not update or reviewed != (filename, rotate, load_options, preferences)):
                raise ValueError("Review the Config changes before confirming the upload.")
            if await server.get_missions_dir() != plan.directory:
                raise ValueError(UPDATES_CONFIRM)
            if update:
                current = await missions.read_saves(server, info)
                if current != plan.current:
                    raise ValueError(UPDATES_CONFIRM)
                if step == "mission":
                    text = missions.proposed_config(plan)
                    before = configimport.read_config(current.text) if current.present else None
                    after = configdoc.parse(text)
                    ww2 = missions.config_variant(plan.entry) == "WW2"
                    if (not after.sections or "FootholdLocale" not in after
                            or ("Era" in after) == ww2 or ("AllowedWW2Planes" in after) != ww2):
                        raise ValueError("The Config does not match the mission variant. Upload without a Config update.")
                    changes = list(_mission_differences(before, after))
                    if pending_uploads.get(token) is not pending:
                        raise ValueError(UPDATES_CONFIRM)
                    pending_uploads[token] = (target, plan, info, (filename, rotate, load_options, preferences))
                    return _upload_review(request, server, plan, info, filename=filename, update=True,
                                          rotate=rotate, load_options=load_options, preferences=preferences,
                                          changes=changes, unchanged=current.text == text)
            rotation = await _resolve_rotation(request, form, server) if rotate else None
            if isinstance(rotation, RedirectResponse):
                return rotation
            # Claim once after awaited checks. A second submit must never install another copy.
            if pending_uploads.get(token) is not pending:
                raise ValueError(UPDATES_CONFIRM)
            pending_uploads[token] = None
            _cancel_eviction(upload_timers, token)
            try:
                result, config = await missions.install_download(server, plan, update_config=update, filename=filename)
            finally:
                still_open = token in pending_uploads
                pending_uploads.pop(token, None)
                _cancel_eviction(upload_timers, token)
            if result.status == "already_present" and still_open:
                pending_uploads[token] = (target, plan, info, None)
                _schedule_eviction(pending_uploads, upload_timers, token)
                return _upload_review(request, server, plan, info, filename=filename, update=update,
                                      rotate=rotate, conflict=filename, load_options=load_options, preferences=preferences)
            request.session.pop("foothold_upload", None)
            if not result.ok:
                raise ValueError(result.error or result.status)
            missions.record_upload(server, result.path, info)
            await _installation_notice(request, result, config, rotation, upload=True)
            if update and (config is None or config.ok):
                return _redirect_editor(request, server, missions.ConfigTarget(missions.config_variant(plan.entry)))
        except psycopg.errors.LockNotAvailable:
            _notice(request, i18n.translate(request, CONFIG_WRITE_LOCKED), ok=False)
        except (OSError, RuntimeError, ValueError) as error:
            _notice(request, _say_translate(request, "Upload stopped. {error}", error=str(error)), ok=False)
        return RedirectResponse(url, status_code=303)

    pending_batches = {}
    batch_timers = {}

    def batch_page(request, job=None, error=""):
        token = ""
        load_reviews = {}
        if job and job.phase in ("select", "confirm"):
            servers = {_server_name(s): s for s in _scoped_servers(request)}
            for group in job.groups if job.phase == "select" else job.immediate:
                if group.server not in servers:
                    raise _not_found(request)
                load_reviews[group.server] = _load_review(request, servers[group.server])
        if job and job.phase != "done":
            if len(pending_batches) >= 3:
                raise HTTPException(status_code=429, detail="Finish an open mission review first.")
            token = secrets.token_urlsafe(24)
            pending_batches[token] = job
            request.session["fh_batch"] = token
            _schedule_eviction(pending_batches, batch_timers, token)
        launch_statuses = {}
        if job and job.phase == "done":
            launch_statuses = {g.server: load_status(request, g.server, g.load_id) for g in job.groups if g.load_id}
        context = _chrome(
            request, crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
            page_title=i18n._("Update missions"), error=error, job=job, token=token, launch_statuses=launch_statuses,
            load_reviews=load_reviews,
            can_rotate=bool(_rotation_action(request)), picker_url=mount.url(PICKER_PATH, app=request.app))
        return HTMLResponse(i18n.render(request, "foothold/batch.html", **context),
                            headers={"Cache-Control": "no-store"})

    @router.get(BATCH_PATH, response_class=HTMLResponse, name="foothold-batch")
    async def batch_open(request: Request):
        if not _allowed(request, CAPABILITY_WRITE):
            raise HTTPException(status_code=403)
        previous = request.session.pop("fh_batch", None)
        pending_batches.pop(previous, None)
        _cancel_eviction(batch_timers, previous)
        try:
            release = await releases.latest()
            rules = await missionbatch.release_catalog(release)
            if rules is None:
                return batch_page(request, error="This release has no verified bulk updates. Use Mission updates for individual downloads.")
        except (ValueError, OSError, RuntimeError, RecursionError):
            return batch_page(request, error="The mission update manifest could not be verified.")
        job = missionbatch.Batch(release, [])
        first = 0
        for server in _scoped_servers(request):
            group = missionbatch.Group(_server_name(server), _node_name(server), _instance_name(server),
                                       bool((getattr(server, "locals", None) or {}).get("autoscan")))
            try:
                group.rows = await missionbatch.inventory(server, rules, release.tag, first)
                first += len(group.rows)
            except Exception:
                group.notice = "Could not read missions on this server."
            job.groups.append(group)
        return batch_page(request, job)

    async def update_batch_config(request, server, target, update):
        try:
            result = await missionbatch.apply_config(server, target, update)
        except psycopg.errors.LockNotAvailable:
            update.status = CONFIG_WRITE_LOCKED
            return
        except Exception:
            update.status = i18n._("Could not update the instance Config.")
            return
        if not result.ok:
            update.status = (IMPORT_STALE if result.status in ("stale", "already_present")
                             else i18n._("Could not update the instance Config."))
            return
        update.status = (IMPORT_UNCHANGED if not update.changed else
                         IMPORT_READY if update.current.present else i18n._("Created"))
        update.editor = _editor_url(request, server, target)

    async def advance_batch(request, job):
        group, item = job.queue.pop(0)
        server = _find_server(request, group.server)
        if (_node_name(server), _instance_name(server)) != (group.node, group.instance):
            raise _not_found(request)
        rotation = None
        if group.rotation:
            rotation = await _resolve_rotation(request, group.rotation, server)
            if isinstance(rotation, RedirectResponse):
                return rotation
        try:
            if job.phase == "checking":
                await missionbatch.review(server, item, job.plans, warehouse_sources=job.warehouse_sources)
            else:
                state = actions_page.state_of(server.status)
                if state not in getattr(actions_page, "MISSIONS_UPLOAD_STATES",
                                        ("UNREGISTERED", "SHUTDOWN", "STOPPED", "PAUSED", "RUNNING")):
                    raise ValueError("Server is busy. Try again after the transition.")
                await missionbatch.install(server, item, job.plans)
        except WaypointReviewError as exc:
            item.message = str(exc)
            item.message_sentence = exc.sentence
        except ValueError as exc:
            item.message = str(exc)
        except Exception:
            item.message = "Could not verify or create this mission. Check the source, destination and node."
        last_in_group = not job.queue or job.queue[0][0] is not group
        if job.phase == "checking" and last_in_group:
            await missionbatch.review_configs(server, group, job.plans)
        if job.phase == "writing" and item.written and not item.message:
            update = group.configs[item.config]
            if not update.status:
                await update_batch_config(request, server, item.config, update)
        if job.phase == "writing" and last_in_group:
            complete = all(r.written and not r.message for r in group.rows) and all(
                update.editor for update in group.configs.values())
            if rotation and not complete:
                group.notice = i18n._("Rotation and load skipped because a mission or Config update failed.")
            elif rotation:
                try:
                    for row in group.rows:
                        await missionbatch.verify_written(server, row, rotating=True)
                    copies = [row.output for row in group.rows]
                    group.notice, complete = await _installation_notice(
                        request, None, None, rotation, copies=copies,
                        launch=group.launch.output if group.launch else copies[-1], notify=False,
                        start_load=lambda name, operation: start_batch_load(request, server, group, name, operation))
                    if group.load_id:
                        for update in group.configs.values():
                            update.editor += "&load_id=" + group.load_id
                except Exception:
                    complete = False
                    group.notice = "Could not finish rotation. Check the server’s mission list."
            if complete and len(job.groups) == 1 and len(group.configs) == 1:
                target, update = next(iter(group.configs.items()))
                message = group.notice or _say_translate(request, UPDATES_WRITTEN,
                                                         name=", ".join(r.output for r in group.rows))
                _notice(request, f"{message} {target.filename} · {i18n.translate(request, update.status)}", ok=True)
                return RedirectResponse(update.editor, status_code=303)
        if not job.queue:
            job.phase = "confirm" if job.phase == "checking" else "done"
        return batch_page(request, job)

    @router.post(BATCH_PATH, dependencies=[Depends(session.csrf_protect)], name="foothold-batch-step")
    async def batch_step(request: Request):
        if not _allowed(request, CAPABILITY_WRITE):
            raise HTTPException(status_code=403)
        form = await request.form()
        token = _form_value(form, "batch_id")
        if not token or request.session.get("fh_batch") != token:
            raise HTTPException(status_code=409, detail="Mission review expired. Start a new review.")
        job = pending_batches.pop(token, None)
        if job is None:
            raise HTTPException(status_code=409, detail="This review step already ran or expired.")
        _cancel_eviction(batch_timers, token)
        request.session.pop("fh_batch", None)
        if form.get("cancel"):
            return RedirectResponse(mount.url(PICKER_PATH, app=request.app), status_code=303)
        servers = {_server_name(s): s for s in _scoped_servers(request)}
        for group in job.groups:
            server = servers.get(group.server)
            if server is None or (group.node, group.instance) != (_node_name(server), _instance_name(server)):
                raise _not_found(request)
        try:
            if job.phase == "select":
                job.select(_form_values(form, "mission_id"), form)
            elif job.phase == "confirm":
                if form.get("create") != "1":
                    return batch_page(request, job, CONFIRM_LOAD)
                for group in job.immediate:
                    preferences = _load_preferences(form, f"{group.launch.index}.")
                    server = servers[group.server]
                    if ((server.is_populated() and not preferences.choice) or
                            ((server.restart_pending or server.on_empty) and not preferences.replace_pending)):
                        return batch_page(request, job, CONFIRM_LOAD)
                    group.rotation.update(load_choice=preferences.choice, modify_mission=str(int(preferences.extensions)),
                                          replace_pending=str(int(preferences.replace_pending)))
                if await releases.latest() != job.release:
                    raise ValueError("Release changed. Review the missions again.")
                job.start("writing", _form_values(form, "replace_embedded"), _form_values(form, "keep_aircraft"),
                          _form_values(form, "keep_roster"), _form_values(form, "keep_scripts"),
                          _form_values(form, "allow_custom"))
        except (OSError, ValueError, RuntimeError) as exc:
            return batch_page(request, error=str(exc))
        return await advance_batch(request, job)

    @router.get(UPDATES_PATH, response_class=HTMLResponse, name="foothold-updates-preview")
    async def _updates_preview(request: Request):
        server, mission = await _update_selection(request, request.query_params)
        create = _config_selection(request, request.query_params)
        installed, installed_error = await _installed_sources(request, server, create) if create else ([], None)
        release = None
        source_digest = ""
        files_message = _sentence(UPDATES_NO_MANIFEST if mission else UPDATES_PICK_MISSION)
        try:
            release = await releases.latest()
            package = await _update_envelope(release) if mission else None
            if package is not None:
                envelope, _ = package
                data = await server.node.read_file(await missions.update_source(server, mission.path))
                match = filesupdate.match_source(envelope, data)
                if match is None:
                    files_message = _sentence(UPDATES_UNKNOWN)
                else:
                    target, source = match
                    source_digest = source.digest
                    files_message = _sentence(UPDATES_READY, family=target.family, version=source.version)
        except (OSError, RuntimeError, ValueError) as error:
            files_message = _sentence(UPDATES_FAILED, error=str(error))
        context = _chrome(
            request, crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
            page_title=i18n._("Create from mission") if create else UPDATES,
            create=create, installed=installed, installed_error=installed_error,
            assets=_mission_assets(release, create), server_name=_server_name(server), mission_name=mission.name if mission else "",
            updates_path=mount.url(UPDATES_PATH, app=request.app),
            editor_url=(_editor_url(request, server, mission) if mission else
                        mount.url(PICKER_PATH, app=request.app) + f"?{SERVER_PARAM}={_query_quote(_server_name(server))}"),
            release_url=f"{releases.RELEASE_URL}/tag/{release.tag}" if release else releases.RELEASE_URL,
            release=release, source_digest=source_digest, files_message=files_message, review=None,
            launch_status=load_status(request, _server_name(server), request.query_params.get("load_id")),
            server_param=SERVER_PARAM, mission_param=MISSION_PARAM,
            server_value=_server_name(server), mission_value=(mission.relative_path or mission.name) if mission else "",
            text={"files": UPDATES_FILES, "full": UPDATES_FULL, "catalog": UPDATES_CATALOG,
                  "copy": UPDATES_COPY, "review": UPDATES_REVIEW, "pick_zip": UPDATES_PICK_ZIP,
                  "note": UPDATES_DOWNLOAD_NOTE,
                  "back": RESTORE_CANCEL if mission else UPDATES_BACK},
        )
        return HTMLResponse(i18n.render(request, UPDATES_TEMPLATE, **context),
                            headers={"Cache-Control": "no-store"})

    @router.post(UPDATES_PATH, dependencies=[Depends(session.csrf_protect)], name="foothold-updates")
    async def _updates(request: Request):
        form = await request.form()
        server, mission = await _update_selection(request, form)
        create = _config_selection(request, form)
        url = _updates_url(request, server, mission or create)
        try:
            release = await releases.latest()
            if release.tag != _form_value(form, "release_tag"):
                _notice(request, UPDATES_CHANGED, ok=False)
                return RedirectResponse(url, status_code=303)
            action = _form_value(form, "update_action")
            if action == "files":
                if mission is None:
                    raise ValueError(UPDATES_PICK_MISSION)
                package = await _update_envelope(release)
                if package is None:
                    raise ValueError(UPDATES_NO_MANIFEST)
                envelope, asset = package
                source_path = await missions.update_source(server, mission.path)
                data = await server.node.read_file(source_path)
                match = filesupdate.match_source(envelope, data)
                if match is None or match[1].digest != _form_value(form, "source_digest"):
                    _notice(request, UPDATES_CHANGED, ok=False)
                    return RedirectResponse(url, status_code=303)
                payload = await releases.download(asset, max_bytes=filesupdate.MAX_PAYLOAD_BYTES)
                output = await asyncio.to_thread(filesupdate.build_copy, envelope, payload, data)
                if (await missions.update_source(server, mission.path) != source_path
                        or filesupdate.digest(await server.node.read_file(source_path)) != match[1].digest):
                    _notice(request, UPDATES_CHANGED, ok=False)
                    return RedirectResponse(url, status_code=303)
                result = await missions.install_files_copy(server, mission, release.tag, output)
            elif action in ("review", "mission"):
                name = _form_value(form, "mission_asset")
                if action == "mission":
                    reviewed = _form_value(form, "review_revision")
                    if not reviewed or request.session.get("foothold_download") != reviewed:
                        _notice(request, UPDATES_CONFIRM, ok=False)
                        return RedirectResponse(url, status_code=303)
                asset, plan = await _review_package(server, release, name, create)
                if action == "review":
                    return _download_review(request, server, mission, release, asset, plan,
                                            create=create, update_config=True)
                if plan.revision != reviewed:
                    _notice(request, UPDATES_CONFIRM, ok=False)
                    return RedirectResponse(url, status_code=303)
                add_rotation = _form_value(form, "add_rotation") == "1"
                rotation = await _resolve_rotation(request, form, server) if add_rotation else None
                if isinstance(rotation, RedirectResponse):
                    return rotation
                request.session.pop("foothold_download", None)
                filename = _form_value(form, "download_name", plan.name)
                update_config = _form_value(form, "update_config") == "1"
                use_options = _form_value(form, "use_options") == "1"
                options = {key[4:]: value for key in form if key.startswith("dcs.")
                           and (value := _form_value(form, key))} if use_options else {}
                copies, launch = {}, ""
                if _form_value(form, "use_profiles") == "1":
                    copies = await _profile_outputs(request, server, form, await _weather_catalog(server))
                    launch = (_form_value(form, "launch") if any(_load_options(form))
                              else next(reversed(copies)))
                    if launch not in copies:
                        raise ValueError("Select which mission to load.")
                warehouse_source = ""
                if _form_value(form, "keep_warehouses") == "1":
                    warehouse_source = _form_value(form, "warehouse_source")
                    try:
                        plan = await missionwarehouse.apply(server, plan, warehouse_source)
                    except missionwarehouse.SOURCE_ERRORS:
                        _notice(request, i18n.translate(request, i18n._(
                            "Warehouse source changed or is incompatible. Review the download again.")), ok=False)
                        return RedirectResponse(url, status_code=303)
                result, config = await missions.install_download(
                    server, plan, update_config=update_config, filename=filename, options=options, variants=copies)
                if copies and not result.ok:
                    raise ValueError(f"{result.path}: {result.error or result.status}")
                if result.status in ("invalid_name", "already_present"):
                    invalid = result.status == "invalid_name"
                    load_options = _load_options(form)
                    return _download_review(request, server, mission, release, asset, plan,
                                            filename=filename if invalid else posixpath.basename(result.path.replace("\\", "/")),
                                            update_config=update_config, invalid=invalid, options=options, use_options=use_options,
                                            create=create, add_rotation=add_rotation, load_options=load_options,
                                            warehouse_source=warehouse_source,
                                            preferences=_load_preferences(form) if load_options[1] else _LoadPreferences())
                if create and result.ok:
                    url = _picker_url(request, server)
                if result.ok and (update_config or add_rotation or copies):
                    load_id = await _installation_notice(
                        request, result, config, rotation, copies=copies, launch=launch,
                        start_load=lambda name, operation: start_batch_load(request, server, None, name, operation))
                    if update_config and (config is None or config.ok):
                        url = _editor_url(request, server, missions.ConfigTarget(missions.config_variant(plan.entry)))
                    if load_id:
                        url += "&load_id=" + load_id
                    return RedirectResponse(url, status_code=303)
            else:
                raise ValueError("Choose a mission update action.")
        except psycopg.errors.LockNotAvailable:
            _notice(request, i18n.translate(request, CONFIG_WRITE_LOCKED), ok=False)
        except (OSError, RuntimeError, ValueError) as error:
            _notice(request, _say_translate(request, UPDATES_FAILED, error=str(error)), ok=False)
        else:
            if result.ok:
                _notice(request, _say_translate(request, UPDATES_WRITTEN,
                                                name=posixpath.basename(result.path.replace("\\", "/"))), ok=True)
            elif result.status == "already_present":
                _notice(request, UPDATES_EXISTS, ok=False)
            else:
                _notice(request, _say_translate(request, UPDATES_FAILED, error=result.error or result.status), ok=False)
        return RedirectResponse(url, status_code=303)

    @router.get(PRESETS_PATH, response_class=HTMLResponse, name="foothold-presets-preview")
    async def _presets_preview(request: Request):
        server, mission = await _load_post_target(request, request.query_params, allow_config=True)
        target = await missions.read_saves(server, mission)
        if not target.present:
            return _redirect_editor(request, server, mission)
        removing = _form_value(request.query_params, "remove")
        confirmation = None
        try:
            names = await missions.list_presets(server, mission)
            saved = []
            for name in names:
                item = await missions.read_preset(server, mission, name)
                if item.present:
                    saved.append({"name": name, "revision": item.revision})
            confirmation = next((item for item in saved if item["name"] == removing), None)
        except (OSError, RuntimeError, ValueError) as error:
            _notice(request, _say_translate(request, PRESET_FAILED, error=str(error)), ok=False)
            return _redirect_editor(request, server, mission)
        presets_url = _editor_url(request, server, mission, path=PRESETS_PATH)
        context = _chrome(
            request, crumb=dashboard_page.crumb(dashboard_page.CRUMB_GROUP, i18n._("Setup"), TITLE),
            page_title=PRESETS, lead=PRESET_LEAD, editor_url=_editor_url(request, server, mission),
            presets_url=presets_url, presets_path=mount.url(PRESETS_PATH, app=request.app),
            presets=saved, confirmation=confirmation, can_add=len(saved) < 3,
            confirmation_text=_sentence(PRESET_REMOVING, name=removing) if confirmation else None,
            server_param=SERVER_PARAM, mission_param=_target_pair(mission)[0],
            server_value=_server_name(server), mission_value=_target_pair(mission)[1], target=target,
            text={"empty": PRESET_EMPTY, "save": PRESET_SAVE, "apply": PRESET_APPLY, "remove": PRESET_REMOVE,
                  "name": PRESET_NAME, "confirm": PRESET_CONFIRM, "back": RESTORE_CANCEL},
        )
        return HTMLResponse(i18n.render(request, PRESETS_TEMPLATE, **context),
                            headers={"Cache-Control": "no-store"})

    @router.post(PRESETS_PATH, dependencies=[Depends(session.csrf_protect)], name="foothold-presets")
    async def _presets(request: Request):
        form = await request.form()
        server, mission = await _load_post_target(request, form, allow_config=True)
        url = _editor_url(request, server, mission, path=PRESETS_PATH)
        name = _form_value(form, "preset_name").strip()
        action = _form_value(form, "preset_action")
        try:
            if action == "remove":
                preset = await missions.read_preset(server, mission, name)
                if not preset.present or preset.revision != _form_value(form, "preset_revision"):
                    raise ValueError(PRESET_CHANGED)
                await missions.remove_preset(server, preset)
                message = PRESET_REMOVED
            else:
                target = await missions.read_saves(server, mission)
                revision = _form_value(form, "config_revision")
                if not target.present or not revision or revision != target.revision:
                    raise ValueError(STALE_CONFIG)
                if action == "save":
                    result = await missions.save_preset(server, mission, name, target)
                    message = PRESET_SAVED
                elif action == "apply":
                    preset = await missions.read_preset(server, mission, name)
                    if not preset.present or preset.revision != _form_value(form, "preset_revision"):
                        raise ValueError(PRESET_CHANGED)
                    doc = configdoc.parse(target.text)
                    source = configdoc.parse(preset.text)
                    release = doc.stamps.get("release")
                    preset_release = source.stamps.get("release")
                    if release is not None and preset_release is not None and release.value == preset_release.value:
                        text = preset.text
                        message = PRESET_APPLIED
                    else:
                        metadata = await _read_display_metadata(server.node, target.path)
                        hidden = metadata.get("hidden_categories", ())
                        choices = _config_choices(doc, source, hidden)
                        if not choices:
                            raise ValueError(RESTORE_EMPTY)
                        text = _restore_selection(doc, source, choices, hidden)
                        message = PRESET_MATCHED
                    if text == target.text:
                        _notice(request, _say_translate(request, PRESET_UNCHANGED, name=name), ok=True)
                        return RedirectResponse(url, status_code=303)
                    result = await missions.write_target(server, mission, text, expected_revision=revision)
                else:
                    raise ValueError("Choose a preset action.")
                if not result.ok:
                    raise ValueError(STALE_CONFIG if result.status == "stale" else result.error or result.status)
        except psycopg.errors.LockNotAvailable:
            _notice(request, i18n.translate(request, CONFIG_WRITE_LOCKED), ok=False)
        except (OSError, RuntimeError, ValueError) as error:
            _notice(request, _say_translate(request, PRESET_FAILED, error=str(error)), ok=False)
        else:
            _notice(request, _say_translate(request, message, name=name), ok=True)
        return RedirectResponse(url, status_code=303)

    # A template review holds only the inspected Lua on the server, never the mission bytes.
    pending_configs = {}
    config_timers = {}

    @router.get(IMPORT_PATH, response_class=HTMLResponse, name="foothold-import-preview")
    async def _import_preview(request: Request):
        server, mission = await _load_post_target(request, request.query_params, allow_config=True)
        direct = isinstance(mission, missions.ConfigTarget)
        miz = direct and request.query_params.get("source") == "miz"
        needs_defaults = direct and not miz and not _mission_action(request, "mission_upload")
        bases = []
        base_error = ""
        try:
            if direct:
                current = await missions.read_saves(server, mission)
                source_revision = current.revision or ""
                if miz or (needs_defaults and not current.present):
                    installed, error = await _installed_sources(request, server, mission)
                    bases.extend(("miz:" + item["ref"], item["ref"]) for item in installed)
                    base_error = error or ""
                if needs_defaults and not current.present:
                    try:
                        release = await releases.latest()
                        bases.extend(("zip:" + asset.name, asset.name) for asset in _mission_assets(release, mission))
                    except (OSError, RuntimeError, ValueError):
                        base_error = i18n._("Published mission packages are unavailable.")
            else:
                _, _, source_revision = await missions.read_mission_defaults(server, mission)
        except (OSError, RuntimeError, ValueError):
            _notice(request, RESTORE_READ_FAILED, ok=False)
            return _redirect_editor(request, server, mission)
        choices = []
        seen = set()
        # A values-only import still needs the chosen instance's trusted base.
        single_create = needs_defaults and not current.present
        for candidate in ([server] if single_create else _scoped_servers(request)):
            name = _server_name(candidate)
            path = await missions.saves_path(candidate, mission)
            key = (_node_name(candidate), path.casefold())
            if key in seen:
                continue
            seen.add(key)
            try:
                existing = current if direct and candidate is server else await missions.read_saves(candidate, mission)
                needs_base = needs_defaults and not single_create and not existing.present
                choices.append({"name": name, "path": path,
                                "choice": None if needs_base else json.dumps([name, existing.revision]),
                                "status": i18n._("Needs mission defaults") if needs_base else
                                          IMPORT_EXISTS if existing.present else IMPORT_CREATE})
            except (OSError, RuntimeError, ValueError):
                choices.append({"name": name, "path": path, "choice": None, "status": IMPORT_TARGET_UNAVAILABLE})
        context = _import_context(request, server, mission, choices=choices, source_revision=source_revision,
                                  bases=bases, base_error=base_error, miz=miz)
        return HTMLResponse(i18n.render(request, IMPORT_TEMPLATE, **context),
                            headers={"Cache-Control": "no-store"})

    @router.post(IMPORT_PATH, dependencies=[Depends(_upload_limit), Depends(session.csrf_protect)], name="foothold-import")
    async def _import(request: Request):
        form = await request.form()
        server, mission = await _load_post_target(request, form, allow_config=True)
        direct = isinstance(mission, missions.ConfigTarget)
        base_ref = _form_value(form, "base") if direct else ""
        mode = _form_value(form, "import_mode")
        url = _editor_url(request, server, mission, path=IMPORT_PATH)
        selected = _form_values(form, "import_target")
        action = _form_value(form, "import_action")
        applying = action == "apply"
        miz = direct and mode in ("keep", "replace")
        source_kind = _form_value(form, "source")
        local_upload = mode == "template" or (miz and source_kind == "local_miz")
        variant = mission.variant if direct else missions.config_variant(mission.config_entry, mission.map)
        if miz:
            url += "&source=miz"
        scoped = {_server_name(item): item for item in _scoped_servers(request)}
        if ((miz and source_kind not in ("local_miz", "installed")) or not selected or len(selected) > len(scoped)
                or mode not in ("keep", "replace", "file", "template")
                or action not in ("review", "apply")):
            _notice(request, IMPORT_SELECT, ok=False)
            return RedirectResponse(url, status_code=303)
        targets = []
        seen = set()
        for entry in selected:
            try:
                selection = json.loads(entry)
                if not isinstance(selection, list) or len(selection) != 2:
                    raise ValueError("Invalid import target.")
                name, revision = selection
                if (not isinstance(name, str) or not name
                        or (revision is not None and
                            (not isinstance(revision, str) or re.fullmatch(r"[0-9a-f]{64}", revision) is None))):
                    raise ValueError("Invalid import target.")
            except (ValueError, TypeError):
                _notice(request, IMPORT_SELECT, ok=False)
                return RedirectResponse(url, status_code=303)
            if name not in scoped:
                raise _not_found(request)
            candidate = scoped[name]
            path = await missions.saves_path(candidate, mission)
            key = (_node_name(candidate), path.casefold())
            if key not in seen:
                seen.add(key)
                targets.append((candidate, revision, path))
        multi = len(targets) > 1
        try:
            entry = ""
            source_name = ""
            if local_upload:
                if not _mission_action(request, "mission_upload") or not _allowed(request, CAPABILITY_WRITE):
                    raise HTTPException(status_code=403, detail="Mission upload is unavailable.")
                base_ref = ""
                if applying:
                    source_revision = _form_value(form, "source_revision")
                    if request.session.get("foothold_miz") != source_revision or source_revision not in pending_configs:
                        raise ValueError(IMPORT_STALE_SOURCE)
                    source_name, entry, source_text = pending_configs[source_revision]
                elif mode == "template":
                    target = missions.ConfigTarget(variant)
                    source_name, _, document = await _uploaded_config(form, False, target)
                    entry, source_text = f"l10n/DEFAULT/{target.filename}", document.text
                    source_revision = secrets.token_urlsafe(24)
                else:
                    plan, _ = await _inspect_mission_file(server, form)
                    source_name, entry, source_text = plan.name, plan.entry, plan.defaults
                    source_revision = plan.revision
                    del plan
            elif miz:
                if not base_ref.startswith("miz:"):
                    raise ValueError("Choose an installed Foothold mission.")
                installed = await _resolve_mission(request, server, base_ref[4:])
                entry, source_text, source_revision = await missions.read_mission_defaults(server, installed)
                source_name = base_ref[4:]
            elif direct:
                if base_ref:
                    if len(targets) != 1 or _server_name(targets[0][0]) != _server_name(server) or targets[0][1] is not None:
                        raise ValueError(IMPORT_STALE)
                elif any(revision is None for _, revision, _ in targets):
                    raise ValueError("A missing Config needs trusted mission defaults.")
                if multi:
                    # The uploaded Lua supplies the values. Each destination checks its own revision below.
                    source_text, source_revision = None, _form_value(form, "source_revision")
                else:
                    source_text, source_revision = await _file_base(request, server, mission, base_ref)
            else:
                entry, source_text, source_revision = await missions.read_mission_defaults(server, mission)
        except (OSError, RuntimeError, ValueError) as error:
            _notice(request, _say_translate(request, IMPORT_FAILED, error=str(error)) if direct else RESTORE_READ_FAILED, ok=False)
            return RedirectResponse(url, status_code=303)
        if (applying or (not miz and not local_upload and not base_ref)) and source_revision != _form_value(form, "source_revision"):
            _notice(request, IMPORT_STALE_SOURCE, ok=False)
            return RedirectResponse(url, status_code=303)
        source = None
        if source_text is not None:
            try:
                source = configimport.read_config(source_text)
                source_text = source.text
            except ValueError as error:
                _notice(request, _say_translate(request, IMPORT_FAILED, error=str(error)), ok=False)
                return RedirectResponse(url, status_code=303)
        if miz or mode == "template":
            ww2 = variant == "WW2"
            if (missions.config_variant(entry) != variant or not source.sections
                    or "FootholdLocale" not in source or ("Era" in source) == ww2
                    or ("AllowedWW2Planes" in source) != ww2):
                _notice(request, i18n.translate(request, "Choose a mission matching this Config type."), ok=False)
                return RedirectResponse(url, status_code=303)
        filename = encoded = ""
        incoming = None
        if mode == "file":
            try:
                filename, encoded, incoming = await _uploaded_config(form, applying, source or mission)
            except (OSError, RuntimeError, ValueError, OverflowError) as error:
                _notice(request, _say_translate(request, IMPORT_FAILED, error=str(error)), ok=False)
                return RedirectResponse(url, status_code=303)
        identity = [url, source_revision, base_ref, source_kind if miz else "", mode, filename, encoded, selected,
                    [(_node_name(candidate), path) for candidate, _, path in targets]]
        review_id = sha256(json.dumps(identity).encode()).hexdigest()
        if applying and request.session.pop("foothold_import", None) != review_id:
            _notice(request, IMPORT_SELECT, ok=False)
            return RedirectResponse(url, status_code=303)
        if applying and local_upload:
            pending_configs.pop(source_revision, None)
            _cancel_eviction(config_timers, source_revision)
            request.session.pop("foothold_miz", None)
        results, plans = [], []
        for index, (candidate, revision, path) in enumerate(targets):
            name = _server_name(candidate)
            ok = False
            skipped = []
            try:
                current = await missions.read_saves(candidate, mission)
                if current.revision != revision or current.present != (revision is not None):
                    message = IMPORT_STALE
                else:
                    parse_previous = configdoc.parse if mode == "replace" else configimport.read_config
                    previous = parse_previous(current.text) if current.present else None
                    text = source_text
                    if mode == "file":
                        base = previous or source
                        if multi and previous and (("Era" in previous) != ("Era" in incoming)
                                                   or ("AllowedWW2Planes" in previous) != ("AllowedWW2Planes" in incoming)):
                            raise ValueError("The Config type does not match the selected file.")
                        metadata = await _read_display_metadata(candidate.node, path)
                        hidden = metadata.get("hidden_categories", ())
                        differences = _config_choices(base, incoming, hidden)
                        chosen = differences
                        if applying and not multi:
                            requested = set(_form_values(form, f"value.{index}"))
                            chosen = [item for item in differences if str(item.start) in requested]
                            if len(chosen) != len(requested):
                                raise ValueError(IMPORT_STALE)
                            if not chosen and current.present:
                                results.append(dict(name=name, path=path, message=IMPORT_NO_VALUES, ok=True,
                                                    editor=_editor_url(request, candidate, missions.ConfigTarget(variant))))
                                continue
                        text = _restore_selection(base, incoming, chosen, hidden, skipped=skipped)
                    elif mode in ("keep", "template"):
                        text = missions.merged_config(entry, source, previous, "")
                    if not applying:
                        if multi:
                            era_change = None
                            if mode == "file" and previous and "Era" in previous:
                                before = previous.setting("Era").value
                                after = configdoc.parse(text).setting("Era").value
                                if before != after:
                                    era_change = (before, after)
                            changed = not current.present or text != current.text
                            plans.append(dict(name=name, path=path, index=index, present=current.present,
                                              changed=changed, differences=[], skipped=skipped, era_change=era_change))
                            continue
                        if mode != "file":
                            proposed = source if text == source_text else configdoc.parse(text)
                            differences = list(_mission_differences(previous, proposed))
                        plans.append(dict(name=name, path=path, index=index, present=current.present,
                                          changed=bool(differences or not current.present) if mode == "file" else text != current.text,
                                          differences=differences, skipped=skipped))
                        continue
                    if current.present and text == current.text:
                        message, ok = IMPORT_UNCHANGED, True
                    else:
                        result = await missions.write_updated_config(candidate, mission, current, text,
                                                                     previous=previous, values_only=mode == "file",
                                                                     remember=mode != "file")
                        ok = result.ok
                        if ok:
                            message = IMPORT_READY if current.present else i18n._("Created")
                        elif result.status in ("stale", "already_present"):
                            message = IMPORT_STALE
                        else:
                            message = _say_translate(request, IMPORT_FAILED, error=result.error or result.status)
            except psycopg.errors.LockNotAvailable:
                message = i18n.translate(request, CONFIG_WRITE_LOCKED)
            except (OSError, RuntimeError, ValueError) as error:
                message = _say_translate(request, IMPORT_FAILED, error=str(error))
            edit = _editor_url(request, candidate, missions.ConfigTarget(variant)) if ok else ""
            if applying and ok and not multi:
                notice = i18n.translate(request, message)
                if skipped:
                    notice += " · " + i18n.translate(request, i18n._("Skipped hidden or locked settings")) + " · " + ", ".join(skipped)
                _notice(request, notice, ok=True)
                return RedirectResponse(edit, status_code=303)
            results.append({"name": name, "path": path, "message": message, "ok": ok, "editor": edit,
                            "skipped": skipped if ok else []})
        if not applying and not results:
            if local_upload:
                previous_source = request.session.get("foothold_miz")
                pending_configs.pop(previous_source, None)
                _cancel_eviction(config_timers, previous_source)
                if len(pending_configs) >= 32:
                    _notice(request, i18n.translate(request, "Too many open reviews. Try again shortly."), ok=False)
                    return RedirectResponse(url, status_code=303)
                request.session["foothold_miz"] = source_revision
                pending_configs[source_revision] = (source_name, entry, source_text)
                _schedule_eviction(pending_configs, config_timers, source_revision)
            request.session["foothold_import"] = review_id
            review = dict(plans=plans, mode=mode, selected=selected, filename=filename, encoded=encoded,
                          multi=multi, source_kind=source_kind,
                          changed=any(plan["changed"] for plan in plans))
            context = _import_context(request, server, mission, source_revision=source_revision,
                                      review=review, filename=source_name or filename, base=base_ref, miz=miz, entry=entry)
            return HTMLResponse(i18n.render(request, IMPORT_TEMPLATE, **context),
                                headers={"Cache-Control": "no-store"})
        context = _import_context(request, server, mission, results=results, filename=source_name or filename, base=base_ref, miz=miz, entry=entry)
        return HTMLResponse(i18n.render(request, IMPORT_TEMPLATE, **context),
                            headers={"Cache-Control": "no-store"})

    return router


def _router() -> APIRouter:
    return add_routes(APIRouter())


def register_pages(ui) -> None:
    declare()
    ui.register_pages(OWNER, _router(), nav=nav_items(), capabilities=capabilities(),
                      templates=TEMPLATE_DIR)


declare()
