import os
import discord
import psycopg
import re

from core import (utils, Plugin, PluginRequiredError, Report, PaginationReport, Server, command,
                  ValueNotInRange, ServiceRegistry, PluginInstallationError, get_translation, DEFAULT_TAG)
from datetime import datetime, timedelta, timezone
from discord import app_commands
from discord.ext import tasks
from discord.utils import MISSING
from pathlib import Path
from psycopg.errors import UniqueViolation
from services.bot import DCSServerBot
from services.monitoring import MonitoringService
from typing import Type

from .listener import MonitoringListener
from ..userstats.filter import StatisticsFilter, PeriodFilter, CampaignFilter, MissionFilter, PeriodTransformer, \
    SquadronFilter

from core.utils.yaml_helper import new_yaml

_ = get_translation(__name__.split('.')[1])

#: Default of ``stats_retention_days``: one month of server- and node-level samples.
STATS_RETENTION_DAYS = 30

#: The relations this plugin owns the lifecycle of. ``serverstats`` is created here, ``nodestats`` by
#: the admin plugin — the purge probes for it, an install without admin has no such table.
STATS_RELATIONS: tuple[str, ...] = ('serverstats', 'nodestats')

#: Rows one purge statement removes. A chunk keeps the DELETE's lock and its WAL burst small on a
#: table that is being inserted into at the same time.
PURGE_BATCH_SIZE = 10000

#: Batches one run may execute per relation. A first run on a huge backlog stops here instead of
#: holding the connection for hours; the rows left behind are counted and logged for the next run.
PURGE_MAX_BATCHES = 20


class ServerLoadFilter(PeriodFilter):

    def __init__(self, period: str = 'hour'):
        super().__init__(period)

    @staticmethod
    def list(bot: DCSServerBot) -> list[str]:
        return ['hour', 'day', 'week', 'month', 'today', 'yesterday']

    @staticmethod
    def supports(bot: DCSServerBot, period: str) -> bool:
        return (period and period.startswith('period:')) or period in ServerLoadFilter.list(bot) or '-' in period

    def filter(self, bot: DCSServerBot) -> str:
        if self.period == 'yesterday':
            return "DATE_TRUNC('day', time) = current_date - 1"
        elif self.period == 'today':
            return "DATE_TRUNC('day', time) = current_date"
        elif self.period in ServerLoadFilter.list(bot):
            return f"time > ((now() AT TIME ZONE 'utc') - interval '1 {self.period}')"
        elif '-' in self.period:
            start, end = self.period.split('-')
            start = start.strip()
            end = end.strip()
            # avoid SQL injection
            pattern = re.compile(r'^\d+\s+(month|week|day|hour|minute)s?$')
            if pattern.match(end):
                return f"time > ((now() AT TIME ZONE 'utc') - interval '{end}')"
            else:
                start = self.parse_date(start) if start else datetime(year=1970, month=1, day=1)
                end = self.parse_date(end) if end else datetime.now(tz=timezone.utc)
                return (f"time >= '{start.strftime('%Y-%m-%d %H:%M:%S')}'::TIMESTAMP AND "
                        f"COALESCE(time, (now() AT TIME ZONE 'utc')) <= '{end.strftime('%Y-%m-%d %H:%M:%S')}'")
        else:
            return "1 = 1"


class Monitoring(Plugin[MonitoringListener]):

    def __init__(self, bot: DCSServerBot, eventlistener: Type[MonitoringListener]):
        super().__init__(bot, eventlistener)
        self._service = None
        self.io_counters = {}
        self.net_io_counters = None

    async def cog_load(self) -> None:
        await super().cog_load()
        self.cleanup.add_exception_type(psycopg.DatabaseError)
        utils.safe_start(self.cleanup)

    async def cog_unload(self):
        await utils.safe_cancel(self.cleanup)
        await super().cog_unload()

    @property
    def service(self) -> MonitoringService:
        if self._service is None:
            self._service = ServiceRegistry.get(MonitoringService)
            if not self._service:
                raise PluginInstallationError(plugin=self.plugin_name, reason="MonitoringService not loaded!")
        return self._service

    async def install(self) -> bool:
        if await super().install():
            try:
                async with self.apool.connection() as conn:
                    cursor = await conn.execute("SELECT version FROM plugins WHERE plugin = 'serverstats'")
                    row = await cursor.fetchone()
                    if row:
                        await conn.execute("UPDATE plugins SET version = %s WHERE plugin = 'monitoring'",
                                           (row[0], ))
                        await conn.execute("DELETE FROM plugins WHERE plugin = 'serverstats'")
                        self.log.info("  => Migrating serverstats to monitoring. Restart triggered ...")
                        await self.node.restart()
                return True
            except UniqueViolation:
                pass
        return False

    async def migrate(self, new_version: str, conn: psycopg.AsyncConnection | None = None) -> None:
        if new_version == '3.3':
            # Check if we had serverstats loaded in main.yaml and if yes, remove it.
            config = os.path.join(self.node.config_dir, 'main.yaml')
            data = new_yaml().load(Path(config).read_text(encoding='utf-8'))
            if 'serverstats' in data.get('opt_plugins', []):
                data['opt_plugins'].remove('serverstats')
                if not data['opt_plugins']:
                    del data['opt_plugins']
                with open(config, mode='w', encoding='utf-8') as outfile:
                    new_yaml().dump(data, outfile)
            # Rewrite the configuration
            service_yaml = os.path.join(self.node.config_dir, 'services', 'monitoring.yaml')
            if os.path.exists(service_yaml):
                service = new_yaml().load(Path(service_yaml).read_text(encoding='utf-8'))
            else:
                service = {}
            for key, value in service.copy().items():
                if 'drive_warn_threshold' in value:
                    service[key].setdefault('thresholds', {}).update(
                        {
                            'Drive': {
                                'warn': value.get('drive_warn_threshold', 10),
                                'alert': value.get('drive_alert_threshold', 5)
                            }
                        }
                    )
                    service[key].pop('drive_warn_threshold', None)
                    service[key].pop('drive_alert_threshold', None)

            plugin_yaml = os.path.join(self.node.config_dir, 'plugins', 'serverstats.yaml')
            if os.path.exists(plugin_yaml):
                plugin = new_yaml().load(Path(plugin_yaml).read_text(encoding='utf-8'))
                for key, value in plugin.items():
                    if key not in service:
                        service[key] = {}
                    if 'min_fps' in value:
                        service[key].setdefault('thresholds', {}).update(
                            {
                                'FPS': {
                                    'min': value.get('min_fps', 30),
                                    'period': value.get('period', 5),
                                    'mentioning': value.get('mentioning', True),
                                    'message': value.get(
                                        'message',
                                        _('The FPS of server {server.name} are below {min_fps} '
                                          'for longer than {period} minutes!'))
                                }
                            }
                        )
                os.remove(plugin_yaml)
                self.locals = self.read_locals()
            if service:
                new_yaml().dump(service, Path(service_yaml).open('w', encoding='utf-8'))
                await ServiceRegistry.get(MonitoringService).stop()
                await ServiceRegistry.get(MonitoringService).start()

    def get_config(self, server: Server | None = None, *, plugin_name: str | None = None,
                   use_cache: bool | None = True) -> dict:
        if plugin_name:
            return super().get_config(server, plugin_name=plugin_name, use_cache=use_cache)
        return self.service.get_config(server)

    async def display_report(self, interaction: discord.Interaction, schema: str, period: str | StatisticsFilter,
                             server: Server, ephemeral: bool):
        await interaction.response.defer(ephemeral=ephemeral)
        report = Report(self.bot, self.plugin_name, schema)
        env = await report.render(period=period, server_name=server.name, node=server.node.name)
        try:
            file = discord.File(fp=env.buffer, filename=env.filename) if env.filename else MISSING
            await interaction.followup.send(embed=env.embed, file=file, ephemeral=ephemeral)
        finally:
            if env.buffer:
                env.buffer.close()

    @command(description=_('Displays the load of your DCS servers'))
    @app_commands.guild_only()
    @utils.app_has_role('DCS Admin')
    @app_commands.rename(_server="server")
    async def serverload(self, interaction: discord.Interaction,
                         _server: app_commands.Transform[Server, utils.ServerTransformer] | None = None,
                         period: app_commands.Transform[
                             StatisticsFilter, PeriodTransformer(flt=[ServerLoadFilter])] = ServerLoadFilter(),
                         ):
        try:
            ephemeral = utils.get_ephemeral(interaction)
            if _server:
                await self.display_report(interaction, 'serverload.json', period, _server, ephemeral=ephemeral)
            else:
                await interaction.response.defer(ephemeral=ephemeral)
                report = PaginationReport(interaction, self.plugin_name, 'serverload.json')
                await report.render(period=period, server_name=None)
        except ValueNotInRange as ex:
            await interaction.followup.send(ex, ephemeral=utils.get_ephemeral(interaction))

    @command(description=_('Shows servers statistics'))
    @app_commands.guild_only()
    @utils.app_has_role('Admin')
    @app_commands.rename(_server="server")
    @app_commands.describe(period='Select one of the default periods or enter the name of a campaign or a mission')
    async def serverstats(self, interaction: discord.Interaction,
                          _server: app_commands.Transform[Server, utils.ServerTransformer] | None,
                          period: app_commands.Transform[
                              StatisticsFilter, PeriodTransformer(
                                  flt=[PeriodFilter, CampaignFilter, MissionFilter, SquadronFilter]
                              )] = PeriodFilter('month')):
        try:
            ephemeral = utils.get_ephemeral(interaction)
            if _server:
                await self.display_report(interaction, 'serverstats.json', period, _server, ephemeral=ephemeral)
            else:
                await interaction.response.defer(ephemeral=ephemeral)
                report = PaginationReport(interaction, self.plugin_name, 'serverstats.json')
                await report.render(period=period, server_name=None)
        except ValueNotInRange as ex:
            await interaction.followup.send(ex, ephemeral=utils.get_ephemeral(interaction))

    def stats_retention_days(self) -> int:
        """``stats_retention_days`` of ``config/plugins/monitoring.yaml``, :data:`STATS_RETENTION_DAYS` if unset.

        A value that is not a positive whole number is reported and replaced by the default: a purge
        that cannot read its retention must not delete more than the default allows.
        """
        raw = (self.locals.get(DEFAULT_TAG) or {}).get('stats_retention_days', STATS_RETENTION_DAYS)
        try:
            days = int(raw)
        except (TypeError, ValueError):
            self.log.warning('stats_retention_days is not a whole number (%r), using %d days.',
                             raw, STATS_RETENTION_DAYS)
            return STATS_RETENTION_DAYS
        if days < 1:
            self.log.warning('stats_retention_days is below 1 (%r), using 1 day.', raw)
            return 1
        return days

    def stats_cutoff(self) -> datetime:
        """The newest ``time`` the purge keeps: the retention in days before now.

        ``serverstats`` and ``nodestats`` store ``TIMESTAMP`` values written in UTC, so the value is
        naive: an aware datetime would be converted on comparison to the session's time zone and
        move the boundary by its offset.
        """
        return datetime.now(tz=timezone.utc).replace(tzinfo=None) - timedelta(days=self.stats_retention_days())

    async def purge_relation(self, conn: psycopg.AsyncConnection, relation: str, cutoff: datetime) -> int:
        """Delete the rows of *relation* older than *cutoff* in batches; return how many went.

        Each statement removes at most :data:`PURGE_BATCH_SIZE` rows by ``ctid``. The loop stops at
        the first batch that deletes nothing — the backlog is drained — and otherwise after
        :data:`PURGE_MAX_BATCHES` batches, where the rows still older than *cutoff* are counted and
        logged so the next run can be sized against what is left.
        """
        if relation not in STATS_RELATIONS:
            raise ValueError(f'{relation} is not a stats relation ({", ".join(STATS_RELATIONS)})')
        deleted = 0
        for _ in range(PURGE_MAX_BATCHES):
            cursor = await conn.execute(
                f'DELETE FROM {relation} WHERE ctid IN ('
                f'SELECT ctid FROM {relation} WHERE time < %s LIMIT {PURGE_BATCH_SIZE})', (cutoff, ))
            batch = cursor.rowcount or 0
            deleted += batch
            if not batch:
                return deleted
        cursor = await conn.execute(f'SELECT COUNT(*) FROM {relation} WHERE time < %s', (cutoff, ))
        remaining = (await cursor.fetchone())[0]
        self.log.info('%s: stopped after %d batches, %d rows deleted, %d rows older than %s left for '
                      'the next run.', relation, PURGE_MAX_BATCHES, deleted, remaining, cutoff)
        return deleted

    async def existing_stats_relations(self, conn: psycopg.AsyncConnection) -> list[str]:
        """The stats relations this database actually has, in :data:`STATS_RELATIONS` order."""
        cursor = await conn.execute(
            'SELECT ' + ', '.join("to_regclass(%s) IS NOT NULL" for _ in STATS_RELATIONS), STATS_RELATIONS)
        row = await cursor.fetchone()
        return [relation for relation, present in zip(STATS_RELATIONS, row) if present]

    async def purge_stats(self, conn: psycopg.AsyncConnection) -> dict[str, int]:
        """Hold every stats relation to the configured retention, in batches.

        The relations a batch removed rows from are ``ANALYZE``d afterwards, named one by one: the
        purge changes the row count by a month of samples, so the plans are stale the moment it
        commits and autovacuum's own threshold is far away. A relation nothing was deleted from is
        not analysed, and nothing is analysed when the pass was a no-op.
        """
        cutoff = self.stats_cutoff()
        deleted = {relation: await self.purge_relation(conn, relation, cutoff)
                   for relation in await self.existing_stats_relations(conn)}
        touched = [relation for relation, rows in deleted.items() if rows]
        if not touched:
            return deleted
        self.log.info('Stats purge: %s.', ', '.join(f'{deleted[r]} rows from {r}' for r in touched))
        await self.analyze_relations(conn, *touched)
        return deleted

    @tasks.loop(hours=12.0)
    async def cleanup(self):
        """Retention job: ``serverstats`` and ``nodestats`` batched down, then the shrunken ones analysed."""
        async with self.apool.connection() as conn:
            await self.purge_stats(conn)


async def setup(bot: DCSServerBot):
    if 'userstats' not in bot.plugins:
        raise PluginRequiredError('userstats')
    await bot.add_cog(Monitoring(bot, MonitoringListener))
