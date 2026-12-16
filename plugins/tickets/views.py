"""The ticket desk's Discord surface: the panel, the modals, the buttons and the ticket channel.

Everything that DECIDES lives in ``actions.py`` — this module only draws, and every WRITE reaches the
desk through ``call_action`` with a context built by :func:`context`. The one exception is the channel
MIRROR, which records a chat message with its own Discord id (``writes.add_message``); the reply action
carries no message id, so the mirror is what makes a channel message land in the thread exactly once.

Three shapes are load-bearing:

* the panel is EDIT-OR-POSTED from ``tk_panels``, so a config change repaints the posted message and a
  second panel can never stack;
* a panel whose type list is longer than one select's 25 options is drawn as PAGES of
  :data:`core.utils.discord.SELECT_LIMIT`, with the house ◀ / page n/m / ▶ row — a page is re-drawn by
  editing the message, and the page number travels in the component's custom id so no state is kept
  between presses (two members paging at once therefore cannot see each other's page);
* a button is a :class:`discord.ui.DynamicItem` with its own template, one class per pattern, so a
  button posted last week answers after a restart and no class answers another class's button.
"""
from __future__ import annotations

import inspect
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

import discord
from discord import ButtonStyle, SelectOption

from core import get_translation
from core.actions import TRANSPORT_DISCORD, ActionContext, call_action, read_action
from core.utils.discord import SELECT_LIMIT, select_pages
from psycopg.rows import dict_row

from . import gate, policy, reads, types
from .actions import BANNED_ONLY
from .compose import NAME_MAX, WHEN_MAX, body_cap_for, compose_body
from .const import AUTHOR_STAFF, BACKEND_DISCORD
from .types import TicketType

log = logging.getLogger(__name__)
_ = get_translation(__name__.split('.')[1])

#: What every command and control answers while ``discord.enabled`` is not true — ONE sentence.
DISCORD_DISABLED = _("The Discord ticket desk is disabled in this configuration.")
NO_PANEL_CHANNEL = _("No ticket panel channel is configured (`discord.panel_channel`).")
NO_TYPES = _("No ticket type is configured, so a ticket cannot be filed.")
PANEL_UPDATED = _("The ticket panel is up to date.")
OPENED = _("Your ticket #{} has been opened.")
CLOSED = _("Ticket #{} has been closed.")
FAILED = _("The ticket desk could not do that: {}")
NO_PUBLIC_ORIGIN = _("A ticket cannot be linked: the web service names no public address. Edit "
                     "config/services/webservice.yaml > auth.public_base_url.")
NO_TICKET_SITE = _("A ticket cannot be linked: no enabled site serves the ticket desk. Tick "
                   "'tickets' in a site's menu on the site settings page.")
DM_TICKET_FILED = _("Your ticket #{} has been filed. Follow it here:")

#: What the admin-channel ping draws. A role mention INSIDE an embed does not ping, so the mention is
#: the message's content and the embed carries the facts beside it.
STAFF_TITLE = _("Ticket #{} — {}")
OPENED_BY_FIELD = _("Opened by")
PLAYER_FIELD = _("Player")
SERVER_FIELD = _("Server")
OPENED_FIELD = _("Opened")
OPEN_IN_CONSOLE = _("Open in console")

#: One embed field's own limit; a value past it is truncated rather than refused by Discord.
STAFF_FIELD_MAX = 1024


#: The three shapes the Discord half can take, decided ONCE per process.
#:
#: ``channel``: the bot holds ``message_content``, so a ticket's channel is its conversation.
#: ``link``: it does not, so nothing is hosted in the guild — the panel still files the ticket, the
#: reporter is mailed the link and the bot's admin channel is pinged with it.
#: ``off``: no link can be built, so the panel is not offered at all: a panel that files tickets
#: nobody can open is worse than no panel.
MODE_CHANNEL = "channel"
MODE_LINK = "link"
MODE_OFF = "off"

PANEL_TITLE = _("Support tickets")
PANEL_HINT = _("Pick what your ticket is about and answer the short form. Only you and the staff can "
               "read it.")
SELECT_HINT = _("What is this about?")

MODAL_TITLE = _("Open a ticket")
SUBJECT_LABEL = _("Subject")
SUBJECT_PLACEHOLDER = _("One line saying what this is about")
BODY_LABEL = _("What happened?")
BODY_PLACEHOLDER = _("What you saw, what you expected, and what you already tried")
NAME_LABEL = _("Your in-game name")
NAME_PLACEHOLDER = _("The name you fly under")
WHEN_LABEL = _("When did it happen?")
WHEN_PLACEHOLDER = _("For example: yesterday around 20:40")
SERVER_LABEL = _("Which server?")
SERVER_PLACEHOLDER = _("Pick the server this is about")

#: The opening message is composed by ``plugins.tickets.compose``: the site door composes through the
#: same module, so its wording and order are stated there ONCE.
TYPE_FIELD = _("Type")
REPORTER_FIELD = _("Reporter")
CLOSED_TITLE = _("Ticket #{} closed")
CLOSED_HINT = _("The transcript has been kept.")

CLOSE_BUTTON = _("Close the ticket")

#: One template PER BUTTON CLASS — discord.py picks the class that answers a press by matching these
#: in order, so two classes sharing a pattern would make the first answer both buttons.
PANEL_TEMPLATE = r"ticket:panel:(?P<page>\d+)$"
PAGE_TEMPLATE = r"ticket:page:(?P<page>\d+)$"
CLOSE_TEMPLATE = r"ticket:close:(?P<ticket>\d+)$"

#: What a member with access may do in a ticket channel: read it, talk in it, and use the buttons.
MEMBER_ALLOWED = discord.PermissionOverwrite(
    view_channel=True, send_messages=True, read_message_history=True, embed_links=True,
    attach_files=True, use_application_commands=True)


# --------------------------------------------------------------------------- the caller's context

def member_scope(member: Any) -> Any | None:
    """The ``managed_by`` scope of one guild member, or ``None`` — which denies everything.

    Resolved through the ONE rule the console uses (:func:`services.webservice.scope.scope_from_roles`
    over :func:`core.utils.discord.member_scope_tokens`), so a ticket filed on Discord is scoped
    exactly like the same member's console session. An import that fails answers ``None``: a scope that
    cannot be resolved must deny, never widen.
    """
    try:
        from core.utils.discord import member_scope_tokens
        from services.webservice.scope import scope_from_roles
    except Exception:
        log.exception("the scope rule could not be imported - the Discord caller is unscoped")
        return None
    names = [str(getattr(role, "name", "") or "") for role in getattr(member, "roles", None) or ()]
    return scope_from_roles(names, member_scope_tokens(member))


def context(interaction: Any) -> ActionContext:
    """The action context of ONE Discord interaction, with the caller's identity stamped on it.

    ``ActionContext.from_interaction`` carries the display name and the role names but neither the
    backend nor the subject, and ``policy.identity_key`` is built from those two — so without this
    stamp a ticket filed from Discord would have no reporter at all. The values are the ones
    ``from_web`` writes: the backend's name, the member's id as its subject, and the scope resolved
    from the member's roles.
    """
    return stamp(ActionContext.from_interaction(interaction), getattr(interaction, "user", None))


def member_context(user: Any, *, node: Any = None, bus: Any = None, pool: Any = None) -> ActionContext:
    """The context of a guild member with no interaction behind them — the channel mirror's caller.

    A message carries an author and a guild, not an interaction, so the context is built by hand and
    stamped exactly like :func:`context` stamps an interaction's.
    """
    ctx = ActionContext(node=node, bus=bus)
    ctx._transport = TRANSPORT_DISCORD
    ctx._db_pool = pool
    return stamp(ctx, user)


def stamp(ctx: ActionContext, user: Any) -> ActionContext:
    """Write one member's identity and scope onto *ctx* — the ONE place a Discord caller is named."""
    if user is None:
        return ctx
    snowflake = getattr(user, "id", None)
    ctx._audit_user = str(getattr(user, "display_name", "") or getattr(user, "name", "") or "")
    ctx._audit_backend = BACKEND_DISCORD if snowflake is not None else ""
    ctx._audit_subject = str(snowflake) if snowflake is not None else ""
    ctx._roles = frozenset(str(getattr(role, "name", "") or "")
                           for role in getattr(user, "roles", None) or ())
    ctx._scope = member_scope(user)
    return ctx


def offered_types(cog: Any | None) -> list[TicketType]:
    """The configured type list of *cog* — the SAME reader the console page and the site use.

    This is the CONFIGURED list, not the caller's: it is what a shared panel's face is drawn from and
    what a redraw of that face shows. Whether one member may file a type is
    :func:`offered_types_for`'s question.
    """
    return types.resolve(gate.plugin_config(cog))


async def offered_types_for(interaction: Any) -> list[TicketType]:
    """The types the PRESSING member may file — the ``ticket_types`` answer for their own context.

    The panel is a PLAYER-facing surface, so it draws the same filtered answer every other picker
    draws: a type the desk withholds from this member (the ban appeal, for a linked and unbanned
    reporter) is not offered to them, and a press that nevertheless names it is refused here instead
    of opening a modal whose submit would be refused. An answer the seam cannot give falls back to
    the configured list, which is the fail-OPEN side: an unreadable desk must not lose the appeal.
    """
    answer = await read_action("ticket_types", context(interaction))
    if not getattr(answer, "success", False):
        return offered_types(_cog_of(interaction))
    entries = (getattr(answer, "data", None) or {}).get("types")
    if not isinstance(entries, list):
        return offered_types(_cog_of(interaction))
    return types.from_dicts(entries)


def _cog_of(interaction: Any) -> Any | None:
    """The running cog behind an interaction's client, or ``None``."""
    client = getattr(interaction, "client", None)
    getter = getattr(client, "get_cog", None)
    return getter("Tickets") if callable(getter) else None


def _node_of(interaction: Any) -> Any | None:
    """The config-bearing node behind an interaction: the cog's own, then the client's."""
    node = getattr(_cog_of(interaction), "node", None)
    return node if node is not None else getattr(getattr(interaction, "client", None), "node", None)


def _pool_of(interaction: Any) -> Any:
    """The pool a read runs on for *interaction*: the cog's own, then the client node's."""
    pool = getattr(_cog_of(interaction), "apool", None)
    return pool if pool is not None else getattr(_node_of(interaction), "apool", None)


async def linked_player_name(interaction: Any) -> str:
    """The roster NAME of the player linked to the pressing member, or ``''`` when nobody is linked.

    ONE read (:func:`plugins.tickets.reads.player_for_discord`), on the pool the interaction already
    answers reads from. Best effort: a press with no member id, no pool, or a roster that cannot be
    read all answer ``''`` — the empty form field the modal has always drawn.
    """
    discord_id = gate.snowflake(getattr(getattr(interaction, "user", None), "id", None))
    pool = _pool_of(interaction)
    if discord_id is None or pool is None:
        return ""
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                player = await reads.player_for_discord(cur, discord_id)
    except Exception:  # noqa: BLE001 - an unreadable roster is an empty field, never a refusal
        log.debug("tickets: the reporter's linked player could not be read", exc_info=True)
        return ""
    return str((player or {}).get("name") or "")


def ticket_address(interaction: Any, scope_token: Any, ticket_id: Any) -> str | None:
    """The ticket's PUBLIC site address as this interaction can build it, or ``None``.

    Built by the ONE builder every surface uses (:func:`plugins.tickets.gate.ticket_link`), from the
    node the interaction can reach — a client or cog with no node, and a ticket that cannot be
    located on a site, both answer ``None`` so the caller states the fact without an empty line.
    """
    node = _node_of(interaction)
    if node is None or ticket_id is None:
        return None
    try:
        return gate.ticket_link(node, scope_token, ticket_id)
    except Exception:
        log.debug("tickets: the ticket's address could not be built", exc_info=True)
        return None


# ------------------------------------------------------------------------------------- the panel

def panel_pages(offered: list[TicketType]) -> list[list[TicketType]]:
    """*offered* split into pages of at most one select's :data:`SELECT_LIMIT` options."""
    return select_pages(offered, SELECT_LIMIT)


def page_options(page: Iterable[TicketType]) -> list[SelectOption]:
    """The select's options for one page: the LABELS only — the sentences live in the message above."""
    return [SelectOption(label=entry.label, value=entry.id) for entry in page]


def panel_embed(offered: list[TicketType], page: int = 0) -> discord.Embed:
    """The panel message: the lead, then this page's types each with the help text the form shows.

    The sentences go in the DESCRIPTION rather than a field: a field is capped at 1024 characters and
    a full page of 25 types with their help does not fit, while a description carries 4096.
    """
    pages = panel_pages(offered) or [[]]
    page = min(max(page, 0), len(pages) - 1)
    blocks = [PANEL_HINT]
    for entry in pages[page]:
        blocks.append(f"**{entry.label}**\n{entry.help}" if entry.help else f"**{entry.label}**")
    embed = discord.Embed(title=PANEL_TITLE, description="\n\n".join(blocks)[:4096],
                          color=discord.Color.blurple())
    if len(pages) > 1:
        embed.set_footer(text=f"{page + 1}/{len(pages)}")
    return embed


def panel_view(offered: list[TicketType], page: int = 0) -> discord.ui.View:
    """One page of the panel: the type select and, when the list spans pages, the paging row.

    The items are DYNAMIC, so the message needs no registered view: a press is answered by the class
    whose template matches the custom id, which is what makes the panel survive a restart.
    """
    pages = panel_pages(offered) or [[]]
    page = min(max(page, 0), len(pages) - 1)
    view = discord.ui.View(timeout=None)
    view.add_item(PanelSelect(page, pages[page]))
    if len(pages) > 1:
        # A disabled arrow never answers a press, but its custom id still has to parse as a page.
        view.add_item(PanelPageButton(target=max(page - 1, 0), label="◀", disabled=page <= 0))
        view.add_item(PanelPageButton(target=min(page + 1, len(pages) - 1), label="▶",
                                      disabled=page >= len(pages) - 1))
    return view


class PanelSelect(discord.ui.DynamicItem[discord.ui.Select], template=PANEL_TEMPLATE):
    """The panel's type select — one press opens the ticket form for the chosen type."""

    def __init__(self, page: int, offered: Iterable[TicketType]):
        self.page = page
        super().__init__(discord.ui.Select(placeholder=SELECT_HINT, min_values=1, max_values=1,
                                           options=page_options(offered),
                                           custom_id=f"ticket:panel:{page}"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: Any):
        return cls(int(match["page"]), offered_types(_cog_of(interaction)))

    async def callback(self, interaction: discord.Interaction) -> None:
        chosen = (self.item.values or [None])[0]
        # THE CALLER'S OWN LIST, not the message's: the panel's face is SHARED, so the list drawn on
        # it cannot be narrowed per member — the offer is decided at the press, which is a member's.
        offered = await offered_types_for(interaction)
        entry = next((item for item in offered if item.id == chosen), None)
        if entry is None:
            configured = offered_types(_cog_of(interaction))
            await interaction.response.send_message(
                BANNED_ONLY if types.is_banned_only(configured, str(chosen or "")) else NO_TYPES,
                ephemeral=True)
            return
        cog = _cog_of(interaction)
        await interaction.response.send_modal(
            TicketModal(entry, limits=types.limits(gate.plugin_config(cog)),
                        servers=gate.fleet_servers(),
                        reporter_name=await linked_player_name(interaction)))


class PanelPageButton(discord.ui.DynamicItem[discord.ui.Button], template=PAGE_TEMPLATE):
    """A panel paging arrow: it re-draws the message on the page its own custom id names.

    The face of a restored press comes from the item Discord hands back, so a ◀ press rebuilds as a ◀
    instead of always as the forward arrow. The custom id carries only the TARGET page, which cannot
    spell a direction on its own.
    """

    def __init__(self, *, target: int, label: str, disabled: bool = False):
        self.target = target
        super().__init__(discord.ui.Button(label=label, style=ButtonStyle.secondary,
                                           disabled=disabled,
                                           custom_id=f"ticket:page:{target}"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: Any):
        return cls(target=int(match["page"]),
                   label=str(getattr(item, "label", None) or "▶"),
                   disabled=bool(getattr(item, "disabled", False)))

    async def callback(self, interaction: discord.Interaction) -> None:
        offered = offered_types(_cog_of(interaction))
        await interaction.response.edit_message(embed=panel_embed(offered, self.target),
                                               view=panel_view(offered, self.target))


async def _panel_message_id(pool: Any, channel_id: int) -> int | None:
    """The panel message ``tk_panels`` stores for *channel_id*, or ``None``."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute("SELECT message_id FROM tk_panels WHERE server_name = %s",
                              (str(channel_id),))
            row = await cur.fetchone()
    if not row:
        return None
    try:
        return int(row["message_id"])
    except (TypeError, ValueError, KeyError):
        return None


async def _store_panel(pool: Any, channel_id: int, message_id: int) -> None:
    """Record the panel message of *channel_id*, replacing a previous id for that channel."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "INSERT INTO tk_panels (server_name, channel_id, message_id) VALUES (%s, %s, %s) "
                "ON CONFLICT (server_name) DO UPDATE SET channel_id = EXCLUDED.channel_id, "
                "message_id = EXCLUDED.message_id",
                (str(channel_id), channel_id, message_id))


async def _read_only(channel: Any) -> None:
    """Make the panel channel read-only for ``@everyone`` — a press is an interaction, not a message."""
    guild = getattr(channel, "guild", None)
    setter = getattr(channel, "set_permissions", None)
    if guild is None or not callable(setter):
        return
    try:
        await setter(guild.default_role, send_messages=False)
    except (discord.Forbidden, discord.HTTPException):
        log.warning("tickets: the panel channel could not be made read-only - give the bot the "
                    "'Manage Channels' permission", exc_info=True)


async def _panel_channel(bot: Any, channel_id: int) -> Any | None:
    """The panel channel: the cache first, then a REST fetch — ONE warning and ``None`` on refusal.

    A cog that loads before READY sees an empty channel cache, so the fetch is what a client that has
    just come up needs. The two refusals are told apart: not visible to the bot (``Forbidden``, or a
    client that cannot fetch at all) and no such channel (``NotFound``).
    """
    channel = bot.get_channel(channel_id)
    if channel is not None:
        return channel
    fetch = getattr(bot, "fetch_channel", None)
    if not callable(fetch):
        log.warning("tickets: the panel channel %s is not visible to the bot.", channel_id)
        return None
    try:
        return await fetch(channel_id)
    except discord.NotFound:
        log.warning("tickets: there is no such channel as %s - check 'discord.panel_channel'.",
                    channel_id)
    except (discord.Forbidden, discord.HTTPException):
        log.warning("tickets: the panel channel %s is not visible to the bot.", channel_id)
    return None


async def ensure_panel(bot: Any, cog: Any) -> bool:
    """Edit the posted panel, or post it — ``False`` when the half is off or nothing is configured.

    The message id comes from ``tk_panels`` keyed by the panel CHANNEL, so a repaint edits the message
    the operator already has and two panels never stack. A stored id that no longer exists in the
    channel is a fresh post, never an error.
    """
    config = gate.discord_config(gate.plugin_config(cog))
    if getattr(cog, "mode", MODE_CHANNEL) == MODE_OFF:
        return False
    if config.get("enabled") is not True:
        return False
    offered = offered_types(cog)
    if not offered:
        log.warning("tickets: no ticket type is configured - the panel is not posted.")
        return False
    channel_id = config.get("panel_channel")
    if isinstance(channel_id, bool) or not isinstance(channel_id, int) or channel_id <= 0:
        log.warning("tickets: %s", NO_PANEL_CHANNEL)
        return False
    channel = await _panel_channel(bot, channel_id)
    if channel is None:
        return False
    await _read_only(channel)
    embed = panel_embed(offered, 0)
    view = panel_view(offered, 0)
    stored = await _panel_message_id(cog.apool, channel_id)
    if stored is not None:
        try:
            message = await channel.fetch_message(stored)
        except discord.NotFound:
            message = None
        except discord.HTTPException:
            log.warning("tickets: the posted panel %s could not be read", stored, exc_info=True)
            message = None
        if message is not None:
            await message.edit(embed=embed, view=view)
            return True
    message = await channel.send(embed=embed, view=view)
    await _store_panel(cog.apool, channel_id, message.id)
    return True


# --------------------------------------------------------------------------------- the ticket channel

def opening_embed(ticket: Mapping[str, Any], body: str) -> discord.Embed:
    """The ticket channel's one message: what the reporter answered, and who they are."""
    label = ticket.get("ticket_type") or ""
    embed = discord.Embed(title=f"#{ticket.get('id')} · {ticket.get('subject') or ''}",
                          description=(body or "")[:4000], color=discord.Color.blurple())
    embed.add_field(name=TYPE_FIELD, value=str(label)[:256] or "-", inline=True)
    embed.add_field(name=REPORTER_FIELD, value=str(ticket.get("reporter_name") or "-")[:256],
                    inline=True)
    return embed


def opening_view(ticket_id: int) -> discord.ui.View:
    """The one control a ticket channel carries: close.

    The channel's own messages ARE the conversation, so nothing else sits beside it — a reply or a
    note control would draw a second, hidden conversation next to the visible one.
    """
    view = discord.ui.View(timeout=None)
    view.add_item(CloseButton(ticket_id))
    return view


def closing_embed(ticket_id: int) -> discord.Embed:
    """The note a channel carries for the instant between the close and its deletion."""
    return discord.Embed(title=CLOSED_TITLE.format(ticket_id), description=CLOSED_HINT,
                         color=discord.Color.dark_gray())


#: The two short labels a channel copy of a message carries, so the author kind is unmistakable
#: beside the name: the person who filed the ticket, or a staff member answering from the site or
#: the console.
REPORTER_LABEL = _("Reporter")
STAFF_LABEL = _("Staff")


def reply_label(author_kind: Any) -> str:
    """The short label of one author kind — ``Staff`` for a staff answer, ``Reporter`` otherwise.

    ``post_ticket_reply`` writes only those two kinds, so an unreadable value is a reporter's.
    """
    return STAFF_LABEL if str(author_kind or "") == AUTHOR_STAFF else REPORTER_LABEL


def reply_embed(message: Mapping[str, Any]) -> discord.Embed:
    """One message written OFF Discord, as the ticket's channel reads it: who, what kind, what was said.

    The NAME is the title so a reader sees the author first; the kind is the embed's own author line,
    which Discord draws small above the title. The body is the description — the words, unedited, up
    to an embed's own 4096 characters.
    """
    label = reply_label(message.get("author_kind"))
    name = str(message.get("author_name") or "").strip() or label
    embed = discord.Embed(title=name[:256], description=str(message.get("body") or "")[:4000],
                          color=discord.Color.blurple())
    embed.set_author(name=label[:256])
    return embed


class CloseButton(discord.ui.DynamicItem[discord.ui.Button], template=CLOSE_TEMPLATE):
    """Close the ticket: the action freezes the transcript, then the channel is deleted."""

    def __init__(self, ticket_id: int):
        self.ticket_id = ticket_id
        super().__init__(discord.ui.Button(label=CLOSE_BUTTON, style=ButtonStyle.secondary,
                                           custom_id=f"ticket:close:{ticket_id}"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Item,
                             match: Any):
        return cls(int(match["ticket"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        result = await call_action("close_ticket", context(interaction), ticket_id=self.ticket_id)
        await _answer(interaction, result, CLOSED.format(self.ticket_id))


async def _answer(interaction: discord.Interaction, result: Any, success: str) -> None:
    """Send one ephemeral answer, tolerating a channel that the write has already removed."""
    text = success if getattr(result, "success", False) else FAILED.format(
        getattr(result, "message", "") or "-")
    try:
        await interaction.followup.send(text, ephemeral=True)
    except (discord.HTTPException, AttributeError):
        log.debug("could not answer the ticket interaction", exc_info=True)


# ------------------------------------------------------------------------------------- the modals

def scope_token_of(name: str, servers: Iterable[Mapping[str, Any]]) -> str | None:
    """The queue a server's ticket belongs to: the first ``managed_by`` value it declares.

    A server that declares none files into the untagged bucket (``None``), which is exactly what the
    console reads for the same server.
    """
    for entry in servers:
        if entry.get("name") == name:
            declared = tuple(entry.get("managed_by") or ())
            return str(declared[0]) if declared else None
    return None


class TicketModal(discord.ui.Modal):
    """The ticket form: the subject, what happened, who reported it and on which server.

    A modal has no date picker, so "when" is a free line the reporter types; it is stored as typed.
    Every field is a :class:`discord.ui.Label` wrapping ONE child, which is the shape Discord accepts:
    the Label carries the text the operator reads, the child carries none of its own. The server is a
    :class:`discord.ui.Select`, and a select can only reach a modal through a Label — a classic action
    row takes a text input and nothing else.

    The field attributes are typed ``Any`` because ``Label.component`` is handed back as a bare
    ``Item``: the child is a ``TextInput`` (or the server's ``Select``) and is what carries ``value``.

    *reporter_name* is the roster name of the member's linked player. A modal cannot hide a filed, so
    a linked reporter's name arrives PREFILLED and editable instead of empty; nobody linked leaves it
    empty. The prefill changes neither the field's ``required`` nor its cap.
    """

    def __init__(self, ticket_type: TicketType, *, limits: Mapping[str, int],
                 servers: Iterable[Mapping[str, Any]] = (), reporter_name: str = ""):
        super().__init__(title=f"{MODAL_TITLE} · {ticket_type.label}"[:45])
        self.ticket_type = ticket_type
        self.servers = [dict(entry) for entry in servers]
        self.subject: Any = discord.ui.Label(
            text=SUBJECT_LABEL,
            component=discord.ui.TextInput(
                placeholder=SUBJECT_PLACEHOLDER, style=discord.TextStyle.short,
                max_length=max(1, min(int(limits.get("subject") or 120), 4000)), required=True))
        self.body: Any = discord.ui.Label(
            text=BODY_LABEL,
            component=discord.ui.TextInput(
                placeholder=BODY_PLACEHOLDER, style=discord.TextStyle.paragraph,
                max_length=max(1, min(
                    body_cap_for(int(limits.get("body") or 4000),
                                 [str(entry["name"]) for entry in self.servers]), 4000)),
                required=True))
        self.in_game_name: Any = discord.ui.Label(
            text=NAME_LABEL,
            component=discord.ui.TextInput(
                placeholder=NAME_PLACEHOLDER, style=discord.TextStyle.short,
                default=str(reporter_name or "").strip()[:NAME_MAX] or None,
                max_length=NAME_MAX, required=True))
        self.when: Any = discord.ui.Label(
            text=WHEN_LABEL,
            component=discord.ui.TextInput(
                placeholder=WHEN_PLACEHOLDER, style=discord.TextStyle.short,
                max_length=WHEN_MAX, required=False))
        self.add_item(self.subject)
        self.add_item(self.body)
        self.add_item(self.in_game_name)
        self.add_item(self.when)
        self.server_field: Any | None = None
        if self.servers:
            self.server_field = discord.ui.Label(
                text=SERVER_LABEL,
                component=discord.ui.Select(
                    placeholder=SERVER_PLACEHOLDER, min_values=1, max_values=1,
                    options=[SelectOption(label=entry["name"], value=entry["name"])
                             for entry in self.servers[:SELECT_LIMIT]]))
            self.add_item(self.server_field)

    def chosen_server(self) -> str:
        """The server named in the modal, or ``""`` when the form offered none."""
        select = self.server_component()
        if select is None:
            return ""
        return str((select.values or [""])[0])

    def server_component(self) -> discord.ui.Select | None:
        """The modal's server select, or ``None`` when the fleet was empty.

        The select is the CHILD of the server Label, so the modal's own children are Labels and the
        select is one level down.
        """
        return self.server_field.component if self.server_field is not None else None

    def payload(self) -> dict:
        """What the ticket form answers, without touching Discord: the action's own parameters."""
        server = self.chosen_server()
        return {
            "ticket_type": self.ticket_type.id,
            "subject": str(self.subject.component.value or "").strip(),
            "body": compose_body(self.body.component.value, self.in_game_name.component.value,
                                 self.when.component.value, server),
            "scope_token": scope_token_of(server, self.servers),
            "server_name": server or None,
        }

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(thinking=True, ephemeral=True)
        fields = self.payload()
        result = await call_action("open_ticket", context(interaction), **fields)
        if not getattr(result, "success", False):
            await _answer(interaction, result, "")
            return
        ticket_id = (getattr(result, "data", None) or {}).get("ticket_id")
        # THE SAME CLICK OPENS THE PAGE: the answer names the ticket AND, when one can be built, its
        # address — a channel-mode reporter has a site page too.
        await _answer(interaction, result,
                      with_link(OPENED.format(ticket_id),
                                ticket_address(interaction, fields.get("scope_token"), ticket_id)))


# ---------------------------------------------------------------------------------- the notices


def with_link(text: str, url: str | None) -> str:
    """*text*, then its address on the NEXT line — the sentence alone when no address was built."""
    return f"{text}\n{url}" if url else text


def filed_notice(ticket_id: int, url: str | None) -> str:
    """The one direct message a link-mode reporter receives: what was filed, and where it lives."""
    return with_link(DM_TICKET_FILED.format(int(ticket_id)), url)


@dataclass(frozen=True)
class StaffNotice:
    """The one admin-channel message a link-mode filing owes: the ping, the facts, the way in."""

    content: str
    embed: discord.Embed
    view: discord.ui.View | None


def unix_of(value: Any) -> int | None:
    """*value* as a unix second — a ``datetime`` from the row, or the ISO text a double answers.

    A value carrying no zone is read as UTC: the desk stores its timestamps in UTC, so rendering a
    naive value in the reader's local zone would name the wrong moment to every staff member.
    """
    moment = value
    if isinstance(moment, str):
        try:
            moment = datetime.fromisoformat(moment)
        except ValueError:
            return None
    if not isinstance(moment, datetime):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return int(moment.timestamp())


def _field_value(value: Any) -> str:
    """*value* as one embed field's text, truncated to the field's own limit."""
    return str(value or "").strip()[:STAFF_FIELD_MAX]


def opened_by(ticket: Mapping[str, Any]) -> str:
    """The reporter as the staff read them: the stored name, then their Discord id in brackets.

    Either half alone is still an answer — a reporter with no stored name is named by their id. Both
    absent is the empty string, which is how a caller knows to leave the field out.
    """
    name = str(ticket.get("reporter_name") or "").strip()
    snowflake = gate.snowflake(ticket.get("reporter_discord_id"))
    if name and snowflake is not None:
        return _field_value(f"{name} ({snowflake})")
    return _field_value(name or (str(snowflake) if snowflake is not None else ""))


def staff_fields(ticket: Mapping[str, Any], ucid: str | None = None) -> list[tuple[str, str]]:
    """The embed's ``(name, value)`` pairs in order — each present only when its value is known."""
    fields: list[tuple[str, str]] = []
    reporter = opened_by(ticket)
    if reporter:
        fields.append((OPENED_BY_FIELD, reporter))
    player = _field_value(ucid)
    if player:
        fields.append((PLAYER_FIELD, player))
    server = _field_value(ticket.get("server_name"))
    if server:
        fields.append((SERVER_FIELD, server))
    moment = unix_of(ticket.get("opened_at"))
    if moment is not None:
        fields.append((OPENED_FIELD, f"<t:{moment}:f>"))
    return fields


def staff_view(url: str | None) -> discord.ui.View | None:
    """The admin message's ONE control: the console ticket, or no view at all when it has no address."""
    if not url:
        return None
    view = discord.ui.View(timeout=None)
    view.add_item(discord.ui.Button(label=OPEN_IN_CONSOLE, style=ButtonStyle.link, url=url))
    return view


def staff_embed(ticket: Mapping[str, Any], url: str | None, *, label: str | None = None,
                ucid: str | None = None, mention: str | None = None) -> StaffNotice:
    """The one message the bot's admin channel receives for a link-mode filing.

    The MENTION is the content and never a part of the embed: a role mention drawn inside an embed
    does not ping. The embed states what the ticket is (its id and its type label), the subject, and
    — each left out when it is not known — who filed it, their linked player, the server and when.
    *url* is the CONSOLE address the staff act on; without one the message carries no button, because
    a button that opens nothing is worse than no button.
    """
    type_label = _field_value(label or ticket.get("ticket_type"))
    embed = discord.Embed(title=STAFF_TITLE.format(int(ticket.get("id") or 0), type_label),
                          description=str(ticket.get("subject") or "")[:4000],
                          color=discord.Color.blurple())
    for name, value in staff_fields(ticket, ucid):
        embed.add_field(name=name, value=value, inline=True)
    return StaffNotice(content=mention or "", embed=embed, view=staff_view(url))


# ---------------------------------------------------------------------------------- the registration

def register(bot: Any) -> None:
    """Make every button answer after a restart — called once from the cog's ``cog_load``."""
    adder = getattr(bot, "add_dynamic_items", None)
    if callable(adder):
        adder(PanelSelect, PanelPageButton, CloseButton)


# ------------------------------------------------------------------------------------ the mirror

async def ticket_by_channel(pool: Any, channel_id: int) -> dict | None:
    """The OPEN ticket whose channel is *channel_id*, or ``None`` — the mirror's one lookup."""
    async with pool.connection() as conn:
        async with conn.cursor(row_factory=dict_row) as cur:
            await cur.execute(
                "SELECT id, scope_token, reporter_key, reporter_name, status FROM tk_tickets "
                "WHERE discord_channel_id = %s AND closed_at IS NULL", (channel_id,))
            return await cur.fetchone()


#: The one line a channel gets per file the desk did not keep. :class:`files.FileRefused` names the
#: file and the reason, so the surface adds the verdict and nothing else.
ATTACHMENT_REFUSED = _("This file was not kept: {}")

#: The same line for a file Discord itself cannot hand over (an expired or unreachable attachment).
UNREADABLE_ATTACHMENT = _("'{}' could not be read from Discord.")


def _attachments_of(message: Any) -> list[Any]:
    """The files a channel message really carries: an entry with no name is not a file."""
    return [entry for entry in (getattr(message, "attachments", None) or ())
            if str(getattr(entry, "filename", "") or "").strip()]


def _upload_of(attachment: Any) -> Any:
    """One Discord attachment as the store's own :class:`files.Upload` — its NAME, never its bytes.

    The bytes stay unread here on purpose: ``files.check`` refuses a declared length over the cap
    before a byte exists, so building the upload must not download the file it may refuse.
    ``content_type`` is Discord's own guess at the type, never a client name.
    """
    from . import files

    return files.Upload(filename=str(getattr(attachment, "filename", "") or ""),
                        declared_size=getattr(attachment, "size", None), data=None,
                        mime=str(getattr(attachment, "content_type", "") or ""))


async def _bytes_of(attachment: Any) -> bytes:
    """The bytes Discord holds for *attachment* — ``Attachment.read`` is a coroutine on a live guild."""
    data = getattr(attachment, "read", lambda: b"")()
    if inspect.isawaitable(data):
        data = await data
    return bytes(data or b"")


async def _say_refused(message: Any, refusals: Iterable[str]) -> None:
    """Post ONE line per refused file in the channel the message was typed in — never silently.

    A channel message already exists by the time a file of it is refused, so a refusal cannot refuse
    the message: the reporter is told which file was left out and why, in the one place they can
    still see it. A channel that cannot be reached is one WARNING; the rows are already the truth.
    """
    lines = [ATTACHMENT_REFUSED.format(reason) for reason in refusals]
    if not lines:
        return
    channel = getattr(message, "channel", None)
    sender = getattr(channel, "send", None)
    if not callable(sender):
        log.warning("tickets: a refused attachment could not be announced in its channel: %s",
                    "; ".join(lines))
        return
    try:
        await sender("\n".join(lines))
    except Exception:
        log.warning("tickets: a refused attachment could not be announced in its channel: %s",
                    "; ".join(lines), exc_info=True)


async def mirror_message(pool: Any, ticket: Mapping[str, Any], message: Any,
                         ctx: ActionContext) -> bool:
    """Record one channel message — its words AND its files — in the ticket's thread.

    The row carries the message's own Discord id, and the unique index plus ``ON CONFLICT … DO
    NOTHING`` is what makes a second sighting of the same message a no-op: ``add_message`` answers
    ``None`` and NOTHING is stored, which is what makes a restart or a re-delivered event harmless.
    The author kind is decided by the same scope rule a console reply obeys.

    A message that carries only files is recorded with an EMPTY body — the render draws its file
    rows under an empty line, which is what the message is. Text is never invented to fill the gap.

    Every file goes through the site's own store (``files.check`` -> ``files.store``), on the SAME
    transaction as the message row: a transaction that fails removes the bytes it stored, so a row
    never describes a file that is missing and a file never outlives a row that was rolled back.

    A file the store REFUSES is skipped and named in the channel (``files.FileRefused`` says which
    file and why); the message and every accepted file are kept, because a channel message cannot be
    un-sent the way a form can be un-submitted. A file Discord itself cannot hand over is skipped
    the same way, so an expired attachment never costs the message.
    """
    from . import files, writes

    author = getattr(message, "author", None)
    snowflake = getattr(author, "id", None)
    body = str(getattr(message, "content", "") or "").strip()
    attachments = _attachments_of(message)
    if snowflake is None or (not body and not attachments):
        return False
    config = types.plugin_config()
    block = files.settings(config)
    store_root = files.root(config)
    refusals: list[str] = []
    chosen: list[tuple[Any, Any]] = []
    for attachment in attachments:
        try:
            plan = files.check([_upload_of(attachment)], block)
        except files.FileRefused as refused:
            refusals.append(str(refused))
            continue
        chosen.extend((attachment, upload) for upload in plan)
    maximum = int(block["max_files"])
    for _attachment, _upload in chosen[maximum:]:
        # the per-call cap is the batch's own rule: one message is one batch, and its excess files
        # are refused the way a form's would be — named in the channel, never dropped in silence
        refusals.append(files.TOO_MANY.format(maximum))
    chosen = chosen[:maximum]
    uploads: list[Any] = []
    for attachment, upload in chosen:
        try:
            upload.data = await _bytes_of(attachment)
        except Exception:
            log.warning("tickets: the attachment %s could not be read from Discord",
                        upload.filename, exc_info=True)
            refusals.append(UNREADABLE_ATTACHMENT.format(upload.filename))
            continue
        uploads.append(upload)
    ticket_id = int(ticket["id"])
    author_key = policy.identity_key(ctx) or f"{BACKEND_DISCORD}:{snowflake}"
    author_name = str(getattr(author, "display_name", "") or "")
    written: int | None = None
    stored: list[Any] = []
    try:
        async with pool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                written = await writes.add_message(
                    cur, ticket_id, author_key=author_key, author_name=author_name,
                    author_kind="staff" if policy.staff_in_scope(ctx, ticket) else "reporter",
                    body=body, source="discord", discord_message_id=int(message.id))
                if written is not None:
                    for upload in uploads:
                        try:
                            kept = await files.store(ticket_id, upload, root=store_root,
                                                     max_file_mb=int(block["max_file_mb"]))
                        except files.FileRefused as refused:
                            refusals.append(str(refused))
                            continue
                        stored.append(kept.path)
                        await writes.add_attachment(
                            cur, ticket_id, message_id=written, uploader_key=author_key,
                            uploader_name=author_name, filename=kept.filename,
                            stored_name=kept.stored_name, size_bytes=kept.size_bytes,
                            mime=kept.mime)
    except BaseException:
        for path in stored:
            files.discard(path)
        raise
    if written is None:
        return False
    await _say_refused(message, refusals)
    return True
