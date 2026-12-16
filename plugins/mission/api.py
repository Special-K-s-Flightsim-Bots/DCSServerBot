"""The mission plugin's ``/api/v1`` rows — one row per exposed action.

A row names an action by QUALNAME and declares its HTTP shape; the parameters are derived from the
action's own signature (``core.action_surface.parameters_for``), so a row cannot disagree with the
action it names. Paths are RELATIVE to the transport prefix: no ``/api/v1`` leads a path here.

The rows are not mounted from this module: it is imported by ``discover_endpoints``, which registers
them and validates them, and a transport builds its routes from ``endpoint_rows()`` afterwards.

The ONE hand-written route of this slice is :func:`upload_router`: a ``.miz`` arrives as BYTES in a
multipart body, which is not what a row answers — a row's parameters are JSON values derived from the
action's signature, while a file part is a stream the transport must read, cap and refuse itself. The
route is declared here beside the rows and handed to the transport through :func:`v1_routers`, the
hook ``plugins/restapi/api_v1.install`` calls for every plugin module, so it carries the same guard
and therefore the same LIFECYCLE floor, and is mounted, gated and removed exactly as a row is.
"""
from __future__ import annotations

import os
from typing import Any

from core.action_surface import Endpoint, Risk, api_v1


# ── Reads ───────────────────────────────────────────────────────────────────

@api_v1.get("/servers", action="list_servers", risk=Risk.READ, tags=("Info",))
async def _servers() -> None:
    """List every DCS server with its status and running mission."""


@api_v1.get("/servers/{server_name}", action="get_server_status", risk=Risk.READ,
            tags=("Info",))
async def _server_status() -> None:
    """One server's status, mission, map, player count and its DCS inventory."""


@api_v1.get("/servers/{server_name}/extensions", action="get_server_extensions", risk=Risk.READ,
            tags=("Info",))
async def _server_extensions() -> None:
    """A server's public extension render: name, version, value and the withheld count."""


@api_v1.get("/servers/{server_name}/players", action="get_server_players", risk=Risk.PERSONAL,
            tags=("Info",))
async def _server_players() -> None:
    """The players sitting in a slot on a server, with the per-coalition seat counts.

    A PERSONAL row: the payload carries a player's nick, so the class decides both the credential
    floor and the MCP exclusion, and `mcp` is left unstated.
    """


@api_v1.get("/servers/{server_name}/mission", action="get_mission_info", risk=Risk.READ,
            tags=("Mission",))
async def _mission_info() -> None:
    """The mission currently running on a server."""


@api_v1.get("/servers/{server_name}/weather", action="read_live_weather", risk=Risk.READ,
            tags=("Info",))
async def _live_weather() -> None:
    """The RUNNING mission's live weather: temperature, pressure, visibility, clouds and wind."""


@api_v1.get("/servers/{server_name}/missions", action="get_mission_list", risk=Risk.READ,
            tags=("Mission",))
async def _mission_list() -> None:
    """A server's configured missions, its rotation state and the 1-based active index."""


@api_v1.get("/servers/{server_name}/mission/weather", action="read_mission_weather",
            risk=Risk.READ, mcp=False, tags=("Mission",))
async def _mission_weather() -> None:
    """The mission FILE's weather as a MizEdit preset document, not live weather — /servers/{server_name}/weather is the live read."""


@api_v1.get("/servers/{server_name}/mission/bullseyes", action="list_mission_bullseyes",
            risk=Risk.READ, tags=("Mission",))
async def _mission_bullseyes() -> None:
    """Both coalitions' bullseyes of the mission a server is running."""


@api_v1.get("/servers/{server_name}/mission/drawings", action="get_mission_drawings",
            risk=Risk.READ, tags=("Mission",))
async def _mission_drawings() -> None:
    """The mission's drawing objects, grouped by drawing layer."""


@api_v1.get("/servers/{server_name}/mission/groups", action="list_mission_groups",
            risk=Risk.READ, tags=("Mission",))
async def _mission_groups() -> None:
    """Every group of one coalition in the running mission."""


@api_v1.get("/servers/{server_name}/mission/groups/{group}", action="get_mission_group",
            risk=Risk.READ, tags=("Mission",))
async def _mission_group() -> None:
    """One group of one coalition, with its units, its waypoints and its raw mission definition."""


@api_v1.get("/servers/{server_name}/mission/groups/{group}/waypoints",
            action="list_mission_group_waypoints", risk=Risk.READ, tags=("Mission",))
async def _mission_group_waypoints() -> None:
    """The lat/lon waypoints of one group, ordered by the mission's own index."""


@api_v1.get("/servers/{server_name}/mission/units/{unit}", action="get_mission_unit",
            risk=Risk.PERSONAL, tags=("Mission",))
async def _mission_unit() -> None:
    """One unit's state: position, loadout, navaids, waypoints and the pilot flying it.

    A PERSONAL row: the payload carries the pilot's name, so the class decides both the credential
    floor and the MCP exclusion, and `mcp` is left unstated.
    """


@api_v1.get("/servers/{server_name}/airbases", action="list_airbases", risk=Risk.READ,
            tags=("Airbase",))
async def _airbases() -> None:
    """Every airbase of the mission a server is running."""


@api_v1.get("/servers/{server_name}/airbases/{airbase_name}", action="get_airbase", risk=Risk.READ,
            tags=("Airbase",))
async def _airbase() -> None:
    """One airbase's information, with its MGRS grid and magnetic variation."""


@api_v1.get("/servers/{server_name}/airbases/{airbase_name}/atis", action="get_airbase_atis",
            risk=Risk.READ, tags=("Airbase",))
async def _airbase_atis() -> None:
    """An airbase's ATIS: wind, pressure, clouds, visibility and the active runways."""


@api_v1.get("/servers/{server_name}/airbases/{airbase_name}/warehouse",
            action="get_airbase_warehouse", risk=Risk.READ, tags=("Airbase",))
async def _airbase_warehouse() -> None:
    """An airbase's warehouse stock, with its unlimited flags."""


# ── Writes ──────────────────────────────────────────────────────────────────

@api_v1.post("/servers/{server_name}/start", action="start_server", risk=Risk.LIFECYCLE,
             tags=("Servers",))
async def _start() -> None:
    """Start a STOPPED server. A RUNNING or PAUSED one takes restart_server; a SHUTDOWN one takes startup_server."""


@api_v1.post("/servers/{server_name}/startup", action="startup_server", risk=Risk.LIFECYCLE,
             tags=("Servers",))
async def _startup() -> None:
    """Boot a SHUTDOWN server (the DCS-level Startup). A STOPPED one takes start_server."""


@api_v1.post("/servers/{server_name}/stop", action="stop_server", risk=Risk.LIFECYCLE,
             tags=("Servers",))
async def _stop() -> None:
    """Stop a RUNNING or PAUSED server, ending its process. A DCS-level shutdown that keeps it registered is shutdown_server."""


@api_v1.post("/servers/{server_name}/shutdown", action="shutdown_server", risk=Risk.LIFECYCLE,
             tags=("Servers",))
async def _shutdown() -> None:
    """Shut a RUNNING or PAUSED server down to SHUTDOWN. Ending its process instead is stop_server."""


@api_v1.post("/servers/{server_name}/restart", action="restart_server", risk=Risk.LIFECYCLE,
             tags=("Servers",))
async def _restart() -> None:
    """Restart a RUNNING, PAUSED or STOPPED server. A SHUTDOWN one takes startup_server."""


@api_v1.post("/servers/{server_name}/mission/pause", action="pause_mission",
             risk=Risk.LIFECYCLE, tags=("Mission",))
async def _pause() -> None:
    """Pause the running mission on a server."""


@api_v1.post("/servers/{server_name}/mission/unpause", action="unpause_mission",
             risk=Risk.LIFECYCLE, tags=("Mission",))
async def _unpause() -> None:
    """Unpause the paused mission on a server."""


@api_v1.post("/servers/{server_name}/mission/restart", action="restart_mission",
             risk=Risk.LIFECYCLE, tags=("Mission",))
async def _restart_mission() -> None:
    """Restart the current mission on a server."""


@api_v1.post("/servers/{server_name}/mission/rotate", action="rotate_mission",
             risk=Risk.LIFECYCLE, tags=("Mission",))
async def _rotate_mission() -> None:
    """Rotate to the next mission in the server's rotation."""


@api_v1.post("/servers/{server_name}/mission/load", action="load_mission", risk=Risk.LIFECYCLE,
             tags=("Mission",))
async def _load_mission() -> None:
    """Load a specific mission on a server."""


@api_v1.put("/servers/{server_name}/airbases/{airbase_name}/warehouse/{item}",
            action="set_airbase_warehouse_item", risk=Risk.LIFECYCLE, tags=("Airbase",))
async def _set_warehouse_item() -> None:
    """Set one warehouse item's count on an airbase."""


@api_v1.post("/servers/{server_name}/airbases/{airbase_name}/capture", action="capture_airbase",
             risk=Risk.LIFECYCLE, tags=("Airbase",))
async def _capture_airbase() -> None:
    """Capture an airbase for a coalition."""


# ── Utilities ───────────────────────────────────────────────────────────────

@api_v1.get("/utilities/coordinates", action="convert_coordinates", risk=Risk.READ,
            tags=("Utilities",))
async def _coordinates() -> None:
    """One coordinate in every form the bot produces, measured in a running server's own DCS."""


# ── The one hand-written route: a multipart body in ─────────────────────────

#: The upload route's declaration, beside the rows and deliberately NOT registered as one: it exists
#: so :func:`upload_router` carries the LIFECYCLE class into ``guard.dependency(...)``, which is what
#: gives the route the same credential floor (an api key) and the same audit as every mission write.
#: The write itself is the ``upload_mission`` action — the ONE implementation, already shipped — so
#: this route names it exactly as a row would and adds nothing to the row registry.
UPLOAD_ROW = Endpoint("POST", "/servers/{server_name}/missions", "upload_mission", Risk.LIFECYCLE,
                      summary="Upload a .miz mission to a server, replacing one of the same name.",
                      tags=("Mission",))
UPLOAD_PATH = UPLOAD_ROW.path

#: The refusal of a body that is not a multipart form carrying a ``file`` part.
NOT_MULTIPART = ("A mission upload is a multipart/form-data request whose 'file' part is the "
                 "mission file itself.")

#: The piece the body is copied in. One piece past the cap is what proves the body is over it, so the
#: refusal never reads the rest of the body into memory.
UPLOAD_CHUNK = 1024 * 1024


class _BodyTooLarge(Exception):
    """Raised when a body crosses :func:`upload_cap` — refused WHOLE, before it is buffered."""


def upload_cap() -> int:
    """The largest body this route buffers, in bytes — the ACTION's own cap, never a second number.

    ``plugins.mission.actions.MAX_MISSION_UPLOAD_BYTES`` is the one place the limit is stated, so the
    transport refuses at the door what the action would refuse with the bytes already in memory. It is
    read when the route is built rather than at import: this module is imported by endpoint discovery
    in processes that carry no web stack.
    """
    from plugins.mission.actions import MAX_MISSION_UPLOAD_BYTES

    return int(MAX_MISSION_UPLOAD_BYTES)


def _cap_text(cap: int) -> str:
    """The cap as a compact binary string — ``100 MiB``, ``1 KiB``, ``512 B``."""
    for unit, size in (("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if cap >= size:
            return f"{cap // size} {unit}"
    return f"{cap} B"


def _over_cap_message(cap: int) -> str:
    """The refusal of a body over :func:`upload_cap` — it names the cap."""
    return (f"The uploaded mission file is larger than the {_cap_text(cap)} limit and was not "
            f"uploaded.")


async def _read_capped(upload: Any, cap: int) -> bytes:
    """Read *upload* into memory up to *cap* bytes, or raise :class:`_BodyTooLarge`.

    The bytes are copied in :data:`UPLOAD_CHUNK` pieces and the copy STOPS at the first piece that
    crosses the cap, so an oversized body is refused without the rest of it being read — which is what
    an unbounded ``await file.read()`` did.
    """
    pieces: list[bytes] = []
    total = 0
    while True:
        piece = await upload.read(UPLOAD_CHUNK)
        if not piece:
            return b"".join(pieces)
        total += len(piece)
        if total > cap:
            raise _BodyTooLarge()
        pieces.append(piece)


def upload_router(guard: Any, prefix: str = "") -> Any:
    """The one hand-written route of this slice, as a router to include beside the rows.

    *guard* is the transport's ``RouteGuard`` — the same object the rows are built with — so this
    route is authenticated and authorised by exactly the rules a row is: its dependency is
    ``guard.dependency(UPLOAD_ROW)`` and its context is ``guard.context``. *prefix* is the transport
    prefix a row's own path is relative to, applied exactly as a row's is.

    The fields are the legacy route's (``plugins/restapi/commands.py::mission_upload``): the posted
    ``file``, an optional ``filename`` defaulting to the uploaded part's own name, and an optional
    ``load_after``. The WRITE is the ``upload_mission`` action with ``force=True`` — the behaviour the
    legacy route has always had — reached through ``guard.dispatch``, which picks the seam by the
    ACTION's kind, so the in-flight guard and the audit apply as they do to any write row.

    A refusal is a ``400`` carrying the action's own sentence, an unknown server a ``404`` with
    ``code=not_found``, and a body over :func:`upload_cap` a ``400`` naming the cap.

    FastAPI is imported here and not at module level: this module is imported by endpoint discovery in
    a process that serves no HTTP and may not carry the web stack.
    """
    from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
    from fastapi.responses import JSONResponse

    from core.action_results import NOT_FOUND
    from core.action_surface import body_of, status_for
    from services.webservice.api_auth import SECURITY_SCHEMES

    cap = upload_cap()

    def _answer(status: int, message: str, code: str = "") -> Any:
        """One refusal body: the envelope, plus ``code`` when the answer names an absence."""
        content: dict[str, Any] = {"status": "error", "message": message}
        if code:
            content["code"] = code
        return JSONResponse(status_code=status, content=content)

    async def handler(server_name: str, request: Request,
                      file: UploadFile | None = File(None),
                      filename: str | None = Form(None),
                      load_after: bool | None = Form(None)) -> Any:
        """Upload one ``.miz`` to a server, optionally loading what was written."""
        ctx = guard.context(UPLOAD_ROW, {"server_name": server_name})
        resolution = await ctx.resolve_scoped_server(server_name)
        if not resolution.is_found:
            return _answer(404, resolution.message, NOT_FOUND)
        server = resolution.server
        if file is None:
            return _answer(400, NOT_MULTIPART)
        declared = request.headers.get("content-length", "")
        if declared.isdigit() and int(declared) > cap:
            # refused before a single piece of the body is copied
            return _answer(400, _over_cap_message(cap))
        try:
            source = await _read_capped(file, cap)
        except _BodyTooLarge:
            return _answer(400, _over_cap_message(cap))
        except Exception as ex:      # a body that cannot be read is a bad request, never a 500
            return _answer(400, f"The uploaded mission file could not be read: {ex}")
        result = await guard.dispatch(UPLOAD_ROW, ctx, {
            "server_name": server_name,
            "name": (filename or "").strip() or (file.filename or ""),
            "source": source,
            "force": True,
        })
        status, headers = status_for(result)
        body = body_of(result)
        if load_after and result.success:
            # Load what was ACTUALLY written: the action's validated ``filename`` (it always sets one
            # on success), never the raw form leaf — if sanitisation altered the name, the raw leaf
            # would name a file that is not there and ``loadMission`` would target nothing.
            written = getattr(result, "filename", "") or ""
            try:
                base_dir = await server.get_missions_dir()
                await server.loadMission(os.path.join(base_dir, written), modify_mission=False)
                body["message"] = f"{body.get('message', '')} Mission loaded."
            except Exception as ex:      # a load that fails does not undo the upload
                body["message"] = f"{body.get('message', '')} It could not be loaded: {ex}"
        return JSONResponse(status_code=status, content=body, headers=headers or None)

    handler.__name__ = handler.__qualname__ = "v1_upload_mission"
    handler.__doc__ = UPLOAD_ROW.summary
    # ``from __future__ import annotations`` compiles the signature's annotations to STRINGS, and the
    # web stack resolves those against THIS module's globals — where FastAPI is imported inside this
    # factory and is therefore absent. Stating them as the objects themselves is what lets the route
    # be built at all.
    handler.__annotations__ = {"server_name": str, "request": Request,
                               "file": UploadFile | None, "filename": str | None,
                               "load_after": bool | None}
    router = APIRouter()
    router.add_api_route(f"{prefix}{UPLOAD_PATH}", handler, methods=["POST"],
                         name="v1_upload_mission", summary=UPLOAD_ROW.summary,
                         description=UPLOAD_ROW.summary, tags=["Mission"],
                         dependencies=[Depends(guard.dependency(UPLOAD_ROW)),
                                       *SECURITY_SCHEMES])
    return router


def v1_routers(guard: Any, prefix: str = "") -> tuple[Any, ...]:
    """Every hand-written v1 route this plugin owns, as routers for the transport to include.

    The hook ``plugins/restapi/api_v1.install`` calls after its row loop: *guard* is the transport's
    own ``RouteGuard`` and *prefix* its own prefix, so this route is mounted, authorised, gated by
    ``endpoints.v1/<path>`` and removed on reload exactly as the rows are.
    """
    return (upload_router(guard, prefix=prefix),)
