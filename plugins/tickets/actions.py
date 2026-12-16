"""The ticket desk's eleven actions — the only bodies that touch ``tk_*`` tables.

FOUR writes (``open_ticket``, ``post_ticket_reply``, ``forward_ticket``, ``close_ticket``) and SEVEN
reads (``list_tickets``, ``get_ticket``, ``ticket_transcript``, ``ticket_unread``,
``ticket_unread_mine``, ``ticket_types``, ``ticket_staff``).
Every surface — the console page, the public site, the Discord cog — reaches them by QUALNAME
through ``call_action``/``read_action``, so nothing outside this plugin imports it and an absent
plugin answers a typed ``action_unavailable`` instead of an ImportError.

``run_sweep`` is the one body here that is NOT an action: it is the desk's own housekeeping (a quiet
ticket closing itself, a closed one being purged), called by the cog's periodic task. It is reached
by no transport, so it takes a pool instead of a context and audits under a context of its own.

The order inside every write is the same: transport → identity → authorisation → validation → the
one transaction → ``audit_action``. Two consequences of that order are load-bearing:

* ``scope_token`` is a parameter of ``open_ticket`` ONLY, and it is validated against the live
  fleet's ``managed_by`` values read from the process's own ``ServiceBus``. A crafted REST call
  cannot mint a queue, and no other action takes a scope at all: a parameter becomes a REST/MCP field
  a caller could set.
* the refusals use ONE sentence (``policy.TICKET_NOT_FOUND``) for "not yours" and "no such id", so a
  manager cannot enumerate another queue by probing ids.
"""
from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any

from core import get_translation
from core.actions import (
    TRANSPORT_DISCORD,
    TRANSPORT_WEB,
    ActionContext,
    ActionResult,
    action,
    audit_action,
    read_action,
)
from psycopg.rows import dict_row

from . import const, files, gate, policy, reads, transcript, types, writes
from .const import (
    AUTHOR_REPORTER,
    AUTHOR_STAFF,
    AUTHOR_SYSTEM,
    AUTO_CLOSE_KEY,
    BACKEND_DISCORD,
    DEFAULT_PAGE,
    MAX_PAGE,
    SOURCE_CONSOLE,
    SOURCE_DISCORD,
    SOURCE_WEB,
    STAFF_ROLES,
    STATUS_OPEN,
    STATUSES,
    SWEEP_BATCH,
)

log = logging.getLogger(__name__)
_ = get_translation(__name__.split('.')[1])

#: The transports that carry a PERSON. A ticket is filed, replied to and closed by somebody, so the
#: REST surface (``plugin``) and the MCP service (``service``) are refused on every write.
HUMAN_TRANSPORTS = (TRANSPORT_WEB, TRANSPORT_DISCORD)

PEOPLE_ONLY = _("Tickets can only be changed by a signed-in person.")
SIGNED_IN_ONLY = _("You need to be signed in to use the ticket desk.")
DB_UNAVAILABLE = _("The database is not available.")
STAFF_ONLY = _("The ticket desk's staff view is not available to you.")
UNKNOWN_STATUS = _("Unknown ticket status '{}'.")
NO_TYPES = _("No ticket type is configured, so a ticket cannot be filed.")
UNKNOWN_TYPE = _("'{}' is not a ticket type of this installation.")
BANNED_ONLY = _("This ticket type is only for a player who is banned on one of our servers, and you "
                "are not banned.")
UNKNOWN_SCOPE = _("'{}' is not a queue of this installation.")
UNKNOWN_SITE = _("'{}' is not a site of this installation.")
SUBJECT_REQUIRED = _("A ticket needs a subject.")
BODY_REQUIRED = _("A message needs a body.")
SUBJECT_TOO_LONG = _("The subject is longer than {} characters.")
BODY_TOO_LONG = _("The message is longer than {} characters.")
RESOLUTION_TOO_LONG = _("The closing words are longer than {} characters.")
OPENED = _("Ticket #{} has been opened.")
REPLIED = _("Your reply was added to ticket #{}.")
NOTE_ADDED = _("Your note was added to ticket #{}.")
ALREADY_CLOSED = _("Ticket #{} is already closed.")
CLOSED = _("Ticket #{} has been closed.")
NO_RESPONSIBLE = _("Ticket #{} has no responsible member yet.")
NO_FORWARD_TARGET = _("A ticket can only be forwarded to a member of its queue.")
FORWARDED = _("Ticket #{} is now {}'s responsibility.")
RESPONSIBILITY_MOVED = _("Responsibility moved to {}.")

#: The two direct messages the desk sends: one to a WEBSITE ticket's reporter whose ticket was
#: answered, one to the staff member a ticket was handed to. Both are best effort and both are ONE
#: line — the ticket's address on its own site follows on a line of its own when the site is still
#: configured.
DM_NEW_ANSWER = _("Your ticket #{} has a new answer.")
DM_HANDED_OVER = _("Ticket #{} has been handed to you.")

#: The two sentences a QUIET ticket earns: the ONE warning a reporter reads in the thread before the
#: close, and the fixed closing words that name the silence afterwards. Both state the configured
#: number of days, and neither names a person — an automatic close has nobody behind it to name.
AUTO_CLOSE_WARNING = _("This ticket closes itself in {} day(s) unless somebody answers.")
AUTO_CLOSED_RESOLUTION = _("Closed automatically after {} day(s) without an answer.")

#: How long a guild's member list is trusted after ONE fetch, in seconds. Long enough that a page
#: render and the roster read beside it cost one Discord call, short enough that somebody who joined
#: a minute ago is already a candidate.
ROSTER_TTL = 60.0

#: The guilds whose member list has been requested, against the ``time.monotonic()`` of the request.
_ROSTER_FETCHED: dict[Any, float] = {}


def _pool(ctx: Any) -> Any:
    """The pool this caller's database work runs on, or ``None``.

    ``ctx.read_pool`` is the transport's OWN pool when it carries one (the console hands in the
    webservice's, so a page never draws the bot's connections) and the node's ``apool`` otherwise.
    Writes run on the same pool: one database view per caller, and no second rule to drift.
    """
    return getattr(ctx, "read_pool", None)


def _transport_refusal(ctx: Any) -> str | None:
    """The typed refusal for a transport with no person behind it, or ``None``."""
    if getattr(ctx, "transport", "") in HUMAN_TRANSPORTS:
        return None
    return PEOPLE_ONLY


def _source_of(ctx: Any) -> str:
    """Which DOOR wrote a message — the value the ``source`` column records.

    A Discord interaction is ``discord``. The two web surfaces are told apart by the fact that
    separates them on the context: the console carries the caller's SCOPE (``permissions.scope_for``,
    always a value, resolved or unresolved) while a public site page carries NO scope at all — its
    context is built from the identity alone, because a page-derived binding would grant staff
    authority. So an unscoped web caller is the site and a scoped one is the console.

    This is the ONE mapping: the opening message and every reply read it, so the three doors cannot
    disagree between a fresh ticket and its thread.
    """
    transport = getattr(ctx, "transport", "")
    if transport == TRANSPORT_DISCORD:
        return SOURCE_DISCORD
    if transport == TRANSPORT_WEB and policy.scope_of(ctx) is None:
        return SOURCE_WEB
    return SOURCE_CONSOLE


def _clip(value: Any, limit: int) -> str:
    """*value* as one bounded line — for a value a caller supplied that is only echoed."""
    return str(value or "").strip()[:limit]


async def _ticket(cur: Any, ticket_id: int) -> dict | None:
    """One ticket row, or ``None``. A non-numeric id is not an id at all."""
    try:
        key = int(ticket_id)
    except (TypeError, ValueError):
        return None
    return await reads.ticket(cur, key)


async def _filing_source(cur: Any, ticket_id: int) -> str:
    """The DOOR a ticket was filed through, or ``""``.

    A ticket row states no door of its own; its OPENING message does, and that is the thread's first
    row — ``open_ticket`` writes it on the same transaction as the ticket. The reader is ``reads``'
    own, so the statement is the modelled one and no second query is invented here.
    """
    rows = await reads.messages(cur, ticket_id)
    return str((rows[0] if rows else {}).get("source") or "")


async def _scope_for_inbox(ctx: Any, cur: Any) -> Any:
    """The token filter this caller's inbox is built from — ``None`` when nothing is filtered.

    An unscoped caller (``Admin``, break-glass) sees every queue, so no filter is read at all — that
    is the ONE case in which the tokens present in the table need not be known.
    """
    scope = policy.scope_of(ctx)
    if policy.scope_unrestricted(scope):
        return None
    return await reads.distinct_scope_tokens(cur)


def _site_block(ctx: Any) -> Mapping | None:
    """Every site the installation configures, or ``None`` when the catalogue cannot be read.

    Read through :func:`plugins.tickets.gate.site_block` — the ONE reader of the console's own site
    catalogue — so a key accepted here is a key a site page is served under. ``None`` is the
    fail-closed answer for a key nobody could validate.
    """
    return gate.site_block(getattr(ctx, "node", None))


def _site_keys(ctx: Any) -> set[str] | None:
    """The site keys this installation configures, or ``None`` when the catalogue cannot be read."""
    block = _site_block(ctx)
    if block is None:
        return None
    return {str(key) for key in block}


def _site_prefix(block: Mapping | None, site_key: Any) -> str | None:
    """The site's own URL prefix for *site_key*, or ``None`` when the catalogue no longer carries it.

    :func:`plugins.tickets.gate.site_prefix` is the ONE rule: the root key is served at ``""`` and
    every other site at ``/<slug>``, and a site whose ``enabled`` is false answers nothing.
    """
    return gate.site_prefix(block, site_key)


def _public_origin(ctx: Any) -> str:
    """The installation's OWN public origin — ``auth.public_base_url`` of the web service.

    Read through :func:`plugins.tickets.gate.public_origin`, the same reader the panel's own mode
    decision uses, so the link a direct message carries and the link the desk announces cannot
    disagree.
    """
    return gate.public_origin(getattr(ctx, "node", None))


def _ticket_url(ctx: Any, ticket: Mapping[str, Any] | None, ticket_id: int) -> str | None:
    """The ticket's address on the site it was filed from, or ``None``.

    Both halves are configuration: the site block for the ticket's ``site_key`` states whether the
    catalogue still carries that site and under which prefix, and the installation states its own
    public origin. A ticket that named no site, a site the catalogue no longer carries and an
    installation with no origin all answer ``None`` — the notice still goes, without a link. The
    missing origin is the one case that WARNINGs: it is a configuration gap, and a relative path in
    a direct message is not an address.
    """
    if not isinstance(ticket, Mapping):
        return None
    prefix = _site_prefix(_site_block(ctx), ticket.get("site_key"))
    if prefix is None:
        return None
    origin = _public_origin(ctx)
    if not origin:
        log.warning("tickets: no 'auth.public_base_url' is configured for the web service - ticket "
                    "#%s is reported without a link", int(ticket_id))
        return None
    return f"{origin}{prefix}/tickets/{int(ticket_id)}"


def _bot(ctx: Any) -> Any | None:
    """The running bot, resolved through the action seam — or ``None`` when this process has none.

    Read off ``core.actions._resolve_bot`` at CALL time rather than imported here: a module-level
    ``from core.actions import _resolve_bot`` would capture the function object and make the seam's
    own resolution (and the test doubles that stand in for it) unreachable.
    """
    from core import actions as seam

    return seam._resolve_bot(ctx)


def _role_tokens(role: Any) -> set[str]:
    """The values a ``managed_by`` entry can match this role by: its id and its name.

    The same pair ``core.utils.discord.holds_scope`` compares, so a queue named by a role's ID and
    one named by its name both find the role.
    """
    tokens: set[str] = set()
    role_id = getattr(role, "id", None)
    if isinstance(role_id, int) and not isinstance(role_id, bool):
        tokens.add(str(role_id))
    name = getattr(role, "name", None)
    if isinstance(name, str) and name:
        tokens.add(name)
    return tokens


def _roster_tokens(bot: Any, token: str | None) -> set[Any]:
    """The bot's OWN configured role values for one queue.

    *token* is a ticket's ``scope_token`` — a ``managed_by`` value, matched by a role's id or its name
    exactly as ``holds_scope`` matches one. The untagged bucket is served by the cluster's staff
    roles, read from ``bot.roles['Admin']`` and ``bot.roles['DCS Admin']`` — the role lists
    ``core/utils/discord.py`` treats as staff everywhere else — and a bot that states no role model
    answers the two names themselves, which is what those lists default to.
    """
    if token:
        return {token}
    configured = getattr(bot, "roles", None)
    tokens: set[Any] = set()
    for name in STAFF_ROLES:
        values = configured.get(name) if isinstance(configured, Mapping) else None
        # an EMPTY list is "nobody holds this role", not "the shipped name applies"
        tokens.update(values if values is not None else (name,))
    return tokens


def _role_objects(bot: Any, guild: Any, tokens: Iterable[Any]) -> list[Any]:
    """The guild's role objects for *tokens* — the bot's own resolver first, never a name guess.

    ``bot.get_role`` (``services/bot/dcsserverbot.py``) is what every role check in this codebase
    resolves through: it answers a role by its id or its name inside the bot's guild. A bot WITHOUT
    one — the headless double, which has no guild REST to resolve against — is served from the
    guild's own roles matched by the very same token pair (:func:`_role_tokens`), so both paths agree
    about which role a ``managed_by`` value means.
    """
    resolver = getattr(bot, "get_role", None)
    found: list[Any] = []
    if callable(resolver):
        for token in tokens:
            try:
                role = resolver(token)
            except Exception:
                role = None      # the bot's own resolver refused this value: no role for it
            if role is not None and role not in found:
                found.append(role)
        return found
    wanted = set(tokens)
    for role in getattr(guild, "roles", None) or ():
        if _role_tokens(role) & wanted and role not in found:
            found.append(role)
    return found


def _is_not_a_person(bot: Any, member: Any) -> bool:
    """Whether *member* must never be offered as a responsible human: a bot, or the client itself."""
    if getattr(member, "bot", False):
        return True
    own = getattr(getattr(bot, "user", None), "id", None)
    return own is not None and getattr(member, "id", None) == own


async def _populate_members(guild: Any) -> bool | None:
    """Ask *guild* for its member list once per :data:`ROSTER_TTL`; answer what the cache now holds.

    A live guild keeps only the client itself in ``role.members`` until the member list has been
    requested — nothing else in this codebase ever requests it — so a roster read has to ask. The
    request is ``fetch_members``, discord.py's own call that fills the cache: it is an async iterator
    over the guild's members, and it carries Discord's own HTTP timeout, so this function cannot
    outlive it.

    ``None``: the guild has nothing to ask WITH (the headless double, whose ``role.members`` IS the
    answer), so the caller keeps reading the cache. ``True``: the cache carries the members now, or
    it was filled less than :data:`ROSTER_TTL` ago. ``False``: the request was refused (a missing
    intent, a rate limit, a dead connection) — the roster is EMPTY, because a cache that holds only
    the bot must never be presented as the staff list.
    """
    fetch = getattr(guild, "fetch_members", None)
    if not callable(fetch):
        return None
    key = getattr(guild, "id", None)
    if key is None:
        key = id(guild)
    last = _ROSTER_FETCHED.get(key)
    if last is not None and time.monotonic() - last < ROSTER_TTL:
        return True
    try:
        try:
            # ``limit=None`` walks the WHOLE guild: it is the size of one request, not a member cap
            requested = fetch(limit=None)
        except TypeError:
            requested = fetch()
        if inspect.isawaitable(requested):
            requested = await requested
        if hasattr(requested, "__aiter__"):
            async for _member in requested:
                pass
    except Exception:
        log.warning("tickets: the member list of this guild could not be read - the staff roster "
                    "is empty", exc_info=True)
        return False
    _ROSTER_FETCHED[key] = time.monotonic()
    return True


async def _staff_candidates(ctx: Any, ticket: Mapping[str, Any] | None) -> list[dict]:
    """The members of the role that owns *ticket*'s queue — read off the BOT's object model.

    The ticket's ``scope_token`` is a ``managed_by`` value and is matched exactly as
    ``holds_scope`` matches one (:func:`_roster_tokens`, :func:`_role_objects`); the untagged bucket
    (``scope_token`` NULL) is served by the cluster's staff roles, which is the set the bot treats as
    staff everywhere else.

    THE MEMBER CACHE IS NOT THE ROSTER. ``role.members`` on a live guild holds the client itself and
    nobody else until the member list is requested, which is why the request is made here
    (:func:`_populate_members`, once a minute). The headless bot has no such call — its
    ``config/services/bot.yaml`` role map answers ``role.members`` directly, and that is the
    requirement, not a fallback.

    No bot is ever offered: a member whose ``bot`` is true and the client's own user are dropped,
    because a ticket cannot be handed to either. A guild that refuses the member list answers an
    EMPTY roster with one WARNING, never a failed read and never the bot-only cache.

    An empty answer is a NORMAL answer — no bot, no such role, a role with nobody in it — and never
    an error. Each entry is ``{"key", "name"}``: ``key`` is the plugin's Discord actor identity
    (``discord:<snowflake>``, the spelling ``views.stamp`` writes on a context), ``name`` is what a
    page prints.
    """
    bot = _bot(ctx)
    guilds = list(getattr(bot, "guilds", None) or ())
    if not guilds:
        return []
    guild = guilds[0]
    token = policy.scope_token_of(ticket)
    try:
        # populate the cache FIRST, then resolve: a live guild's role objects read the member cache
        # at access time, and a refused member list must not be followed by a roster read at all
        if await _populate_members(guild) is False:
            return []
        roles = _role_objects(bot, guild, _roster_tokens(bot, token))
        found: dict[str, dict] = {}
        for role in roles:
            for member in getattr(role, "members", None) or ():
                member_id = getattr(member, "id", None)
                if member_id in (None, "") or _is_not_a_person(bot, member):
                    continue
                key = f"{BACKEND_DISCORD}:{member_id}"
                name = str(getattr(member, "display_name", "") or getattr(member, "name", "")
                           or member_id)
                found.setdefault(key, {"key": key, "name": name})
    except Exception:
        # a bot whose object model cannot be walked is an EMPTY roster, never a failed page
        log.warning("tickets: the staff roster of this guild could not be read", exc_info=True)
        return []
    return [found[key] for key in sorted(found, key=lambda key: (found[key]["name"].lower(), key))]


async def _attach(cur: Any, ticket_id: int, message_id: int | None, plan: Sequence[files.Upload],
                  *, config: Mapping[str, Any], uploader_key: str, uploader_name: str) -> list[Any]:
    """Store every file of *plan* and insert its row, all on the caller's transaction.

    A refusal or a failed write removes the files THIS call already stored and re-raises, so the
    caller's transaction rolls back with no byte left behind: a ticket is never written with an
    attachment silently dropped. The paths are RETURNED, because this call cannot see the commit:
    a transaction that fails on its way out still leaves these files on disk, and the caller is
    what unlinks them (:func:`_discard_uncommitted`).
    """
    block = files.settings(config)
    root = files.root(config)
    stored: list[Any] = []
    try:
        for entry in plan:
            written = await files.store(ticket_id, entry, root=root,
                                        max_file_mb=int(block["max_file_mb"]))
            stored.append(written.path)
            await writes.add_attachment(
                cur, ticket_id, message_id=message_id, uploader_key=uploader_key,
                uploader_name=uploader_name, filename=written.filename,
                stored_name=written.stored_name, size_bytes=written.size_bytes, mime=written.mime)
    except BaseException:
        for path in stored:
            files.discard(path)
        raise
    return stored


def _discard_uncommitted(stored: Iterable[Any]) -> None:
    """Remove the stored files of a call whose transaction did NOT commit.

    The commit is the connection's own exit, so a failure there is invisible inside the transaction:
    without this the files of a rolled-back write stay on disk with no row naming them.
    """
    for path in stored:
        log.debug("tickets: the transaction did not commit, removing the stored file %s", path)
        files.discard(path)


async def _linked_ucid(pool: Any, discord_id: int | None) -> str | None:
    """The UCID linked to *discord_id*, or ``None`` — best effort, never a refusal.

    Read on its own connection BEFORE the ticket's transaction: a roster that cannot be read (a
    missing table, a lock) must not poison the write that has nothing to do with it.
    """
    if discord_id is None:
        return None
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                return await reads.ucid_for_discord(cur, discord_id)
    except Exception:
        log.warning("tickets: the reporter's linked player could not be read", exc_info=True)
        return None


#: The mission plugin's read of a player's ACTIVE bans, asked for by QUALNAME through the seam: the
#: ``bans`` table belongs to that plugin, so the desk reads it THERE and never from a second query.
BANS_ACTION = "player_bans"


async def _caller_banned(ctx: Any) -> bool | None:
    """Whether the caller's LINKED player holds an active ban — ``None`` when that cannot be told.

    ``None`` is the fail-OPEN answer, and it is what a surface must act on wherever an offer is
    narrowed: nobody can tell whether an UNLINKED reporter is banned, and a ban appeal that cannot
    be reached is worse than one shown to somebody who does not need it. It covers, in order:

    * a transport with no person behind it (REST, MCP) — nobody to resolve;
    * a STAFF caller, because the console files on somebody's behalf and must not lose the type;
    * an identity that carries no Discord snowflake — the roster links players to snowflakes only;
    * a process with no pool, and a roster that cannot be read (the link is then unknown, not absent);
    * a reporter with no linked player;
    * an installation that loads no mission plugin, and any other failed read of the ban state.

    ``True``/``False`` are therefore only answered for a signed-in, non-staff reporter whose player
    the desk could actually look up.
    """
    if getattr(ctx, "transport", "") not in HUMAN_TRANSPORTS:
        return None
    if policy.is_staff(ctx):
        return None
    discord_id = policy.reporter_discord_id(ctx)
    if discord_id is None:
        return None
    pool = _pool(ctx)
    if pool is None:
        return None
    ucid = await _linked_ucid(pool, discord_id)
    if not ucid:
        return None
    answer = await read_action(BANS_ACTION, ctx, ucid=ucid)
    known = answer.data.get("banned") if (answer.success and isinstance(answer.data, Mapping)) \
        else None
    if not isinstance(known, bool):
        # "could not tell" covers an absent plugin (``action_unavailable``), a refused read and an
        # answer that does not state the flag at all — a maybe must never read as "not banned".
        log.debug("tickets: the player's ban state could not be read (%s) - every type is offered",
                  answer.message)
        return None
    return known


@action
async def open_ticket(ctx: Any, ticket_type: str, subject: str, body: str,
                      scope_token: str | None = None,
                      site_key: str | None = None,
                      server_name: str | None = None,
                      uploads: Sequence[Any] | None = None) -> ActionResult:
    """File ONE ticket in a queue and answer its id.

    Args:
        ticket_type: A key of the configured type list.
        subject: The one-line headline of the ticket.
        body: The opening message.
        scope_token: The ``managed_by`` value of the queue, or ``None`` for the untagged bucket.
        site_key: The site the ticket was filed from, or ``None`` when no site was involved.
        server_name: The server the ticket is about, or ``None`` when none was named. Only a
            plain label: it is stored so the admin ping resolves that server's own admin channel,
            and it never selects a queue (that stays ``scope_token``).
        uploads: The files the reporter attached to the opening message.

    The type must be one the configuration offers and the queue must be one the FLEET declares — a
    token nothing manages is refused, so a crafted call cannot create a queue. ``site_key`` is
    PROVENANCE and nothing else: it is validated against the sites the installation configures (so a
    crafted call cannot label a ticket with a site that does not exist), it is stored, and no
    authorisation reads it — the queue stays ``scope_token``. The reporter's identity and name are
    snapshotted onto the row (a later roster change must not rewrite a conversation), and the Discord
    channel is best effort: with the Discord half off, the ticket has no channel for ever and that is
    the operator's chosen surface.

    ``uploads`` are validated BEFORE the transaction opens, so a refused file takes the whole call
    down with the file named and nothing written. ``reporter_ucid`` is the LINK the roster holds for
    the reporter's Discord id, when there is one: an unlinked reporter is stored as NULL and is
    never a refusal.
    """
    refusal = _transport_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal})")
    reporter_key = policy.identity_key(ctx)
    if not reporter_key:
        return await audit_action(ctx, ActionResult(success=False, message=SIGNED_IN_ONLY),
                                  message=f"refused ({SIGNED_IN_ONLY})")
    config = types.plugin_config()
    offered = types.resolve(config)
    if not offered:
        return await audit_action(ctx, ActionResult(success=False, message=NO_TYPES),
                                  message=f"refused ({NO_TYPES})")
    wanted_type = str(ticket_type or "").strip()
    if wanted_type not in types.ids(offered):
        text = UNKNOWN_TYPE.format(_clip(wanted_type, 40))
        return await audit_action(ctx, ActionResult(success=False, message=text),
                                  message=f"refused ({text})")
    # A CRAFTED REQUEST IS NOT THE PAGE: a type that declares it is for a banned player only is
    # refused for a caller the picker would not have offered it to either, in a sentence of its own.
    # The same fail-open rule applies — a ban state the desk cannot read refuses nobody.
    if types.is_banned_only(offered, wanted_type) and await _caller_banned(ctx) is False:
        return await audit_action(ctx, ActionResult(success=False, message=BANNED_ONLY),
                                  message=f"refused ({BANNED_ONLY})")
    wanted_scope = str(scope_token or "").strip() or None
    if wanted_scope is not None:
        known = policy.known_scope_tokens()
        if known is None or wanted_scope not in known:
            text = UNKNOWN_SCOPE.format(_clip(wanted_scope, 80))
            return await audit_action(ctx, ActionResult(success=False, message=text),
                                      message=f"refused ({text})")
    wanted_site = str(site_key or "").strip() or None
    if wanted_site is not None:
        configured = _site_keys(ctx)
        if configured is None or wanted_site not in configured:
            text = UNKNOWN_SITE.format(_clip(wanted_site, 80))
            return await audit_action(ctx, ActionResult(success=False, message=text),
                                      message=f"refused ({text})")
    wanted_server = _clip(server_name, 200) or None
    bounds = types.limits(config)
    headline = str(subject or "").strip()
    if not headline:
        return await audit_action(ctx, ActionResult(success=False, message=SUBJECT_REQUIRED),
                                  message=f"refused ({SUBJECT_REQUIRED})")
    if len(headline) > bounds["subject"]:
        text = SUBJECT_TOO_LONG.format(bounds["subject"])
        return await audit_action(ctx, ActionResult(success=False, message=text),
                                  message=f"refused ({text})")
    message_body = str(body or "").strip()
    if not message_body:
        return await audit_action(ctx, ActionResult(success=False, message=BODY_REQUIRED),
                                  message=f"refused ({BODY_REQUIRED})")
    if len(message_body) > bounds["body"]:
        text = BODY_TOO_LONG.format(bounds["body"])
        return await audit_action(ctx, ActionResult(success=False, message=text),
                                  message=f"refused ({text})")
    try:
        plan = files.check(uploads, files.settings(config))
    except files.FileRefused as refused:
        return await audit_action(ctx, ActionResult(success=False, message=str(refused)),
                                  message=f"refused ({refused})")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    reporter_name = str(getattr(ctx, "_audit_user", "") or reporter_key)
    reporter_discord_id = policy.reporter_discord_id(ctx)
    reporter_ucid = await _linked_ucid(pool, reporter_discord_id)
    stored: list[Any] = []
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                ticket_id, message_id = await writes.create_ticket(
                    cur, ticket_type=wanted_type, subject=headline, body=message_body,
                    reporter_key=reporter_key, reporter_name=reporter_name,
                    source=_source_of(ctx),
                    scope_token=wanted_scope, site_key=wanted_site,
                    server_name=wanted_server,
                    reporter_discord_id=reporter_discord_id, reporter_ucid=reporter_ucid)
                if plan:
                    stored = await _attach(cur, ticket_id, message_id, plan, config=config,
                                           uploader_key=reporter_key, uploader_name=reporter_name)
    except files.FileRefused as refused:
        _discard_uncommitted(stored)
        return await audit_action(ctx, ActionResult(success=False, message=str(refused)),
                                  message=f"refused ({refused})")
    except Exception as ex:
        _discard_uncommitted(stored)
        log.exception("open_ticket failed")
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=f"failed ({ex})")
    await _after_open(ticket_id, wanted_scope, headline)
    return await audit_action(
        ctx, ActionResult(success=True, message=OPENED.format(ticket_id),
                          data={"ticket_id": ticket_id, "scope_token": wanted_scope,
                                "site_key": wanted_site, "ticket_type": wanted_type}),
        message=f"opened ticket #{ticket_id} type={wanted_type} scope={wanted_scope or '-'}")


async def _after_open(ticket_id: int, scope_token: str | None, subject: str) -> None:
    """Ask the Discord half to do what the filing needs — a no-op when the half is off.

    *scope_token* and *subject* are what the action already knows; the cog reads the row back for
    everything else, so the surface it draws can never describe a ticket other than the one committed.
    """
    opener = gate.bridge_method(gate.discord_bridge(), "after_open")
    if opener is None:
        return
    try:
        await opener({"id": ticket_id, "scope_token": scope_token, "subject": subject})
    except Exception:
        log.warning("tickets: the Discord side of ticket %s could not be reached", ticket_id,
                    exc_info=True)


def _discord_recipient(key: Any) -> int | None:
    """The snowflake named by a ``discord:<id>`` identity key, or ``None`` for any other identity."""
    text = str(key or "")
    prefix = f"{BACKEND_DISCORD}:"
    if not text.startswith(prefix):
        return None
    return gate.snowflake(text[len(prefix):])


async def _notify(discord_id: Any, text: str) -> None:
    """Send ONE direct message as best effort — a no-op when the Discord half is off.

    The same gate the channel calls sit behind (:func:`gate.discord_bridge`), so a bot-less install
    sends nothing and raises nothing. A delivery that fails is the gate's own WARNING and never an
    exception here: the row the caller just committed is already the truth.
    """
    if gate.discord_bridge() is None:
        return
    await gate.send_direct_message(discord_id, text)


def _notice(text: str, url: str | None) -> str:
    """*text* with the ticket's address on its own line, when there is an address to give."""
    return f"{text}\n{url}" if url else text


async def _notify_reporter(ctx: Any, ticket: Mapping[str, Any] | None, ticket_id: int,
                           filing: str) -> None:
    """Tell a WEBSITE ticket's reporter their ticket has a new answer — no other ticket is mailed.

    *filing* is the door the ticket came through (the opening message's ``source``). A ticket filed in
    Discord is conversed with in its own channel: the reporter and the staff are both already there,
    so a direct message would be a second, duplicate ping. The site reporter is not in the channel,
    which is exactly why the message (and its link) goes out for them.
    """
    if str(filing or "") != SOURCE_WEB:
        return
    recipient = ticket.get("reporter_discord_id") if isinstance(ticket, Mapping) else None
    if gate.snowflake(recipient) is None:
        return
    await _notify(recipient, _notice(DM_NEW_ANSWER.format(int(ticket_id)),
                                     _ticket_url(ctx, ticket, ticket_id)))


async def _notify_responsible(ctx: Any, ticket: Mapping[str, Any] | None, ticket_id: int,
                              to_key: Any) -> None:
    """Tell the member a ticket was handed to that it is theirs — nothing for a non-Discord key."""
    recipient = _discord_recipient(to_key)
    if recipient is None:
        return
    await _notify(recipient, _notice(DM_HANDED_OVER.format(int(ticket_id)),
                                     _ticket_url(ctx, ticket, ticket_id)))


async def _post_reply_to_channel(ticket: Mapping[str, Any] | None, ticket_id: int,
                                 message_id: Any, *, author_name: str, author_kind: str,
                                 body: str, source: str, hidden: bool) -> None:
    """Post one message written OFF Discord into the ticket's channel — a no-op when there is none.

    The channel is where a ticket's conversation lives, so a reporter's reply written on the site and
    a staff answer written in the console are echoed there for the people watching it.

    Three skips, each a rule rather than an optimisation:

    * a HIDDEN staff note is staff-only on the website and the channel may hold the reporter;
    * a message MIRRORED FROM the channel is never echoed back into it (``source``);
    * a ticket without a channel — the shipped website-only install — posts nothing and warns about
      nothing, because there is nowhere to post.

    Best effort: the bridge is the running cog, an install without one answers ``None`` and skips,
    and a bridge that raises is ONE warning. The row the caller committed is already the truth.
    """
    if hidden or str(source or "") == SOURCE_DISCORD:
        return
    channel_id = gate.snowflake(ticket.get("discord_channel_id")
                                if isinstance(ticket, Mapping) else None)
    if channel_id is None:
        return
    poster = gate.bridge_method(gate.discord_bridge(), "post_reply")
    if poster is None:
        return
    try:
        await poster({"ticket_id": int(ticket_id), "message_id": message_id,
                      "channel_id": channel_id, "author_name": author_name,
                      "author_kind": author_kind, "body": body})
    except Exception:
        log.warning("tickets: the message of ticket %s could not be posted in its channel",
                    ticket_id, exc_info=True)


@action
async def post_ticket_reply(ctx: Any, ticket_id: int, body: str, hidden: bool = False,
                            uploads: Sequence[Any] | None = None) -> ActionResult:
    """Append a reply to a thread; ``hidden`` makes it a staff note a reporter never receives.

    Args:
        ticket_id: The ticket to append to.
        body: The message text.
        hidden: Keep the message out of every reporter's view.
        uploads: The files this message carries.

    A hidden note is staff-in-scope only; a plain reply is the reporter's or staff's. The author kind
    is decided HERE, not by the caller, so a staff reply is never labelled a reporter's — which is
    also what decides the ACCEPT: the first staff message in scope takes an open ticket to
    ``accepted``, and a reporter's own message never does.

    A reply's files are counted against the ticket's cap, not the call's: the eleventh file of a
    thread is refused whatever message it was meant to ride on.

    The ticket's row is LOCKED before its closed state is read, so a reply cannot land after a close
    has stamped and removed that ticket's files; a reply that waited for a close is refused.
    """
    refusal = _transport_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal})")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    text = str(body or "").strip()
    if not text:
        return await audit_action(ctx, ActionResult(success=False, message=BODY_REQUIRED),
                                  message=f"refused ({BODY_REQUIRED})")
    config = types.plugin_config()
    bounds = types.limits(config)
    if len(text) > bounds["body"]:
        message = BODY_TOO_LONG.format(bounds["body"])
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    try:
        plan = files.check(uploads, files.settings(config))
    except files.FileRefused as refused:
        return await audit_action(ctx, ActionResult(success=False, message=str(refused)),
                                  message=f"refused ({refused})")
    stored: list[Any] = []
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                ticket = await _ticket(cur, ticket_id)
                refusal = policy.authorize(ctx, ticket, staff=bool(hidden))
                if refusal:
                    return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                              message=f"refused ({refusal})")
                key = int(ticket["id"])
                # THE CLOSED STATE IS READ UNDER THE TICKET'S ROW LOCK, for EVERY reply — a text-only
                # one included. The close holds the same row (its `UPDATE … WHERE closed_at IS NULL`)
                # while it stamps the file rows, so whichever transaction takes the lock second sees
                # the other's commit: an unlocked read lets a reply commit after the close's wipe and
                # leave a file on a closed ticket, and the lock is what a reply pays for that rule.
                locked = await reads.lock_ticket(cur, key)
                if locked is None or locked.get("closed_at"):
                    message = ALREADY_CLOSED.format(key)
                    return await audit_action(ctx, ActionResult(success=False, message=message),
                                              message=f"refused ({message})")
                if plan:
                    # THE CAP IS DECIDED UNDER THE SAME LOCK: a plain count lets two concurrent
                    # replies both pass, and the lock is what makes the second one wait for the
                    # first to commit so its count already includes the first's rows.
                    held = await reads.attachment_count(cur, key)
                    cap = int(files.settings(config)["max_files"])
                    if held + len(plan) > cap:
                        message = files.TOO_MANY.format(cap)
                        return await audit_action(ctx, ActionResult(success=False, message=message),
                                                  message=f"refused ({message})")
                staff = policy.staff_in_scope(ctx, ticket)
                filing = await _filing_source(cur, key) if staff and not hidden else ""
                author_key = policy.identity_key(ctx) or str(getattr(ctx, "_audit_user", ""))
                author_name = str(getattr(ctx, "_audit_user", "") or "")
                source = _source_of(ctx)
                message_id = await writes.add_message(
                    cur, key, author_key=author_key, author_name=author_name,
                    author_kind=AUTHOR_STAFF if staff else AUTHOR_REPORTER,
                    body=text, hidden=bool(hidden),
                    source=source)
                if plan:
                    stored = await _attach(cur, key, message_id, plan, config=config,
                                           uploader_key=author_key, uploader_name=author_name)
    except files.FileRefused as refused:
        _discard_uncommitted(stored)
        return await audit_action(ctx, ActionResult(success=False, message=str(refused)),
                                  message=f"refused ({refused})")
    except Exception as ex:
        _discard_uncommitted(stored)
        log.exception("post_ticket_reply failed")
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=f"failed ({ex})")
    if staff and not hidden:
        # ONE direct message per STAFF ANSWER, after the commit: a hidden note is staff-only and a
        # reporter's own message is not an answer, so neither reaches the reporter's inbox. A ticket
        # filed in Discord is answered in its channel and is not mailed.
        await _notify_reporter(ctx, ticket, key, filing)
    # THE CHANNEL COPY, also after the commit: a message written on the site or in the console is
    # what the people watching the ticket's channel cannot see otherwise. The rollback rule and the
    # three skips (a hidden note, a Discord-sourced row, a ticket with no channel) are the helper's.
    await _post_reply_to_channel(ticket, key, message_id, author_name=author_name,
                                 author_kind=AUTHOR_STAFF if staff else AUTHOR_REPORTER,
                                 body=text, source=source, hidden=bool(hidden))
    message = (NOTE_ADDED if hidden else REPLIED).format(key)
    return await audit_action(
        ctx, ActionResult(success=True, message=message,
                          data={"ticket_id": key, "hidden": bool(hidden)}),
        message=f"replied to ticket #{key} hidden={bool(hidden)}")


@action
async def forward_ticket(ctx: Any, ticket_id: int, to_key: str, to_name: str) -> ActionResult:
    """Hand ONE ticket to another staff member in its queue.

    Args:
        ticket_id: The ticket to hand on.
        to_key: The identity ``ticket_staff`` listed the member under (``discord:<snowflake>``).
        to_name: That member's display name, snapshotted as the new responsible.

    The responsible member IS the accepted stamp (``accepted_by`` / ``accepted_at``), so a forward
    rewrites that one stamp rather than adding a second field beside it — one fact, one home.

    Authorised with :func:`plugins.tickets.policy.authorize` exactly like every other ticket write,
    so a reporter's own ticket earns the policy's sentence and not a forward.

    Two states are refused with sentences of their own: a CLOSED ticket (there is nothing left to
    hand on) and an ``open`` one (nobody has answered yet, so there is no responsible member to
    move — the first answerer would claim it, not a successor).

    The move is ONE conditional statement taken under the ticket's row lock, so two staff forwarding
    the same ticket at once serialise instead of both overwriting. The reporter is TOLD: a VISIBLE
    ``system`` message carries the new name into the thread, because the person who filed the ticket
    is entitled to know who holds it. The audit entry, like every other write's, names the ticket and
    the new responsible — and the name it moved away from, read from the row the lock holds.
    """
    refusal = _transport_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal})")
    target_key = str(to_key or "").strip()
    target_name = _clip(to_name, 200)
    if not target_key or not target_name:
        return await audit_action(ctx, ActionResult(success=False, message=NO_FORWARD_TARGET),
                                  message=f"refused ({NO_FORWARD_TARGET})")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    previous = ""
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                ticket = await _ticket(cur, ticket_id)
                if ticket is None:
                    return await audit_action(
                        ctx, ActionResult(success=False, message=policy.TICKET_NOT_FOUND),
                        message=f"refused ({policy.TICKET_NOT_FOUND})")
                refusal = policy.authorize(ctx, ticket, staff=True)
                if refusal:
                    return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                              message=f"refused ({refusal})")
                key = int(ticket["id"])
                # THE ROW LOCK SERIALISES THE MOVE: the state this decision is taken on is read
                # under it, so it is the committed one and never a value from before the wait.
                locked = await reads.lock_ticket(cur, key)
                if locked is None:
                    return await audit_action(
                        ctx, ActionResult(success=False, message=policy.TICKET_NOT_FOUND),
                        message=f"refused ({policy.TICKET_NOT_FOUND})")
                if locked.get("closed_at"):
                    message = ALREADY_CLOSED.format(key)
                    return await audit_action(ctx, ActionResult(success=False, message=message),
                                              message=f"refused ({message})")
                if str(locked.get("status") or "") == STATUS_OPEN:
                    message = NO_RESPONSIBLE.format(key)
                    return await audit_action(ctx, ActionResult(success=False, message=message),
                                              message=f"refused ({message})")
                # THE PREDECESSOR IS THE LOCKED ROW'S NAME, never the fetch above: that one ran
                # before the wait, so a racing forward may already have moved ``accepted_by`` and
                # this move would be credited with displacing a holder it never touched. Read on
                # the same cursor INSIDE the lock, the row cannot change before the UPDATE.
                held = await reads.ticket(cur, key) or {}
                previous = str(held.get("accepted_by") or "")
                moved = await writes.forward_ticket(cur, key, to_name=target_name)
                if moved is None:
                    message = ALREADY_CLOSED.format(key)
                    return await audit_action(ctx, ActionResult(success=False, message=message),
                                              message=f"refused ({message})")
                await writes.add_message(
                    cur, key, author_key=AUTHOR_SYSTEM, author_name="",
                    author_kind=AUTHOR_SYSTEM, body=RESPONSIBILITY_MOVED.format(target_name),
                    hidden=False, source=_source_of(ctx))
    except Exception as ex:
        log.exception("forward_ticket failed")
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=f"failed ({ex})")
    await _notify_responsible(ctx, ticket, key, target_key)
    return await audit_action(
        ctx, ActionResult(success=True, message=FORWARDED.format(key, target_name),
                          data={"ticket_id": key, "accepted_by": target_name,
                                "accepted_from": previous, "to_key": target_key}),
        message=f"forwarded ticket #{key}: responsible moved from {previous or '-'} to "
                f"{target_name} ({target_key})")


@action
async def close_ticket(ctx: Any, ticket_id: int, resolution: str = "",
                       resolution_hidden: bool = False) -> ActionResult:
    """Close ONE ticket, freeze its transcript, and answer the frozen record's id.

    Args:
        ticket_id: The ticket to close.
        resolution: Optional closing words, shown in the transcript.
        resolution_hidden: Keep the closing words away from the REPORTER; staff still read them.

    Staff-in-scope only. The close is a CONDITIONAL update, so a second closer is a typed refusal
    and never a second snapshot. The Discord channel is cleaned up afterwards and only afterwards: a
    deletion that fails leaves the row (and its channel id) intact, and the record is already frozen.

    The ticket's FILES are wiped: their rows are stamped and their bytes removed after the close has
    committed, so a file that is already gone is one DEBUG line and never a failed close.

    ``resolution`` is free text that lands in the row AND in the frozen record, so it carries the
    same bound a message body does (``limits.body``) and is refused BEFORE a connection is opened —
    an over-long reason writes nothing at all.

    ``resolution_hidden`` is stamped by the SAME statement as ``closed_at`` (never a second write
    that could land without it), and a close that names nothing leaves the flag FALSE: the closing
    words reach the reporter unless this call says otherwise.
    """
    refusal = _transport_refusal(ctx)
    if refusal:
        return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                  message=f"refused ({refusal})")
    closing = str(resolution or "").strip()
    bounds = types.limits(types.plugin_config())
    if len(closing) > bounds["body"]:
        text = RESOLUTION_TOO_LONG.format(bounds["body"])
        return await audit_action(ctx, ActionResult(success=False, message=text),
                                  message=f"refused ({text})")
    pool = _pool(ctx)
    if pool is None:
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                ticket = await _ticket(cur, ticket_id)
                refusal = policy.authorize(ctx, ticket, staff=True)
                if refusal:
                    return await audit_action(ctx, ActionResult(success=False, message=refusal),
                                              message=f"refused ({refusal})")
                key = int(ticket["id"])
            wiped = await writes.close_ticket(
                conn, key, closed_by=str(getattr(ctx, "_audit_user", "") or ""),
                resolution=closing, resolution_hidden=bool(resolution_hidden))
    except Exception as ex:
        log.exception("close_ticket failed")
        return await audit_action(ctx, ActionResult(success=False, message=DB_UNAVAILABLE),
                                  message=f"failed ({ex})")
    if wiped is None:
        message = ALREADY_CLOSED.format(key)
        return await audit_action(ctx, ActionResult(success=False, message=message),
                                  message=f"refused ({message})")
    files.discard_all(files.root(types.plugin_config()), key, wiped)
    await _close_channel(key)
    return await audit_action(
        ctx, ActionResult(success=True, message=CLOSED.format(key),
                          data={"ticket_id": key,
                                "resolution_hidden": bool(resolution_hidden)}),
        message=f"closed ticket #{key} resolution_hidden={bool(resolution_hidden)}")


async def _close_channel(ticket_id: int) -> None:
    """Ask the Discord half to delete the ticket's channel — a no-op when the half is off."""
    closer = gate.bridge_method(gate.discord_bridge(), "close_channel")
    if closer is None:
        return
    try:
        await closer(ticket_id)
    except Exception:
        log.warning("tickets: the Discord channel of ticket %s could not be removed", ticket_id,
                    exc_info=True)


def _sweep_context(node: Any, bus: Any) -> ActionContext:
    """The context a sweep acts and audits under: the desk itself, under :data:`AUTO_CLOSE_KEY`.

    A hand-built context carries no human transport and no identity, which is the truth about a
    sweep, and its audit ACTOR is the same transparent constant the close stamps on ``closed_by``.
    The trail therefore cannot read as if a member had pressed Close.
    """
    ctx = ActionContext(node=node, bus=bus)
    ctx._audit_user = AUTO_CLOSE_KEY
    return ctx


async def _quiet_candidates(pool: Any, *, days: int, max_days: int | None = None) -> list[dict]:
    """One bounded read of the quiet tickets, on a short connection of its own."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            return await reads.quiet_tickets(cur, days=days, limit=SWEEP_BATCH, max_days=max_days)


async def _warn_quiet(pool: Any, *, settings: Mapping[str, Any]) -> list[int]:
    """Write the ONE warning a ticket due to close earns, and answer the ids it was written for.

    The batch is the tickets that are DUE a warning but not yet due a close (``max_days``), so a
    backlog never gets a warning and its close in the same run. Each ticket then takes its own row
    lock and asks the thread whether the CURRENT silence already carries a warning
    (:func:`reads.warned_since_last_answer`) — an answer that arrived after the last warning clears
    it, so the next silence warns again. Both the lock and the check are what hold "at most once"
    when two processes sweep at the same moment.
    """
    after = int(settings["after_days"])
    warn = int(settings["warn_days"])
    if warn <= 0:
        return []
    candidates = await _quiet_candidates(pool, days=after - warn, max_days=after)
    warned: list[int] = []
    for row in candidates:
        ticket_id = int(row["id"])
        try:
            async with pool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    locked = await reads.lock_ticket(cur, ticket_id)
                    if locked is None or locked.get("closed_at"):
                        continue
                    if await reads.warned_since_last_answer(cur, ticket_id, key=AUTO_CLOSE_KEY):
                        continue
                    await writes.add_message(
                        cur, ticket_id, author_key=AUTO_CLOSE_KEY, author_name="",
                        author_kind=AUTHOR_SYSTEM, body=AUTO_CLOSE_WARNING.format(warn),
                        source=SOURCE_CONSOLE)
        except Exception:
            log.warning("tickets: ticket #%s could not be warned that it closes itself", ticket_id,
                        exc_info=True)
            continue
        log.info("tickets: ticket #%s was warned that it closes itself in %d day(s)", ticket_id,
                 warn)
        warned.append(ticket_id)
    return warned


async def _close_quiet(pool: Any, *, settings: Mapping[str, Any],
                       config: Mapping[str, Any], ctx: Any) -> list[int]:
    """Close the tickets past their silence, through the ordinary close, and answer their ids.

    The candidate read is bounded by :data:`SWEEP_BATCH`, and every ticket is re-checked under its
    own row lock with the SAME quiet rule: an answer that landed between the read and the lock
    postpones the close instead of being closed over. The close is ``writes.close_ticket`` — the
    one path a staff member's Close takes, so the row lock, the conditional update, the frozen
    transcript and the wiped files are all the same code.

    No direct message goes out: the reporter has the warning in the thread, and a mail for silence
    would be noise. The channel, where the ticket has one, is removed by the ordinary close's own
    bridge (:func:`_close_channel`).
    """
    days = int(settings["after_days"])
    candidates = await _quiet_candidates(pool, days=days)
    root = files.root(config)
    closed: list[int] = []
    for row in candidates:
        ticket_id = int(row["id"])
        try:
            async with pool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    locked = await reads.lock_ticket(cur, ticket_id)
                    if locked is None or locked.get("closed_at"):
                        continue
                    due = await reads.quiet_tickets(cur, days=days, limit=1, ticket_id=ticket_id)
                    if not due:
                        continue
                    wiped = await writes.close_ticket(
                        conn, ticket_id, closed_by=AUTO_CLOSE_KEY,
                        resolution=AUTO_CLOSED_RESOLUTION.format(days))
        except Exception:
            log.warning("tickets: ticket #%s could not be closed for silence", ticket_id,
                        exc_info=True)
            continue
        if wiped is None:
            continue
        files.discard_all(root, ticket_id, wiped)
        await _close_channel(ticket_id)
        await audit_action(
            ctx, ActionResult(success=True, message=""),
            message=f"auto-closed ticket #{ticket_id} after {days} days without an answer")
        log.info("tickets: ticket #%s was closed after %d days without an answer", ticket_id, days)
        closed.append(ticket_id)
    return closed


def _purge_files(root: Path, ticket_id: int, names: Iterable[Mapping[str, Any]]) -> list[str]:
    """Unlink the stored files of a purged ticket and answer the names that were missing.

    The rows are committed away before this runs, so what a missing byte means is read off the row
    it came from: a WIPED row lost its bytes at the close (nothing to do, one DEBUG line), while an
    unwiped one is a file that vanished under the desk — ONE warning naming the ticket, and the
    sweep goes on. An unlink that fails for any other reason is a warning of its own, never a failed
    sweep.
    """
    missing: list[str] = []
    for entry in names:
        stored_name = entry.get("stored_name")
        path = files.absolute(root, ticket_id, stored_name)
        try:
            Path(path).unlink()
        except FileNotFoundError:
            if entry.get("wiped"):
                log.debug("tickets: purged ticket #%s held the name %s of a file the close already "
                          "removed", ticket_id, stored_name)
                continue
            missing.append(str(stored_name))
            log.warning("tickets: ticket #%s was purged but its file %s was already gone",
                        ticket_id, stored_name)
        except OSError:
            log.warning("tickets: the file %s of purged ticket #%s could not be removed",
                        stored_name, ticket_id, exc_info=True)
    return missing


async def _purge_expired(pool: Any, *, days: int,
                         config: Mapping[str, Any], ctx: Any) -> list[int]:
    """Delete the closed tickets past ``retention_days`` and answer their ids.

    Each ticket is purged in its own transaction (:func:`writes.purge_ticket`), so a row a
    concurrent transaction holds, or a file that will not unlink, is ONE warning naming the ticket
    and never the end of the sweep. The file bytes go after the delete has committed, and the audit
    entry is what outlives the ticket: it is the record that this id existed and was purged.
    """
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            candidates = await reads.retention_tickets(cur, days=days, limit=SWEEP_BATCH)
    root = files.root(config)
    purged: list[int] = []
    for row in candidates:
        ticket_id = int(row["id"])
        try:
            async with pool.connection() as conn:
                names = await writes.purge_ticket(conn, ticket_id)
        except Exception:
            log.warning("tickets: ticket #%s could not be purged after %d days closed", ticket_id,
                        days, exc_info=True)
            continue
        if names is None:
            continue
        closed_at = str(row.get("closed_at") or "")
        _purge_files(root, ticket_id, names)
        await audit_action(
            ctx, ActionResult(success=True, message=""),
            message=f"purged ticket #{ticket_id} (closed {closed_at}, kept {days} days) - its "
                    f"thread, its files and its views are gone")
        log.info("tickets: ticket #%s was purged after %d days closed", ticket_id, days)
        purged.append(ticket_id)
    return purged


async def run_sweep(pool: Any, *, config: Mapping[str, Any] | None = None,
                    node: Any = None, bus: Any = None) -> dict[str, list[int]]:
    """One pass of the desk's own housekeeping, and the ids it touched.

    Two rules, both off by default and both free when off:

    * ``auto_close.enabled`` — a ticket whose last answer is ``after_days`` old closes itself, and
      ``warn_days`` before that the thread carries ONE warning;
    * ``retention_days`` — a ticket closed longer ago than that is deleted with its thread, its
      files and its views.

    The config is read FIRST and a pass with neither rule switched on returns before a connection is
    opened: a disabled sweep runs no query at all, which is what keeps a default install from paying
    for a feature it never asked to have.

    Every ticket is handled in its own transaction and its own ``try``: a locked row or a file that
    will not unlink is one WARNING naming the ticket, and the pass carries on. The answer is
    ``{"warned": [ids], "closed": [ids], "purged": [ids]}``.
    """
    resolved = config if config is not None else types.plugin_config()
    settings = const.auto_close_settings(resolved)
    keep = const.retention_days(resolved)
    done: dict[str, list[int]] = {"warned": [], "closed": [], "purged": []}
    if not settings["enabled"] and keep <= 0:
        return done
    ctx = _sweep_context(node, bus)
    if settings["enabled"]:
        done["warned"] = await _warn_quiet(pool, settings=settings)
        done["closed"] = await _close_quiet(pool, settings=settings, config=resolved, ctx=ctx)
    if keep > 0:
        done["purged"] = await _purge_expired(pool, days=keep, config=resolved, ctx=ctx)
    return done


@action(kind="read")
async def list_tickets(ctx: Any, status: str = STATUS_OPEN, mine: bool = False,
                       limit: int = DEFAULT_PAGE, statuses: Sequence[str] | None = None,
                       query: str | None = None, counts: bool = False) -> ActionResult:
    """List tickets of one status or of several — the caller's own, or the staff queue in scope.

    Args:
        status: 'open', 'accepted' or 'closed'.
        mine: Only the caller's own tickets.
        limit: How many rows at most.
        statuses: Several statuses at once ('open' and 'accepted' on one page); REPLACES ``status``.
        query: One search term, matched case-insensitively against what the page SHOWS of a ticket:
            the REPORTER's name, key, UCID and Discord id (as its decimal text), the subject, the
            name of the roster player linked by the reporter's UCID, and any message body of the
            thread. The term's own ``%`` and ``_`` are literal characters, not wildcards. A HIDDEN
            note is searched only for a caller who may read one (staff, or their own ``mine`` read
            as staff) — a reporter's search never matches words only a staff note holds.
        counts: Answer how many tickets of EACH status the caller's scope holds beside the rows.

    ``mine`` needs an IDENTITY: a caller that states none (a REST or MCP call with no actor) earns
    the signed-in refusal, never a successful empty list — "nothing of yours" and "nobody" are
    different answers. An unknown status in ``statuses`` is refused by name, like an unknown
    ``status``, so a typo cannot silently answer an empty page.

    The answer carries ``statuses`` back beside the rows (and ``status`` as ``None`` when the
    several-state read was used), so a page can render its own selection without re-deriving it.

    ``counts=True`` adds ``data["counts"]`` — ``{"open", "accepted", "closed", "all"}``, every key
    always present and 0 when nothing is there. The figures come from the COUNT statement beside the
    rows (``reads.list_tickets(counts=True)``), never from the page window, so a desk past ``limit``
    rows still states its true size. A caller that does not ask for it gets the payload it always
    got.
    """
    wanted_plural: list[str] | None = None
    if statuses is not None:
        raw = [statuses] if isinstance(statuses, str) else (
            list(statuses) if isinstance(statuses, Iterable) else [statuses])
        wanted_plural = [str(value or "").strip().lower() for value in raw]
        for candidate in wanted_plural:
            if candidate not in STATUSES:
                return ActionResult(success=False,
                                    message=UNKNOWN_STATUS.format(_clip(candidate, 20)))
        wanted = ""
    else:
        wanted = str(status or STATUS_OPEN).strip().lower()
        if wanted not in STATUSES:
            return ActionResult(success=False, message=UNKNOWN_STATUS.format(_clip(wanted, 20)))
    found = str(query or "").strip() or None
    how_many = DEFAULT_PAGE if isinstance(limit, bool) or not isinstance(limit, int) else limit
    how_many = max(1, min(int(how_many), MAX_PAGE))
    mine_key = policy.identity_key(ctx) if mine else ""
    if mine and not mine_key:
        return ActionResult(success=False, message=SIGNED_IN_ONLY)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    rows: list[dict] = []
    totals: dict[str, int] = {}
    # a hidden note is staff-only, so only a caller who may READ one may FIND a ticket by it
    sees_hidden = policy.is_staff(ctx)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                if mine:
                    answer = await reads.list_tickets(
                        cur, status=None if wanted_plural is not None else wanted,
                        statuses=wanted_plural, reporter_key=mine_key, query=found,
                        tokens=None, limit=how_many, counts=counts,
                        include_hidden=sees_hidden)
                elif sees_hidden:
                    tokens = await _scope_for_inbox(ctx, cur)
                    allowed = None if tokens is None else policy.visible_tokens(
                        policy.scope_of(ctx), tokens)
                    answer = await reads.list_tickets(
                        cur, status=None if wanted_plural is not None else wanted,
                        statuses=wanted_plural, query=found, tokens=allowed, limit=how_many,
                        counts=counts, include_hidden=sees_hidden)
                else:
                    return ActionResult(success=False, message=STAFF_ONLY)
                rows, totals = answer if counts else (answer, {})
    except Exception as ex:
        log.exception("list_tickets failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    data: dict[str, Any] = {"tickets": rows,
                            "status": None if wanted_plural is not None else wanted,
                            "statuses": wanted_plural, "query": found, "mine": bool(mine)}
    if counts:
        # the four figures the inbox draws, EVERY key present: a status nobody filed reads 0
        data["counts"] = {name: int(totals.get(name, 0)) for name in STATUSES}
        data["counts"]["all"] = sum(data["counts"][name] for name in STATUSES)
    return ActionResult(success=True, message="", data=data)


@action(kind="read")
async def ticket_staff(ctx: Any, ticket_id: int) -> ActionResult:
    """The staff members this ticket could be handed to — its queue's own role, as bot members.

    Args:
        ticket_id: The ticket to list candidates for.

    Staff-in-scope only: the picker is part of the staff view, so a reporter's own ticket earns the
    policy's sentence. A ticket that is already settled (closed) is refused like every other read
    of a finished record — there is nobody left to hand it to. An ``open`` ticket is refused in the
    same words :func:`forward_ticket` answers it: nobody holds it yet, so there is no successor to
    offer and a roster would be a pick the write could not land.

    The answer is ``data["staff"]``, a list of ``{"key", "name"}``: ``key`` is what
    :func:`forward_ticket` takes back and ``name`` is what a page prints. The members are read off
    the BOT's own object model (its configured roles, resolved through ``bot.get_role``) and the
    guild's member list is requested when it has not been asked for within the last minute
    (:func:`_staff_candidates`), so a live guild answers its real admins rather than the bot alone.
    The headless bot answers the same shape out of ``config/services/bot.yaml``, with no call to make.

    An EMPTY list is a successful answer and never an error: no bot, no role configured for the
    queue, or a role nobody holds all render "no candidates" from the same success.
    """
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                ticket = await _ticket(cur, ticket_id)
                if ticket is None:
                    return ActionResult(success=False, message=policy.TICKET_NOT_FOUND)
                refusal = policy.authorize(ctx, ticket, staff=True)
                if refusal:
                    return ActionResult(success=False, message=refusal)
                if ticket.get("closed_at"):
                    return ActionResult(success=False,
                                        message=ALREADY_CLOSED.format(int(ticket["id"])))
                # NO SUCCESSOR WITHOUT A HOLDER: a forward of this ticket is refused in these same
                # words, so a roster here would be a pick the write cannot land.
                if str(ticket.get("status") or "") == STATUS_OPEN:
                    return ActionResult(success=False,
                                        message=NO_RESPONSIBLE.format(int(ticket["id"])))
    except Exception as ex:
        log.exception("ticket_staff failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    return ActionResult(success=True, message="", data={"staff": await _staff_candidates(ctx, ticket)})


@action(kind="read")
async def get_ticket(ctx: Any, ticket_id: int) -> ActionResult:
    """One ticket with its thread — hidden staff notes are dropped for a reporter.

    Args:
        ticket_id: The ticket to read.

    Reading a ticket is also what marks it seen for the caller: the badge ``ticket_unread`` computes
    is "a message newer than THIS viewer's last look". That is the viewer's own marker, never the
    ticket ("a read changes nothing it is asked about"), and a marker that cannot be written is a
    WARNING and not a failed read — the thread is what the caller asked for.
    """
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                ticket = await _ticket(cur, ticket_id)
                refusal = policy.authorize(ctx, ticket)
                if refusal:
                    return ActionResult(success=False, message=refusal)
                staff = policy.staff_in_scope(ctx, ticket)
                key = int(ticket["id"])
                rows = await reads.messages(cur, key)
                held = await reads.attachments(cur, key)
                try:
                    await writes.mark_seen(cur, key, policy.identity_key(ctx)
                                          or str(getattr(ctx, "_audit_user", "") or ""))
                except Exception:
                    log.warning("tickets: ticket %s could not be marked as seen", key,
                                exc_info=True)
    except Exception as ex:
        log.exception("get_ticket failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    record = transcript.audience(transcript.announce(ticket, rows, held), staff=staff)
    return ActionResult(success=True, message="", data={"ticket": record["ticket"],
                                                       "messages": record["messages"],
                                                       "mine": policy.is_reporter(ctx, ticket)})


@action(kind="read")
async def ticket_transcript(ctx: Any, ticket_id: int) -> ActionResult:
    """The FROZEN transcript of a closed ticket, or the live thread while it is open.

    Args:
        ticket_id: The ticket to render.

    Both surfaces render from this one function, and it filters through ``transcript.audience``, so a
    reporter never receives a hidden staff note — closed or open.
    """
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                ticket = await _ticket(cur, ticket_id)
                refusal = policy.authorize(ctx, ticket)
                if refusal:
                    return ActionResult(success=False, message=refusal)
                staff = policy.staff_in_scope(ctx, ticket)
                key = int(ticket["id"])
                record = await reads.transcript_of(cur, key)
                if record is None:
                    record = await transcript.live(cur, key)
    except Exception as ex:
        log.exception("ticket_transcript failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    rendered = transcript.audience(record, staff=staff)
    return ActionResult(success=True, message="",
                        data={"ticket": rendered["ticket"], "messages": rendered["messages"],
                              "frozen": bool(ticket.get("closed_at"))})


@action(kind="read")
async def ticket_unread(ctx: Any) -> ActionResult:
    """Unclosed tickets holding a message newer than this viewer's last look — the staff badge."""
    if not policy.is_staff(ctx):
        return ActionResult(success=False, message=STAFF_ONLY)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    viewer = policy.identity_key(ctx) or str(getattr(ctx, "_audit_user", "") or "")
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                tokens = await _scope_for_inbox(ctx, cur)
                allowed = None if tokens is None else policy.visible_tokens(
                    policy.scope_of(ctx), tokens)
                rows = await reads.unread(cur, viewer_key=viewer, tokens=allowed)
    except Exception as ex:
        log.exception("ticket_unread failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    return ActionResult(success=True, message="", data={"tickets": rows, "viewer": viewer})


@action(kind="read")
async def ticket_unread_mine(ctx: Any) -> ActionResult:
    """How many of the CALLER'S OWN tickets hold an answer newer than their last look.

    The site's Support badge reads this: ``data["count"]`` — one number, because a badge prints one.

    The rows are the caller's own (``reporter_key`` is the caller's identity and nothing else), so
    one reporter's tickets can never show in another's figure. The marker is the STAFF badge's own
    (``tk_ticket_views.seen_at`` under this viewer's key), so opening a ticket on ANY surface clears
    both — this read introduces no second notion of "seen".

    A caller that states no identity earns the signed-in refusal rather than a zero: "nothing of
    yours" and "nobody" are different answers, exactly as ``list_tickets(mine=True)`` has it.
    """
    reporter_key = policy.identity_key(ctx)
    if not reporter_key:
        return ActionResult(success=False, message=SIGNED_IN_ONLY)
    pool = _pool(ctx)
    if pool is None:
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    viewer = reporter_key
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                count = await reads.unread_mine(cur, viewer_key=viewer, reporter_key=reporter_key)
    except Exception as ex:
        log.exception("ticket_unread_mine failed")
        return ActionResult(success=False, message=DB_UNAVAILABLE)
    return ActionResult(success=True, message="", data={"count": int(count)})


@action(kind="read")
async def ticket_types(ctx: Any) -> ActionResult:
    """The types THIS caller may file — the picker's options, with each type's help text.

    A type that declares ``banned_only`` is offered only where a ban appeal makes sense: a reporter
    whose linked player holds an active ban. An unlinked reporter, the console (which files on
    somebody's behalf) and every caller the desk cannot resolve keep the whole list — see
    :func:`_caller_banned`, whose ``None`` is the fail-open answer.

    The list is public by nature, so no authorisation applies. An unusable configuration answers an
    EMPTY list with a WARNING (``types.resolve`` logs why) — the fail-closed answer for a render,
    never an exception a page would turn into a 500. The answer can therefore be empty for a second
    reason too: a linked, unbanned player on an installation whose only type is the appeal, which is
    why ``withheld`` names the types this caller was NOT offered and ``labels`` stays COMPLETE.

    Three keys, and only ``types`` is filtered:

    * ``types`` — the picker's contract on every surface: what THIS caller may file;
    * ``labels`` — ``{id: label}`` over the WHOLE configured list, because a ticket filed before its
      type was withheld still has to render by name in the reporter's own list and thread;
    * ``withheld`` — the entries ``types`` dropped, so a page can tell "nothing is configured" from
      "nothing here is for you".
    """
    offered = types.resolve(types.plugin_config())
    withheld: list[types.TicketType] = []
    if any(entry.banned_only for entry in offered) and await _caller_banned(ctx) is False:
        withheld = [entry for entry in offered if entry.banned_only]
        offered = types.without_banned_only(offered)
    return ActionResult(success=True, message="", data={
        "types": [entry.to_dict() for entry in offered],
        "labels": {entry.id: entry.label for entry in [*offered, *withheld]},
        "withheld": [entry.to_dict() for entry in withheld],
    })
