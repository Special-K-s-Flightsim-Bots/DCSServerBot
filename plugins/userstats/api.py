"""The userstats plugin's ``/api/v1`` rows — one row per statistics read.

A row names an action by QUALNAME and declares its HTTP shape; the parameters are derived from the
action's own signature (``core.action_surface.parameters_for``), so a row cannot disagree with the
action it names. Paths are RELATIVE to the transport prefix: no ``/api/v1`` leads a path here.

Every row is ``Risk.PERSONAL``: its payload carries pilot names and UCIDs. The class decides both
policies at once — the credential floor (an api key on every network, where a plain READ is
anonymous on loopback) and the MCP exclusion (handing other players' names and UCIDs to an agent is
a decision nobody has taken) — so a row states neither.

Every row carries the ``Statistics`` tag: it is the group a reader of the generated API document
looks a statistics read under, so the tag is stated per row rather than derived from the module the
row happens to live in.

Nothing is mounted from this module. It is imported by ``discover_endpoints``, which registers the
rows, stamps their owner and validates them; a transport builds its routes from ``endpoint_rows()``
afterwards.

The ONE hand-written route of this slice is :func:`trap_image_router`: a carrier pass image is bytes
with a content type, which is not what a row answers, so it is a declared route beside the rows
rather than an ``Endpoint``. It is handed to the transport through :func:`v1_routers`, the hook
``plugins/restapi/api_v1.install`` calls for every plugin module — so it carries the same guard and
therefore the same PERSONAL floor, and is mounted, gated and removed exactly as a row is.
"""
from __future__ import annotations

from typing import Any

from core.action_surface import Endpoint, Risk, register_endpoint

#: The statistics reads, the player reads, the player's own facts and the ranking, in the order the
#: design record lists them.
ROWS: tuple[Endpoint, ...] = (
    Endpoint("GET", "/stats", "get_community_statistics", Risk.PERSONAL,
             summary="The community's headline figures over the fleet or one server.",
             tags=("Statistics",)),
    Endpoint("GET", "/stats/activity", "get_activity_statistics", Risk.PERSONAL,
             summary="Playtime, pilots and sorties per ISO week over the fleet or one server.",
             tags=("Statistics",)),
    Endpoint("GET", "/stats/hours", "get_hours_statistics", Risk.PERSONAL,
             summary="Flight time by UTC hour of day and by ISO weekday.",
             tags=("Statistics",)),
    Endpoint("GET", "/stats/aircraft", "get_aircraft_statistics", Risk.PERSONAL,
             summary="The most-flown airframes of the fleet or one server, by playtime.",
             tags=("Statistics",)),
    Endpoint("GET", "/stats/carriers", "get_carrier_board", Risk.PERSONAL,
             summary="The carrier board: every pilot's record and one column per pass.",
             tags=("Statistics",)),
    Endpoint("GET", "/stats/carriers/{ucid}", "get_carrier_record", Risk.PERSONAL,
             summary="One pilot's carrier record, one page of passes at a time.",
             tags=("Statistics",)),
    Endpoint("GET", "/players", "find_players", Risk.PERSONAL,
             summary="Find players by name, UCID or Discord link — one selector is required.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}", "get_player_profile", Risk.PERSONAL,
             summary="One player's profile and per-server break-down.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/stats", "get_player_stats", Risk.PERSONAL,
             summary="One player's statistics over a period, over the fleet or one server.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/standing", "get_player_standing", Risk.PERSONAL,
             summary="Where one player stands in the fleet's K/D cohort, with the band cuts — "
                     "over the fleet, not one server.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/progress", "get_player_progress", Risk.PERSONAL,
             summary="One player's flights over time, with the return rate and K/D — over the "
                     "fleet, not one server.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/sorties", "get_player_sorties", Risk.PERSONAL,
             summary="One player's completed sorties, newest first, reconstructed from the "
                     "event stream.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/modules", "get_player_modules", Risk.PERSONAL,
             summary="One player's rows per airframe over a period.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/weapons", "get_player_weapons", Risk.PERSONAL,
             summary="One player's weapon employment and PK over a period.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/squadrons", "get_player_squadrons", Risk.PERSONAL,
             summary="The squadrons one player is on.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/credits", "get_player_credits", Risk.PERSONAL,
             summary="One player's credits in a campaign, with the squadrons' split of it.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/traps", "get_player_traps", Risk.PERSONAL,
             summary="One player's carrier passes, newest first, one page at a time.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/events", "get_player_events", Risk.PERSONAL,
             summary="One player's rows of the combat log, in a time window.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/refuelings", "get_player_refuelings", Risk.PERSONAL,
             summary="One player's air-to-air refuellings per airframe and tanker.",
             tags=("Statistics",)),
    Endpoint("GET", "/players/{ucid}/server", "get_player_server", Risk.PERSONAL,
             summary="The server one player is flying on right now.",
             tags=("Statistics",)),
    Endpoint("GET", "/leaderboard", "get_leaderboard", Risk.PERSONAL,
             summary="The fleet's rankings: one metric per board, one bounded page at a time.",
             tags=("Statistics",)),
    Endpoint("GET", "/squadrons", "list_squadrons", Risk.PERSONAL,
             summary="Every squadron with its figures, its command posts and its roster size.",
             tags=("Statistics",)),
    Endpoint("GET", "/squadrons/{squadron_id}", "get_squadron", Risk.PERSONAL,
             summary="One squadron: its standing and its roster.",
             tags=("Statistics",)),
    Endpoint("GET", "/squadrons/{squadron_id}/members", "list_squadron_members", Risk.PERSONAL,
             summary="One squadron's roster.",
             tags=("Statistics",)),
    Endpoint("GET", "/squadrons/{squadron_id}/credits", "get_squadron_credits", Risk.PERSONAL,
             summary="One squadron's credit split in a campaign.",
             tags=("Statistics",)),
)

#: The trap-image route of this slice — the one route that answers BYTES. It is NOT an ``Endpoint``
#: and is deliberately absent from :data:`ROWS`: a row's answer is the JSON envelope, while an image
#: is bytes with a content type, which the transport renders itself. It is declared here, beside the
#: rows, and carries this declaration into the guard so the route needs the same credential and the
#: same PERSONAL floor as every row above.
TRAP_IMAGE_ROW = Endpoint("GET", "/players/{ucid}/traps/{trap_id}/image", "", Risk.PERSONAL,
                          summary="The recorded image of one player's carrier pass.",
                          tags=("Statistics",))
TRAP_IMAGE_PATH = TRAP_IMAGE_ROW.path


def register() -> tuple[Endpoint, ...]:
    """Append :data:`ROWS` to the endpoint registry and return them."""
    return tuple(register_endpoint(row) for row in ROWS)


def trap_image_router(guard: Any, prefix: str = "") -> Any:
    """The one hand-written bytes route of this slice, as a router to include beside the rows.

    *guard* is the transport's ``RouteGuard`` — the same object the rows are built with, so this
    route is authenticated and authorised by exactly the rules a row is: its dependency is
    ``guard.dependency(TRAP_IMAGE_ROW)`` and its context is ``guard.context``. *prefix* is the
    transport prefix a row's own path is relative to, applied exactly as a row's is. The database
    work is ``plugins.userstats.actions.get_player_trap_image``; only the rendering is here, because
    a ``Response`` cannot be a row's ``ActionResult``.

    FastAPI is imported here and not at module level: this module is imported by endpoint discovery
    in a process that serves no HTTP and may not carry the web stack.
    """
    from fastapi import APIRouter, Depends
    from fastapi.responses import JSONResponse, Response

    from core.action_surface import body_of, status_for
    from services.webservice.api_auth import SECURITY_SCHEMES

    async def handler(ucid: str, trap_id: int) -> Any:
        """The recorded image of one carrier pass of one player."""
        from plugins.userstats import actions

        ctx = guard.context(TRAP_IMAGE_ROW, {})
        result = await actions.get_player_trap_image(ctx, ucid, trap_id)
        if not result.success:
            status, headers = status_for(result)
            return JSONResponse(status_code=status, content=body_of(result), headers=headers or None)
        data = result.data or {}
        return Response(content=data.get("content", b""),
                        media_type=data.get("media_type", "image/png"))

    handler.__name__ = handler.__qualname__ = "v1_get_player_trap_image"
    handler.__doc__ = TRAP_IMAGE_ROW.summary
    router = APIRouter()
    router.add_api_route(f"{prefix}{TRAP_IMAGE_PATH}", handler, methods=["GET"],
                         name="v1_get_player_trap_image", summary=TRAP_IMAGE_ROW.summary,
                         description=TRAP_IMAGE_ROW.summary, tags=list(TRAP_IMAGE_ROW.tags),
                         dependencies=[Depends(guard.dependency(TRAP_IMAGE_ROW)),
                                       *SECURITY_SCHEMES])
    return router


def v1_routers(guard: Any, prefix: str = "") -> tuple[Any, ...]:
    """Every hand-written v1 route this plugin owns, as routers for the transport to include.

    The hook ``plugins/restapi/api_v1.install`` calls after its row loop: *guard* is the transport's
    own ``RouteGuard`` and *prefix* its own prefix, so these routes are mounted, authorised, gated by
    ``endpoints.v1/<path>`` and removed on reload exactly as the rows are.
    """
    return (trap_image_router(guard, prefix=prefix),)


register()
