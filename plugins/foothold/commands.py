from __future__ import annotations

from services.bot import DCSServerBot

from .listener import FootholdEventListener
from .report import Foothold

__all__ = ["Foothold", "FootholdEventListener"]


async def setup(bot: DCSServerBot):
    await bot.add_cog(Foothold(bot, FootholdEventListener))
