"""The public site's radar page: the live moving map over one site's servers.

WHAT THE PAGE IS. It is the AWACS scope the mock at ``mockups/radar/`` draws — a dark scope with
chevron tracks, a velocity vector and an ageing dot trail on each, a hover card, a server picker, a
zulu clock, layer switches and a status strip — ported onto the real page and fed by THIS site's
own servers. It ships none of the mock's invented data: the frame on the wire is
:meth:`~services.radar.service.RadarService.frame_for`'s, already cut to what the connection may
see by :func:`services.radar.fog.filter_frame`.

THE TRANSPORT IS SERVER-SENT EVENTS, over ``text/event-stream`` with the anti-buffer headers the
dashboard's live stream uses (:data:`services.webservice.pages.live.HEARTBEAT_FRAME`'s own shape).
The frame contract is the one :meth:`RadarService.snapshot` publishes: ``e`` (epoch), ``st``
(state), ``age``, ``k`` (keyframe), ``u`` (tracks), ``g`` (gone ids), ``w`` (weapons) and ``m``
(the manifest's extent, on a keyframe only), with ``fog`` (the rule in force) added here. Every
frame's ``data`` is ONE line of JSON, so no newline inside it can break the framing.

THE FIRST FRAME OF EVERY CONNECTION IS A KEYFRAME, whatever ``Last-Event-ID`` carried: a reconnecting
browser redraws from a full picture rather than trusting a delta it may have missed. An epoch change
(the mission reloaded, the reader reconnected) is sent as a keyframe too, and the client wipes what
it held because ``e`` moved. Past the cap a client still receives its keyframe and the stream then
closes cleanly after a ``retry:`` line rather than queueing behind a slot it will never get.

WHO SEES WHICH TRACK is :func:`services.radar.fog.filter_for`'s answer, resolved ONCE per connection
from the request's own identity and the mission's ``optionsView``; the page never decides. An
anonymous visitor under ``optview_allies`` therefore receives no track at all, and the strip says
which rule produced the picture (:data:`Filter.label`).

THE TILES ARE THE OPINIONATED ONE. The manifest's fixed-zoom quadtree is served read-only from
``<install>/radar/<theatre>/<z>/<tx>/<ty>.png``; the route admits only a level the manifest lists and
an in-range tile index (never a value from the request used to build a path), caches them
``immutable`` and answers ``404`` for anything else. A site with no built tiles draws the outline and
the strip's own "map assets not built" instead of an empty square.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, Response, StreamingResponse

from core import ServiceRegistry, Status
from .. import i18n, sites, site_pages, site_reads
from ..site_pages import NAV_PATHS, identity, pool, render_site_page, resolve_site, site_url
from services.radar import bullseye as radar_bullseye
from services.radar import fog
from services.radar.grid import covered_bounds, read_manifest, tile_path, valid_tile
from services.radar.service import RadarService, empty_payload, OFFLINE, CLOSED

__all__ = [
    "NAV_ID",
    "TEMPLATE",
    "RADAR_PATH",
    "STREAM_PATH",
    "TILES_PATH",
    "SERVER_PARAM",
    "FRAME_EVENT",
    "HEARTBEAT_FRAME",
    "DEFAULT_REFRESH_SECONDS",
    "map_extent",
    "manifest_for",
    "server_cells",
    "mission_cell",
    "viewer_of",
    "mission_view_of",
    "policy_of",
    "page_model",
    "frame_payload",
    "event_stream",
    "add_route",
    "stream_route",
    "tile_route",
]

log = logging.getLogger(__name__)

#: this page's id in ``site_pages.NAV_PATHS`` (its path inside a site is that table's ``"/radar"``).
NAV_ID = "radar"

TEMPLATE = "site_radar.html"

#: the page, its stream and its tiles, all built under the site's prefix. The tiles carry the
#: manifest's own ``(level, tx, ty)`` as three integer segments, so a non-numeric address is not this
#: route at all and no request value ever becomes a path component.
RADAR_PATH = NAV_PATHS[NAV_ID]
STREAM_PATH = f"{RADAR_PATH}/stream"
TILES_PATH = f"{RADAR_PATH}/tiles/{{level:int}}/{{tx:int}}/{{ty:int}}"

#: the query parameter that picks one server of the site: the picker's own value.
SERVER_PARAM = "server"

#: the SSE event that carries a frame; a delta and a keyframe travel the SAME event, cut to the
#: viewer, so the client switches on ``k`` rather than on the event name.
FRAME_EVENT = "frame"

#: a comment frame every heartbeat, so a proxy or the server does not cut an idle stream.
HEARTBEAT_FRAME = ": ping\n\n"

DEFAULT_REFRESH_SECONDS = 1.0
HEARTBEAT_SECONDS = 15.0
#: how often an open connection re-resolves its viewer: a role granted or revoked mid-session, or a
#: bot that was still starting when the page reconnected, changes the rule without a reload.
VIEWER_REFRESH_SECONDS = 30.0

#: what the strip prints while the base map's tiles are missing: the bake runs in the background,
#: so the sentence has to say that the picture arrives by itself.
NO_TILES = i18n._("Base map tiles are being built - they appear here once ready")
#: the strip's sentence when the theatre has no manifest at all AND no service to build one.
NO_MANIFEST = i18n._("No map assets for this theatre yet")
#: the strip's sentence when the radar service is not running in this process.
NOT_READY = i18n._("Radar is not running")
#: why nothing will be built: the page keeps offering the picture, so it must say who builds it.
NO_SERVICE = i18n._("The radar service is not running on this node, so no map tiles are being built")
#: the strip's sentence when the selected server is not running a mission: nothing is missing and
#: nothing is being built, there is simply nothing to draw yet
NO_MISSION = i18n._("No mission is running on this server")
#: the message band over a paused mission's map, and the sentence for a server that is not running
PAUSED_SENTENCE = i18n._("The server is paused")
NOT_RUNNING = i18n._("The server is not running")

#: the mission clock's absent-value spelling: no mission or no clock must never read 00:00:00
ABSENT = "\u2014"

#: one tile is 256 px, immutably cached for a year: the bake never rewrites an address in place.
#: A day, not a year: tiles are regenerated when a theatre is re-baked, and an immutable
#: response outlives the map it describes.
TILE_CACHE = "public, max-age=86400"


# ------------------------------------------------------------------------------- what feeds the page

def _radar_service() -> Any | None:
    """The running :class:`RadarService`, or ``None`` when this process carries none."""
    try:
        return ServiceRegistry.get(RadarService)
    except Exception:  # noqa: BLE001 - a build without the service serves an empty picture
        return None


def _settings(app: Any, server: Any = None) -> dict:
    """The radar settings in force for *server* (``radar.yaml``), or ``{}``.

    The web service loads ``webservice.yaml``, not this document, so the application alone holds
    nothing: the values have to be asked of the radar service that did load them. An explicitly
    installed ``webui_radar_settings`` (a test, the render harness) wins, and a missing service is
    an empty mapping — never an exception from a readout.
    """
    held = getattr(getattr(app, "state", None), "webui_radar_settings", None)
    if held:
        return dict(held)
    service = _radar_service()
    reader = getattr(service, "page_settings", None) if service is not None else None
    if reader is None:
        return {}
    try:
        return dict(reader(server) or {})
    except Exception:  # noqa: BLE001 - a settings read is never a page fault
        log.debug("radar: the page could not read radar.yaml", exc_info=True)
        return {}


def policy_of(app: Any, server: Any = None) -> fog.Policy:
    """The ``viewers:`` policy in force for this request, from the radar settings."""
    return fog.Policy.from_config(_settings(app, server))


def _install_root(request: Request) -> Any:
    """The directory the baked tiles live under (``<install>/<theatre_assets>``), or ``None``."""
    from pathlib import Path

    state = getattr(getattr(request.app, "state", None), "webui_radar_tiles", None)
    if state is not None:
        return Path(state)
    root = getattr(getattr(request.app, "state", None), "webui_install_dir", None)
    if root is None:
        # the console's config dir sits inside the installation; its parent is the root
        config = getattr(getattr(request.app, "state", None), "webui_config_dir", None)
        if config is None:
            return None
        root = Path(config).parent
    # the service bakes into services/radar.yaml's ``theatre_assets``; both sides read one value
    assets = str(_settings(request.app).get("theatre_assets") or "radar")
    return Path(root) / assets


def _select_server(resolved: Any, wanted: Any) -> Any | None:
    """The server of *resolved* the request names, else the one the page opens on; ``None`` if
    absent.

    The default is the first RUNNING server in the picker's own order (the names sorted, as
    ``server_cells`` lists them); with no server running, the first server in that order. A
    paused mission is not running, so a single running server is chosen over a paused one that
    sorts before it.
    """
    live = sites.live_servers()
    names = sorted(str(name) for name in (getattr(resolved, "servers", ()) or ()))
    if wanted:
        token = str(wanted)
        return live.get(token) if token in names else None
    members = [live[name] for name in names if name in live]
    running = [server for server in members if _status_of(server) == "running"]
    return next(iter(running or members), None)


def manifest_for(server: Any, root: Any = None) -> dict:
    """The tile manifest of *server*'s theatre; ``{}`` when that theatre has no baked manifest.

    A mission that names a theatre gets exactly that theatre's manifest or none: another theatre's
    picture is a different grid, so falling back to it would draw the tracks in the wrong place. Only
    a server whose mission names no theatre at all falls back to Caucasus.

    The manifest is read from the theatre's own tile directory — it is generated there by the bake,
    beside the tiles it describes, and exists only once that theatre has been baked.
    """
    theatre = ""
    mission = getattr(server, "current_mission", None) if server is not None else None
    if mission is not None:
        theatre = str(getattr(mission, "map", "") or "").strip()
    if not theatre:
        theatre = "Caucasus"
    if root is None:
        return {}
    return read_manifest(Path(root), theatre) or {}


def map_extent(manifest: dict) -> dict:
    """The wire shape of the manifest's extent, as the client projects against it."""
    if not manifest:
        return {}
    # the theatre's own rectangle when the bake stored one: the square it was drawn into is
    # larger, and fitting the square leaves the map in a corner with empty space around it
    bounds = manifest.get("bounds") or covered_bounds(manifest)
    origin = manifest["origin"]
    return {
        "z": max(manifest.get("levels") or [0]),
        "imgW": 0,
        "imgH": 0,
        "originX": origin["x"],
        "originY": origin["z"],
        "worldW": manifest["extent"],
        "bbox": [bounds["min_z"], bounds["min_x"], bounds["max_z"], bounds["max_x"]],
        "levels": list(manifest.get("levels") or []),
        "tile_px": manifest.get("tile_px", 256),
        "theatre": str(manifest.get("theatre_id") or ""),
        # the cutter's recipe: tiles are served immutable, so the address of a tile has to change
        # when the map under it does, or a browser keeps yesterday's coast under today's airfields
        "recipe": manifest.get("recipe") or 0,
    }


def server_cells(resolved: Any) -> list[dict]:
    """The picker's rows: the site's own servers, the fleet's flying count on each."""
    live = sites.live_servers()
    cells: list[dict] = []
    for name in sorted(str(n) for n in (getattr(resolved, "servers", ()) or ())):
        server = live.get(name)
        flying = len(getattr(server, "players", {}) or {}) if server is not None else 0
        cells.append({"id": name, "name": name, "flying": flying, "on": server is not None})
    return cells


def _status_of(server: Any) -> str:
    """The server's status as a lower-case word, or ``""`` when the server carries none."""
    status = getattr(server, "status", None) if server is not None else None
    if status is None:
        return ""
    name = getattr(status, "name", None)
    if isinstance(name, str) and name:
        return name.strip().lower()
    if isinstance(status, Status):
        return status.name.lower()
    return str(getattr(status, "value", status)).strip().lower()


def _current_clock(server: Any) -> str:
    """The radar service's current telemetry clock for *server*, or ``""`` when it has none."""
    service = _radar_service()
    reader = getattr(service, "current_clock", None) if service is not None else None
    if reader is None:
        return ""
    try:
        return str(reader(server) or "")
    except Exception:  # noqa: BLE001 - a clock read is never a page fault
        log.debug("radar: the page could not read the telemetry clock", exc_info=True)
        return ""


def mission_cell(server: Any) -> dict:
    """The strip's mission: its name, theatre and the zulu clock, from the live mission.

    The clock is the mission's CLOCK, not its elapsed time: ``mission_time`` counts seconds since
    the start, so ``date + start_time + mission_time`` is the moment in the mission's own day. The
    server page reads it through the same helper — one spelling of the clock in both places — but
    the radar page prefers the telemetry's own clock when the service has it.
    """
    mission = getattr(server, "current_mission", None) if server is not None else None
    if mission is None:
        return {"name": "", "theatre": "", "clock": ABSENT, "players": 0}
    clock = _current_clock(server)
    if not clock:
        clock = site_reads.mission_clock(mission).get("time") or ""
    return {
        "name": str(getattr(mission, "name", "") or ""),
        "theatre": str(getattr(mission, "map", "") or ""),
        "clock": clock or ABSENT,
        "players": len(getattr(server, "players", {}) or {}),
    }


def tile_state(root: Any, manifest: dict) -> str:
    """``ready`` / ``building`` / ``none`` — what the page may promise about the base map.

    A manifest says which grid the theatre uses, NOT that anything was drawn: the shipped manifest
    makes every theatre's extent known before a single tile exists. The coarsest tile on disk is
    the one piece of evidence that a bake got far enough to show a picture, so the page asks the
    filesystem — through the same path helper the tile route serves from — and never the manifest.
    """
    if not manifest:
        return "none"
    if root is None:
        return "building"
    from pathlib import Path

    try:
        probe = tile_path(Path(root), manifest, 0, 0, 0)
    except Exception:  # noqa: BLE001 - an unreadable manifest promises nothing
        return "building"
    return "ready" if probe.is_file() else "building"


async def viewer_of(request: Request, resolved: Any, db: Any, server: Any) -> fog.Viewer:
    """The :class:`~services.radar.fog.Viewer` this request's identity describes.

    Anonymous when there is no identity; signed-in when there is one but no slot; slotted when one
    of the viewer's own UCIDs sits in an ACTIVE slot on *server*. The rule that a spectator is not
    slotted lives in :func:`services.radar.fog.viewer_for_player` — this only finds the player.
    """
    who = identity(request)
    name = str(getattr(who, "name", "") or "")
    if who is None:
        return fog.Viewer(kind=fog.ANONYMOUS)
    ucids: list[str] = []
    if db is not None:
        try:
            ucids = await site_reads.my_ucids(resolved, db, getattr(who, "subject", ""))
        except Exception:  # noqa: BLE001 - an unreadable link is a spectator, not an error
            ucids = []
    owned = set(ucids)
    players = getattr(server, "players", {}) if server is not None else {}
    base = fog.Viewer(kind=fog.SIGNED_IN, name=name)
    for player in (players or {}).values():
        if str(getattr(player, "ucid", "")) in owned:
            unit_id = getattr(player, "unit_id", 0) or 0
            base = fog.viewer_for_player(player, unit_ids=(unit_id,), name=name)
            break
    # the controller grant is decided here, on the identity's live roles and UCIDs, because it is
    # the one rule that widens past the mission's own F10 view
    granted = fog.grant_side(getattr(who, "roles", ()) or (), ucids, policy_of(request.app, server))
    if granted is not None:
        # a side grant names the side the controller works for, not the side they are slotted on
        side = granted if granted in fog.SLOT_SIDES else base.side
        return fog.Viewer(kind=fog.GCI, side=side, unit_ids=base.unit_ids, name=name)
    return base


def mission_view_of(server: Any) -> fog.MissionView:
    """The mission's stored F10 view, normalised — the ceiling every filter reads."""
    mission = getattr(server, "current_mission", None) if server is not None else None
    return fog.mission_view(
        getattr(mission, "options_view", None),
        getattr(mission, "options_view_extended", None),
        server=str(getattr(server, "name", "") or ""),
    )


# ------------------------------------------------------------------------------------ the frames

def _for_server(href: str, server: Any) -> str:
    """*href* carried with the server it belongs to.

    A site can serve several servers, and the tiles and the stream are per server: without the name
    in the address both fall back to the site's FIRST server, which is how a Persian Gulf mission
    came to be drawn over a Caucasus base map while its own airfields sat on top.
    """
    name = str(getattr(server, "name", "") or "")
    if not name:
        return href
    return f"{href}?{SERVER_PARAM}={quote(name)}"


def page_model(resolved: Any, server: Any, rule: fog.Filter, manifest: dict, root: Any = None,
               bullseyes: dict | None = None) -> dict:
    """Everything the page's first paint needs, composed from the reads — pure enough to pin."""
    extent = map_extent(manifest)
    state = tile_state(root, manifest)
    service_on = _radar_service() is not None
    mission = mission_cell(server)
    mission_obj = getattr(server, "current_mission", None) if server is not None else None
    has_mission = mission_obj is not None and bool(str(mission.get("name") or "").strip())
    status = _status_of(server)
    paused_mission = has_mission and status == "paused"
    running = status in ("", "running")
    map_visible = has_mission and (running or paused_mission)
    paused_sentence = PAUSED_SENTENCE if paused_mission else ""
    # a server with no mission is not a server whose tiles are being built: saying so sends the
    # reader looking for a bake that has nothing to do with what they are waiting for
    if not map_visible:
        state = "none"
        if not has_mission:
            sentence = NO_MISSION if running else NOT_RUNNING
        else:
            sentence = NOT_RUNNING
    elif paused_mission:
        sentence = PAUSED_SENTENCE
    elif state == "ready":
        sentence = ""
    elif not service_on:
        sentence = NO_SERVICE
    elif state == "building":
        sentence = NO_TILES
    else:
        sentence = NO_MANIFEST
    if not map_visible:
        mission = dict(mission, clock=ABSENT)
    return {
        "servers": server_cells(resolved),
        "mission": mission,
        "fog": rule.label,
        "server": str(getattr(server, "name", "") or ""),
        "extent": extent,
        "airbases": list(manifest.get("airbases") or []),
        "towns": list(manifest.get("towns") or []),
        "bullseyes": dict(bullseyes or {}),
        "has_tiles": state == "ready",
        "tiles_state": state,
        "service_on": service_on,
        "no_tiles_sentence": sentence,
        "map_visible": map_visible,
        "paused_sentence": paused_sentence,
        "stream_href": _for_server(site_url(resolved, STREAM_PATH), server),
        "tiles_href": _for_server(site_url(resolved, f"{RADAR_PATH}/tiles"), server),
        "server_param": SERVER_PARAM,
    }


async def frame_payload(app: Any, resolved: Any, server: Any, rule: fog.Filter, *,
                        keyframe: bool, known: set[int]) -> dict:
    """One filtered frame: the radar service's snapshot cut to what *rule* may send."""
    service = _radar_service()
    mission = getattr(server, "current_mission", None) if server is not None else None
    if service is None:
        payload = empty_payload(OFFLINE, keyframe=keyframe)
    else:
        try:
            frame = await service.frame_for(server, keyframe=keyframe)
            payload = dict(getattr(frame, "payload", None) or empty_payload(OFFLINE, keyframe=keyframe))
        except Exception:  # noqa: BLE001 - a broken pull is an empty picture, never a 500
            log.debug("Radar: frame_for failed for %s; sending an empty frame.",
                      getattr(server, "name", ""), exc_info=True)
            payload = empty_payload(OFFLINE, keyframe=keyframe)
    # the clock rides on every frame so a refresh, a reconnect or a throttled tab cannot drift;
    # the telemetry's own clock wins and the 1-minute mission clock is only the fallback
    clock = str(payload.get("clock") or "")
    if mission is None:
        clock = ""
    elif not clock:
        clock = site_reads.mission_clock(mission).get("time") or ""
    payload["clock"] = clock
    payload["mission"] = mission is not None
    # ... and so does the theatre: the tiles under the tracks belong to the first paint's manifest,
    # so a mission loaded on another map is a different picture, not a moved one. The page reloads
    # itself when this stops matching what it booted with.
    payload["theatre"] = str(getattr(mission, "map", "") or "")
    return fog.filter_frame(payload, rule, known=known)


def _event(name: str, payload: dict) -> str:
    """One SSE event: ``event:`` line, one-line JSON ``data:`` line, blank line."""
    return f"event: {name}\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"


def _frame_interval(app: Any, server: Any = None) -> float:
    """How often the page asks for a frame: the reader's own publish rate, not a second opinion.

    The stream used to poll on the web service's ``dashboard.refresh_seconds`` — a different
    document — so a reader publishing at 1 Hz was drawn at 0.5 Hz and the mission clock skipped a
    second at a time. One rate, stated once.
    """
    try:
        hz = float(_settings(app, server).get("publish_hz") or 1)
    except (TypeError, ValueError):
        hz = 1.0
    return min(max(1.0 / hz if hz > 0 else 1.0, 0.2), 5.0)


async def event_stream(app: Any, resolved: Any, server: Any, rule: fog.Filter,
                       *, refresh: float = DEFAULT_REFRESH_SECONDS,
                       registry: Any = None,
                       rule_of: Callable[[], Awaitable[fog.Filter]] | None = None,
                       ) -> AsyncIterator[str]:
    """The connection's frames, forever: a keyframe first, then a delta whenever the picture moves.

    The generator owns nothing the caller does not release: the caller takes one
    :class:`~services.webservice.pages.live.LiveRegistry` slot before iterating and returns it in its
    own ``finally``. Past the cap the caller passes ``registry=None`` and the generator answers ONE
    keyframe and then a ``retry:`` line, closing the stream.

    ``rule_of`` re-resolves the viewer behind the connection. It is asked once every
    :data:`VIEWER_REFRESH_SECONDS`; a rule that changed is adopted, ``known`` is cleared and the next
    frame is a keyframe — the keyframe is what removes what the page already holds (it empties its
    lists on ``k``), and the cleared ``known`` delivers tracks a re-widened rule now allows.
    """
    known: set[int] = set()
    if registry is None:
        payload = await frame_payload(app, resolved, server, rule, keyframe=True, known=known)
        yield _event(FRAME_EVENT, payload)
        yield "retry: 30000\n\n"
        return
    last_epoch: int | None = None
    last_hash: str | None = None
    waited = 0.0
    since_viewer = 0.0
    keyframe = True
    while True:
        if rule_of is not None and since_viewer >= VIEWER_REFRESH_SECONDS:
            since_viewer = 0.0
            try:
                fresh = await rule_of()
            except Exception:  # noqa: BLE001 - a failed resolution keeps the rule in force
                log.debug("Radar: an open connection's viewer could not be re-resolved.",
                          exc_info=True)
                fresh = rule
            if fresh != rule:
                rule = fresh
                known.clear()
                keyframe = True
        payload = await frame_payload(app, resolved, server, rule, keyframe=keyframe, known=known)
        epoch = payload.get("e")
        if last_epoch is not None and epoch != last_epoch and not payload.get("k"):
            # the epoch moved under a delta: the reader reset, so send the full picture instead
            payload = await frame_payload(app, resolved, server, rule, keyframe=True, known=known)
        digest = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        if keyframe or epoch != last_epoch or digest != last_hash:
            yield _event(FRAME_EVENT, payload)
            last_epoch, last_hash = payload.get("e"), digest
            waited = 0.0
        keyframe = False
        try:
            await asyncio.sleep(refresh)
        except asyncio.CancelledError:
            return
        waited += refresh
        since_viewer += refresh
        if waited >= HEARTBEAT_SECONDS:
            yield HEARTBEAT_FRAME
            waited = 0.0


# ------------------------------------------------------------------------------------ the routes

def _switch_on(resolved: Any) -> bool:
    """Whether this page exists here: the site's menu links to it (its own one gate)."""
    return site_pages.page_offered(NAV_ID) and bool(
        getattr(resolved, "page_enabled", lambda _id: False)(NAV_ID))


def _not_found(request: Request, site: Any, resolved: Any) -> HTMLResponse:
    """The site's not-found answer for a radar address this connection will not be served."""
    model = {"servers": [], "mission": {"name": "", "theatre": "", "clock": ABSENT, "players": 0},
             "fog": fog.LABELS[fog.MAP], "server": "", "extent": {}, "has_tiles": False,
             "no_tiles_sentence": NO_TILES, "map_visible": False, "paused_sentence": "",
             "stream_href": site_url(resolved, STREAM_PATH),
             "tiles_href": site_url(resolved, f"{RADAR_PATH}/tiles"), "server_param": SERVER_PARAM}
    return render_site_page(request, site, TEMPLATE, active=NAV_ID, resolved=resolved,
                            model=model, status_code=404)


async def _bullseyes_of(server: Any) -> dict:
    """The RUNNING mission's bullseyes, or none: the layer is drawn, it never decides the page.

    The file is taken from the mission DCS reports, never from the server's mission list:
    ``get_current_mission_file()`` falls back to the next entry in that list when the running
    mission has no path, which is a guess about the FUTURE — it answers with a mission that has not
    been loaded and whose bullseye belongs to another map. A wrong bullseye is worse than none.

    A missing layer is a data question, not a page fault, so it never raises — but it is logged,
    because "no bullseye appears" with nothing anywhere is a complaint that cannot be answered.
    """
    mission = getattr(server, "current_mission", None) if server is not None else None
    if mission is None:
        return {}
    miz = str(getattr(mission, "filename", "") or "")
    name = getattr(server, "name", "?")
    if not miz:
        log.info("radar: %s reports no mission file for its running mission - no bullseye", name)
        return {}
    if not Path(miz).exists():
        log.info("radar: the running mission's file %s is not readable - no bullseye", miz)
        return {}
    points = radar_bullseye.bullseyes_of(miz)
    if not points:
        log.info("radar: no coalition bullseye in %s", miz)
    return points


def add_route(router: APIRouter, site: Any) -> str:
    """Serve the radar page at *site*'s ``/radar`` address and return the registered path.

    A page with no server to draw renders its own "no server" state at ``200`` — the site is served
    even when the cluster is quiet, exactly like the fleet's empty list. A ``?server=`` that names a
    server this site does not carry is a request for a server that is not here, so it answers the
    not-found page at ``404``.
    """
    path = site_url(site, RADAR_PATH)

    async def site_radar(request: Request) -> HTMLResponse:
        resolved = resolve_site(request, site)
        if not _switch_on(resolved):
            return _not_found(request, site, resolved)
        db = pool()
        wanted = request.query_params.get(SERVER_PARAM)
        server = _select_server(resolved, wanted)
        if server is None and wanted:
            # a name was asked for and this site does not carry it: not this page's server
            return _not_found(request, site, resolved)
        if server is None:
            return render_site_page(request, site, TEMPLATE, active=NAV_ID, resolved=resolved,
                                    model=page_model(resolved, None, fog.filter_for(
                                        fog.Viewer(kind=fog.ANONYMOUS),
                                        fog.mission_view(None)), {}))
        viewer = await viewer_of(request, resolved, db, server)
        rule = fog.filter_for(viewer, mission_view_of(server), policy_of(request.app, server))
        root = _install_root(request)
        manifest = manifest_for(server, root)
        bullseyes = await _bullseyes_of(server)
        return render_site_page(request, site, TEMPLATE, active=NAV_ID, resolved=resolved,
                                model=page_model(resolved, server, rule, manifest, root=root,
                                                 bullseyes=bullseyes))

    router.add_api_route(path, site_radar, methods=["GET"], response_class=HTMLResponse,
                         name=f"site-radar-{site.key}")
    return path


def stream_route(router: APIRouter, site: Any) -> str:
    """Serve the connection's frames as ``text/event-stream`` at ``/radar/stream``."""
    from .live import LiveRegistry

    path = site_url(site, STREAM_PATH)

    async def site_radar_stream(request: Request) -> Any:
        resolved = resolve_site(request, site)
        if not _switch_on(resolved):
            return _not_found(request, site, resolved)
        db = pool()
        server = _select_server(resolved, request.query_params.get(SERVER_PARAM))
        if server is None:
            return _not_found(request, site, resolved)
        viewer = await viewer_of(request, resolved, db, server)
        rule = fog.filter_for(viewer, mission_view_of(server), policy_of(request.app, server))

        async def rule_now() -> fog.Filter:
            """The rule this connection's identity resolves to NOW: roles and slots move under it."""
            who = await viewer_of(request, resolved, db, server)
            return fog.filter_for(who, mission_view_of(server), policy_of(request.app, server))

        registry = getattr(getattr(request.app, "state", None), "webui_radar_registry", None)
        if registry is None:
            registry = LiveRegistry(int(_settings(request.app, server).get("stream_clients") or 16))
            request.app.state.webui_radar_registry = registry
        slot = registry.try_acquire()

        async def generate() -> AsyncIterator[str]:
            try:
                async for chunk in event_stream(
                        request.app, resolved, server, rule,
                        refresh=_frame_interval(request.app, server),
                        registry=(registry if slot else None),
                        rule_of=rule_now):
                    yield chunk
            finally:
                if slot:
                    registry.release()

        return StreamingResponse(generate(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    router.add_api_route(path, site_radar_stream, methods=["GET"], response_class=StreamingResponse,
                         name=f"site-radar-stream-{site.key}")
    return path


def tile_route(router: APIRouter, site: Any) -> str:
    """Serve one baked tile as ``image/png`` at ``/radar/tiles/<level>/<tx>/<ty>``.

    The manifest is the allowlist: a level it does not list, or an index outside that level's grid,
    answers ``404`` before any path is built from the request — the value is only ever compared,
    never joined. A tile that is not on disk answers ``404`` too, so a missing bake is the page's
    "map assets not built" and never a listing of the filesystem.
    """
    from pathlib import Path

    path = site_url(site, TILES_PATH)

    async def site_radar_tile(request: Request, level: int, tx: int, ty: int) -> Response:
        resolved = resolve_site(request, site)
        if not _switch_on(resolved):
            return Response(status_code=404)
        server = _select_server(resolved, request.query_params.get(SERVER_PARAM))
        root = _install_root(request)
        manifest = manifest_for(server, root)
        if not manifest or not valid_tile(manifest, level, tx, ty):
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        if root is None:
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        file = Path(tile_path(Path(root), manifest, level, tx, ty))
        if not file.is_file():
            return Response(status_code=404, headers={"Cache-Control": "no-store"})
        return Response(content=file.read_bytes(), media_type="image/png",
                        headers={"Cache-Control": TILE_CACHE})

    router.add_api_route(path, site_radar_tile, methods=["GET"], response_class=Response,
                         name=f"site-radar-tile-{site.key}")
    return path
