from __future__ import annotations

import discord

from core import Group, Plugin, Server, get_translation, utils
from discord import app_commands
from typing import Type

from . import writes
from .listener import AnticheatEventListener

_ = get_translation(__name__.split('.')[1])


class Anticheat(Plugin[AnticheatEventListener]):
    """Collects behavioural evidence about players and surfaces it for review.

    Nothing here sanctions anybody: detections are recorded, and a decision is a human act.
    """

    anticheat = Group(name="anticheat", description=_("Anti-cheat findings for this server"))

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


async def setup(bot) -> None:
    await bot.add_cog(Anticheat(bot, AnticheatEventListener))
