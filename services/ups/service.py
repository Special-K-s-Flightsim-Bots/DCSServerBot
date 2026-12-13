import asyncio

from core import Service, ServiceRegistry, Coalition, Status, utils
from discord.ext import tasks
from services.cron.actions import halt
from services.servicebus import ServiceBus

from .nut2 import PyNUTClient, PyNUTError


@ServiceRegistry.register(depends_on=[ServiceBus])
class UPSService(Service):
    def __init__(self, node):
        super().__init__(node=node, name="UPS")
        self.bus = ServiceRegistry.get(ServiceBus)
        self.on_battery = False

    async def start(self):
        if not self.get_config():
            return
        await super().start()
        utils.safe_start(self.monitoring)

    async def stop(self):
        await utils.safe_cancel(self.monitoring)
        await super().stop()

    @tasks.loop(minutes=1.0)
    async def monitoring(self):
        def get_ups_status() -> dict:
            client = PyNUTClient(
                host=config['host'],
                port=config.get('port', 3493),
                login=config.get('username'),
                password=config.get('password')
            )
            return client.list_vars(config['device'])

        # The whole tick is guarded: anything it raises is logged with its traceback and the
        # tick ends normally, so the next minute still runs. CancelledError is a BaseException
        # and deliberately not caught here — shutdown depends on it reaching the loop.
        try:
            config = self.get_config()
            if not config:
                return

            try:
                ups_status = await asyncio.to_thread(get_ups_status)
            except PyNUTError as ex:
                self.log.error(f"Error connecting to UPS on {config['host']}:{config.get('port', 3493)}: {ex}")
                return
            except Exception as ex:
                self.log.exception(f"Error obtaining UPS status from {config['host']}:"
                                   f"{config.get('port', 3493)}: {type(ex).__name__}: {ex}")
                return

            # A missing key is a protocol violation; a present-but-empty value is a valid
            # reply whose power state is simply unknown. The two are not the same branch.
            if 'ups.status' not in ups_status:
                self.log.error(f"UPS reply from {config['host']}:{config.get('port', 3493)} "
                               f"carries no 'ups.status': {ups_status!r}")
                return

            # ups.status is a whitespace-separated list of symbols ('OB DISCHRG', 'OL CHRG').
            status = str(ups_status['ups.status'] or '').strip()
            if not status:
                # Unknown state: on_battery keeps its previous value and no popup is sent, so an
                # unknown reply can never be read as "mains is back". Warned once per episode.
                if not getattr(self, '_status_unknown_logged', False):
                    self.log.warning(
                        f"UPS on {config['host']}:{config.get('port', 3493)} reports an empty "
                        f"'ups.status': power state is unknown, power-failure detection is "
                        f"inactive for this UPS.")
                    self._status_unknown_logged = True
                return
            self._status_unknown_logged = False

            if any(token in ('OB', 'LB', 'B') for token in status.split()):
                self.on_battery = True
                thresholds = {
                    "warn": 90,
                    "shutdown": 50,
                    "halt": 20
                } | config.get('thresholds', {})
                for what, charge in thresholds.items():
                    self.log.warning(f"UPS is running on battery and charge is below {what} threshold of {charge}!")
                    if charge < thresholds['warn']:
                        for server in self.bus.servers.values():
                            if not server.is_remote:
                                asyncio.create_task(server.sendPopupMessage(
                                    Coalition.ALL,
                                    "*** Attention ***\n"
                                    "Server PC has a power failure. Expect a shutdown at any minute!")
                                )
                    elif charge < thresholds['shutdown']:
                        for server in self.bus.servers.values():
                            if not server.is_remote and server.status in [Status.RUNNING, Status.PAUSED]:
                                asyncio.create_task(server.shutdown(force=True))
                    elif charge < thresholds['halt']:
                        await halt(self.node)
                        return
            elif self.on_battery:
                self.on_battery = False
                for server in self.bus.servers.values():
                    if not server.is_remote:
                        asyncio.create_task(server.sendPopupMessage(
                            Coalition.ALL,
                            "Power is back, happy flying!")
                        )
        except Exception as ex:
            self.log.exception(f"Error handling UPS status in the monitoring tick:"
                               f" {type(ex).__name__}: {ex}")
