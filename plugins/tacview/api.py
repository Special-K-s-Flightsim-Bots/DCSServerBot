"""The tacview plugin's ``/api/v1`` rows — the replay index, its pilot search, and one recording.

A row names an action by QUALNAME and declares its HTTP shape; the parameters are derived from the
action's own signature (``core.action_surface.parameters_for``), so a row cannot disagree with the
action it names. Paths are RELATIVE to the transport prefix: no ``/api/v1`` leads a path here.

Every row is ``Risk.PERSONAL``: the payload carries the pilot names its recordings wrote and the
UCIDs those names resolved to. The class supplies the api-key floor and the agent exclusion, so a
row states neither.

Every row carries the ``Replays`` tag: it is the group a reader of the generated API document looks
a recording read under, so the tag is stated per row rather than derived from the module the row
happens to live in.

Nothing is mounted from this module. It is imported by ``discover_endpoints``, which registers the
rows and validates them; a transport builds its routes from ``endpoint_rows()`` afterwards.

The ONE hand-written route of this slice is :func:`download_router`: a recording's file is bytes with
a content type, which is not what a row answers, so it is a declared route beside the rows rather
than an ``Endpoint``. It is handed to the transport through :func:`v1_routers`, the hook
``plugins/restapi/api_v1.install`` calls for every plugin module — so it carries the same guard and
therefore the same PERSONAL floor, and is mounted, gated and removed exactly as a row is.
"""
from __future__ import annotations

from typing import Any

from core.action_surface import Endpoint, Risk, register_endpoint
from core.http_names import content_disposition

#: The replay reads, in the order the design record lists them. ``/replays/pilots`` comes before the
#: detail row because the two paths share a prefix and the literal segment must match first.
ROWS: tuple[Endpoint, ...] = (
    Endpoint("GET", "/replays", "list_replay_recordings", Risk.PERSONAL,
             summary="One page of the replay index, newest first.",
             tags=("Replays",)),
    Endpoint("GET", "/replays/pilots", "find_replay_pilots", Risk.PERSONAL,
             summary="Pilot names the recordings carry, for the index's filter.",
             tags=("Replays",)),
    Endpoint("GET", "/replays/{recording_id}", "get_replay_recording", Risk.PERSONAL,
             summary="One recording and the aircraft it carries.",
             tags=("Replays",)),
)

#: The download route of this slice — the one route that answers BYTES. It is NOT an ``Endpoint``
#: and is deliberately absent from :data:`ROWS`: a row's answer is the JSON envelope, while a file is
#: bytes with a content type, which the transport renders itself. It is declared here, beside the
#: rows, and carries this declaration into the guard so the route needs the same credential and the
#: same PERSONAL floor as every row above.
DOWNLOAD_ROW = Endpoint("GET", "/replays/{recording_id}/download", "", Risk.PERSONAL,
                        summary="One recording's file, or one flight trimmed out of it.",
                        tags=("Replays",))
DOWNLOAD_PATH = DOWNLOAD_ROW.path


def register() -> tuple[Endpoint, ...]:
    """Append :data:`ROWS` to the endpoint registry and return them."""
    return tuple(register_endpoint(row) for row in ROWS)


def download_router(guard: Any, prefix: str = "") -> Any:
    """The one hand-written bytes route of this slice, as a router to include beside the rows.

    *guard* is the transport's ``RouteGuard`` — the same object the rows are built with, so this
    route is authenticated and authorised by exactly the rules a row is: its dependency is
    ``guard.dependency(DOWNLOAD_ROW)`` and its context is ``guard.context``. *prefix* is the
    transport prefix a row's own path is relative to, applied exactly as a row's is. The database
    work and the transfer are ``plugins.tacview.actions.get_replay_download``; only the rendering is
    here, because a ``Response`` cannot be a row's ``ActionResult``.

    FastAPI is imported here and not at module level: this module is imported by endpoint discovery
    in a process that serves no HTTP and may not carry the web stack.
    """
    from fastapi import APIRouter, Depends
    from fastapi.responses import JSONResponse, StreamingResponse

    from core.action_surface import body_of, status_for
    from services.webservice.api_auth import SECURITY_SCHEMES

    async def handler(recording_id: str, flight: str = "") -> Any:
        """One recording's file, or one aircraft's window trimmed out of it."""
        from plugins.tacview import actions

        ctx = guard.context(DOWNLOAD_ROW, {})
        result = await actions.get_replay_download(ctx, recording_id, flight)
        if not result.success:
            status, headers = status_for(result)
            return JSONResponse(status_code=status, content=body_of(result), headers=headers or None)
        data = result.data or {}
        name = data.get("filename") or "recording.acmi"
        return StreamingResponse(data["stream"],
                                 media_type=data.get("media_type") or "application/octet-stream",
                                 headers={"Content-Disposition":
                                          content_disposition(name, "recording.acmi")})

    handler.__name__ = handler.__qualname__ = "v1_get_replay_download"
    handler.__doc__ = DOWNLOAD_ROW.summary
    router = APIRouter()
    router.add_api_route(f"{prefix}{DOWNLOAD_PATH}", handler, methods=["GET"],
                         name="v1_get_replay_download", summary=DOWNLOAD_ROW.summary,
                         description=DOWNLOAD_ROW.summary, tags=list(DOWNLOAD_ROW.tags),
                         dependencies=[Depends(guard.dependency(DOWNLOAD_ROW)),
                                       *SECURITY_SCHEMES])
    return router


def v1_routers(guard: Any, prefix: str = "") -> tuple[Any, ...]:
    """Every hand-written v1 route this plugin owns, as routers for the transport to include.

    The hook ``plugins/restapi/api_v1.install`` calls after its row loop: *guard* is the transport's
    own ``RouteGuard`` and *prefix* its own prefix, so these routes are mounted, authorised, gated by
    ``endpoints.v1/<path>`` and removed on reload exactly as the rows are.
    """
    return (download_router(guard, prefix=prefix),)


register()
