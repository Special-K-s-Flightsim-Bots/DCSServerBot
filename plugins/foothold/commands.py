from __future__ import annotations

from core import Plugin
from services.bot import DCSServerBot

from .listener import FootholdEventListener


class Foothold(Plugin[FootholdEventListener]):
    """Optional plugin for the Foothold mission manager.

    Version 0.1 ships the loadable plugin skeleton and the framework-free config document
    model in :mod:`plugins.foothold.configdoc`. It registers no slash commands, no database
    tables and no DCS Lua bridge yet. The plugin boots without a ``foothold.yaml`` file.
    """


async def setup(bot: DCSServerBot):
    await bot.add_cog(Foothold(bot, FootholdEventListener))
