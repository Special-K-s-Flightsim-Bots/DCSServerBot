"""The userstats plugin's actions: the console's squadron writes and the fleet's statistics reads.

TWO AUDIENCES, ONE MODULE.

The SQUADRON WRITES are ``TRANSPORT_WEB`` only: they exist for the admin console's squadron page, and
the Discord commands (``/squadron create|add|lock``) already carry the same operations for a chat
caller. A REST/MCP caller carries no roles, so admitting it here would be a door with no identity
behind it.

The SQUADRON READS (:func:`list_squadrons`, :func:`list_squadron_members`, :func:`get_squadron`,
:func:`get_squadron_credits`) answer the console's page AND the machine surface: a roster is a page's
content, not a control, and the row's own credential floor is what refuses an anonymous caller. The
capability gate stays on the console half only — a machine key carries no roles, and a read carries
no capability.

The statistics reads (:func:`get_community_statistics` and its five siblings) are the MACHINE half:
they answer the ``/api/v1`` statistics rows and call ``services.webservice.site_reads`` — the site's
own read layer, standard library only, so a plugin imports it without the web stack. They carry no
console gate, because the row's own ``min_auth`` floor is what refuses an anonymous caller.

The PLAYER reads (:func:`find_players`, :func:`get_player_profile`, :func:`get_player_stats`) are
that half's lookup by person: a UCID first, with a name and a ``discord_id`` selector for a caller
that has to find one. The identity and the search are statements over ``players`` /
``players_hist`` — an installation-wide table with no server column — and every NUMBER they and the
profile answer is ``site_reads``' own read, so the API and the website cannot disagree about a
figure.

The writings are plain statements against the plugin's own tables (``squadrons``,
``squadron_members``); membership keeps exactly the shape the commands write, so a squadron created
here is the same row ``/squadron info`` reads and the site renders.

Each action returns an :class:`~core.action_results.ActionResult`; a write records its own audit entry,
including a refusal, and a read records nothing.
"""
from __future__ import annotations

import logging
import re
import types
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from core import get_translation
from core.action_results import ActionResult, NOT_FOUND
from core.actions import TRANSPORT_PLUGIN, TRANSPORT_WEB, action, audit_action
from psycopg.errors import ForeignKeyViolation, UndefinedTable, UniqueViolation
from services.webservice import site_reads

log = logging.getLogger(__name__)

_ = get_translation(__name__.split('.')[1])

#: The roles the console declares for this surface (the squadron page's capability). A plugin may
#: not import the console package, so the names are stated here once and the page's own gate
#: re-checks the same declaration; a caller reaching the action by any other route is refused.
SQUADRON_ROLES: tuple[str, ...] = ("Admin", "DCS Admin")

#: The transports a squadron READ answers on. The writes stay ``TRANSPORT_WEB`` only (see the module
#: docstring): the admin console's page and the machine surface both read a roster, and the machine
#: half is authorised by the row's own credential floor.
READ_TRANSPORTS: tuple[str, ...] = (TRANSPORT_WEB, TRANSPORT_PLUGIN)

#: A UCID is 32 hexadecimal characters — the same shape the squadrons foreign key holds.
UCID_PATTERN = re.compile(r"[0-9a-f]{32}")

#: Bounds on the operator-supplied text. A squadron name is a label, not a paragraph.
NAME_MIN = 1
NAME_MAX = 64
DESCRIPTION_MAX = 500

#: An image is a remote resource: an absolute URL with one of these schemes and a host. A relative
#: path, ``data:`` and ``javascript:`` are all refused, so the column can be rendered in an ``img``
#: tag without the page having to sanitise it.
IMAGE_SCHEMES: tuple[str, ...] = ("http", "https")

#: The two command ranks a squadron carries. ``co_ucid``/``xo_ucid`` on ``squadrons`` are the
#: single source of command; ``squadron_members.rank`` mirrors it for the roster.
RANKS: tuple[str, ...] = ("CO", "XO")

CONSOLE_ONLY = _("Squadrons can only be changed from the website.")
CAPABILITY_REFUSAL = _("You need the DCS Admin role to change squadrons.")
DB_UNAVAILABLE = _("The database is not available.")
NAME_REFUSAL = _("A squadron needs a name of at most {maximum} characters.")
DESCRIPTION_REFUSAL = _("A description is at most {maximum} characters.")
DUPLICATE_NAME = _("A squadron named '{name}' already exists.")
UNKNOWN_SQUADRON = _("No squadron with id {squadron_id}.")
UCID_REFUSAL = _("A UCID is 32 hexadecimal characters.")
UNKNOWN_PLAYER = _("No player with UCID {ucid}.")
RANK_REFUSAL = _("The command rank must be CO or XO.")
ROLE_MISMATCH = _("That Discord role does not exist on this bot.")
READ_FAILED = _("The squadrons could not be read.")
IMAGE_REFUSAL = _("The squadron image must be an absolute http:// or https:// URL, or empty.")
NOT_A_MEMBER = _("Only a member of the squadron can take one of its command posts.")
ALREADY_MEMBER = _("Player {ucid} is already a member of '{name}'.")
NOT_ON_ROSTER = _("Player {ucid} is not on the roster of '{name}'.")
#: A cleared post: the answer the page shows and, for a post nobody held, the audit entry too.
POST_EMPTY = _("The {rank} of '{name}' is empty.")
CLEARED_AUDIT = _("cleared the {rank} of squadron {name}.")
#: A membership write answers an unknown UCID with the same sentence the create already uses.
TARGET_NOT_FOUND = UNKNOWN_PLAYER


def _pool(ctx: Any) -> Any:
    """This caller's read pool, or ``None``."""
    return getattr(ctx, "read_pool", None)


def _capability_refusal(ctx: Any) -> str | None:
    """The typed refusal for a caller outside the console's squadron capability.

    THE DECLARED ROLES ARE THE WHOLE TEST. The page's capabilities are declared without
    ``scope_grants``, so a manager's scope grants nothing there and the action must not grant it
    either: a context carrying no role fails closed, whatever scope it holds.
    """
    roles = set(getattr(ctx, "roles", None) or ())
    if roles & set(SQUADRON_ROLES):
        return None
    return CAPABILITY_REFUSAL


def _read_refusal(ctx: Any) -> str | None:
    """The typed refusal for a squadron read, or ``None`` when the caller may read it.

    Three cases, in one place so the reads cannot drift apart: a transport outside
    :data:`READ_TRANSPORTS` is refused with :data:`CONSOLE_ONLY`; the console's own caller is held to
    the page's capability (:func:`_capability_refusal`); the machine surface is authorised by the
    row's credential floor before the action runs, so it adds no second gate here.
    """
    transport = getattr(ctx, "transport", "")
    if transport not in READ_TRANSPORTS:
        return CONSOLE_ONLY
    if transport == TRANSPORT_WEB:
        return _capability_refusal(ctx)
    return None


def _text(value: Any) -> str:
    """A form value as text (``None`` -> ``""``)."""
    return value if isinstance(value, str) else ("" if value is None else str(value))


def _snowflake(value: Any) -> int | None:
    """A Discord id from an int or a digits-only string; anything else is no value at all."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value or None
    text = _text(value).strip()
    return int(text) if text.isdigit() else None


def _rank(value: Any) -> str:
    """``CO`` / ``XO`` from any casing; empty when the value is neither."""
    wanted = _text(value).strip().upper()
    return wanted if wanted in RANKS else ""


def _flag(value: Any) -> bool:
    """A checkbox-ish value: a real bool, or the usual form spellings."""
    if isinstance(value, bool):
        return value
    return _text(value).strip().lower() in ("1", "true", "on", "yes")


def _image_url(value: Any) -> str | None:
    """The ``image_url`` column: ``""`` or an absolute http(s) URL with a host, ``None`` otherwise."""
    text = _text(value).strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme.lower() not in IMAGE_SCHEMES or not parts.netloc:
        return None
    return text


def _squadron_id(value: Any) -> int:
    """An int from an int or an integer string; ``0`` when the value is neither."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


@action(kind="read")
async def list_squadrons(ctx: Any) -> ActionResult:
    """Read every squadron with its roster count and its two command posts.

    Returns ``{squadrons: [{id, name, description, image_url, locked, co_ucid, xo_ucid, co_name,
    xo_name, role, channel, members, first_joined}]}``. ``members`` is the roster count;
    ``first_joined`` is the earliest roster join date as an ISO string (``None`` for an empty
    roster), not the squadron's creation — the table holds no such column. ``description`` is an
    empty string when the row carries none, and ``image_url`` likewise.
    ``co_name``/``xo_name`` are the commander's current
    ``players.name`` and an empty string when the post is empty or the database holds no ``players``
    row for that UCID — the commander is a UCID first and a name second. Rows are plain and
    unformatted.

    Readable from the console's page and from the machine surface (:data:`READ_TRANSPORTS`).
    """
    refusal = _read_refusal(ctx)
    if refusal:
        return ActionResult(success=False, message=refusal)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT s.id, s.name, s.description, s.image_url, s.locked, s.co_ucid, s.xo_ucid, "
                "s.role, s.channel, MIN(m.joined_at) AS first_joined, "
                "COUNT(m.player_ucid) AS members, pc.name AS co_name, px.name AS xo_name "
                "FROM squadrons s LEFT JOIN squadron_members m ON m.squadron_id = s.id "
                "LEFT JOIN players pc ON pc.ucid = s.co_ucid "
                "LEFT JOIN players px ON px.ucid = s.xo_ucid "
                "GROUP BY s.id, pc.name, px.name ORDER BY s.name")
            rows = await cursor.fetchall()
    except Exception:
        log.exception("list_squadrons failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, data={"squadrons": [
        {"id": row[0], "name": row[1], "description": row[2] or "", "image_url": row[3] or "",
         "locked": bool(row[4]), "co_ucid": row[5], "xo_ucid": row[6], "role": row[7],
         "channel": row[8], "members": row[10], "first_joined": _stamp(row[9]),
         "co_name": row[11] or "", "xo_name": row[12] or ""}
        for row in rows]})


@action(kind="read")
async def list_squadron_members(ctx: Any, squadron_id: Any) -> ActionResult:
    """Read one squadron's roster: ``{squadron_id, members: [{ucid, name, rank}]}`` in name order.

    ``name`` is the player's current name from ``players`` and an empty string when the database
    holds no row for that ucid — the seat is still a seat and is still returned. ``rank`` is the
    roster's own column, empty for a plain member.

    Readable from the console's page and from the machine surface (:data:`READ_TRANSPORTS`); an
    empty roster is an empty list, and an id nothing answers to is an empty list too — whether the
    squadron exists is ``/squadrons``' answer.
    """
    refusal = _read_refusal(ctx)
    if refusal:
        return ActionResult(success=False, message=refusal)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    wanted = _squadron_id(squadron_id)
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT m.player_ucid, m.rank, p.name FROM squadron_members m "
                "LEFT JOIN players p ON p.ucid = m.player_ucid "
                "WHERE m.squadron_id = %s ORDER BY p.name NULLS LAST, m.player_ucid",
                (wanted,))
            rows = await cursor.fetchall()
    except Exception:
        log.exception("list_squadron_members failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, data={"squadron_id": wanted, "members": [
        {"ucid": row[0], "name": row[2] or "", "rank": row[1] or ""} for row in rows]})


#: The credit split of ONE squadron in ONE campaign: each member's points, largest first. A member
#: with no row in that campaign is still a line of the split, at zero — the roster is the seat.
_SQUADRON_CREDIT_SPLIT_SQL = """
SELECT sm.player_ucid AS ucid,
       p.name,
       COALESCE(SUM(cr.points), 0)::bigint AS points
  FROM squadron_members sm
  LEFT JOIN players p ON p.ucid = sm.player_ucid
  LEFT JOIN credits cr ON cr.player_ucid = sm.player_ucid
                      AND cr.campaign_id = %(campaign_id)s
 WHERE sm.squadron_id = %(squadron_id)s
 GROUP BY sm.player_ucid, p.name
 ORDER BY 3 DESC, LOWER(COALESCE(p.name, '')), sm.player_ucid
"""

SQUADRON_MESSAGE = "One squadron with its standing and its roster."
SQUADRON_CREDITS_MESSAGE = "The squadron's credit split in one campaign."


@action(kind="read")
async def get_squadron(ctx: Any, squadron_id: str) -> ActionResult:
    """One squadron: its standing and its roster — the ``/squadrons/{squadron_id}`` read.

    The site's own read (``site_reads.squadron_detail``) is the whole answer, over the fleet as the
    mission history names it: the squadron's row (``id``, ``name``, ``description``, ``image_url``),
    its ``members``/``active_members``/``campaign_points``, its ``rating`` and ``rating_available``,
    its ``rank`` and the ``total`` it is ranked out of (campaign points, descending), its ``roster``
    (one entry per member of one of the installation's servers, with playtime, sorties, K/D and
    ``last_seen``) and its ``credits`` split. Rows are plain and unformatted.

    A squadron whose roster is empty is a success with ``roster: []`` — a state, not an absence. An
    id no squadron carries is the surface's not-found answer (``code: not_found``), never an empty
    object, and so is an id that is not a number at all.
    """
    site, pool, refusal = await _site_scope(ctx, "")
    if refusal is not None:
        return refusal
    wanted = _squadron_id(squadron_id)
    try:
        data = await site_reads.squadron_detail(site, pool, wanted)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    except Exception:
        log.exception("get_squadron failed")
        return ActionResult(success=False, message=READ_FAILED)
    if data is None:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=UNKNOWN_SQUADRON.format(squadron_id=wanted))
    return ActionResult(success=True, message=SQUADRON_MESSAGE, data=dict(data))


@action(kind="read")
async def get_squadron_credits(ctx: Any, squadron_id: str, campaign: str = "") -> ActionResult:
    """The credit split of one squadron in one campaign — the ``/squadrons/{id}/credits`` read.

    ``campaign`` names the campaign to read; empty serves the campaign running now, which is the
    sibling credit read's rule. The squadron is looked up in :func:`list_squadrons`' own answer, so
    an id that read does not list is the surface's not-found answer (``code: not_found``) here too.
    The split is one entry per seat on the squadron's roster with that member's points in the
    campaign (``0`` when they hold none), largest first, and ``total`` is their sum.

    Returns ``{squadron_id, name, campaign_id, campaign, credits: [{ucid, name, points}], total}``.
    A named campaign nothing answers to, and a database with no running campaign, are the
    not-found answer as well (``code: not_found``); a database without the credit plugin's tables
    answers a sentence a client can show, never an exception.
    """
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    wanted = _squadron_id(squadron_id)
    label = _text(campaign).strip()
    try:
        listing = await list_squadrons(ctx)
    except Exception:
        log.exception("get_squadron_credits failed")
        return ActionResult(success=False, message=READ_FAILED)
    if not listing.success:
        return listing
    found = next((row for row in (listing.data or {}).get("squadrons", [])
                  if _squadron_id(row.get("id")) == wanted), None)
    if found is None:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=UNKNOWN_SQUADRON.format(squadron_id=wanted))
    try:
        async with pool.connection() as conn:
            if label:
                campaigns = await _fetch_all(conn, _CAMPAIGN_BY_NAME_SQL, {"campaign": label})
            else:
                campaigns = await _fetch_all(conn, _CAMPAIGN_RUNNING_SQL, {})
            if not campaigns:
                if label:
                    return ActionResult(success=False, code=NOT_FOUND,
                                        message=NO_CAMPAIGN.format(campaign=label))
                return ActionResult(success=False, code=NOT_FOUND, message=NO_RUNNING_CAMPAIGN)
            campaign_id = campaigns[0].get("id")
            names = await _fetch_all(conn, _SQUADRON_CREDIT_SPLIT_SQL,
                                     {"squadron_id": wanted, "campaign_id": campaign_id})
    except UndefinedTable:
        return ActionResult(success=False, message=CAMPAIGNS_UNAVAILABLE)
    except Exception:
        log.exception("get_squadron_credits failed")
        return ActionResult(success=False, message=READ_FAILED)
    credits = [{"ucid": row.get("ucid"), "name": row.get("name") or "",
                "points": _figure(row.get("points")) or 0} for row in names]
    return ActionResult(success=True, message=SQUADRON_CREDITS_MESSAGE, data={
        "squadron_id": wanted,
        "name": found.get("name") or "",
        "campaign_id": campaign_id,
        "campaign": campaigns[0].get("name") or "",
        "credits": credits,
        "total": sum(entry["points"] for entry in credits),
    })


@action
async def create_squadron(ctx: Any, name: str, description: str = "", locked: Any = False,
                          role_id: Any = None, channel_id: Any = None,
                          co_ucid: str = "") -> ActionResult:
    """Create one squadron, optionally with its CO, its Discord role and its channel.

    The name is unique (the table's index) and the row is written once. A CO given here becomes a
    member with the ``CO`` rank in the same transaction, so a fresh squadron always has a commander
    on its roster; the Discord role is stored as an id and never created — the squadron's listener
    hands it to the member the next time the roster changes.

    A player may hold a seat in several squadrons, so a named CO is never refused for belonging to
    another one: the membership row is keyed by ``(squadron_id, player_ucid)``, which is what makes
    this write a new seat here and an update of the same seat only.

    Returns ``{squadron_id, name, co_ucid}``; an absent ``co_ucid`` is an empty string.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    label = _text(name).strip()
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) name={label}")
    if not label or len(label) > NAME_MAX:
        message = NAME_REFUSAL.format(maximum=NAME_MAX)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message}) name={label}")
    note = _text(description).strip()
    if len(note) > DESCRIPTION_MAX:
        message = DESCRIPTION_REFUSAL.format(maximum=DESCRIPTION_MAX)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message}) name={label}")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    commander = _text(co_ucid).strip().lower()
    if commander and not UCID_PATTERN.fullmatch(commander):
        return await audit_action(ctx, ActionResult(success=False, message=UCID_REFUSAL),
                                  message=f"refused ({UCID_REFUSAL}) name={label}")

    audit = (_("created squadron {name} with CO {ucid}.").format(name=label, ucid=commander)
             if commander else _("created squadron {name}.").format(name=label))
    try:
        async with pool.connection() as conn:
            if commander:
                cursor = await conn.execute("SELECT 1 FROM players WHERE ucid = %s", (commander,))
                if await cursor.fetchone() is None:
                    message = UNKNOWN_PLAYER.format(ucid=commander)
                    return await audit_action(ctx, ActionResult(success=False, message=message),
                                              message=f"refused ({message}) name={label}")
            cursor = await conn.execute(
                "INSERT INTO squadrons (name, description, role, channel, locked, co_ucid) "
                "VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (label, note or None, _snowflake(role_id), _snowflake(channel_id),
                 _flag(locked), commander or None))
            squadron_id = (await cursor.fetchone())[0]
            if commander:
                await conn.execute(
                    "INSERT INTO squadron_members (squadron_id, player_ucid, rank) VALUES (%s, %s, 'CO') "
                    "ON CONFLICT (squadron_id, player_ucid) DO UPDATE SET rank = EXCLUDED.rank",
                    (squadron_id, commander))
    except UniqueViolation:
        message = DUPLICATE_NAME.format(name=label)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    except ForeignKeyViolation:
        message = UNKNOWN_PLAYER.format(ucid=commander)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message}) name={label}")
    except Exception as ex:
        log.exception("create_squadron failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The squadron could not be created: {error}")
                              .format(error=ex)), message=audit)

    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron_id, "name": label,
                                              "co_ucid": commander},
                          message=_("Squadron '{name}' created.").format(name=label)),
        message=audit)


@action
async def assign_squadron_commander(ctx: Any, squadron_id: Any, ucid: str,
                                    rank: str = "CO") -> ActionResult:
    """Hand a squadron's CO or XO post to one player.

    The player is written into the roster with that rank AND into ``squadrons.co_ucid`` /
    ``xo_ucid``, which is the column the site, the commands and the application inbox read. A player
    may hold seats in several squadrons, so this only ever ADDS or UPDATES the seat in THIS
    squadron: the existing membership rows elsewhere are left alone, and the player becomes the
    commander of both.

    Promotion between the two posts keeps one commander per post: a pilot who was the XO and becomes
    the CO is cleared from ``xo_ucid``, so the same player is never both.

    A commander is always ON the roster: a player who is not a member of THIS squadron is refused
    (the seat is never created by a promotion — membership is its own write).

    Returns ``{squadron_id, ucid, rank}``.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) squadron={squadron_id}")
    wanted = _rank(rank)
    if not wanted:
        return await audit_action(ctx, ActionResult(success=False, message=RANK_REFUSAL),
                                  message=f"refused ({RANK_REFUSAL}) squadron={squadron_id}")
    player = _text(ucid).strip().lower()
    if not UCID_PATTERN.fullmatch(player):
        return await audit_action(ctx, ActionResult(success=False, message=UCID_REFUSAL),
                                  message=f"refused ({UCID_REFUSAL}) squadron={squadron_id}")
    try:
        squadron = int(squadron_id)
    except (TypeError, ValueError):
        squadron = 0
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)

    name = ""
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute("SELECT name FROM squadrons WHERE id = %s", (squadron,))
            row = await cursor.fetchone()
            if row is None:
                message = UNKNOWN_SQUADRON.format(squadron_id=squadron)
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message})")
            name = row[0]
            cursor = await conn.execute("SELECT 1 FROM players WHERE ucid = %s", (player,))
            if await cursor.fetchone() is None:
                message = UNKNOWN_PLAYER.format(ucid=player)
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message}) squadron={squadron}")
            cursor = await conn.execute(
                "SELECT 1 FROM squadron_members WHERE squadron_id = %s AND player_ucid = %s",
                (squadron, player))
            if await cursor.fetchone() is None:
                return await audit_action(
                    ctx, ActionResult(success=False, message=NOT_A_MEMBER),
                    message=f"refused ({NOT_A_MEMBER}) squadron={squadron} ucid={player}")
            await conn.execute(
                "INSERT INTO squadron_members (squadron_id, player_ucid, rank) VALUES (%s, %s, %s) "
                "ON CONFLICT (squadron_id, player_ucid) DO UPDATE SET rank = EXCLUDED.rank",
                (squadron, player, wanted))
            column = "co_ucid" if wanted == "CO" else "xo_ucid"
            other = "xo_ucid" if wanted == "CO" else "co_ucid"
            # the PREVIOUS holder of this post leaves it: one post, one holder, in both places the
            # rank is read from — the roster row (the page's tag, the Discord notification's
            # recipient list) and ``squadrons`` itself
            await conn.execute(
                "UPDATE squadron_members SET rank = NULL "
                "WHERE squadron_id = %s AND player_ucid <> %s AND rank = %s",
                (squadron, player, wanted))
            await conn.execute(
                f"UPDATE squadrons SET {column} = %s, "
                f"{other} = CASE WHEN {other} = %s THEN NULL ELSE {other} END WHERE id = %s",
                (player, player, squadron))
    except Exception as ex:
        log.exception("assign_squadron_commander failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The commander could not be set: {error}")
                              .format(error=ex)), message=f"squadron={squadron}")

    audit = _("set the {rank} of squadron {name} to {ucid}.").format(rank=wanted, name=name,
                                                                    ucid=player)
    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron, "ucid": player, "rank": wanted},
                          message=_("{rank} of '{name}' set.").format(rank=wanted, name=name)),
        message=audit)


@action
async def clear_squadron_post(ctx: Any, squadron_id: Any, rank: str = "CO") -> ActionResult:
    """Empty one of a squadron's two command posts.

    Both places the rank is read from are cleared in the same transaction: the roster row of the
    player holding the post loses its ``rank``, and ``squadrons.co_ucid`` / ``xo_ucid`` is set to
    NULL. Clearing one place only would leave the page tagging a commander the column no longer
    names, or the commands messaging one the roster has released.

    A post nobody holds is a success that writes nothing — the caller asked for an empty post and
    that is what it already is.

    Returns ``{squadron_id, rank, cleared}``.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) squadron={squadron_id}")
    wanted = _rank(rank)
    if not wanted:
        return await audit_action(ctx, ActionResult(success=False, message=RANK_REFUSAL),
                                  message=f"refused ({RANK_REFUSAL}) squadron={squadron_id}")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    squadron = _squadron_id(squadron_id)
    name = ""
    holder = None
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "SELECT name, co_ucid, xo_ucid FROM squadrons WHERE id = %s", (squadron,))
            row = await cursor.fetchone()
            if row is None:
                message = UNKNOWN_SQUADRON.format(squadron_id=squadron)
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message})")
            name = row[0]
            holder = row[1] if wanted == "CO" else row[2]
            if holder:
                column = "co_ucid" if wanted == "CO" else "xo_ucid"
                await conn.execute(
                    "UPDATE squadron_members SET rank = NULL "
                    "WHERE squadron_id = %s AND player_ucid = %s AND rank = %s",
                    (squadron, holder, wanted))
                await conn.execute(
                    f"UPDATE squadrons SET {column} = NULL WHERE id = %s", (squadron,))
    except Exception as ex:
        log.exception("clear_squadron_post failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The squadron could not be changed: {error}")
                              .format(error=ex)), message=f"squadron={squadron}")

    message = POST_EMPTY.format(rank=wanted, name=name)
    audit = (CLEARED_AUDIT.format(rank=wanted, name=name) if holder else message)
    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron, "rank": wanted,
                                              "cleared": bool(holder)}, message=message),
        message=audit)


@action
async def lock_squadron(ctx: Any, squadron_id: Any, locked: Any = True) -> ActionResult:
    """Open or close a squadron's applications — the same ``locked`` switch ``/squadron lock`` sets.

    Returns ``{squadron_id, locked}``.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) squadron={squadron_id}")
    try:
        squadron = int(squadron_id)
    except (TypeError, ValueError):
        squadron = 0
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    state = _flag(locked)
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "UPDATE squadrons SET locked = %s WHERE id = %s RETURNING name", (state, squadron))
            row = await cursor.fetchone()
    except Exception as ex:
        log.exception("lock_squadron failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The squadron could not be changed: {error}")
                              .format(error=ex)), message=f"squadron={squadron}")
    if row is None:
        message = UNKNOWN_SQUADRON.format(squadron_id=squadron)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    name = row[0]
    audit = _("{state} squadron {name}.").format(
        state=_("locked") if state else _("unlocked"), name=name)
    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron, "locked": state},
                          message=_("'{name}' is {state}.").format(
                              name=name, state=_("locked") if state else _("open"))),
        message=audit)


@action
async def update_squadron(ctx: Any, squadron_id: Any, name: str, description: str = "",
                          image_url: str = "", role_id: Any = None, channel_id: Any = None,
                          locked: Any = False) -> ActionResult:
    """Change one squadron's name, note, image and its two Discord references.

    The name keeps the table's rules: non-empty, bounded, and unique across squadrons (the live
    ``idx_squadrons_name`` index), so a name another squadron holds is refused. ``image_url`` is
    empty or an absolute ``http://``/``https://`` URL with a host — a relative path, ``data:`` and
    ``javascript:`` are refused by the field's own sentence.

    Returns ``{squadron_id, name, image_url}``.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    label = _text(name).strip()
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) squadron={squadron_id}")
    if not label or len(label) > NAME_MAX:
        message = NAME_REFUSAL.format(maximum=NAME_MAX)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message}) squadron={squadron_id}")
    note = _text(description).strip()
    if len(note) > DESCRIPTION_MAX:
        message = DESCRIPTION_REFUSAL.format(maximum=DESCRIPTION_MAX)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message}) squadron={squadron_id}")
    image = _image_url(image_url)
    if image is None:
        return await audit_action(
            ctx, ActionResult(success=False, message=IMAGE_REFUSAL),
            message=f"refused ({IMAGE_REFUSAL}) squadron={squadron_id} image={_text(image_url)}")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    squadron = _squadron_id(squadron_id)
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute(
                "UPDATE squadrons SET name = %s, description = %s, image_url = %s, role = %s, "
                "channel = %s, locked = %s WHERE id = %s RETURNING name",
                (label, note or None, image, _snowflake(role_id), _snowflake(channel_id),
                 _flag(locked), squadron))
            row = await cursor.fetchone()
    except UniqueViolation:
        message = DUPLICATE_NAME.format(name=label)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    except Exception as ex:
        log.exception("update_squadron failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The squadron could not be changed: {error}")
                              .format(error=ex)), message=f"squadron={squadron}")
    if row is None:
        message = UNKNOWN_SQUADRON.format(squadron_id=squadron)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    audit = _("changed squadron {name}.").format(name=label)
    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron, "name": label,
                                              "image_url": image},
                          message=_("Squadron '{name}' saved.").format(name=label)),
        message=audit)


@action
async def delete_squadron(ctx: Any, squadron_id: Any) -> ActionResult:
    """Remove one squadron; its roster and its applications follow through their foreign keys.

    The deletion is one statement and the schema does the rest: ``squadron_members`` and
    ``squadron_applications`` both cascade from ``squadrons(id)``, so neither table is touched here.
    The audit entry names the squadron as it was.

    Returns ``{squadron_id, name}``.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) squadron={squadron_id}")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    squadron = _squadron_id(squadron_id)
    name = ""
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute("SELECT name FROM squadrons WHERE id = %s", (squadron,))
            row = await cursor.fetchone()
            if row is None:
                message = UNKNOWN_SQUADRON.format(squadron_id=squadron)
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message})")
            name = row[0]
            await conn.execute("DELETE FROM squadrons WHERE id = %s", (squadron,))
    except Exception as ex:
        log.exception("delete_squadron failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The squadron could not be deleted: {error}")
                              .format(error=ex)), message=f"squadron={squadron}")

    audit = _("deleted squadron {name}.").format(name=name)
    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron, "name": name},
                          message=_("Squadron '{name}' deleted.").format(name=name)),
        message=audit)


@action
async def add_squadron_member(ctx: Any, squadron_id: Any, ucid: str) -> ActionResult:
    """Put one player on a squadron's roster.

    The UCID must belong to a known player. The roster key is ``(squadron_id, player_ucid)``, so a
    player already on this roster is not an error: the call answers success with the "already a
    member" sentence and writes nothing. A plain member carries no command rank.

    Returns ``{squadron_id, ucid, added}``.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) squadron={squadron_id}")
    player = _text(ucid).strip().lower()
    if not UCID_PATTERN.fullmatch(player):
        return await audit_action(ctx, ActionResult(success=False, message=UCID_REFUSAL),
                                  message=f"refused ({UCID_REFUSAL}) squadron={squadron_id}")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    squadron = _squadron_id(squadron_id)
    name = ""
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute("SELECT name FROM squadrons WHERE id = %s", (squadron,))
            row = await cursor.fetchone()
            if row is None:
                message = UNKNOWN_SQUADRON.format(squadron_id=squadron)
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message})")
            name = row[0]
            cursor = await conn.execute("SELECT 1 FROM players WHERE ucid = %s", (player,))
            if await cursor.fetchone() is None:
                message = TARGET_NOT_FOUND.format(ucid=player)
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message}) squadron={squadron}")
            cursor = await conn.execute(
                "INSERT INTO squadron_members (squadron_id, player_ucid, rank) "
                "VALUES (%s, %s, NULL) ON CONFLICT (squadron_id, player_ucid) DO NOTHING "
                "RETURNING player_ucid", (squadron, player))
            added = await cursor.fetchone() is not None
    except Exception as ex:
        log.exception("add_squadron_member failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The member could not be added: {error}")
                              .format(error=ex)), message=f"squadron={squadron}")

    if added:
        audit = _("added player {ucid} to squadron {name}.").format(ucid=player, name=name)
        message = _("{ucid} joined '{name}'.").format(ucid=player, name=name)
    else:
        audit = _("player {ucid} is already a member of squadron {name}.").format(
            ucid=player, name=name)
        message = ALREADY_MEMBER.format(ucid=player, name=name)
    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron, "ucid": player,
                                              "added": added}, message=message),
        message=audit)


@action
async def remove_squadron_member(ctx: Any, squadron_id: Any, ucid: str) -> ActionResult:
    """Take one player off a squadron's roster.

    The roster row is the only write: ``trg_clear_co_xo`` clears ``co_ucid``/``xo_ucid`` after the
    delete, so this action must not repeat that update. A player who is not on the roster answers
    success with the "not on the roster" sentence.

    Returns ``{squadron_id, ucid, removed}``.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal}) squadron={squadron_id}")
    player = _text(ucid).strip().lower()
    if not UCID_PATTERN.fullmatch(player):
        return await audit_action(ctx, ActionResult(success=False, message=UCID_REFUSAL),
                                  message=f"refused ({UCID_REFUSAL}) squadron={squadron_id}")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    squadron = _squadron_id(squadron_id)
    name = ""
    try:
        async with pool.connection() as conn:
            cursor = await conn.execute("SELECT name FROM squadrons WHERE id = %s", (squadron,))
            row = await cursor.fetchone()
            if row is None:
                message = UNKNOWN_SQUADRON.format(squadron_id=squadron)
                return await audit_action(ctx, ActionResult(success=False, message=message),
                                          message=f"refused ({message})")
            name = row[0]
            cursor = await conn.execute(
                "DELETE FROM squadron_members WHERE squadron_id = %s AND player_ucid = %s",
                (squadron, player))
            removed = cursor.rowcount > 0
    except Exception as ex:
        log.exception("remove_squadron_member failed")
        return await audit_action(
            ctx, ActionResult(success=False, message=_("The member could not be removed: {error}")
                              .format(error=ex)), message=f"squadron={squadron}")

    if removed:
        audit = _("removed player {ucid} from squadron {name}.").format(ucid=player, name=name)
        message = _("{ucid} left '{name}'.").format(ucid=player, name=name)
    else:
        audit = _("player {ucid} was not on the roster of squadron {name}.").format(
            ucid=player, name=name)
        message = NOT_ON_ROSTER.format(ucid=player, name=name)
    return await audit_action(
        ctx, ActionResult(success=True, data={"squadron_id": squadron, "ucid": player,
                                              "removed": removed}, message=message),
        message=audit)


# --------------------------------------------------------------------------- statistics reads

#: The upper bound of the aircraft ranking a caller may ask for; ``top_aircraft`` bounds the bottom.
AIRCRAFT_LIMIT_MAX = 50

#: The sentences a machine client can show. Plain English on purpose: these are wire payloads, not
#: console copy, and a client that renders ``message`` needs no catalog to read them.
STATISTICS_UNAVAILABLE = ("This installation has no statistics: the aggregate views the "
                          "statistics are read from are missing.")
CARRIER_UNAVAILABLE = "This installation records no carrier qualifications."
UCID_REQUIRED = "A UCID is required."
COMMUNITY_MESSAGE = "Community statistics."
ACTIVITY_MESSAGE = "Activity statistics."
HOURS_MESSAGE = "Activity by hour of day and weekday."
AIRCRAFT_MESSAGE = "Most-flown aircraft."
CARRIER_BOARD_MESSAGE = "Carrier board."
CARRIER_RECORD_MESSAGE = "Carrier record."


async def _site_scope(ctx: Any, server_name: Any) -> tuple[Any, Any, ActionResult | None]:
    """The site scope and the pool a ``site_reads`` call runs against, or the refusal to answer.

    ``site_reads`` binds one array of server names into every statement (``_server_list`` raises
    ``ValueError`` without a site), so the scope is built here, once, for all six reads:

    * ``server_name`` names ONE server, resolved through the caller's scope — a name nothing answers
      to, or one this caller may not see, is that resolution's own refusal and no read runs;
    * without it the scope is the fleet as the MISSION HISTORY names it (``SELECT DISTINCT
      server_name FROM missions``), not the configured server list, so a renamed or retired server
      still counts.
    """
    pool = _pool(ctx)
    if pool is None:
        return None, None, ActionResult(success=False, message=DB_UNAVAILABLE)
    name = _text(server_name).strip()
    if name:
        resolution = await ctx.resolve_scoped_server(name)
        if not resolution.is_found:
            # NOT_PERMITTED carries no sentence of its own (the route words that one), so the
            # not-found wording is the fallback: a machine client is told the name, not the reason.
            message = resolution.message or f"Server '{name}' not found."
            return None, None, ActionResult(success=False, code=NOT_FOUND, message=message)
        resolved = _text(getattr(resolution.server, "name", "")) or name
        return types.SimpleNamespace(servers=frozenset({resolved})), pool, None
    async with pool.connection() as conn:
        cursor = await conn.execute("SELECT DISTINCT server_name FROM missions")
        rows = await cursor.fetchall()
    names = {_text(row[0]).strip() for row in rows or ()
             if row and row[0] is not None and _text(row[0]).strip()}
    return types.SimpleNamespace(servers=frozenset(names)), pool, None


@action(kind="read")
async def get_community_statistics(ctx: Any, server_name: str = "") -> ActionResult:
    """The community's headline figures over the fleet, or over one server.

    ``server_name`` narrows the read to one server; without it the scope is every server the mission
    history names. Returns ``community_totals``' own keys: ``known_pilots``, ``total_playtime``,
    ``avg_session``, ``sessions``, ``sorties``, ``air_starts``, ``missions_flown``,
    ``active_this_week``, ``active_last_week``, ``active_change``.
    """
    site, pool, refusal = await _site_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    try:
        data = await site_reads.community_totals(site, pool)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    return ActionResult(success=True, data=dict(data), message=COMMUNITY_MESSAGE)


@action(kind="read")
async def get_activity_statistics(ctx: Any, server_name: str = "",
                                  window: str = site_reads.DEFAULT_ACTIVITY_WINDOW) -> ActionResult:
    """Playtime, pilots and sorties per ISO week over the fleet, or over one server.

    ``window`` is one of ``site_reads.ACTIVITY_WINDOWS`` (``30d``, ``90d``, ``1y``, ``all``); any
    other value resolves to the default and the answer states the window it served. Returns
    ``activity_over_time``' own keys: ``window``, ``weeks``, ``air_starts``.
    """
    site, pool, refusal = await _site_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    try:
        data = await site_reads.activity_over_time(site, pool, window)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    return ActionResult(success=True, data=dict(data), message=ACTIVITY_MESSAGE)


@action(kind="read")
async def get_hours_statistics(ctx: Any, server_name: str = "") -> ActionResult:
    """Flight time by UTC hour of day and by ISO weekday, zero-filled over the scope.

    Returns ``hours_of_day``' own keys: ``hours`` (24 entries) and ``weekdays`` (7 entries).
    """
    site, pool, refusal = await _site_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    try:
        data = await site_reads.hours_of_day(site, pool)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    return ActionResult(success=True, data=dict(data), message=HOURS_MESSAGE)


@action(kind="read")
async def get_aircraft_statistics(ctx: Any, server_name: str = "",
                                  limit: int = site_reads.AIRCRAFT_ROWS) -> ActionResult:
    """The most-flown airframes of the scope by playtime, with their session counts.

    ``limit`` is bounded 1..:data:`AIRCRAFT_LIMIT_MAX` and defaults to ``site_reads.AIRCRAFT_ROWS``.
    Returns ``top_aircraft``' own keys: ``limit`` and ``rows``.
    """
    site, pool, refusal = await _site_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    try:
        wanted = int(limit)
    except (TypeError, ValueError):
        wanted = site_reads.AIRCRAFT_ROWS
    wanted = max(1, min(wanted, AIRCRAFT_LIMIT_MAX))
    try:
        data = await site_reads.top_aircraft(site, pool, wanted)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    return ActionResult(success=True, data=dict(data), message=AIRCRAFT_MESSAGE)


@action(kind="read")
async def get_carrier_board(ctx: Any, server_name: str = "", airframe: str = "") -> ActionResult:
    """The carrier board: every pilot's record and one grid column per pass, over the scope.

    ``airframe`` narrows the board to one ``unit_type``; empty means every airframe. Returns
    ``carrier_board``' own keys: ``columns``, ``airframes``, ``pilots``, ``totals``. A database
    without the carrier plugin's table is a typed refusal, never an empty board.
    """
    site, pool, refusal = await _site_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    wanted = _text(airframe).strip()
    try:
        data = await site_reads.carrier_board(site, pool, wanted or None)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    if data is None:
        return ActionResult(success=False, message=CARRIER_UNAVAILABLE)
    return ActionResult(success=True, data=dict(data), message=CARRIER_BOARD_MESSAGE)


@action(kind="read")
async def get_carrier_record(ctx: Any, ucid: str, server_name: str = "",
                             offset: int = 0) -> ActionResult:
    """One pilot's carrier record over the scope, one page of passes at a time.

    ``ucid`` is a path segment and therefore required: a blank or whitespace-only value is a typed
    refusal, not an empty record. ``offset`` pages the newest-first pass list by
    ``site_reads.CARRIER_TRAP_PAGE_SIZE`` rows. Returns ``carrier_record``' own keys: ``ucid``,
    ``name``, ``totals``, ``traps``, ``achievements``, ``page``, ``truncated``.
    """
    player = _text(ucid).strip()
    if not player:
        return ActionResult(success=False, message=UCID_REQUIRED)
    try:
        start = max(int(offset), 0)
    except (TypeError, ValueError):
        start = 0
    site, pool, refusal = await _site_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    try:
        data = await site_reads.carrier_record(site, pool, player, start)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    if data is None:
        return ActionResult(success=False, message=CARRIER_UNAVAILABLE)
    return ActionResult(success=True, data=dict(data), message=CARRIER_RECORD_MESSAGE)


# --------------------------------------------------------------------------- player reads

#: The selectors a search accepts. At least ONE is required: ``players`` holds every player the
#: installation ever saw, so a call naming none is a full load rather than a search.
PLAYER_SELECTORS: tuple[str, ...] = ("nick", "ucid", "discord_id")

#: The search page: the size a call gets when it states none, and the ceiling it is held to. A
#: caller may page, never widen the page.
PLAYER_SEARCH_LIMIT = 25
PLAYER_SEARCH_LIMIT_MAX = 200

#: The furthest a search may start from: a PAGE BOUND, not a data bound. Without it an over-large
#: ``offset`` makes the database walk the whole ordered set before the ``LIMIT`` applies, which is
#: the "search, not a dump" rule only half kept.
PLAYER_SEARCH_OFFSET_MAX = 10_000

#: ``players.discord_id`` uses ``-1`` for "no link", which is not an id: the payload says ``null``.
UNLINKED = -1

PLAYERS_MESSAGE = "Players matching the search."
PROFILE_MESSAGE = "Player profile."
PLAYER_STATS_MESSAGE = "Player statistics."
STANDING_MESSAGE = "Player standing."
PROGRESS_MESSAGE = "Player progress."
SORTIES_MESSAGE = "Player sorties."
SELECTOR_REQUIRED = (f"A search needs one of {', '.join(PLAYER_SELECTORS)}: this table holds every "
                     "player the installation ever saw.")
AT_REFUSAL = ("at must be a date the name applied on, as an ISO date (YYYY-MM-DD) or timestamp.")
#: A selector value that is not the shape its column holds at all: a malformed REQUEST (400), never
#: a not-found — a client must be able to tell "not an id" from "no player carries that id".
DISCORD_ID_REFUSAL = ("discord_id must be a Discord id: a digits-only snowflake such as "
                      "123456789012345678.")
#: One sentence per selector, so a miss names the value the caller actually sent.
SELECTOR_MISS = {
    "ucid": "No player with UCID '{value}'.",
    "nick": "No player matches the name '{value}'.",
    "discord_id": "No player is linked to Discord id {value}.",
}

#: A player's own record. ``players`` carries no server column, so this read has no site filter:
#: it answers the one UCID it is asked for.
_PLAYER_IDENTITY_SQL = """
SELECT p.ucid, p.name, p.discord_id, p.first_seen, p.last_seen
  FROM players p
 WHERE p.ucid = %(ucid)s
 LIMIT 1
"""

#: The search: ONE statement, ONE page, and a ``LIMIT`` the caller cannot widen past
#: :data:`PLAYER_SEARCH_LIMIT_MAX`. A name is matched case-insensitively as a SUBSTRING of the
#: player's current name or of a name they used before (``players_hist``). ``{seen_on}`` is the
#: ``at`` restriction, pasted as one of two fixed sentences or left empty — never caller text.
_PLAYER_SEARCH_SQL = """
SELECT p.ucid, p.name AS nick, p.discord_id, p.last_seen
  FROM players p
 WHERE (
        (%(nick)s <> '' AND LOWER(p.name) LIKE %(pattern)s)
     OR (%(nick)s <> '' AND EXISTS (
             SELECT 1
               FROM players_hist h
              WHERE h.ucid = p.ucid
                AND LOWER(h.name) LIKE %(pattern)s
                {seen_on}))
     OR (%(ucid)s <> '' AND p.ucid = %(ucid)s)
     OR (%(discord_id)s IS NOT NULL AND p.discord_id = %(discord_id)s)
 )
 ORDER BY LOWER(p.name), p.ucid
 LIMIT %(limit)s OFFSET %(offset)s
"""

#: The ``at`` restriction on a HISTORIC name: a ``players_hist`` row's ``time`` is the moment the
#: name stopped being used, so the name was still in force on every date up to it. The CURRENT name
#: is in force now and therefore at any date the caller names — it needs no restriction.
_SEEN_ON = "AND h.time >= %(at)s::timestamp"


def _stamp(value: Any) -> str | None:
    """A date/time column as an ISO string, or ``None`` for a value that is not one."""
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _linked(value: Any) -> int | None:
    """A ``players.discord_id`` as an id, or ``None`` — ``-1`` means "not linked", not an id."""
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > UNLINKED else None


def _pattern(value: str) -> str:
    """*value* as a BOUND ``LIKE`` pattern: lower-cased, wildcard-escaped, wrapped in ``%``.

    The escape characters are doubled so a caller's ``%`` or ``_`` is a literal, and the pattern
    travels as a parameter — the statement's own ``LIKE`` uses the default backslash escape.
    """
    escaped = value.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _at_stamp(value: Any) -> datetime | None:
    """The ``at`` selector as a datetime, ``None`` when it states none.

    Raises :class:`ValueError` for a value that is not an ISO date or timestamp; the action answers
    that as its own refusal rather than running a statement with an unreadable bound.
    """
    text = _text(value).strip()
    return datetime.fromisoformat(text) if text else None


async def _fetch_all(conn: Any, statement: str, params: Any) -> list[dict]:
    """Every row of *statement* as a plain dict (no driver row object leaves this module)."""
    from psycopg.rows import dict_row

    async with conn.cursor(row_factory=dict_row) as cursor:
        await cursor.execute(statement, params)
        return [dict(row) async for row in cursor]


def _selector_miss(nick: str, ucid: str, discord_id: str) -> str:
    """The not-found sentence for the selector the caller actually sent.

    A call may state several; the identity selectors are the more specific, so they are named
    first — ucid, then the Discord link, then the name.
    """
    for key, value in (("ucid", ucid), ("discord_id", discord_id), ("nick", nick)):
        if value:
            return SELECTOR_MISS[key].format(value=value)
    return SELECTOR_REQUIRED


def _search_limits(limit: Any, offset: Any) -> tuple[int, int]:
    """``(size, start)`` for a search: a page of 1..:data:`PLAYER_SEARCH_LIMIT_MAX`, from
    0..:data:`PLAYER_SEARCH_OFFSET_MAX`."""
    try:
        size = int(limit)
    except (TypeError, ValueError):
        size = PLAYER_SEARCH_LIMIT
    try:
        start = int(offset)
    except (TypeError, ValueError):
        start = 0
    return (max(1, min(size, PLAYER_SEARCH_LIMIT_MAX)),
            max(0, min(start, PLAYER_SEARCH_OFFSET_MAX)))


@action(kind="read")
async def find_players(ctx: Any, nick: str = "", ucid: str = "", discord_id: str = "",
                       at: str = "", limit: int = PLAYER_SEARCH_LIMIT,
                       offset: int = 0) -> ActionResult:
    """Find players by name, UCID or Discord link — the ``/players`` search.

    At least one of ``nick``, ``ucid`` or ``discord_id`` is REQUIRED: the table holds every player
    the installation ever saw, and a call naming none is answered with a refusal naming the three
    rather than with a load. A selector that matches nothing is the surface's not-found answer
    (``code: not_found``), never an empty page that reads like success.

    *nick* is matched case-insensitively as a SUBSTRING of the player's current name or of a former
    one (``players_hist``). *at* narrows the former-name match to the names that were in force on
    that date (an ISO date or timestamp): a historic row's ``time`` is the moment the name stopped
    being used, so the name applied at every date up to it. The current name is in force now and is
    therefore matched at any date. *at* without *nick* states nothing and is not bound.

    *limit* defaults to :data:`PLAYER_SEARCH_LIMIT` and is CLAMPED to
    :data:`PLAYER_SEARCH_LIMIT_MAX` — an over-large page is served the maximum, never obeyed — and
    *offset* pages. The statement carries that ``LIMIT`` itself, so no caller can turn the search
    into a full load.

    A ``discord_id`` that is not a digits-only snowflake at all is a MALFORMED REQUEST and answers
    :data:`DISCORD_ID_REFUSAL` — a plain 400, so a client can tell it from the not-found answer a
    well-formed id nobody carries gets.

    *offset* is likewise clamped, to 0..:data:`PLAYER_SEARCH_OFFSET_MAX`: an over-large page start
    is served the ceiling rather than making the database walk the whole ordered set. The answer
    states the ``offset`` it served.

    Returns ``{players: [{ucid, nick, discord_id, last_seen}], limit, offset}``, the page served.
    ``discord_id`` is ``null`` for an unlinked player and ``last_seen`` ``null`` for one no session
    has stamped.
    """
    name = _text(nick).strip()
    player_ucid = _text(ucid).strip()
    link = _text(discord_id).strip()
    if not (name or player_ucid or link):
        return ActionResult(success=False, message=SELECTOR_REQUIRED)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        since = _at_stamp(at)
    except ValueError:
        return ActionResult(success=False, message=AT_REFUSAL)
    wanted_link: int | None = None
    if link:
        wanted_link = _snowflake(link)
        if wanted_link is None:
            return ActionResult(success=False, message=DISCORD_ID_REFUSAL)
    size, start = _search_limits(limit, offset)
    # the ``at`` restriction belongs to the NAME branch, so a call that names no name binds nothing
    seen_on = since if name else None
    params: dict[str, Any] = {"nick": name, "pattern": _pattern(name), "ucid": player_ucid,
                              "discord_id": wanted_link, "limit": size, "offset": start}
    if seen_on is not None:
        params["at"] = seen_on
    try:
        async with pool.connection() as conn:
            rows = await _fetch_all(conn, _PLAYER_SEARCH_SQL.format(
                seen_on=_SEEN_ON if seen_on is not None else ""), params)
    except Exception:
        log.exception("find_players failed")
        return ActionResult(success=False, message=READ_FAILED)
    if not rows:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=_selector_miss(name, player_ucid, link))
    return ActionResult(success=True, message=PLAYERS_MESSAGE, data={
        "players": [{"ucid": row.get("ucid"),
                     "nick": row.get("nick") or "",
                     "discord_id": _linked(row.get("discord_id")),
                     "last_seen": _stamp(row.get("last_seen"))} for row in rows],
        "limit": size,
        "offset": start,
    })


@action(kind="read")
async def get_player_profile(ctx: Any, ucid: str) -> ActionResult:
    """One player's profile — the ``/players/{ucid}`` read.

    The identity is the ``players`` row (a UCID exists whether or not the pilot ever flew), so a
    player the installation has never seen is the surface's not-found answer (``code:
    not_found``), never an empty profile that reads like success.

    Returns ``{ucid, nick, discord_id, first_seen, last_seen, servers}``. ``discord_id`` is ``null``
    for an unlinked player. ``servers`` is ``site_reads.pilot_statistics``' own per-server
    break-down (playtime, sessions, kills, deaths, K/D), so the profile and the statistics read
    cannot disagree about a server's figure; a database without the statistics tables answers an
    empty break-down rather than a refusal, because the identity it was asked for is still there.
    """
    wanted = _text(ucid).strip()
    if not wanted:
        return ActionResult(success=False, message=UCID_REQUIRED)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            rows = await _fetch_all(conn, _PLAYER_IDENTITY_SQL, {"ucid": wanted})
    except Exception:
        log.exception("get_player_profile failed")
        return ActionResult(success=False, message=READ_FAILED)
    if not rows:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=UNKNOWN_PLAYER.format(ucid=wanted))
    identity = rows[0]
    try:
        site, _, refusal = await _site_scope(ctx, "")
        if refusal is not None:
            return refusal
        numbers = await site_reads.pilot_statistics(site, pool, wanted, "all")
        servers = numbers.get("per_server") or []
    except UndefinedTable:
        servers = []
    except Exception:
        log.exception("get_player_profile failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=PROFILE_MESSAGE, data={
        "ucid": identity.get("ucid") or wanted,
        "nick": identity.get("name") or "",
        "discord_id": _linked(identity.get("discord_id")),
        "first_seen": _stamp(identity.get("first_seen")),
        "last_seen": _stamp(identity.get("last_seen")),
        "servers": servers,
    })


@action(kind="read")
async def get_player_standing(ctx: Any, ucid: str, period: str = "quarter") -> ActionResult:
    """One player's place in the K/D cohort — the ``/players/{ucid}/standing`` read.

    The numbers are ``site_reads.pilot_standing``'s own: the cohort is every pilot with at least
    that read's flight floor in *period*, ranked on the leaderboard's own K/D. The read takes no
    server scope, so the cohort is the fleet's, not one server's.

    *period* is the bot's own vocabulary (``all``, ``today``, ``yesterday``, ``day``, ``week``,
    ``month``, ``quarter``, ``halfyear``, ``year``); any other value is served as ``all``, which
    the answer states.

    Returns ``{period, floor, size, place, value, sorties, cuts, air_starts}``. ``place`` and
    ``value`` are ``null`` for a pilot the cohort does not rank, and a band the cohort is too small
    to have answers ``null`` in ``cuts`` — a state, not a refusal.
    """
    wanted = _text(ucid).strip()
    if not wanted:
        return ActionResult(success=False, message=UCID_REQUIRED)
    site, pool, refusal = await _site_scope(ctx, "")
    if refusal is not None:
        return refusal
    try:
        numbers = await site_reads.pilot_standing(site, pool, wanted, period)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_standing failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=STANDING_MESSAGE, data=dict(numbers))


@action(kind="read")
async def get_player_progress(ctx: Any, ucid: str, period: str = "quarter") -> ActionResult:
    """One player's flights over time — the ``/players/{ucid}/progress`` read.

    The numbers are ``site_reads.pilot_progress``'s own: a sortie is a FLIGHT reconstructed from
    the event stream, not a ``statistics`` row — one boarding can hold two flights, and a pilot who
    never left the ramp is no flight at all. The read takes no server scope, so the flights are the
    fleet's, not one server's.

    *period* is the bot's own vocabulary (``all``, ``today``, ``yesterday``, ``day``, ``week``,
    ``month``, ``quarter``, ``halfyear``, ``year``); any other value is served as ``all``, which
    the answer states.

    Returns ``{period, grain, buckets, sorties, returned, lost, unfinished, aborted, kills, kd,
    return_rate}``. A database without the ``missionstats`` table answers the sentence the other
    event read answers (:data:`EVENTS_UNAVAILABLE`), never an empty object that reads like success.
    """
    wanted = _text(ucid).strip()
    if not wanted:
        return ActionResult(success=False, message=UCID_REQUIRED)
    site, pool, refusal = await _site_scope(ctx, "")
    if refusal is not None:
        return refusal
    try:
        numbers = await site_reads.pilot_progress(site, pool, wanted, period)
    except UndefinedTable:
        return ActionResult(success=False, message=EVENTS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_progress failed")
        return ActionResult(success=False, message=READ_FAILED)
    if numbers is None:
        return ActionResult(success=False, message=EVENTS_UNAVAILABLE)
    return ActionResult(success=True, message=PROGRESS_MESSAGE, data=dict(numbers))


@action(kind="read")
async def get_player_stats(ctx: Any, ucid: str, period: str = "all",
                           server_name: str = "") -> ActionResult:
    """One player's statistics over one period — the ``/players/{ucid}/stats`` read.

    The numbers are the legacy ``/stats`` reader's and they come from ``site_reads.
    pilot_statistics``, the ONE per-pilot, per-period read this installation has: playtime,
    sessions, distinct missions, every kill and death counter with the PvP split, takeoffs,
    landings, ejections, crashes, teamkills, both K/D ratios and the per-airframe and per-server
    rows. A caller may compare them against the legacy answer for the same UCID: they are the same
    columns.

    *period* is the bot's own vocabulary (``all``, ``today``, ``yesterday``, ``day``, ``week``,
    ``month``, ``quarter``, ``halfyear``, ``year``), and any other value is served as ``all``, which
    the answer states. *server_name* narrows the read to one server; empty means the whole fleet.

    An unknown UCID is the surface's not-found answer (``code: not_found``) — a player who exists
    but never flew is a success whose totals are zero and whose ``found`` is False. A database
    without the statistics tables answers the sentence the other statistics reads answer, never an
    exception.
    """
    wanted = _text(ucid).strip()
    if not wanted:
        return ActionResult(success=False, message=UCID_REQUIRED)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            rows = await _fetch_all(conn, _PLAYER_IDENTITY_SQL, {"ucid": wanted})
    except Exception:
        log.exception("get_player_stats failed")
        return ActionResult(success=False, message=READ_FAILED)
    if not rows:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=UNKNOWN_PLAYER.format(ucid=wanted))
    try:
        site, _, refusal = await _site_scope(ctx, server_name)
        if refusal is not None:
            return refusal
        numbers = await site_reads.pilot_statistics(site, pool, wanted, period)
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_stats failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=PLAYER_STATS_MESSAGE, data=dict(numbers))


# --------------------------------------------------------------------------- player facts

#: The page a fact list serves when the caller states none, and the ceiling it is held to. Every
#: fact of a player is a LIST, so every one of them is bounded: ``/players`` holds one row per
#: player ever seen, and a read that returns the table is a dump, not a fact.
PLAYER_PAGE_LIMIT = 25
PLAYER_PAGE_MAX = 200

#: The furthest a fact list may start from — a page bound, not a data bound, so an over-large
#: ``offset`` cannot make the database walk the whole ordered set before ``LIMIT`` applies.
PLAYER_PAGE_OFFSET_MAX = 10_000

#: The ceiling on the event rows fetched to decorate one served page of sorties.
SORTIE_LOG_MAX = 5_000

MODULES_MESSAGE = "Player module statistics."
WEAPONS_MESSAGE = "Player weapon employment."
SQUADRONS_MESSAGE = "Player squadrons."
CREDITS_MESSAGE = "Player credits."
TRAPS_MESSAGE = "Player carrier passes."
EVENTS_MESSAGE = "Player combat log."
REFUELINGS_MESSAGE = "Player refuellings."
SERVER_MESSAGE = "The server the player is on."
NO_CAMPAIGN = "No campaign named '{campaign}'."
NO_RUNNING_CAMPAIGN = "No campaign is running."
CAMPAIGNS_UNAVAILABLE = "This installation runs no campaigns."
EVENTS_UNAVAILABLE = "This installation records no mission events."
REFUELINGS_UNAVAILABLE = "This installation records no refuellings."
#: A date filter that cannot be read at all: a malformed REQUEST (400), never a not-found.
STAMP_REFUSAL = "'{name}' must be an ISO date or timestamp, such as 2026-12-01 or " \
                "2026-12-01T20:00:00."
TRAP_ID_REFUSAL = "'trap_id' must be a whole number."
IMAGE_NOT_FOUND = "No image is recorded for trap {trap_id}."
#: The registry a presence read walks. A process without one cannot answer "where is he now".
NO_SERVER_REGISTRY = "The server registry is not available."

#: Whether ONE UCID exists. ``players`` holds every player ever seen, so this is the ONE probe
#: every fact of a player runs first: absence is the surface's not-found answer, never an empty list.
_PLAYER_EXISTS_SQL = "SELECT 1 FROM players WHERE ucid = %(ucid)s"

#: One player's rows per AIRFRAME over a period: the legacy ``/modulestats`` figures, expressed over
#: ``statistics`` (the raw sessions) so a period can narrow them — ``mv_statistics`` is all-time.
_PLAYER_MODULES_SQL = """
SELECT s.slot AS module,
       COALESCE(SUM(s.kills), 0) AS kills,
       COALESCE(SUM(s.deaths), 0) AS deaths,
       COALESCE(SUM(EXTRACT(EPOCH FROM (COALESCE(s.hop_off, (NOW() AT TIME ZONE 'utc')) - s.hop_on))),
                0)::bigint AS playtime
  FROM statistics s
 WHERE s.player_ucid = %(ucid)s
   AND {period}
 GROUP BY 1
 ORDER BY 2 DESC, 1
 LIMIT %(limit)s OFFSET %(offset)s
"""

#: The legacy ``/weaponpk`` read: shots and hits per weapon on the EVENT stream. ``pk`` is computed
#: from those two counts, never stored, so it cannot disagree with them.
_PLAYER_WEAPONS_SQL = """
SELECT weapon,
       SUM(CASE WHEN event = 'S_EVENT_SHOT' THEN 1 ELSE 0 END) AS shots,
       SUM(CASE WHEN event = 'S_EVENT_HIT' THEN 1 ELSE 0 END) AS hits
  FROM missionstats ms
 WHERE init_id = %(ucid)s
   AND weapon IS NOT NULL
   AND {period}
 GROUP BY weapon
 ORDER BY 2 DESC, 1
 LIMIT %(limit)s
"""

#: The legacy ``/player_squadrons`` read: the squadrons one pilot is on, name and image.
_PLAYER_SQUADRONS_SQL = """
SELECT s.name, s.image_url
  FROM squadrons s
  JOIN squadron_members sm ON sm.squadron_id = s.id
 WHERE sm.player_ucid = %(ucid)s
 ORDER BY s.name
 LIMIT %(limit)s
"""

#: The campaign a credits read serves: the one the caller named, or else the one running now.
_CAMPAIGN_BY_NAME_SQL = """
SELECT id, name FROM campaigns WHERE name = %(campaign)s ORDER BY start DESC LIMIT 1
"""

_CAMPAIGN_RUNNING_SQL = """
SELECT id, name FROM campaigns
 WHERE (now() AT TIME ZONE 'utc') BETWEEN start AND COALESCE(stop, now() AT TIME ZONE 'utc')
 ORDER BY start DESC LIMIT 1
"""

#: One pilot's credits and badge in ONE campaign. Both reads are LEFT-joined by the caller: a
#: campaign the pilot holds nothing in answers zero and empty, not a not-found — the campaign exists.
_PLAYER_CREDITS_SQL = """
SELECT COALESCE(SUM(points), 0) AS credits
  FROM credits
 WHERE campaign_id = %(campaign_id)s AND player_ucid = %(ucid)s
"""

_PLAYER_BADGE_SQL = """
SELECT badge_name, badge_url
  FROM players_badges
 WHERE campaign_id = %(campaign_id)s AND player_ucid = %(ucid)s
 LIMIT 1
"""

#: The squadrons the pilot is on, with their credits in that campaign (the fleet's split of the
#: campaign's points, as ``/squadron_credits`` reports it).
_PLAYER_SQUADRON_CREDITS_SQL = """
SELECT sq.id, sq.name, COALESCE(sc.points, 0) AS credits
  FROM squadrons sq
  JOIN squadron_members sm ON sm.squadron_id = sq.id
  LEFT JOIN squadron_credits sc ON sc.squadron_id = sq.id AND sc.campaign_id = %(campaign_id)s
 WHERE sm.player_ucid = %(ucid)s
 ORDER BY sq.name
 LIMIT %(limit)s
"""

#: The legacy ``/traps`` read: one pilot's carrier passes, newest first, with the recorded track.
_PLAYER_TRAPS_SQL = """
SELECT t.id, t.unit_type, t.grade, t.comment, t.place, t.trapcase, t.wire, t.night, t.points,
       t.time, t.trapdata, t.tgroove, t.landingdist, t.wind
  FROM traps t
 WHERE t.player_ucid = %(ucid)s
 ORDER BY t.time DESC
 LIMIT %(limit)s OFFSET %(offset)s
"""

#: The pass image of ONE trap that belongs to ONE pilot: the UCID is part of the key, so a caller
#: cannot read another pilot's sheet by guessing an id.
_PLAYER_TRAP_IMAGE_SQL = """
SELECT trapsheet FROM traps WHERE id = %(trap_id)s AND player_ucid = %(ucid)s LIMIT 1
"""

#: The legacy ``/events`` read: the event stream rows this pilot started or was the target of, in a
#: time window, with the event and the actor's type as optional filters.
_PLAYER_EVENTS_SQL = """
SELECT ms.mission_id, ms.event, ms.init_id, ms.init_side, ms.init_type, ms.init_cat,
       ms.target_id, ms.target_side, ms.target_type, ms.target_cat,
       ms.weapon, ms.place, ms.comment, ms.time
  FROM missionstats ms
 WHERE (ms.init_id = %(ucid)s OR ms.target_id = %(ucid)s)
   AND (%(start_time)s::timestamp IS NULL OR ms.time >= %(start_time)s::timestamp)
   AND (%(end_time)s::timestamp IS NULL OR ms.time <= %(end_time)s::timestamp)
   AND (%(event)s = '' OR ms.event = %(event)s)
   AND (%(type)s = '' OR ms.init_type = %(type)s)
 ORDER BY ms.time DESC
 LIMIT %(limit)s OFFSET %(offset)s
"""

#: One pilot's sortie boundary rows, in the order the reconstruction needs them (``ms.id``, not
#: ``time``: two events can share a timestamp and the reconstruction is a state machine over the
#: stream), scoped to the site's servers and the optional time window.
_SORTIE_EVENTS_SQL = """
SELECT ms.mission_id, ms.event, ms.init_type, ms.init_side, ms.place, ms.time,
       m.mission_name, m.mission_theatre, m.server_name
  FROM missionstats ms
  JOIN missions m ON m.id = ms.mission_id
 WHERE ms.init_id = %(ucid)s
   AND ms.event = ANY(%(events)s::text[])
   AND m.server_name = ANY(%(servers)s::text[])
   AND (%(start_time)s::timestamp IS NULL OR ms.time >= %(start_time)s::timestamp)
   AND (%(end_time)s::timestamp IS NULL OR ms.time <= %(end_time)s::timestamp)
 ORDER BY ms.id
"""

#: One pilot's kills, with the AAR/site kill predicate, for the kill attribution.
_SORTIE_KILLS_SQL = """
SELECT ms.mission_id, ms.time, ms.init_type, ms.target_id, ms.target_side, ms.target_type,
       ms.target_cat, ms.weapon
  FROM missionstats ms
  JOIN missions m ON m.id = ms.mission_id
 WHERE ms.init_id = %(ucid)s
   AND ms.init_id IS DISTINCT FROM ms.target_id
   AND ms.event = 'S_EVENT_KILL'
   AND ms.weapon != ms.init_type
   AND ms.target_cat IS NOT NULL
   AND ms.target_side != '0'
   AND m.server_name = ANY(%(servers)s::text[])
   AND (%(start_time)s::timestamp IS NULL OR ms.time >= %(start_time)s::timestamp)
   AND (%(end_time)s::timestamp IS NULL OR ms.time <= %(end_time)s::timestamp)
 ORDER BY ms.time
"""

#: One pilot's refuelling rows over the same scope and window.
_SORTIE_REFUELINGS_SQL = """
SELECT r.mission_id, r.init_type, r.tanker, r.fuel_taken, r.transfer_complete, r.transfer_time,
       r.time
  FROM refuelingstats r
  JOIN missions m ON m.id = r.mission_id
 WHERE r.init_id = %(ucid)s
   AND m.server_name = ANY(%(servers)s::text[])
   AND (%(start_time)s::timestamp IS NULL OR r.time >= %(start_time)s::timestamp)
   AND (%(end_time)s::timestamp IS NULL OR r.time <= %(end_time)s::timestamp)
 ORDER BY r.time
"""

#: One pilot's event rows (init or target) for the per-sortie log, bounded to the served page: the
#: page's mission ids, the page's time window and an explicit row cap. Python assigns each row to
#: the flight whose window contains it.
_SORTIE_LOG_SQL = """
SELECT ms.mission_id, ms.event, ms.init_id, ms.init_side, ms.init_type, ms.init_cat,
       ms.target_id, ms.target_side, ms.target_type, ms.target_cat,
       ms.weapon, ms.place, ms.comment, ms.time
  FROM missionstats ms
  JOIN missions m ON m.id = ms.mission_id
 WHERE (ms.init_id = %(ucid)s OR ms.target_id = %(ucid)s)
   AND m.server_name = ANY(%(servers)s::text[])
   AND ms.mission_id = ANY(%(mission_ids)s::int[])
   AND (%(start_time)s::timestamp IS NULL OR ms.time >= %(start_time)s::timestamp)
   AND (%(end_time)s::timestamp IS NULL OR ms.time <= %(end_time)s::timestamp)
 ORDER BY ms.time, ms.id
 LIMIT %(limit)s
"""

#: The legacy ``/refuelings`` read: one pilot's air-to-air transfers, grouped by airframe and tanker.
_PLAYER_REFUELINGS_SQL = """
SELECT init_type AS module,
       tanker,
       COUNT(*) AS refuelings,
       ROUND(SUM(fuel_taken), 2) AS fuel_taken,
       ROUND(AVG(fuel_taken), 2) AS avg_fuel,
       ROUND(AVG(transfer_time), 2) AS avg_time,
       SUM(CASE WHEN COALESCE(transfer_complete, TRUE) IS TRUE THEN 1 ELSE 0 END) AS completed
  FROM refuelingstats
 WHERE init_id = %(ucid)s
   AND (%(module)s = '' OR init_type = %(module)s)
   AND (%(tanker)s = '' OR tanker = %(tanker)s)
 GROUP BY 1, 2
 ORDER BY 3 DESC, 1, 2
 LIMIT %(limit)s
"""


def _figure(value: Any) -> Any:
    """A database figure as a JSON number: ``Decimal`` never leaves this module, ``None`` stays."""
    from decimal import Decimal

    if value is None:
        return None
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else float(value)
    if isinstance(value, bool):
        return int(value)
    return value


def _ratio(kills: Any, deaths: Any) -> Any:
    """The legacy K/D: ``kills / deaths`` rounded to two places; without deaths it is the kills."""
    killed = _figure(kills) or 0
    lost = _figure(deaths) or 0
    return killed if lost == 0 else round(killed / lost, 2)


def _pk(shots: Any, hits: Any) -> float:
    """The legacy PK: hits over shots, two places; no shots fired is ``0.0``, not a division by zero."""
    fired = _figure(shots) or 0
    landed = _figure(hits) or 0
    return 0.0 if fired == 0 else round(landed / fired, 2)


def _page(limit: Any, offset: Any) -> tuple[int, int]:
    """``(size, start)`` for a fact list: a page of 1..:data:`PLAYER_PAGE_MAX` from
    0..:data:`PLAYER_PAGE_OFFSET_MAX`."""
    try:
        size = int(limit)
    except (TypeError, ValueError):
        size = PLAYER_PAGE_LIMIT
    try:
        start = int(offset)
    except (TypeError, ValueError):
        start = 0
    return (max(1, min(size, PLAYER_PAGE_MAX)),
            max(0, min(start, PLAYER_PAGE_OFFSET_MAX)))


async def _player_refusal(conn: Any, ucid: str) -> ActionResult | None:
    """The refusal for a UCID that names no player, or ``None`` when it names one.

    A blank UCID is a malformed request (:data:`UCID_REQUIRED`, a 400) because there is no such
    thing as an empty identity; a well-formed UCID nobody carries is absence
    (:data:`NOT_FOUND`, a 404 with ``code``), never an empty list that reads like success.
    """
    if not ucid:
        return ActionResult(success=False, message=UCID_REQUIRED)
    cursor = await conn.execute(_PLAYER_EXISTS_SQL, {"ucid": ucid})
    if await cursor.fetchone() is None:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=UNKNOWN_PLAYER.format(ucid=ucid))
    return None


def _session_period(period: Any) -> tuple[str, str]:
    """The bot's period vocabulary expressed against a SESSION's own start (``statistics.hop_on``).

    ``plugins.userstats.filter.PeriodFilter`` is the one definition of that vocabulary, and its
    clauses already name ``s.hop_on``, which is the alias the module read binds. An unpublished name
    serves ``all``, which the answer states.
    """
    from plugins.userstats.filter import PeriodFilter

    wanted = _text(period).strip().lower()
    served = wanted if wanted in PeriodFilter.list(None) else "all"  # type: ignore[arg-type]
    return PeriodFilter(served).filter(None), served  # type: ignore[arg-type]


def _event_period(period: Any) -> tuple[str, str]:
    """The bot's period vocabulary expressed against the EVENT stream's own ``time`` column.

    ``PeriodFilter``'s own clauses name ``s.hop_on`` (a session's start); the event stream has no
    such column, so its :class:`~plugins.userstats.filter.MissionStatisticsFilter` sibling is the one
    definition consulted here. An unpublished name serves ``all``, which the answer states.
    """
    from plugins.userstats.filter import MissionStatisticsFilter

    wanted = _text(period).strip().lower()
    served = wanted if wanted in MissionStatisticsFilter.list(None) else "all"  # type: ignore[arg-type]
    return MissionStatisticsFilter(served).filter(None), served  # type: ignore[arg-type]


@action(kind="read")
async def get_player_modules(ctx: Any, ucid: str, period: str = "all") -> ActionResult:
    """One player's rows per airframe — the ``/players/{ucid}/modules`` read.

    The legacy ``/modulestats`` figures (kills, deaths, playtime per slot) read over ``statistics``
    rather than ``mv_statistics``, so a period can narrow them; ``period`` is the bot's own
    vocabulary and any other value is served as ``all``, which the answer states. ``kdr`` is
    :func:`_ratio`'s rule: kills when nothing died, otherwise kills over deaths.

    Returns ``{ucid, period, modules: [{module, kills, deaths, kdr, playtime}], limit, offset}``.
    An unknown UCID is the surface's not-found answer (``code: not_found``), never an empty list.
    """
    wanted = _text(ucid).strip()
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    size, start = _page(PLAYER_PAGE_LIMIT, 0)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            clause, served = _session_period(period)
            rows = await _fetch_all(conn, _PLAYER_MODULES_SQL.format(period=clause),
                                    {"ucid": wanted, "limit": size, "offset": start})
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_modules failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=MODULES_MESSAGE, data={
        "ucid": wanted, "period": served,
        "modules": [{"module": row.get("module") or "",
                     "kills": _figure(row.get("kills")) or 0,
                     "deaths": _figure(row.get("deaths")) or 0,
                     "kdr": _ratio(row.get("kills"), row.get("deaths")),
                     "playtime": _figure(row.get("playtime")) or 0} for row in rows],
        "limit": size, "offset": start,
    })


@action(kind="read")
async def get_player_weapons(ctx: Any, ucid: str, period: str = "all") -> ActionResult:
    """One player's weapon employment and PK — the ``/players/{ucid}/weapons`` read.

    The legacy ``/weaponpk`` statement: shots (``S_EVENT_SHOT``) and hits (``S_EVENT_HIT``) per
    weapon on the event stream, with ``pk`` derived from those two counts. ``period`` is the bot's
    own vocabulary over the event stream's ``time``; any other value is served as ``all``, which the
    answer states.

    Returns ``{ucid, period, weapons: [{weapon, shots, hits, pk}], limit, offset}``. An unknown UCID
    is the surface's not-found answer (``code: not_found``).
    """
    wanted = _text(ucid).strip()
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    size, start = _page(PLAYER_PAGE_LIMIT, 0)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            clause, served = _event_period(period)
            rows = await _fetch_all(conn, _PLAYER_WEAPONS_SQL.format(period=clause),
                                    {"ucid": wanted, "limit": size})
    except UndefinedTable:
        return ActionResult(success=False, message=EVENTS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_weapons failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=WEAPONS_MESSAGE, data={
        "ucid": wanted, "period": served,
        "weapons": [{"weapon": row.get("weapon") or "",
                     "shots": _figure(row.get("shots")) or 0,
                     "hits": _figure(row.get("hits")) or 0,
                     "pk": _pk(row.get("shots"), row.get("hits"))} for row in rows],
        "limit": size, "offset": start,
    })


@action(kind="read")
async def get_player_squadrons(ctx: Any, ucid: str) -> ActionResult:
    """The squadrons one player is on — the ``/players/{ucid}/squadrons`` read.

    The legacy ``/player_squadrons`` statement: the squadron's ``name`` and its ``image_url`` (an
    empty string when the row carries none, so a client can render the field unconditionally).

    Returns ``{ucid, squadrons: [{name, image_url}]}``. An unknown UCID is the surface's not-found
    answer (``code: not_found``), never an empty list.
    """
    wanted = _text(ucid).strip()
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            rows = await _fetch_all(conn, _PLAYER_SQUADRONS_SQL,
                                    {"ucid": wanted, "limit": PLAYER_PAGE_MAX})
    except UndefinedTable:
        return ActionResult(success=False, message=READ_FAILED)
    except Exception:
        log.exception("get_player_squadrons failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=SQUADRONS_MESSAGE, data={
        "ucid": wanted,
        "squadrons": [{"name": row.get("name") or "",
                       "image_url": row.get("image_url") or ""} for row in rows],
    })


@action(kind="read")
async def get_player_credits(ctx: Any, ucid: str, campaign: str = "") -> ActionResult:
    """One player's credits — the ``/players/{ucid}/credits`` read.

    ``campaign`` names the campaign to read; empty serves the campaign running now. The answer is
    the fleet's and the squadrons' split of that ONE campaign: the pilot's own points, the badge they
    hold in it (``rank`` is the badge's name, as the legacy answer names it), and one row per
    squadron they are on with that squadron's points in the same campaign. A campaign the pilot
    holds nothing in is a success of zero, not a not-found — the campaign exists.

    Returns ``{ucid, campaign_id, campaign, credits, rank, badge, squadrons: [{id, name, credits}]}``.
    A named campaign nothing answers to, and a database with no running campaign, are the surface's
    not-found answer (``code: not_found``).
    """
    wanted = _text(ucid).strip()
    label = _text(campaign).strip()
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            if label:
                rows = await _fetch_all(conn, _CAMPAIGN_BY_NAME_SQL, {"campaign": label})
            else:
                rows = await _fetch_all(conn, _CAMPAIGN_RUNNING_SQL, {})
            if not rows:
                if label:
                    return ActionResult(success=False, code=NOT_FOUND,
                                        message=NO_CAMPAIGN.format(campaign=label))
                return ActionResult(success=False, code=NOT_FOUND, message=NO_RUNNING_CAMPAIGN)
            found = rows[0]
            campaign_id = found.get("id")
            name = found.get("name") or ""
            totals = await _fetch_all(conn, _PLAYER_CREDITS_SQL,
                                      {"campaign_id": campaign_id, "ucid": wanted})
            badges = await _fetch_all(conn, _PLAYER_BADGE_SQL,
                                      {"campaign_id": campaign_id, "ucid": wanted})
            squadrons = await _fetch_all(conn, _PLAYER_SQUADRON_CREDITS_SQL,
                                         {"campaign_id": campaign_id, "ucid": wanted,
                                          "limit": PLAYER_PAGE_MAX})
    except UndefinedTable:
        return ActionResult(success=False, message=CAMPAIGNS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_credits failed")
        return ActionResult(success=False, message=READ_FAILED)
    badge = badges[0] if badges else {}
    return ActionResult(success=True, message=CREDITS_MESSAGE, data={
        "ucid": wanted,
        "campaign_id": campaign_id,
        "campaign": name,
        "credits": _figure(totals[0].get("credits")) if totals else 0,
        "rank": badge.get("badge_name") or "",
        "badge": badge.get("badge_url") or "",
        "squadrons": [{"id": row.get("id"), "name": row.get("name") or "",
                       "credits": _figure(row.get("credits")) or 0} for row in squadrons],
    })


@action(kind="read")
async def get_player_traps(ctx: Any, ucid: str, limit: int = PLAYER_PAGE_LIMIT,
                           offset: int = 0) -> ActionResult:
    """One player's carrier passes, newest first — the ``/players/{ucid}/traps`` read.

    The legacy ``/traps`` statement, unchanged in its column set: the pass, its grade and points,
    the recorded track (``trapdata``, passed through as JSON) and the groove/landing distance/wind.
    ``limit`` is clamped to :data:`PLAYER_PAGE_MAX` (the statement carries the clamped value) and
    ``offset`` to :data:`PLAYER_PAGE_OFFSET_MAX`; the answer states both.

    Returns ``{ucid, traps: [{id, unit_type, grade, comment, place, trapcase, wire, night, points,
    time, trapdata, tgroove, landingdist, wind}], limit, offset}``. A database without the carrier
    plugin's table answers a typed refusal, never an empty board; an unknown UCID is the surface's
    not-found answer (``code: not_found``).
    """
    wanted = _text(ucid).strip()
    size, start = _page(limit, offset)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            rows = await _fetch_all(conn, _PLAYER_TRAPS_SQL,
                                    {"ucid": wanted, "limit": size, "offset": start})
    except UndefinedTable:
        return ActionResult(success=False, message=CARRIER_UNAVAILABLE)
    except Exception:
        log.exception("get_player_traps failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=TRAPS_MESSAGE, data={
        "ucid": wanted,
        "traps": [{"id": row.get("id"),
                   "unit_type": row.get("unit_type") or "",
                   "grade": row.get("grade") or "",
                   "comment": row.get("comment") or "",
                   "place": row.get("place") or "",
                   "trapcase": row.get("trapcase"),
                   "wire": row.get("wire"),
                   "night": bool(row.get("night")),
                   "points": _figure(row.get("points")),
                   "time": _stamp(row.get("time")),
                   "trapdata": row.get("trapdata"),
                   "tgroove": _figure(row.get("tgroove")),
                   "landingdist": row.get("landingdist"),
                   "wind": row.get("wind")} for row in rows],
        "limit": size, "offset": start,
    })


async def get_player_trap_image(ctx: Any, ucid: str, trap_id: Any) -> ActionResult:
    """The recorded image of one carrier pass, as BYTES — the ``/players/{ucid}/traps/{id}/image``.

    This is NOT a row's action and is deliberately not decorated: a row answers the JSON envelope,
    and an image is bytes with a content type, so the transport renders this answer itself. The
    statement keys on the PILOT as well as the pass, so a caller cannot read another pilot's sheet by
    guessing an id.

    Returns ``data={"content": <bytes>, "media_type": "image/png"}``. A pass with no recorded sheet,
    or a pass that is not this pilot's, is the surface's not-found answer (``code: not_found``).
    """
    wanted = _text(ucid).strip()
    try:
        number = int(trap_id)
    except (TypeError, ValueError):
        return ActionResult(success=False, message=TRAP_ID_REFUSAL)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            rows = await _fetch_all(conn, _PLAYER_TRAP_IMAGE_SQL,
                                    {"trap_id": number, "ucid": wanted})
    except UndefinedTable:
        return ActionResult(success=False, message=CARRIER_UNAVAILABLE)
    except Exception:
        log.exception("get_player_trap_image failed")
        return ActionResult(success=False, message=READ_FAILED)
    sheet = rows[0].get("trapsheet") if rows else None
    if not sheet:
        return ActionResult(success=False, code=NOT_FOUND,
                            message=IMAGE_NOT_FOUND.format(trap_id=number))
    return ActionResult(success=True, data={"content": bytes(sheet),
                                            "media_type": "image/png"})


@action(kind="read")
async def get_player_events(ctx: Any, ucid: str, start_time: str = "", end_time: str = "",
                            event: str = "", type: str = "", limit: int = PLAYER_PAGE_LIMIT,
                            offset: int = 0) -> ActionResult:
    """One player's rows of the combat log — the ``/players/{ucid}/events`` read.

    The legacy ``/events`` statement: every event stream row this pilot started or was the target of,
    newest first. ``start_time`` and ``end_time`` are ISO dates or timestamps and are optional —
    a GET may not require a filter, so empty means unbounded and the statement binds NULL. ``event``
    filters the event name, ``type`` the actor's ``init_type``.

    ``limit`` is clamped to :data:`PLAYER_PAGE_MAX` and ``offset`` to :data:`PLAYER_PAGE_OFFSET_MAX`;
    the answer states both. An unreadable date is a malformed request (:data:`STAMP_REFUSAL`, a 400).
    An unknown UCID is the surface's not-found answer (``code: not_found``).

    Returns ``{ucid, events: [{mission_id, event, init_id, init_side, init_type, init_cat,
    target_id, target_side, target_type, target_cat, weapon, place, comment, time}], limit, offset}``.
    """
    wanted = _text(ucid).strip()
    size, start = _page(limit, offset)
    try:
        since = _at_stamp(start_time)
    except ValueError:
        return ActionResult(success=False, message=STAMP_REFUSAL.format(name="start_time"))
    try:
        until = _at_stamp(end_time)
    except ValueError:
        return ActionResult(success=False, message=STAMP_REFUSAL.format(name="end_time"))
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            rows = await _fetch_all(conn, _PLAYER_EVENTS_SQL, {
                "ucid": wanted, "start_time": since, "end_time": until,
                "event": _text(event).strip(), "type": _text(type).strip(),
                "limit": size, "offset": start})
    except UndefinedTable:
        return ActionResult(success=False, message=EVENTS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_events failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=EVENTS_MESSAGE, data={
        "ucid": wanted,
        "events": [{"mission_id": row.get("mission_id"),
                    "event": row.get("event") or "",
                    "init_id": row.get("init_id"),
                    "init_side": row.get("init_side"),
                    "init_type": row.get("init_type"),
                    "init_cat": row.get("init_cat"),
                    "target_id": row.get("target_id"),
                    "target_side": row.get("target_side"),
                    "target_type": row.get("target_type"),
                    "target_cat": row.get("target_cat"),
                    "weapon": row.get("weapon") or "",
                    "place": row.get("place") or "",
                    "comment": row.get("comment") or "",
                    "time": _stamp(row.get("time"))} for row in rows],
        "limit": size, "offset": start,
    })


@action(kind="read")
async def get_player_refuelings(ctx: Any, ucid: str, module: str = "",
                                tanker: str = "") -> ActionResult:
    """One player's air-to-air refuellings — the ``/players/{ucid}/refuelings`` read.

    The legacy ``/refuelings`` statement, one row per (airframe, tanker) pair: the transfer count,
    the fuel taken, the averages and how many transfers completed. ``module`` narrows to one
    ``init_type`` and ``tanker`` to one tanker; empty means no narrowing.

    Returns ``{ucid, refuelings: [{module, tanker, refuelings, fuel_taken, avg_fuel, avg_time,
    completed_transfers}]}``. A database without the plugin's table answers a typed refusal; an
    unknown UCID is the surface's not-found answer (``code: not_found``).
    """
    wanted = _text(ucid).strip()
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            rows = await _fetch_all(conn, _PLAYER_REFUELINGS_SQL, {
                "ucid": wanted, "module": _text(module).strip(),
                "tanker": _text(tanker).strip(), "limit": PLAYER_PAGE_MAX})
    except UndefinedTable:
        return ActionResult(success=False, message=REFUELINGS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_refuelings failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=REFUELINGS_MESSAGE, data={
        "ucid": wanted,
        "refuelings": [{"module": row.get("module") or "",
                        "tanker": row.get("tanker") or "",
                        "refuelings": _figure(row.get("refuelings")) or 0,
                        "fuel_taken": _figure(row.get("fuel_taken")) or 0,
                        "avg_fuel": _figure(row.get("avg_fuel")) or 0,
                        "avg_time": _figure(row.get("avg_time")) or 0,
                        "completed_transfers": _figure(row.get("completed")) or 0}
                       for row in rows],
    })


@action(kind="read")
async def get_player_sorties(ctx: Any, ucid: str, server_name: str = "", start_time: str = "",
                             end_time: str = "", limit: int = PLAYER_PAGE_LIMIT,
                             offset: int = 0) -> ActionResult:
    """One player's completed sorties, newest first — the ``/players/{ucid}/sorties`` read.

    Sorties are reconstructed from the event stream with
    ``plugins.missionstats.aar.reconstruct_sorties`` — the same function the AAR PDF and the site's
    progress read use — and every reconstructed flight is returned, including ``Incomplete`` ones,
    so this read and ``/progress`` count the same sorties for one pilot. Ramp-sitters that never
    got airborne are not sorties. ``outcome`` is ``Sortie.outcome`` verbatim.

    ``start_time`` and ``end_time`` are ISO dates or timestamps and are optional — empty means
    unbounded. ``server_name`` narrows the scope to one server; empty means every server the mission
    history names. ``limit`` is clamped to :data:`PLAYER_PAGE_MAX` and ``offset`` to
    :data:`PLAYER_PAGE_OFFSET_MAX`; the answer states both, and paging runs in Python after the
    reconstruction, newest ``takeoff_time`` first.

    Each sortie carries ``mission_id``, ``mission_name``, ``theatre``, ``server``, ``plane``,
    ``side``, ``takeoff_time``, ``end_time``, ``duration``, ``departure``, ``arrival``,
    ``airstart``, ``outcome``, ``lost``, ``recovered``, ``kill_count``, ``kills``, ``refuelings``
    and ``events``. Kills use the AAR/site kill predicate; ``kill_count`` is ``len(kills)`` for
    every sortie, ``Incomplete`` flights included. Refuelings are the ``/refuelings`` vocabulary
    rows inside the flight window; events are the ``/players/{ucid}/events`` rows (init or target)
    inside the flight window, fetched only for the served page's missions and window.

    Returns ``{ucid, sorties, limit, offset, server_name, start_time, end_time, filtered_total}``
    where ``filtered_total`` is the number of reconstructed sorties before paging (no all-time
    ``total`` is computed). A database without the ``missionstats`` table answers
    :data:`EVENTS_UNAVAILABLE`; a database without ``refuelingstats`` still answers with empty
    refuelings. An unreadable date is :data:`STAMP_REFUSAL`; an unknown UCID is the surface's
    not-found answer (``code: not_found``).
    """
    from plugins.missionstats import aar

    wanted = _text(ucid).strip()
    try:
        since = _at_stamp(start_time)
    except ValueError:
        return ActionResult(success=False, message=STAMP_REFUSAL.format(name="start_time"))
    try:
        until = _at_stamp(end_time)
    except ValueError:
        return ActionResult(success=False, message=STAMP_REFUSAL.format(name="end_time"))
    size, start = _page(limit, offset)
    site, pool, refusal = await _site_scope(ctx, server_name)
    if refusal is not None:
        return refusal
    servers = sorted(site.servers)
    params = {"ucid": wanted, "servers": servers, "start_time": since, "end_time": until,
              "events": list(aar.SORTIE_EVENTS)}
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
            rows = await _fetch_all(conn, _SORTIE_EVENTS_SQL, params)
            kills = await _fetch_all(conn, _SORTIE_KILLS_SQL, params)
            try:
                refuelings = await _fetch_all(conn, _SORTIE_REFUELINGS_SQL, params)
            except UndefinedTable:
                refuelings = []
            sorties, _aborted = aar.reconstruct_sorties(rows)
            sorties.sort(key=lambda s: (s.start or datetime.min, s.mission_id), reverse=True)
            page_sorties = sorties[start:start + size]
            log_rows = []
            if page_sorties:
                page_starts = [s.start for s in page_sorties if s.start is not None]
                page_ends = [s.end for s in page_sorties]
                page_start = min(page_starts) if page_starts else since
                page_end = (max(page_ends) if all(end is not None for end in page_ends)
                            else until)
                log_rows = await _fetch_all(conn, _SORTIE_LOG_SQL, {
                    "ucid": wanted, "servers": servers,
                    "mission_ids": sorted({s.mission_id for s in page_sorties}),
                    "start_time": page_start, "end_time": page_end,
                    "limit": SORTIE_LOG_MAX})
    except UndefinedTable:
        return ActionResult(success=False, message=EVENTS_UNAVAILABLE)
    except Exception:
        log.exception("get_player_sorties failed")
        return ActionResult(success=False, message=READ_FAILED)

    def in_flight(sortie: Any, moment: Any) -> bool:
        if not isinstance(moment, datetime) or sortie.start is None:
            return False
        if moment < sortie.start:
            return False
        return sortie.end is None or moment <= sortie.end

    def event_row(row: dict) -> dict:
        return {"mission_id": row.get("mission_id"),
                "event": row.get("event") or "",
                "init_id": row.get("init_id"),
                "init_side": row.get("init_side"),
                "init_type": row.get("init_type"),
                "init_cat": row.get("init_cat"),
                "target_id": row.get("target_id"),
                "target_side": row.get("target_side"),
                "target_type": row.get("target_type"),
                "target_cat": row.get("target_cat"),
                "weapon": row.get("weapon") or "",
                "place": row.get("place") or "",
                "comment": row.get("comment") or "",
                "time": _stamp(row.get("time"))}

    def refueling_row(row: dict) -> dict:
        complete = row.get("transfer_complete")
        return {"init_type": row.get("init_type") or "",
                "tanker": row.get("tanker") or "",
                "fuel_taken": _figure(row.get("fuel_taken")),
                "transfer_complete": True if complete is None else bool(complete),
                "transfer_time": _figure(row.get("transfer_time")),
                "time": _stamp(row.get("time"))}

    entries = []
    for sortie in page_sorties:
        own_kills = [row for row in kills
                     if row.get("mission_id") == sortie.mission_id
                     and in_flight(sortie, row.get("time"))]
        flight_refuelings = [row for row in refuelings
                             if row.get("mission_id") == sortie.mission_id
                             and in_flight(sortie, row.get("time"))]
        flight_events = [row for row in log_rows
                         if row.get("mission_id") == sortie.mission_id
                         and in_flight(sortie, row.get("time"))]
        entries.append({
            "mission_id": sortie.mission_id,
            "mission_name": sortie.mission_name,
            "theatre": sortie.theatre,
            "server": sortie.server,
            "plane": sortie.plane,
            "side": sortie.side,
            "takeoff_time": _stamp(sortie.start),
            "end_time": _stamp(sortie.end),
            "duration": sortie.duration,
            "departure": sortie.departure,
            "arrival": sortie.arrival,
            "airstart": sortie.airstart,
            "outcome": sortie.outcome,
            "lost": sortie.lost,
            "recovered": sortie.recovered,
            "kill_count": len(own_kills),
            "kills": [{"mission_id": row.get("mission_id"),
                       "time": _stamp(row.get("time")),
                       "init_type": row.get("init_type"),
                       "target_id": row.get("target_id"),
                       "target_side": row.get("target_side"),
                       "target_type": row.get("target_type"),
                       "target_cat": row.get("target_cat"),
                       "weapon": row.get("weapon") or ""} for row in own_kills],
            "refuelings": [refueling_row(row) for row in flight_refuelings],
            "events": [event_row(row) for row in flight_events],
        })

    resolved = next(iter(site.servers), "") if _text(server_name).strip() else ""
    return ActionResult(success=True, message=SORTIES_MESSAGE, data={
        "ucid": wanted,
        "sorties": entries,
        "limit": size,
        "offset": start,
        "server_name": resolved,
        "start_time": _text(start_time).strip(),
        "end_time": _text(end_time).strip(),
        "filtered_total": len(sorties),
    })


@action(kind="read")
async def get_player_server(ctx: Any, ucid: str) -> ActionResult:
    """The server one player is flying on right now — the ``/players/{ucid}/server`` read.

    The legacy ``/current_server`` answer: the registry is walked for a server that holds the UCID as
    an ACTIVE player. A pilot who is on no server is a success whose ``server`` is ``null`` — being
    offline is not an absence of the player, so this read is not a not-found for that case.

    Returns ``{ucid, server}``. An unknown UCID is the surface's not-found answer
    (``code: not_found``).
    """
    wanted = _text(ucid).strip()
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            refusal = await _player_refusal(conn, wanted)
            if refusal is not None:
                return refusal
    except Exception:
        log.exception("get_player_server failed")
        return ActionResult(success=False, message=READ_FAILED)
    bus = getattr(ctx, "bus", None)
    servers = getattr(bus, "servers", None)
    if not isinstance(servers, dict):
        return ActionResult(success=False, message=NO_SERVER_REGISTRY)
    for server in servers.values():
        player = server.get_player(ucid=wanted, active=True)
        if player is not None:
            return ActionResult(success=True, message=SERVER_MESSAGE,
                                data={"ucid": wanted, "server": server.name})
    return ActionResult(success=True, message=SERVER_MESSAGE,
                        data={"ucid": wanted, "server": None})


# --------------------------------------------------------------------------- the leaderboard

# Every metric the leaderboard can rank is the union of the columns the five legacy ranking routes
# answer: ``/leaderboard`` (eight), ``/topkills`` and ``/topkdr`` (two of its eight, already
# counted), ``/trueskill`` (one) and ``/highscore`` (nine, its ``playtime`` being the same figure as
# ``/leaderboard``'s). The names are the legacy models' own field names, so a client that already
# reads ``LeaderBoard``/``Highscore`` needs no translation table.

#: The five loss columns every ranking route adds up — never ``statistics.deaths``, which the ranking
#: routes do not read. The spelling is the legacy statements' own, character for character, because
#: :func:`_leaderboard_statement` ranks with the expression its route ranks with.
_LEAGUE_LOSSES = ("s.deaths_planes + s.deaths_helicopters + s.deaths_ships + s.deaths_sams "
                  "+ s.deaths_ground")
_LEAGUE_BARE_LOSSES = ("deaths_planes + deaths_helicopters + deaths_ships + deaths_sams "
                       "+ deaths_ground")
_LEAGUE_DEATHS = f"SUM({_LEAGUE_LOSSES})"
_LEAGUE_KILLS = "SUM(s.kills)"
_LEAGUE_PVP = "SUM(s.pvp)"
_LEAGUE_PVP_DEATHS = "SUM(s.deaths_pvp)"

#: Playtime in whole seconds. ``mv_statistics`` holds the same sum rounded, so one expression serves
#: ``/leaderboard``'s all-time column and ``/highscore``'s period-bound one.
_LEAGUE_PLAYTIME = ("ROUND(SUM(EXTRACT(EPOCH FROM(COALESCE(s.hop_off, NOW() AT TIME ZONE 'UTC') "
                    "- s.hop_on))))::BIGINT")

#: The two ratios ``/leaderboard`` ranks, rounded to two places and reading ``kills`` when nothing
#: died (the legacy route's own fallback, never a division by zero).
_LEAGUE_KDR = (f"CASE WHEN {_LEAGUE_DEATHS} = 0 THEN {_LEAGUE_KILLS} "
               f"ELSE ROUND(SUM(s.kills::DECIMAL) / SUM(({_LEAGUE_LOSSES})::DECIMAL), 2) END")
_LEAGUE_KDR_PVP = (f"CASE WHEN {_LEAGUE_PVP_DEATHS} = 0 THEN {_LEAGUE_PVP} "
                   f"ELSE ROUND(SUM(s.pvp::DECIMAL) / SUM(s.deaths_pvp::DECIMAL), 2) END")

#: ``/highscore``'s ratio boards, which rank the UNROUNDED ratio: ordering by the rounded figure
#: would swap rows whose ratios round to the same two places.
_LEAGUE_KD_RATIO = (f"CASE WHEN SUM({_LEAGUE_BARE_LOSSES}) = 0 THEN {_LEAGUE_KILLS} "
                    f"ELSE SUM(s.kills::DECIMAL)/SUM(({_LEAGUE_BARE_LOSSES})::DECIMAL) END")
_LEAGUE_PVP_KD_RATIO = (f"CASE WHEN {_LEAGUE_PVP_DEATHS} = 0 THEN {_LEAGUE_PVP} "
                        f"ELSE SUM(s.pvp::DECIMAL)/SUM(s.deaths_pvp::DECIMAL) END")

#: The two per-hour boards: a session's hours are summed, so a closed flight is the only thing that
#: counts (``hop_off``, not ``COALESCE(hop_off, now())``), exactly as the legacy statement has it.
_LEAGUE_HOURS = "SUM(EXTRACT(EPOCH FROM (s.hop_off - s.hop_on)))::DECIMAL / 3600.0"
_LEAGUE_KILLS_PER_HOUR = f"SUM(s.kills::DECIMAL) / ({_LEAGUE_HOURS})"
_LEAGUE_CRASHES_PER_HOUR = f"SUM(s.crashes::DECIMAL) / ({_LEAGUE_HOURS})"

#: One pilot's credits, as a scalar subquery rather than a joined table: the legacy route's credit
#: join multiplies every SUMMED figure of its statement by the pilot's number of credit rows.
_LEAGUE_CREDITS = ("(SELECT COALESCE(MAX(c.points), 0) FROM credits c "
                   "WHERE c.player_ucid = p.ucid)")

#: ``trueskill`` is one row per pilot, owned by another plugin: an installation without that table
#: answers :data:`STATISTICS_UNAVAILABLE` rather than an empty board.
_LEAGUE_TRUESKILL = "t.skill_mu"
_LEAGUE_TRUESKILL_JOIN = "LEFT JOIN trueskill t ON t.player_ucid = p.ucid"
_LEAGUE_TRUESKILL_GROUP = ", t.skill_mu"

#: The two metrics ranked per flight hour. ``/highscore`` bounds both at an hour of flight — but not
#: over a period of one day or less, where the bound would swallow the whole window.
_LEAGUE_HOUR_METRICS = frozenset({"most_efficient_killers", "most_wasteful_pilots"})
_LEAGUE_SUB_DAY = frozenset({"today", "yesterday", "day"})
_LEAGUE_HOUR_BOUND = ("AND EXTRACT(EPOCH FROM (COALESCE(s.hop_off, NOW() AT TIME ZONE 'UTC') "
                      "- s.hop_on)) >= 3600")


@dataclass(frozen=True)
class _Ranking:
    """One metric of the leaderboard: the figure it ranks by, and what its route needs to rank.

    ``figure`` is the expression the legacy statement ranks with, so asking for the metric answers
    the rows AND the order that route answers. ``join``/``group`` state the table its route joins
    and the column that join forces into the grouping; both empty state that the route reads the
    session table alone.
    """

    figure: str
    join: str = ""
    group: str = ""


#: The closed metric list, in the order a reader meets it: ``/leaderboard``'s eight columns, then
#: ``/trueskill``'s one, then the eight remaining ``/highscore`` boards.
_RANKINGS: dict[str, _Ranking] = {
    # -- /leaderboard (and, for its two subsets, /topkills and /topkdr)
    "kills": _Ranking(_LEAGUE_KILLS),
    "kills_pvp": _Ranking(_LEAGUE_PVP),
    "deaths": _Ranking(_LEAGUE_DEATHS),
    "kdr": _Ranking(_LEAGUE_KDR),
    "deaths_pvp": _Ranking(_LEAGUE_PVP_DEATHS),
    "kdr_pvp": _Ranking(_LEAGUE_KDR_PVP),
    "playtime": _Ranking(_LEAGUE_PLAYTIME),
    "credits": _Ranking(_LEAGUE_CREDITS),
    # -- /trueskill
    "trueskill": _Ranking(_LEAGUE_TRUESKILL, join=_LEAGUE_TRUESKILL_JOIN,
                          group=_LEAGUE_TRUESKILL_GROUP),
    # -- /highscore
    "air_targets": _Ranking("SUM(s.kills_planes+s.kills_helicopters)"),
    "ships": _Ranking("SUM(s.kills_ships)"),
    "air_defence": _Ranking("SUM(s.kills_sams)"),
    "ground_targets": _Ranking("SUM(s.kills_ground)"),
    "kd_ratio": _Ranking(_LEAGUE_KD_RATIO),
    "pvp_kd_ratio": _Ranking(_LEAGUE_PVP_KD_RATIO),
    "most_efficient_killers": _Ranking(_LEAGUE_KILLS_PER_HOUR),
    "most_wasteful_pilots": _Ranking(_LEAGUE_CRASHES_PER_HOUR),
}

#: The metrics ``/highscore`` alone ranks. Its nine boards all drop a zero figure, so these boards
#: answer exactly its rows; a metric ``/leaderboard`` also ranks keeps that route's row set.
_LEAGUE_BOARD_METRICS = frozenset({
    "air_targets", "ships", "air_defence", "ground_targets", "kd_ratio", "pvp_kd_ratio",
    "most_efficient_killers", "most_wasteful_pilots",
})

#: The two directions a board runs in. Every legacy ranking route ranks descending, which is the
#: default; ascending is what this surface adds.
LEADERBOARD_DIRECTIONS: tuple[str, ...] = ("desc", "asc")
LEADERBOARD_DEFAULT_DIRECTION = "desc"

#: The board a call that names none gets: playtime is the ranking every installation can answer.
LEADERBOARD_METRIC = "playtime"

#: The page a board serves when the caller states none, the ceiling it is held to, and the furthest
#: it may start from — a ranking is a bounded page, never a table read.
LEADERBOARD_LIMIT = 25
LEADERBOARD_LIMIT_MAX = 200
LEADERBOARD_OFFSET_MAX = 10_000

LEADERBOARD_MESSAGE = "Leaderboard."
METRIC_REFUSAL = "metric must be one of: {metrics}."
SORT_REFUSAL = "sort must be one of: {metrics}."
DIRECTION_REFUSAL = "direction must be 'desc' or 'asc'."

#: ONE statement per request, and every fragment pasted into it comes from this module's constants:
#: the board's figure, the order's figure, the period clause ``PeriodFilter`` builds from a
#: published name, a fixed server predicate, and the two clauses a ``/highscore`` board adds. The
#: page travels as binds (``%(limit)s``/``%(offset)s``), never as text. The order is completed by
#: the pilot's name and UCID, so two identical calls cannot swap tied rows.
_LEADERBOARD_SQL = """
SELECT p.ucid, p.name AS nick, DATE_TRUNC('second', p.last_seen) AS date,
       {figure} AS "value"
  FROM statistics s
  JOIN missions m ON m.id = s.mission_id
  JOIN players p ON p.ucid = s.player_ucid
  {join}
 WHERE 1 = 1
   AND {period}
   {bound}
   {server}
 GROUP BY p.ucid, p.name, p.last_seen{group}
 {having}
 ORDER BY {order} {direction}, p.name, p.ucid
 LIMIT %(limit)s OFFSET %(offset)s
"""


def _leaderboard_statement(metric: str, order: str, direction: str, period_clause: str,
                           served_period: str, *, server: bool) -> str:
    """The one statement a board runs: *metric*'s figure, ordered by *order*'s own.

    The row set is *metric*'s (its route's ``HAVING`` and hour bound included); *order* only states
    how the board is sorted, so asking for one metric over another's figure is a re-sort and not a
    second board.
    """
    board = _RANKINGS[metric]
    bound = (_LEAGUE_HOUR_BOUND
             if metric in _LEAGUE_HOUR_METRICS and served_period not in _LEAGUE_SUB_DAY else "")
    having = f"HAVING {board.figure} > 0" if metric in _LEAGUE_BOARD_METRICS else ""
    return _LEADERBOARD_SQL.format(
        figure=board.figure,
        join=board.join,
        group=board.group,
        period=period_clause,
        bound=bound,
        server="AND m.server_name = %(server_name)s" if server else "",
        having=having,
        order=_RANKINGS[order].figure,
        direction=direction,
    )


def _board_page(limit: Any, offset: Any) -> tuple[int, int]:
    """``(size, start)`` for a board: 1..:data:`LEADERBOARD_LIMIT_MAX` from
    0..:data:`LEADERBOARD_OFFSET_MAX`."""
    try:
        size = int(limit)
    except (TypeError, ValueError):
        size = LEADERBOARD_LIMIT
    try:
        start = int(offset)
    except (TypeError, ValueError):
        start = 0
    return (max(1, min(size, LEADERBOARD_LIMIT_MAX)),
            max(0, min(start, LEADERBOARD_OFFSET_MAX)))


@action(kind="read")
async def get_leaderboard(ctx: Any, metric: str = "", period: str = "all", sort: str = "",
                          direction: str = "", server_name: str = "", offset: int = 0,
                          limit: int = LEADERBOARD_LIMIT) -> ActionResult:
    """The fleet's rankings as one collection — the ``/leaderboard`` read.

    ``metric`` names the board from :data:`_RANKINGS`' closed list and defaults to
    :data:`LEADERBOARD_METRIC`. ``period`` is the bot's own vocabulary over a session's start
    (``PeriodFilter``); a name it does not publish is served as ``all``, which the answer states.
    ``sort`` re-orders the board by another metric of the same list and an empty value orders it by
    the board's own figure. ``direction`` is :data:`LEADERBOARD_DEFAULT_DIRECTION` or ``asc``.

    ``limit`` is clamped 1..:data:`LEADERBOARD_LIMIT_MAX` and ``offset``
    0..:data:`LEADERBOARD_OFFSET_MAX`, and the statement carries both, so one call is one bounded
    page. Ties are broken by the pilot's name and UCID.

    Returns ``{metric, period, sort, direction, server_name, limit, offset, rows: [{rank, ucid,
    nick, date, value}]}``. A metric, a sort or a direction outside its list is a typed refusal
    naming that list — never an empty board. A named server nothing answers to is the surface's
    not-found answer (``code: not_found``), and ``server_name`` in the answer is the resolved
    spelling, empty for the fleet.
    """
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    board = _text(metric).strip().lower() or LEADERBOARD_METRIC
    if board not in _RANKINGS:
        return ActionResult(success=False,
                            message=METRIC_REFUSAL.format(metrics=", ".join(sorted(_RANKINGS))))
    ordering = _text(sort).strip().lower() or board
    if ordering not in _RANKINGS:
        return ActionResult(success=False,
                            message=SORT_REFUSAL.format(metrics=", ".join(sorted(_RANKINGS))))
    way = _text(direction).strip().lower() or LEADERBOARD_DEFAULT_DIRECTION
    if way not in LEADERBOARD_DIRECTIONS:
        return ActionResult(success=False, message=DIRECTION_REFUSAL)
    name = _text(server_name).strip()
    resolved = ""
    if name:
        resolution = await ctx.resolve_scoped_server(name)
        if not resolution.is_found:
            # NOT_PERMITTED carries no sentence of its own (the route words that one), so the
            # not-found wording is the fallback: a machine client is told the name, not the reason.
            return ActionResult(success=False, code=NOT_FOUND,
                                message=resolution.message or f"Server '{name}' not found.")
        resolved = _text(getattr(resolution.server, "name", "")) or name
    size, start = _board_page(limit, offset)
    clause, served = _session_period(period)
    statement = _leaderboard_statement(board, ordering, way, clause, served, server=bool(resolved))
    try:
        async with pool.connection() as conn:
            rows = await _fetch_all(conn, statement, {"server_name": resolved, "limit": size,
                                                      "offset": start})
    except UndefinedTable:
        return ActionResult(success=False, message=STATISTICS_UNAVAILABLE)
    except Exception:
        log.exception("get_leaderboard failed")
        return ActionResult(success=False, message=READ_FAILED)
    return ActionResult(success=True, message=LEADERBOARD_MESSAGE, data={
        "metric": board,
        "period": served,
        "sort": ordering,
        "direction": way,
        "server_name": resolved,
        "limit": size,
        "offset": start,
        "rows": [{"rank": start + index + 1,
                  "ucid": row.get("ucid"),
                  "nick": row.get("nick") or "",
                  "date": _stamp(row.get("date")),
                  "value": _figure(row.get("value"))} for index, row in enumerate(rows)],
    })
