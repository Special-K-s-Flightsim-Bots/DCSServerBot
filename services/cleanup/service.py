import asyncio
import os

from core import ServiceRegistry, Service, utils, Instance
from datetime import timedelta, datetime
from discord.ext import tasks
from pathlib import Path
from services.bot import BotService
from services.servicebus import ServiceBus
from services.cron.actions import purge_channel

__all__ = ["CleanupService"]


@ServiceRegistry.register(depends_on=[ServiceBus])
class CleanupService(Service):

    def __init__(self, node):
        super().__init__(node=node, name="Cleanup")
        self._bot: BotService | None = None

    @property
    def bot(self) -> BotService | None:
        if not self._bot:
            self._bot = ServiceRegistry.get(BotService)
        return self._bot

    async def start(self, *args, **kwargs):
        await super().start()
        utils.safe_start(self.schedule)

    async def stop(self, *args, **kwargs):
        await utils.safe_cancel(self.schedule)
        await super().stop()

    async def switch(self, master: bool):
        await super().switch(master)
        self._bot = None

    async def do_directory_cleanup(self, instance: Instance, config: dict) -> None:

        async def check_and_delete(file_path: Path) -> None:
            try:
                file_mtime = await asyncio.to_thread(os.path.getmtime, file_path)
                if file_mtime < threshold_timestamp:
                    self.log.debug(f"  => {file_path.name} is older than {delete_after} days, deleting ...")
                    await asyncio.to_thread(utils.safe_rmtree, file_path)
            except FileNotFoundError:
                pass
            except Exception as ex:
                self.log.error(f"Could not delete {file_path}: {ex}")

        directory = Path(
            os.path.expandvars(utils.format_string(config['directory'], node=self.node, instance=instance)))
        delete_after = int(config.get('delete_after', 30))
        threshold_time = datetime.now() - timedelta(days=delete_after)
        threshold_timestamp = threshold_time.timestamp()
        patterns = config['pattern']
        recursive = config.get('recursive', False)
        if not isinstance(patterns, list):
            patterns = [patterns]
        tasks = []
        for pattern in patterns:
            search_pattern = f"**/{pattern}" if recursive else pattern
            # The scan runs on a worker thread so a slow or hung path cannot stall the event loop.
            matches = await asyncio.to_thread(lambda: list(directory.glob(search_pattern)))
            for file_path in matches:
                tasks.append(check_and_delete(file_path))
        await utils.run_parallel_nofail(*tasks)

    async def do_channel_cleanup(self, config: dict):
        try:
            await purge_channel(self.node, config['channel'], int(config.get('delete_after', 0)), config.get('ignore'))
        except Exception as ex:
            self.log.error(f"Could not purge channel {config['channel']}: {ex}")

    async def do_cleanup(self, instance: Instance | None = None) -> None:
        try:
            if instance:
                for name, config in self.get_config(instance.server).items():
                    self.log.debug(f"- Running cleanup for {name} ...")
                    if 'directory' in config:
                        await self.do_directory_cleanup(instance, config)
            elif self.node.master:
                for name, config in self.get_config().items():
                    if 'channel' in config:
                        self.log.debug(f"- Running channel cleanup ...")
                        await self.do_channel_cleanup(config)
        except Exception:
            self.log.exception("Error in cleanup:", exc_info=True)

    async def run(self):
        if not self.locals:
            return
        for instance in self.node.instances.values():
            asyncio.create_task(self.do_cleanup(instance))
        asyncio.create_task(self.do_cleanup())

    @tasks.loop(hours=12)
    async def schedule(self):
        await self.run()

    @schedule.before_loop
    async def before_schedule(self):
        if self.node.master:
            for i in range(10):
                if self.bot:
                    break
                await asyncio.sleep(1)
            if not self.bot or not self.bot.bot:
                return
            await self.bot.bot.wait_until_ready()
