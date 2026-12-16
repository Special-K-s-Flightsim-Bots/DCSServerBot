"""The ticket desk's Discord half: the cog, its one command, and the bridge the actions call.

The plugin loads through this module (``services/bot/dcsserverbot.py::load_plugin`` imports
``plugins.<name>.commands``), so the cog is where the plugin's configuration lives and where the
``discord`` block is read. Three things are worth stating once:

* the cog is the BRIDGE. ``actions.open_ticket`` / ``actions.close_ticket`` reach the Discord half by
  asking ``gate.discord_bridge()`` for this cog and calling ``after_open`` / ``close_channel`` on it,
  so the write path never imports Discord and a process without a bot simply gets ``None`` back;
* the chat is MIRRORED, not written through an action: ``post_ticket_reply`` has no message id, and the
  unique index on ``discord_message_id`` is what makes one sighting of a chat message one row;
* the half has ONE mode per process (:meth:`Tickets._decide_mode`): ``channel`` when the bot may read
  the guild's messages, ``link`` when it may not but a ticket can be linked, and ``off`` when it
  cannot be linked at all — and ``off`` posts no panel, because a panel that files tickets nobody can
  open is worse than no panel.
"""
from __future__ import annotations

import asyncio
import io
import re
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands, tasks
from psycopg.rows import dict_row

from core import Plugin, get_translation, utils
from core.plugin import Group
from services.bot import DCSServerBot

from . import actions, files, gate, reads, types, views, writes
from .const import SWEEP_INTERVAL_HOURS

_ = get_translation(__name__.split('.')[1])

#: The bare name of the one command group, as the operator switches it in ``commands:``.
COMMAND_GROUP = "ticket"

#: How long the panel kickoff waits for the client to be READY before it gives up, in seconds.
PANEL_READY_TIMEOUT = 60.0


def panel_not_ready(deadline: float) -> str:
    """The ONE warning a kickoff that never saw READY leaves: the deadline, and the manual way out."""
    return (f"tickets: the client was not ready within {deadline:g} s - post the panel by hand with "
            "`?ticket panel` / `/ticket panel`.")


class Tickets(Plugin):
    """The ticket desk. The website is the record; Discord is an optional second door."""

    # Command group "/ticket"
    ticket = Group(name=COMMAND_GROUP, description=_("The ticket desk"))

    def __init__(self, bot: DCSServerBot, eventlistener: Any = None):
        super().__init__(bot, eventlistener)
        #: Whether the chat can be mirrored: reading a message's text needs the privileged intent.
        self.mirror = True
        #: Which of the three shapes this process runs in — :meth:`_decide_mode` sets it once.
        self.mode = views.MODE_CHANNEL
        #: Why the panel is not offered, in the operator's own words; ``""`` unless the mode is off.
        self.panel_refusal = ""
        #: The panel kickoff: it waits for READY off the load path, and is cancelled on unload.
        self._panel_task: asyncio.Task | None = None

    # ----------------------------------------------------------------- registrations and switches

    def change_commands(self, cmds: dict, all_cmds: dict) -> None:
        """Apply the configured command switches, including ``{ticket: {enabled: false}}``.

        ``core.plugin.Plugin.change_commands`` descends into a group's params to reach its
        SUBCOMMANDS, so the group's own ``enabled`` flag has no reader there. It is read here: the
        whole ``/ticket`` group is dropped from the cog when the operator switches it off.
        """
        switch = (cmds or {}).get(COMMAND_GROUP)
        rest = {name: value for name, value in (cmds or {}).items() if name != COMMAND_GROUP}
        if isinstance(switch, dict):
            if switch.get("enabled", True) is False:
                for command in list(self.__cog_app_commands__):
                    if getattr(command, "name", None) == COMMAND_GROUP:
                        self.__cog_app_commands__.remove(command)
                return
            rest[COMMAND_GROUP] = {name: value for name, value in switch.items()
                                   if name != "enabled"}
        super().change_commands(rest, all_cmds)

    async def cog_load(self) -> None:
        await super().cog_load()
        views.register(self.bot)
        self.mirror = bool(getattr(getattr(self.bot, "intents", None), "message_content", False))
        self._decide_mode()
        # THE SWEEP IS THE COG'S OWN TASK, started whatever the mode is: closing a quiet ticket and
        # purging an expired one are due on a headless install exactly as on one with a Discord half,
        # and a task that only started with a channel would silently stop doing the operator's work.
        utils.safe_start(self.sweep)
        if self.mode == views.MODE_OFF or gate.discord_bridge(self) is None:
            return
        self._panel_task = asyncio.create_task(self._panel_when_ready())

    def _link_gaps(self) -> list[str]:
        """What keeps a ticket from having an address: one sentence per missing precondition.

        Both halves are configuration and neither is inferable from the other: the ORIGIN is the
        installation's own public address (the web service's ``auth.public_base_url``), and the SITE
        is one whose menu links the ticket desk. A ticket with no address is a ticket nobody but the
        bot can open.
        """
        gaps: list[str] = []
        if not gate.public_origin(self.node):
            gaps.append(views.NO_PUBLIC_ORIGIN)
        if not gate.desk_sites(self.node):
            gaps.append(views.NO_TICKET_SITE)
        return gaps

    def _decide_mode(self) -> str:
        """Settle this process's mode ONCE, and say which one it is in one line.

        The intent decides whether a ticket channel can hold the conversation at all: without
        ``message_content`` Discord blanks the text of every message the bot did not send, in the
        gateway and in the REST answers alike, so a channel would be a room nobody can read. The two
        link preconditions then decide whether there is anywhere to FILE instead. Anything short of
        both means the panel is not offered, and that is said as ONE warning naming what is missing
        (``panel_refusal``), which is also the sentence the command answers with.
        """
        gaps = self._link_gaps() if not self.mirror else []
        if self.mirror:
            self.mode, self.panel_refusal = views.MODE_CHANNEL, ""
            self.log.info("tickets: mode 'channel' - the bot reads this guild's messages, so a "
                          "ticket's channel is its conversation")
        elif gaps:
            self.mode, self.panel_refusal = views.MODE_OFF, " ".join(gaps)
            self.log.warning("tickets: mode 'off' - the ticket panel is not offered. %s",
                             self.panel_refusal)
        else:
            self.mode, self.panel_refusal = views.MODE_LINK, ""
            self.log.info("tickets: mode 'link' - no message intent, so no ticket channel: the "
                          "panel files the ticket on the site, the reporter is mailed the link and "
                          "the admin channel is pinged with it")
        return self.mode

    async def cog_unload(self) -> None:
        await utils.safe_cancel(self.sweep)
        task, self._panel_task = self._panel_task, None
        if task is not None and not task.done():
            task.cancel()
        await super().cog_unload()

    async def _panel_when_ready(self) -> None:
        """Wait for READY, then ensure the panel — under a deadline, cancelling silently.

        The load path must not touch the client: a cache lookup before READY answers nothing, which is
        the whole reason the panel used to vanish. :data:`PANEL_READY_TIMEOUT` bounds the wait; the one
        warning names the deadline and the manual command, so an unready client is never a traceback.
        """
        try:
            await asyncio.wait_for(self.bot.wait_until_ready(), PANEL_READY_TIMEOUT)
        except asyncio.TimeoutError:
            self.log.warning(panel_not_ready(PANEL_READY_TIMEOUT))
            return
        try:
            await views.ensure_panel(self.bot, self)
        except Exception:
            self.log.warning("tickets: the ticket panel could not be posted", exc_info=True)

    # --------------------------------------------------------------------------------- the command

    @ticket.command(description=_("Post or refresh the ticket panel"))
    @app_commands.guild_only()
    @utils.app_has_role("Admin")
    async def panel(self, interaction: discord.Interaction) -> None:
        if gate.discord_bridge(self) is None:
            await interaction.response.send_message(views.DISCORD_DISABLED, ephemeral=True)
            return
        if self.mode == views.MODE_OFF:
            await interaction.response.send_message(
                self.panel_refusal or " ".join(self._link_gaps()), ephemeral=True)
            return
        await interaction.response.defer(thinking=True, ephemeral=True)
        try:
            posted = await views.ensure_panel(self.bot, self)
        except Exception:
            self.log.warning("tickets: the ticket panel could not be posted", exc_info=True)
            posted = False
        await interaction.followup.send(
            views.PANEL_UPDATED if posted else views.NO_PANEL_CHANNEL, ephemeral=True)

    # ------------------------------------------------------------------------------------- the sweep

    @tasks.loop(hours=SWEEP_INTERVAL_HOURS)
    async def sweep(self) -> None:
        """The desk's own housekeeping, every :data:`SWEEP_INTERVAL_HOURS` hours.

        Two rules live here and both are the operator's: a ticket nobody answered is closed after
        ``auto_close.after_days`` (warned first), and a ticket closed longer ago than
        ``retention_days`` is purged. Neither is switched on by default, and a pass with both off
        costs one config read and no query at all (:func:`plugins.tickets.actions.run_sweep`).
        """
        await self.sweep_once()

    async def sweep_once(self) -> dict:
        """Run ONE pass and answer what it did — the body of :meth:`sweep`, callable on its own.

        A pass that raises (an unreachable database in the candidate read) is ONE warning: the
        loop keeps running and the next hour tries again, instead of a dead task nobody notices.
        """
        try:
            return await actions.run_sweep(self.apool, config=self.get_config(None),
                                           node=self.node, bus=self.bus)
        except Exception:
            self.log.warning("tickets: the sweep could not run - the next one is due in %g h",
                             SWEEP_INTERVAL_HOURS, exc_info=True)
            return {}

    # ----------------------------------------------------------------------------------- the bridge

    async def after_open(self, payload: dict) -> None:
        """Do what a filed ticket needs on Discord — decided by the mode, never by both at once.

        Called by ``actions.open_ticket`` after the row is committed, with what that action knows
        (``id``, ``scope_token``, ``subject``); everything else is read back from the row, so neither
        a channel nor a notice can describe a ticket other than the one committed.

        In ``channel`` mode the ticket gets its channel. In ``link`` mode there is no channel at all:
        the reporter is mailed the ticket's address and the bot's admin channel receives one message
        with the same link. In ``off`` mode the panel was never offered, so a call that arrives anyway
        (a hand-made one) leaves the ticket on the site and touches no guild surface. Best effort
        throughout: a ticket without a Discord surface is a website ticket, which is the shipped
        default.
        """
        ticket_id = int((payload or {}).get("id") or 0)
        if not ticket_id or self.mode == views.MODE_OFF:
            return
        ticket = await self._ticket(ticket_id)
        if ticket is None:
            return
        if self.mode == views.MODE_LINK:
            await self._announce(ticket)
        elif not ticket.get("discord_channel_id"):
            await self._open_channel(ticket)

    async def _open_channel(self, ticket: dict) -> None:
        """Create the ticket's channel, store its id, and post the one message it carries."""
        ticket_id = int(ticket["id"])
        guild = self._guild()
        if guild is None:
            self.log.warning("tickets: no guild is available - ticket #%s stays on the website",
                             ticket_id)
            return
        config = gate.discord_config(self.get_config(None))
        category_id = config.get("category")
        category = None
        if isinstance(category_id, int) and not isinstance(category_id, bool) and category_id > 0:
            found = self.bot.get_channel(category_id)
            category = found if isinstance(found, discord.CategoryChannel) else None
        try:
            channel = await guild.create_text_channel(
                name=channel_name(ticket_id, ticket.get("ticket_type")),
                category=category,
                topic=topic_of(ticket)[:1024],
                overwrites=await self._overwrites(guild, ticket, config),
                reason=f"ticket #{ticket_id}")
        except (discord.Forbidden, discord.HTTPException):
            self.log.warning("tickets: the channel of ticket #%s could not be created", ticket_id,
                             exc_info=True)
            return
        await self._store_channel(ticket_id, channel, guild)
        await self._post_opening(channel, ticket, config)

    async def _announce(self, ticket: dict) -> None:
        """Mail the reporter the ticket's address, and ping it once in the bot's admin channel.

        TWO AUDIENCES, TWO ADDRESSES: the reporter reads the PUBLIC site page of the site they filed
        on (``gate.ticket_link``), while the staff act in the console (``gate.console_ticket_link``).

        Both halves are best effort and neither decides the write: a closed inbox or no configured
        admin channel is ONE warning each, and the row the caller committed is already the truth.
        """
        ticket_id = int(ticket["id"])
        await gate.send_direct_message(ticket.get("reporter_discord_id"),
                                       views.filed_notice(
                                           ticket_id,
                                           gate.ticket_link(self.node, ticket.get("scope_token"),
                                                            ticket_id)))
        await self._announce_admins(ticket, gate.console_ticket_link(self.node, ticket_id))

    async def _announce_admins(self, ticket: dict, url: str | None) -> None:
        """Post the one admin-channel message a link-mode filing owes: the ping and the embed.

        The role mention is the message's CONTENT (a mention drawn inside an embed pings nobody) and
        the embed carries the ticket with, where the roster links the reporter, their player. The
        console address is the embed's one button; a desk that can build none posts no button.
        """
        channel = self._admin_channel(ticket)
        if channel is None:
            self.log.warning("tickets: no admin channel is configured for ticket #%s - neither its "
                             "server's own channel nor the bot's central one - so it is announced "
                             "nowhere", ticket.get("id"))
            return
        config = gate.discord_config(self.get_config(None))
        guild = getattr(channel, "guild", None) or self._guild()
        wanted = config.get("ping")
        role = self._role(guild, wanted) if (guild is not None and wanted) else None
        notice = views.staff_embed(ticket, url,
                                   label=self._type_label(ticket.get("ticket_type")),
                                   ucid=await self._reporter_ucid(ticket),
                                   mention=role.mention if role is not None else None)
        try:
            await channel.send(content=notice.content or None, embed=notice.embed,
                               view=notice.view)
        except discord.HTTPException:
            self.log.warning("tickets: the admin announcement of ticket #%s could not be posted",
                             ticket.get("id"), exc_info=True)

    def _type_label(self, ticket_type: Any) -> str:
        """The configured LABEL of one type id, or the stored id itself when the config lost it."""
        wanted = str(ticket_type or "").strip()
        for entry in types.resolve(self.get_config(None)):
            if entry.id == wanted:
                return entry.label
        return wanted

    async def _reporter_ucid(self, ticket: dict) -> str | None:
        """The UCID the roster links to the ticket's reporter — ``None`` when nobody is linked.

        Read through the ONE link lookup the bot's member resolution uses
        (:func:`plugins.tickets.reads.ucid_for_discord`); a reporter without a Discord id is no
        lookup at all, and a failed read is a debug line rather than a missing announcement.
        """
        discord_id = gate.snowflake(ticket.get("reporter_discord_id"))
        if discord_id is None:
            return None
        try:
            async with self.apool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    return await reads.ucid_for_discord(cur, discord_id)
        except Exception:
            self.log.debug("tickets: the player of ticket #%s could not be read",
                           ticket.get("id"), exc_info=True)
            return None

    async def close_channel(self, ticket_id: int) -> None:
        """Say the ticket is closed in its channel, then delete it — the transcript is already frozen."""
        ticket = await self._ticket(int(ticket_id))
        channel_id = (ticket or {}).get("discord_channel_id")
        channel = self.bot.get_channel(int(channel_id)) if channel_id else None
        if channel is None:
            return
        try:
            await channel.send(embed=views.closing_embed(int(ticket_id)))
        except discord.HTTPException:
            self.log.debug("tickets: the closing note of ticket #%s could not be posted", ticket_id,
                           exc_info=True)
        try:
            await channel.delete(reason=f"ticket #{ticket_id} closed")
        except discord.HTTPException:
            self.log.warning("tickets: the channel of ticket #%s could not be deleted", ticket_id,
                             exc_info=True)

    async def post_reply(self, payload: dict) -> None:
        """Post one message written OFF Discord into the ticket's channel — best effort.

        Called by ``actions.post_ticket_reply`` after the row is committed, with what that action
        knows (``ticket_id``, ``message_id``, ``channel_id``, ``author_name``, ``author_kind``,
        ``body``). A hidden staff note never arrives here and a message MIRRORED from the channel is
        never handed back to it, so the channel only ever sees what was written on another surface.

        The bot's own post is NOT written back into the thread: it is the bot's message, and the
        mirror skips bot authors. The row the action committed is the one copy of the words.

        A channel that was deleted, a refused send and an upload Discord rejects are ONE warning
        each, and the reply is already the truth.
        """
        ticket_id = int((payload or {}).get("ticket_id") or 0)
        channel_id = gate.snowflake((payload or {}).get("channel_id"))
        if not ticket_id or channel_id is None:
            return
        channel = self.bot.get_channel(channel_id)
        if channel is None:
            self.log.warning("tickets: the channel of ticket #%s is gone - the message written on "
                             "another surface is only on the website", ticket_id)
            return
        try:
            attached = await self._reply_files(ticket_id, (payload or {}).get("message_id"))
        except Exception:
            self.log.warning("tickets: the files of ticket #%s could not be read", ticket_id,
                             exc_info=True)
            attached = []
        try:
            await channel.send(embed=views.reply_embed(payload), files=attached)
        except discord.HTTPException:
            self.log.warning("tickets: the message of ticket #%s could not be posted in its "
                             "channel", ticket_id, exc_info=True)

    async def _reply_files(self, ticket_id: int, message_id: Any) -> list[Any]:
        """The files ONE message carries, read off the store's own bytes — a lost file is skipped.

        The rows are the ticket's, narrowed to this message's id, and only unwiped ones are read: a
        closed ticket's bytes are already gone. A file that cannot be read is ONE warning naming it
        and the embed still goes, because the words are what the channel is for.
        """
        try:
            key = int(message_id)
        except (TypeError, ValueError):
            return []
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                rows = await reads.attachments(cur, ticket_id)
        root = files.root(self.get_config(None))
        found: list[Any] = []
        for row in rows:
            if int(row.get("message_id") or 0) != key or row.get("wiped_at"):
                continue
            path = files.absolute(root, ticket_id, row.get("stored_name"))
            data: bytes | None = None
            if path is not None:
                try:
                    data = Path(path).read_bytes()
                except OSError:
                    data = None
            if data is None:
                self.log.warning("tickets: the file %s of ticket #%s cannot be read - its message "
                                 "is posted without it", row.get("filename"), ticket_id)
                continue
            found.append(discord.File(io.BytesIO(data),
                                      filename=str(row.get("filename") or path.name)))
        return found

    async def _ticket(self, ticket_id: int) -> dict | None:
        """One ticket row, read on the node's pool."""
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                return await reads.ticket(cur, ticket_id)

    async def _store_channel(self, ticket_id: int, channel: Any, guild: Any) -> None:
        """Record the channel and its guild on the ticket — the restart-safe handle on the thread."""
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                await writes.set_discord_channel(cur, ticket_id, channel.id, guild.id)

    async def _post_opening(self, channel: Any, ticket: dict, config: dict) -> None:
        """The ONE message the channel carries: the reporter's words, and its one control."""
        async with self.apool.connection() as conn:
            async with conn.cursor(row_factory=dict_row) as cur:
                rows = await reads.messages(cur, int(ticket["id"]))
        body = str((rows[0] if rows else {}).get("body") or "")
        mentions = [f"<@{ticket['reporter_discord_id']}>"] if ticket.get("reporter_discord_id") \
            else []
        role = self._role(channel.guild, config.get("ping")) if config.get("ping") else None
        if role is not None:
            mentions.append(role.mention)
        try:
            await channel.send(content=" ".join(mentions) or None,
                               embed=views.opening_embed(ticket, body),
                               view=views.opening_view(int(ticket["id"])))
        except discord.HTTPException:
            self.log.warning("tickets: the opening message of ticket #%s could not be posted",
                             ticket["id"], exc_info=True)

    async def _overwrites(self, guild: Any, ticket: dict, config: dict) -> dict:
        """Who may see the channel: the reporter, the queue's own role and the configured roles."""
        allowed = views.MEMBER_ALLOWED
        overwrites: dict[Any, Any] = {}
        default_role = getattr(guild, "default_role", None)
        if default_role is not None:
            overwrites[default_role] = discord.PermissionOverwrite(view_channel=False)
        me = getattr(guild, "me", None)
        if me is not None:
            overwrites[me] = allowed
        reporter = await self._member(guild, ticket.get("reporter_discord_id"))
        if reporter is not None:
            overwrites[reporter] = allowed
        wanted = [ticket.get("scope_token"), *(config.get("access_roles") or []),
                  config.get("ping")]
        for value in wanted:
            role = self._role(guild, value)
            if role is not None:
                overwrites[role] = allowed
        return overwrites

    def _guild(self) -> Any | None:
        """The one guild this bot serves, or ``None`` — a client that has not come up serves none."""
        guilds = getattr(self.bot, "guilds", None) or []
        return guilds[0] if guilds else None

    def _fleet_server(self, name: Any) -> Any | None:
        """The live fleet's ``Server`` for *name*, or ``None`` — a name no live server answers is none.

        Read off the process's own ``ServiceBus`` (the source the panel's server picker and the queue
        validation already read), by the fleet key first and then by the object's own ``name``.
        """
        text = str(name or "").strip()
        if not text:
            return None
        servers = getattr(self.bus, "servers", None)
        if not isinstance(servers, dict):
            return None
        found = servers.get(text)
        if found is not None:
            return found
        for candidate in servers.values():
            if str(getattr(candidate, "name", "")) == text:
                return candidate
        return None

    def _admin_channel(self, ticket: dict | None = None) -> Any | None:
        """Where a ticket is announced: its OWN server's admin channel first, then the bot's central.

        ``bot.get_admin_channel(server)`` answers the CENTRAL ``channels.admin`` when the bot config
        names one, else that server's own admin channel, else ``None`` — so a ticket has to name its
        server to reach a per-server channel at all, which is why the row carries ``server_name``.
        The name is resolved against the live fleet; a ticket that names none, and a name no live
        server answers, both fall back to the central answer. ``None`` only when BOTH answer nothing.
        """
        reader = getattr(self.bot, "get_admin_channel", None)
        if not callable(reader):
            return None
        server = self._fleet_server((ticket or {}).get("server_name"))
        if server is not None:
            try:
                channel = reader(server)
            except Exception:
                self.log.debug("tickets: the ticket server's admin channel could not be resolved",
                               exc_info=True)
                channel = None
            if channel is not None:
                return channel
        try:
            return reader()
        except Exception:
            self.log.debug("tickets: the central admin channel could not be resolved", exc_info=True)
            return None

    async def _member(self, guild: Any, discord_id: Any) -> Any | None:
        """One guild member by snowflake, cached or fetched — ``None`` when they are gone."""
        if discord_id is None:
            return None
        try:
            identifier = int(discord_id)
        except (TypeError, ValueError):
            return None
        member = guild.get_member(identifier)
        if member is not None:
            return member
        try:
            return await guild.fetch_member(identifier)
        except (discord.HTTPException, AttributeError):
            self.log.debug("tickets: the reporter %s is not a member of this guild", identifier)
            return None

    def _role(self, guild: Any, value: Any) -> Any | None:
        """A guild role by id, by name, or by its ``<@&…>`` mention — the config accepts all three."""
        if value is None or value == "":
            return None
        if isinstance(value, int) and not isinstance(value, bool):
            return guild.get_role(value)
        text = str(value).strip()
        if text.startswith("<@&") and text.endswith(">") and text[3:-1].isdigit():
            return guild.get_role(int(text[3:-1]))
        if text.isdigit():
            found = guild.get_role(int(text))
            if found is not None:
                return found
        return discord.utils.get(getattr(guild, "roles", None) or (), name=text)

    # ------------------------------------------------------------------------------------ the mirror

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """Record a message typed in a ticket channel into that ticket's thread.

        The listener stays wired whatever the intents say: without ``message_content`` Discord
        delivers an EMPTY ``content`` for a plain channel message but still delivers the words of a
        reply to the bot's own message, and those are worth recording. A message that carries
        neither words nor a file is dropped before the lookup, so a message nobody can read costs no
        query; a message that carries only files is mirrored, with an empty body.

        Filtered three ways besides: the bot's own posts are skipped (a reply is posted by the bot
        and is already a row), a message outside a ticket channel costs one indexed lookup, and a
        duplicate sighting of the same message is a no-op inside the driver (the unique index).
        """
        if getattr(getattr(message, "author", None), "bot", False):
            return
        if (not str(getattr(message, "content", "") or "").strip()
                and not getattr(message, "attachments", None)):
            return
        channel_id = getattr(getattr(message, "channel", None), "id", None)
        if not isinstance(channel_id, int) or isinstance(channel_id, bool):
            return
        ticket = await views.ticket_by_channel(self.apool, channel_id)
        if ticket is None:
            return
        ctx = views.member_context(getattr(message, "author", None), node=self.node, bus=self.bus,
                                   pool=self.apool)
        try:
            await views.mirror_message(self.apool, ticket, message, ctx)
        except Exception:
            self.log.warning("tickets: a message in ticket #%s could not be recorded",
                             ticket.get("id"), exc_info=True)


def channel_name(ticket_id: int, ticket_type: Any) -> str:
    """The channel's name: ``tk-<id>-<type>``, with everything Discord rejects folded to a dash."""
    text = re.sub(r"[^a-z0-9]+", "-", str(ticket_type or "ticket").lower()).strip("-")
    return f"tk-{ticket_id}-{text or 'ticket'}"[:100]


def topic_of(ticket: dict) -> str:
    """The channel's topic: the ticket, who filed it and what it is about."""
    parts = [f"Ticket #{ticket.get('id')}", str(ticket.get("reporter_name") or "").strip(),
             str(ticket.get("ticket_type") or "").strip(),
             str(ticket.get("subject") or "").strip()]
    return " · ".join(part for part in parts if part)


async def setup(bot: DCSServerBot):
    await bot.add_cog(Tickets(bot))
