import asyncio
import random

from core import EventListener, utils, Server, Report, Player, event
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .commands import MOTD


class MOTDListener(EventListener["MOTD"]):

    async def on_join(self, config: dict, server: Server, player: Player) -> str | None:
        if 'messages' in config:
            if config.get('random', False):
                cfg = random.choice(config['messages'])
                return await self.on_join(cfg, server, player)
            for cfg in config['messages']:
                message = await self.on_join(cfg, server, player)
                if message:
                    return message
            else:
                return None
        else:
            if 'recipients' in config:
                players = [p async for p in self.plugin.get_recipients(server, config)]
                if player not in players:
                    return None
            return utils.format_string(config['message'], server=server, player=player)

    async def on_birth(self, config: dict, server: Server, player: Player) -> tuple[str | None, dict | None]:
        if 'messages' in config:
            if config.get('random', False):
                cfg = random.choice(config['messages'])
                return await self.on_birth(cfg, server, player)
            for cfg in config['messages']:
                message, _ = await self.on_birth(cfg, server, player)
                if message:
                    return message, cfg
            else:
                return None, None
        else:
            message = None
            if 'recipients' in config:
                players = [p async for p in self.plugin.get_recipients(server, config)]
                if player not in players:
                    return None, None
            if 'message' in config:
                message = utils.format_string(config['message'], server=server, player=player)
            elif 'report' in config:
                report = Report(self.bot, self.plugin_name, config['report'])
                env = await report.render(server=server, player=player,
                                          guild=self.bot.guilds[0] if self.bot.guilds else None)
                message = utils.embed_to_simpletext(env.embed)
            return message, config

    @event(name="onMissionLoadEnd")
    async def onMissionLoadEnd(self, server: Server, _: dict) -> None:
        # make sure the config cache is re-read on mission changes
        self.plugin.get_config(server, use_cache=False)

    @event(name="onPlayerStart")
    async def onPlayerStart(self, server: Server, data: dict) -> None:
        async def _send_message(config: dict, server: Server, player: Player) -> None:
            msg = await self.on_join(config['on_join'], server, player)
            if msg:
                await player.sendChatMessage(msg)

        if data['id'] == 1 or 'ucid' not in data:
            return
        config = self.plugin.get_config(server)
        if config and 'on_join' in config:
            player = server.get_player(ucid=data['ucid'])
            if player:
                asyncio.create_task(_send_message(config, server, player))

    @event(name="onMissionEvent")
    async def onMissionEvent(self, server: Server, data: dict) -> None:
        def _send_message(message: str, server: Server, cfg: dict, player: Player) -> None:
            asyncio.create_task(self.plugin.send_message(message, server, cfg, player))

        config = self.plugin.get_config(server)
        if not config:
            return
        initiator = data.get('initiator') or {}
        name = initiator.get('name')
        if not name:
            return
        if data['eventName'] == 'S_EVENT_BIRTH' and 'on_birth' in config:
            player = server.get_player(name=name, active=True)
            if not player:
                # should never happen, just in case
                return
            message, cfg = await self.on_birth(config['on_birth'], server, player)
            if message and cfg:
                if 'delay' in cfg:
                    self.loop.call_later(cfg['delay'], _send_message, message, server, cfg, player)
                else:
                    _send_message(message, server, cfg, player)
