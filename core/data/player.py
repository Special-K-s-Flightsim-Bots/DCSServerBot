from __future__ import annotations

import asyncio
import discord

from core import utils
from core.data.dataobject import DataObject, DataObjectFactory
from core.data.const import Side, Coalition
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, AsyncGenerator
from typing_extensions import override

from core.services.registry import ServiceRegistry

if TYPE_CHECKING:
    from .server import Server
    from services.bot import DCSServerBot

__all__ = ["Player"]

#: Seconds between two looks for the screenshot a server was asked to take.
SCREENSHOT_POLL_SECONDS = 1


@dataclass
@DataObjectFactory.register()
class Player(DataObject):
    server: Server = field(compare=False)
    id: int = field(compare=False)
    active: bool = field(compare=False)
    side: Side = field(compare=False)
    ucid: str
    ipaddr: str
    connected: bool = field(compare=False, default=True, init=False)
    banned: bool = field(compare=False, default=False, init=False)
    slot: int = field(compare=False, default=0)
    sub_slot: int = field(compare=False, default=0)
    unit_callsign: str = field(compare=False, default='')
    unit_id: int = field(compare=False, default=0)
    unit_name: str = field(compare=False, default='')
    unit_display_name: str = field(compare=False, default='')
    unit_type: str = field(compare=False, default='Planes')
    unit_category: str = field(compare=False, default='')
    group_id: int = field(compare=False, default=0)
    group_name: str = field(compare=False, default='')
    _member: discord.Member | None = field(compare=False, repr=False, default=None, init=False)
    _verified: bool = field(compare=False, default=False)
    coalition: Coalition | None = field(compare=False, default=None)
    _watchlist: bool = field(compare=False, default=False)
    _vip: bool = field(compare=False, default=False)
    bot: DCSServerBot = field(compare=False, repr=False, init=False)
    pending: bool = field(compare=False, default=False)
    _muted: bool = field(compare=False, default=False)

    @override
    def __post_init__(self):
        from services.bot import BotService

        super().__post_init__()
        self.bot = ServiceRegistry.get(BotService).bot
        if self.id == 1:
            self.active = False

    async def prep(self) -> Player:
        if self.id == 1:
            return self

        lock_time = self.server.locals.get('coalitions', {}).get('lock_time', '1 day')
        self._member = await self.bot.get_member_by_ucid(self.ucid)
        async with self.apool.connection() as conn:
            # add new players to the database
            await conn.execute("""
                INSERT INTO players (ucid, discord_id, name, last_seen) 
                VALUES (%s, -1, %s, (now() AT TIME ZONE 'utc')) 
                ON CONFLICT (ucid) DO UPDATE SET name=excluded.name, last_seen=excluded.last_seen
                """, (self.ucid, self.name))
            # get the player information
            cursor = await conn.execute(f"""
                SELECT DISTINCT p.discord_id, 
                       CASE WHEN b.ucid IS NOT NULL THEN TRUE ELSE FALSE END AS banned, 
                       p.manual, 
                       c.coalition, 
                       CASE WHEN w.player_ucid IS NOT NULL THEN TRUE ELSE FALSE END AS watchlict, 
                       p.vip,
                       p.muted 
                FROM players p 
                LEFT OUTER JOIN bans b ON p.ucid = b.ucid 
                     AND (b.server_name IS NULL OR b.server_name = %s)
                     AND (
                         b.banned_until IS NULL
                         OR b.banned_until >= (now() AT TIME ZONE 'utc')
                     )
                LEFT OUTER JOIN coalitions c 
                     ON p.ucid = c.player_ucid 
                     AND c.server_name = %s 
                     AND c.coalition_join > (NOW() AT TIME ZONE 'UTC' - interval '{lock_time}')
                LEFT OUTER JOIN watchlist w ON p.ucid = w.player_ucid
                WHERE p.ucid = %s 
            """, (self.server.name, self.server.name, self.ucid))
            # existing member found?
            row = await cursor.fetchone()
            if row:
                if self._member:
                    # special handling for discord-less bots
                    if isinstance(self._member, discord.Member):
                        self._verified = row[2]
                    else:
                        self._verified = True
                self.banned = row[1]
                if row[3]:
                    self.coalition = Coalition(row[3])
                self._watchlist = row[4]
                self._vip = row[5]
                self._muted = row[6]
            else:
                rules = self.server.locals.get('rules')
                if rules:
                    await conn.execute("""
                        INSERT INTO messages (sender, player_ucid, message, ack) 
                        VALUES (%s, %s, %s, %s)
                    """, (self.server.locals.get('server_user', 'Admin'), self.ucid, rules,
                          self.server.locals.get('accept_rules_on_join', False)))

        # if automatch is enabled, try to match the user
        if not self.member and self.bot.locals.get('automatch', False):
            discord_user = await self.bot.match_user({"ucid": self.ucid, "name": self.name})
            if discord_user:
                self.member = discord_user
        return self

    def is_active(self) -> bool:
        return self.active

    def is_connected(self) -> bool:
        return self.connected

    def is_multicrew(self) -> bool:
        return self.sub_slot != 0

    def is_banned(self) -> bool:
        return self.banned

    @property
    def member(self) -> discord.Member | None:
        return self._member

    @member.setter
    def member(self, member: discord.Member) -> None:
        if member != self._member:
            asyncio.create_task(self.update_member(member))
            self._member = member

    async def update_member(self, member: discord.Member) -> None:
        async with self.apool.connection() as conn:
            await conn.execute('UPDATE players SET discord_id = %s WHERE ucid = %s',
                               (member.id if member else -1, self.ucid))

    @property
    def verified(self) -> bool:
        return self._verified

    @verified.setter
    def verified(self, verified: bool) -> None:
        if verified == self._verified:
            return
        asyncio.create_task(self.update_verified(verified))
        self._verified = verified

    async def update_verified(self, verified: bool) -> None:
        if not self.member:
            return
        async with self.apool.connection() as conn:
            await conn.execute('UPDATE players SET manual = %s WHERE ucid = %s', (verified, self.ucid))
            if verified:
                # delete all old automated links (this will delete the token also)
                await conn.execute("DELETE FROM players WHERE ucid = %s AND manual = FALSE", (self.ucid,))
                await conn.execute("DELETE FROM players WHERE discord_id = %s AND length(ucid) = 4",
                                   (self.member.id,))
                await conn.execute("UPDATE players SET discord_id = -1 WHERE discord_id = %s AND manual = FALSE",
                                   (self.member.id,))

    @property
    def watchlist(self) -> bool:
        return self._watchlist

    @property
    def vip(self) -> bool:
        return self._vip

    @vip.setter
    def vip(self, vip: bool):
        asyncio.create_task(self.update_vip(vip))
        self._vip = vip

    async def update_vip(self, vip: bool) -> None:
        async with self.apool.connection() as conn:
            await conn.execute('UPDATE players SET vip = %s WHERE ucid = %s', (vip, self.ucid))

    @property
    def display_name(self) -> str:
        return utils.escape_string(self.name)

    async def update(self, data: dict):
        async with self.apool.connection() as conn:
            if 'id' in data:
                # a net id is reissued to the next connection: claim the new one, release the old
                previous_id = self.id
                if self.id != data['id']:
                    self.id = data['id']
                self.server.register_player_id(self, previous_id)
            if 'active' in data:
                self.active = data['active']
            if 'name' in data and self.name != data['name']:
                self.name = data['name']
                await conn.execute('UPDATE players SET name = %s WHERE ucid = %s', (self.name, self.ucid))
            if 'side' in data:
                self.side = Side(data['side'])
            if 'slot' in data:
                self.slot = int(data['slot'])
            if 'sub_slot' in data:
                self.sub_slot = data['sub_slot']
            if 'unit_callsign' in data:
                self.unit_callsign = data['unit_callsign']
            if 'unit_id' in data:
                self.unit_id = data['unit_id']
            if 'unit_name' in data:
                self.unit_name = data['unit_name']
            if 'unit_type' in data and data['unit_type'] != self.unit_type:
                self.unit_type = data['unit_type']
                # we changed the slot in the slot menu, but we are not in the plane yet
                self.pending = True
            if 'unit_category' in data:
                self.unit_category = data['unit_category']
            if 'group_name' in data:
                self.group_name = data['group_name']
            if 'group_id' in data:
                self.group_id = data['group_id']
            if 'unit_display_name' in data:
                self.unit_display_name = data['unit_display_name']
            if 'ipaddr' in data:
                self.ipaddr = data['ipaddr']
            await conn.execute("""
                UPDATE players SET last_seen = (now() AT TIME ZONE 'utc') 
                WHERE ucid = %s
            """, (self.ucid, ))
        # a callsign belongs to one pilot: drop records of the same name held by other accounts
        self.server.evict_name_collision(self)

    def has_discord_roles(self, roles: list[str | int]) -> bool:
        valid_roles = []
        for role in roles:
            valid_roles.extend(self.bot.roles[role])
        return self.verified and self._member is not None and utils.check_roles(set(valid_roles), self._member)

    async def sendChatMessage(self, message: str, sender: str = None):
        async def message_lines(m: str) -> AsyncGenerator[str, None]:
            for line in m.splitlines():
                yield line

        async for msg in message_lines(message):
            await self.server.send_to_dcs({
                "command": "sendChatMessage",
                "to": self.id,
                "from": sender,
                "message": msg
            })

    async def sendUserMessage(self, message: str, timeout: int | None = -1):
        asyncio.create_task(self.sendPopupMessage(message, timeout))
        asyncio.create_task(self.sendChatMessage(message))

    async def sendPopupMessage(self, message: str, timeout: int | None = -1, sender: str = None):
        if timeout == -1:
            timeout = self.server.locals.get('message_timeout', 10)
        await self.server.send_to_dcs({
                "command": "sendPopupMessage",
                "from": sender,
                "to": "unit",
                "id": self.unit_name,
                "message": message,
                "time": timeout
        })

    async def playSound(self, sound: str):
        await self.server.send_to_dcs({
            "command": "playSound",
            "to": "unit",
            "id": self.unit_name,
            "sound": sound
        })

    async def add_role(self, role: str | int):
        if not self.member or not role:
            return
        try:
            _role = self.bot.get_role(role)
            if not _role:
                self.log.error(f'Role {role} not found!')
                return
            await self.member.add_roles(_role)
        except discord.Forbidden:
            await self.bot.audit('permission "Manage Roles" missing.', user=self.bot.member)
        except discord.DiscordException as ex:
            self.log.error(f"Error while adding role {role}: {ex}")

    async def remove_role(self, role: str | int):
        if not self.member or not role:
            return
        try:
            _role = self.bot.get_role(role)
            if not _role:
                self.log.error(f'Role {role} not found!')
                return
            await self.member.remove_roles(_role)
        except discord.Forbidden:
            await self.bot.audit('permission "Manage Roles" missing.', user=self.bot.member)
        except discord.DiscordException as ex:
            self.log.error(f"Error while removing role {role}: {ex}")

    def check_exemptions(self, exemptions: dict | list) -> bool:
        def _check_exemption(exemption: dict) -> bool:
            if 'ucid' in exemption:
                if not isinstance(exemption['ucid'], list):
                    ucids = [exemption['ucid']]
                else:
                    ucids = exemption['ucid']
                if self.ucid in ucids:
                    return True
            if 'discord' in exemption:
                if not self.member:
                    return False
                if not isinstance(exemption['discord'], list):
                    roles = [exemption['discord']]
                else:
                    roles = exemption['discord']
                if utils.check_roles(roles, self.member):
                    return True
            if 'side' in exemption:
                if self.side.name.lower() == exemption['side'].lower():
                    return True
            return False

        if isinstance(exemptions, list):
            ret = False
            for exemption in exemptions:
                ret = _check_exemption(exemption) | ret
        else:
            ret = _check_exemption(exemptions)
        return ret

    async def makeScreenshot(self) -> None:
        await self.server.send_to_dcs({
            "command": "makeScreenshot",
            "id": self.id
        })

    async def getScreenshots(self) -> list[str]:
        data = await self.server.send_to_dcs_sync({
            "command": "getScreenshots",
            "id": self.id
        }, timeout=120)
        if not data:
            return []
        return data.get('screens', [])

    async def take_screenshot(self, timeout: int = 10) -> str | None:
        """Ask the server for a screenshot and return the key of the NEW file, or ``None``.

        Freshness is the list difference between the screenshots before and after the request,
        never a position: DCS owns the order of ``screens`` and a late capture from an earlier
        request is still listed. The returned key carries the ``/screenshots/`` prefix that DCS
        2.9.11+ omits.
        """
        before = await self.getScreenshots()
        await self.makeScreenshot()
        for _ in range(timeout):
            await asyncio.sleep(SCREENSHOT_POLL_SECONDS)
            after = await self.getScreenshots()
            fresh = [screen for screen in after if screen not in before]
            if fresh:
                key = fresh[-1]
                if 'screenshots' not in key:
                    key = '/screenshots/' + key
                return key
        return None

    async def deleteScreenshot(self, key: str) -> None:
        await self.server.send_to_dcs({
            "command": "deleteScreenshot",
            "id": self.id,
            "key": key
        })

    async def lock(self) -> None:
        await self.server.send_to_dcs({
            "command": "lock_player",
            "ucid": self.ucid
        })

    async def unlock(self) -> None:
        await self.server.send_to_dcs({
            "command": "unlock_player",
            "ucid": self.ucid
        })

    def update_muted(self, muted: bool) -> None:
        self._muted = muted
        with self.pool.connection() as conn:
            conn.execute('UPDATE players SET muted = %s WHERE ucid = %s', (muted, self.ucid))

    async def mute(self) -> None:
        await self.server.send_to_dcs({
            "command": "mute_player",
            "ucid": self.ucid
        })
        if not self._muted:
            self.update_muted(True)

    async def unmute(self) -> None:
        await self.server.send_to_dcs({
            "command": "unmute_player",
            "ucid": self.ucid
        })
        if self._muted:
            self.update_muted(False)

    @property
    def muted(self) -> bool:
        return self._muted
