"""The website's squadron writes — the console's door onto the squadrons table.

Every action here is ``TRANSPORT_WEB`` only: they exist for the admin console's squadron page, and
the Discord commands (``/squadron create|add|lock``) already carry the same operations for a chat
caller. A REST/MCP caller carries no roles, so admitting it here would be a door with no identity
behind it.

The writes are plain statements against the plugin's own tables (``squadrons``,
``squadron_members``); membership keeps exactly the shape the commands write, so a squadron created
here is the same row ``/squadron info`` reads and the site renders.

Each action returns an :class:`~core.action_results.ActionResult` and records its own audit entry,
including a refusal — the console renders ``message`` as-is and nothing here SELECTs a server.
"""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit

from core import get_translation
from core.action_results import ActionResult
from core.actions import TRANSPORT_WEB, action, audit_action
from psycopg.errors import ForeignKeyViolation, UniqueViolation

log = logging.getLogger(__name__)

_ = get_translation(__name__.split('.')[1])

#: The roles the console declares for this surface (the squadron page's capability). A plugin may
#: not import the console package, so the names are stated here once and the page's own gate
#: re-checks the same declaration; a caller reaching the action by any other route is refused.
SQUADRON_ROLES: tuple[str, ...] = ("Admin", "DCS Admin")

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
    """This process node's connection pool, or ``None``."""
    return getattr(getattr(ctx, "node", None), "apool", None)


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
    ``first_joined`` is the earliest roster join date (``None`` for an empty roster), not the
    squadron's creation — the table holds no such column. ``description`` is an empty string when the
    row carries none, and ``image_url`` likewise. ``co_name``/``xo_name`` are the commander's current
    ``players.name`` and an empty string when the post is empty or the database holds no ``players``
    row for that UCID — the commander is a UCID first and a name second. Rows are plain and
    unformatted.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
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
         "channel": row[8], "members": row[10], "first_joined": row[9],
         "co_name": row[11] or "", "xo_name": row[12] or ""}
        for row in rows]})


@action(kind="read")
async def list_squadron_members(ctx: Any, squadron_id: Any) -> ActionResult:
    """Read one squadron's roster: ``{squadron_id, members: [{ucid, name, rank}]}`` in name order.

    ``name`` is the player's current name from ``players`` and an empty string when the database
    holds no row for that ucid — the seat is still a seat and is still returned. ``rank`` is the
    roster's own column, empty for a plain member.
    """
    if ctx.transport != TRANSPORT_WEB:
        return ActionResult(success=False, message=CONSOLE_ONLY)
    refusal = _capability_refusal(ctx)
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
