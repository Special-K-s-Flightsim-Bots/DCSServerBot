from __future__ import annotations

import discord
from discord.ext import commands

from core import ServerUploadHandler
from services.bot import DCSServerBot

from . import missions
from .listener import FootholdEventListener
from .report import Foothold
from .upload import (CONFIG_UPLOAD_PATTERN, FootholdConfigUploadHandler, _delete_message,
                     is_config_upload)

__all__ = ["Foothold", "FootholdConfigUpload", "FootholdEventListener"]

NON_MEMBER_SENTENCE = "You need to be a member of the Discord server to upload files."


class FootholdConfigUpload(commands.Cog):
    """Upload Foothold Config .lua files through Discord into a server's Saves folder."""

    def __init__(self, bot: DCSServerBot, plugin: Foothold):
        super().__init__()
        self.bot = bot
        self.plugin = plugin
        self.log = plugin.log

    async def on_ready(self) -> None:
        """The bot awaits on_ready() on every registered cog; this uploader has no startup work."""
        return None

    def _uploads(self, server) -> dict:
        config = self.plugin.get_config(server)
        uploads = config.get("uploads") if isinstance(config, dict) else None
        return uploads if isinstance(uploads, dict) else {}

    def _server_by_instance(self, instance_name: str, node_name: str | None = None):
        for server in self.bot.servers.values():
            if server.instance.name != instance_name:
                continue
            if node_name is not None and getattr(server.node, "name", None) != node_name:
                continue
            return server
        return None

    async def _resolve_server(self, message: discord.Message):
        """Resolve the target server from an uploads.channel mapping, else get_server()."""
        channel_id = message.channel.id
        for node_name, node in (self.plugin.locals or {}).items():
            if node_name in ("commands", "chat_commands") or not isinstance(node, dict):
                continue
            if node_name == "DEFAULT":
                channel = (node.get("uploads") or {}).get("channel")
                if channel and channel == channel_id:
                    return await self._get_server(message, channel_id=channel)
            elif "uploads" in node:
                channel = (node.get("uploads") or {}).get("channel")
                if channel and channel == channel_id:
                    server = self._server_by_instance(node_name)
                    if server:
                        return server
            else:
                for instance_name, instance in node.items():
                    if not isinstance(instance, dict):
                        continue
                    channel = (instance.get("uploads") or {}).get("channel")
                    if channel and channel == channel_id:
                        server = self._server_by_instance(instance_name, node_name=node_name)
                        if server:
                            return server
        return await self._get_server(message)

    async def _get_server(self, message: discord.Message, **kwargs):
        server = await ServerUploadHandler.get_server(message, **kwargs)
        if isinstance(server, list):
            server = server[0] if len(server) == 1 else None
        return server

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.attachments:
            return
        attachments = [att for att in message.attachments if is_config_upload(att.filename)]
        if not attachments:
            return
        if not isinstance(message.author, discord.Member):
            member = await self.bot.get_member(message.author.id)
            if not member:
                await message.channel.send(NON_MEMBER_SENTENCE)
                await _delete_message(message)
                return
            message.author = member
        server = await self._resolve_server(message)
        if not server:
            return
        uploads = self._uploads(server)
        roles = uploads.get("discord", self.bot.roles['DCS Admin'])
        if not ServerUploadHandler.is_valid(message, [CONFIG_UPLOAD_PATTERN.pattern], roles=roles):
            return
        if not uploads.get("enabled", True):
            self.log.warning("Foothold Config upload is disabled!")
            return

        handler = FootholdConfigUploadHandler(self.plugin, server, message,
                                              [CONFIG_UPLOAD_PATTERN.pattern])
        await handler.upload(attachments=attachments)


async def setup(bot: DCSServerBot):
    plugin = Foothold(bot, FootholdEventListener)
    await bot.add_cog(plugin)
    await missions.start_badge_session(tuple(bot.servers.values()))
    await bot.add_cog(FootholdConfigUpload(bot, plugin))
