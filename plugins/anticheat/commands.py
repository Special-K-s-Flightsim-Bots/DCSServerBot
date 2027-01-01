from __future__ import annotations

import logging

import discord

from core import Group, Plugin, Server, get_translation, utils
from discord import app_commands
from discord.ext import commands
from typing import Type

from . import discord_buttons, writes
from .actions import anticheat_flag_status
from .listener import AnticheatEventListener

_ = get_translation(__name__.split('.')[1])
log = logging.getLogger(__name__)


class Anticheat(Plugin[AnticheatEventListener]):
    """Collects behavioural evidence about players and surfaces it for review.

    Nothing here sanctions anybody: detections are recorded, and a decision is a human act.
    """

    anticheat = Group(name="anticheat", description=_("Anti-cheat findings for this server"))

    async def cog_load(self) -> None:
        await super().cog_load()
        if self.eventlistener:
            self.eventlistener.start_general_allowlist()

    async def cog_unload(self) -> None:
        task = getattr(self.eventlistener, 'general_startup_task', None)
        if task is not None and not task.done():
            task.cancel()
        await super().cog_unload()

    @anticheat.command(description=_("List the open anti-cheat findings of a server"))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    async def flags(self, interaction: discord.Interaction,
                    server: app_commands.Transform[Server, utils.ServerTransformer]):
        await interaction.response.defer(thinking=True, ephemeral=True)
        rows = await writes.list_open_flags(self.apool, server.name)
        if not rows:
            await interaction.followup.send(
                _("No open findings on {server}.").format(server=server.name), ephemeral=True)
            return
        embed = discord.Embed(
            title=_("Open anti-cheat findings"),
            description=_("Server: {server}").format(server=server.name),
            colour=discord.Colour.orange() if any(r['severity'] == 'critical' for r in rows)
            else discord.Colour.blue()
        )
        for row in rows:
            embed.add_field(
                name=f"{row['name'] or row['ucid']} · {row['severity']} · {row['score']:.2f}",
                value=(row['note'] or '')[:900] or _("no detail"),
                inline=False
            )
        await interaction.followup.send(embed=embed, ephemeral=True)

    def _can_decide(self, user) -> bool:
        allowed: set = set()
        for role_name in discord_buttons.decide_role_names():
            allowed.update(self.bot.roles.get(role_name, ()))
        return bool(allowed) and utils.check_roles(allowed, user)

    async def _finding_open(self, flag_id: int) -> bool:
        """True when the finding is still open or its state could not be read."""
        pool = getattr(self, "apool", None)
        if pool is None:
            return True
        try:
            status = await anticheat_flag_status(pool, flag_id)
        except Exception:
            log.exception("Anticheat: reading the state of finding %s failed", flag_id)
            return True
        return status == "open"

    @commands.Cog.listener()
    async def on_interaction(self, interaction: discord.Interaction):
        if interaction.type is not discord.InteractionType.component:
            return
        parsed = discord_buttons.parse_custom_id((interaction.data or {}).get("custom_id", ""))
        if parsed is None:
            return
        if not self._can_decide(interaction.user):
            await interaction.response.send_message(
                _("You are not allowed to decide anti-cheat findings."), ephemeral=True)
            return
        action, flag_id, ucid = parsed
        if not await self._finding_open(flag_id):
            await discord_buttons.remove_alert_buttons(interaction)
            return
        try:
            if action == "dismiss":
                await interaction.response.send_modal(discord_buttons.DismissModal(flag_id))
            elif action == "watch":
                await interaction.response.send_modal(
                    discord_buttons.watch_modal(flag_id, ucid))
            elif action == "ban":
                modal = discord_buttons.ban_modal(ucid)
                if modal is None:
                    await interaction.response.send_message(
                        _("The mission plugin is not available."), ephemeral=True)
                    return
                await interaction.response.send_modal(modal)
        except Exception:
            log.exception("Anticheat: opening the %s control for finding %s failed",
                          action, flag_id)
            try:
                if not interaction.response.is_done():
                    await interaction.response.send_message(
                        _("The action could not be opened."), ephemeral=True)
            except Exception:
                pass


async def setup(bot) -> None:
    await bot.add_cog(Anticheat(bot, AnticheatEventListener))
