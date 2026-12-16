from __future__ import annotations

import asyncio
import ipaddress
import math
import os
import re
import shlex
import socket
import psutil
import subprocess
import sys
import time

from core import Status, Server, utils, proxy, Node, Port, PortType
from core.services.base import Service
from core.services.registry import ServiceRegistry
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from discord.ext import tasks
from typing import cast, Iterator

from ..servicebus import ServiceBus
from ..bot import BotService
from .portstats import collect_port_stats, collect_udp_source_ips, _get_tcp_player_ips, PortStats, UdpCapture

__all__ = [
    "FirewallService"
]


@dataclass(frozen=True)
class PortTarget:
    """One monitored port and the label its port_traffic rows carry."""
    label: str
    port: int
    protocols: tuple[str, ...]
    kind: str               # 'game' | 'web' | 'extension'
    server_name: str | None


@dataclass(frozen=True)
class NodeBwReading:
    """One node-wide bandwidth tick: what was read and what decided it."""
    total: int                      # inbound bytes/sec over the resolved adapters
    rates: dict[str, float]         # adapter name -> that adapter's bytes/sec
    floor: float                    # the rate an anomaly had to exceed
    floor_note: str                 # which of the floor's terms set it


# Defaults per port kind for every per-port threshold. A value in
# ddos_detection[<key>] overrides the kind default for all ports, and
# ddos_detection['port_overrides'][<port>][<key>] overrides both.
PORT_KIND_DEFAULTS: dict[str, dict[str, float]] = {
    'game': {
        'min_samples': 30,
        'threshold_sigma': 3.0,
        'consecutive_ticks': 3,
        'recovery_ticks': 5,
        'min_excess_conns': 10,
        'min_non_player_ips': 10,
        'min_abs_bytes_per_sec': 4 * 1024 * 1024,
    },
    'web': {
        'min_samples': 30,
        'threshold_sigma': 3.0,
        'consecutive_ticks': 3,
        'recovery_ticks': 5,
        'min_abs_bytes_per_sec': 8 * 1024 * 1024,
    },
    'extension': {
        'min_samples': 30,
        'threshold_sigma': 3.0,
        'consecutive_ticks': 3,
        'recovery_ticks': 5,
        'min_abs_bytes_per_sec': 4 * 1024 * 1024,
    },
}

# Which checks a port kind takes part in. Web ports carry bytes only: a browser
# opens several parallel connections per page and `players` has no meaning on
# an HTTP port, so the connection-based checks would fire on normal use.
PORT_KIND_CHECKS: dict[str, set[str]] = {
    'game': {'connections', 'udp_flood', 'per_ip'},
    'web': set(),
    'extension': set(),
}

# Ticks a signal must stay anomalous, with no firewall block applied against it,
# before its level is folded into the baseline as the new normal. A level that
# steps up and stays up is the new normal; a blocked signal is an attack and
# never migrates, because folding it would teach the baseline to accept attacks.
# Shorter anomalous runs keep the old centre and keep alerting.
BASELINE_MIGRATION_TICKS = 15

# ddos_detection keys an earlier release carried and this one does not. A key
# here is ACCEPTED and DROPPED, never read: a firewall.yaml written for that
# release keeps loading, the log names it once per process, and save_config
# writes the config back without it. It stays in the schema so an old file is
# not refused for carrying it.
RETIRED_DDOS_KEYS: tuple[str, ...] = ('node_block',)

# The public address the egress route is resolved against. No packet is sent:
# connect() on a UDP socket only picks the route and fills in the local address.
EGRESS_PROBE_ADDRESS = ('1.1.1.1', 53)

# A node-wide rate must also be this multiple of the baseline mean before it
# counts as anomalous, so a near-zero spread cannot call a modest burst "3σ".
NODE_BW_RATE_MULTIPLE = 2.0

# A per-port byte rate must also clear this multiple of that port's learned
# mean: the effective floor is max(absolute floor, ratio x mean), so a fixed
# byte figure alone cannot call a busy-but-normal port an attack.
BYTE_RATE_MEAN_RATIO = 2.0

# Lifetime of an automatic per-IP block. An expired entry has its firewall rule
# lifted through the helper's unblock_ip command, the same way a manual lift does.
AUTO_BLOCK_TTL_HOURS = 24

# The persistent firewall rule the manual blacklist and the automatic blocks
# share. It carries addresses only — no owner and no time — so the ddos_blocks
# table is what tells an automatic block from a manual one.
BLOCK_RULE_NAME = 'DCS-blocked'

# Consecutive failed attempts after which one ERROR names a lift that never
# landed, together with the command that clears it. The lift keeps being
# retried; the ERROR is written once per key.
PENDING_LIFT_ALERT_ATTEMPTS = 5


def _helper_marker(response: str) -> str:
    """
    The structured marker of a helper answer: the token after OK/ERROR.

    `OK ALREADY_BLOCKED ...` answers 'ALREADY_BLOCKED', a plain `OK message`
    answers 'message'. An empty answer answers ''.
    """
    parts = response.split(None, 2)
    return parts[1] if len(parts) > 1 else ''


def _as_utc(value: datetime) -> datetime:
    """A stored timestamp as an aware UTC datetime (PostgreSQL returns it naive)."""
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


# The retired keys already named in the log, so one config does not warn per node.
_RETIRED_KEYS_LOGGED: set[str] = set()


def _config_blocks(config: dict) -> Iterator[dict]:
    """
    Every instance block of a service config: the DEFAULT block and one per instance.

    A service config is DEFAULT -> block, or node -> instance -> block; both
    levels are walked so a block anywhere in the file is found.
    """
    for value in config.values():
        if not isinstance(value, dict):
            continue
        yield value
        for nested in value.values():
            if isinstance(nested, dict):
                yield nested


def _egress_address(probe: tuple[str, int] = EGRESS_PROBE_ADDRESS) -> str | None:
    """The local address a route to `probe` uses, or None when there is no route."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(probe)
            return sock.getsockname()[0]
        except OSError:
            return None


def _is_wan_address(address: str) -> bool:
    """True when an address can carry internet traffic: no loopback, link-local, unspecified."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified)


def _wan_interfaces(addrs: dict) -> dict[str, list[str]]:
    """Adapter name -> its IPv4 addresses that are worth reading, by ADDRESS not by name."""
    usable: dict[str, list[str]] = {}
    for name, entries in addrs.items():
        addresses = [entry.address for entry in entries
                     if entry.family == socket.AF_INET and _is_wan_address(entry.address)]
        if addresses:
            usable[name] = addresses
    return usable


def resolve_bandwidth_interfaces(configured: list[str] | None, addrs: dict,
                                 egress: str | None) -> tuple[list[str], list[str]]:
    """
    Resolve the adapters the node-wide bandwidth signal reads.

    Returns (names, missing). `missing` lists configured names this node does not
    have; the caller warns once with the adapters that do exist, and an empty
    `names` disables the signal entirely — a reading from the wrong adapter is
    worse than no reading. A configured name is read as given (the operator named
    it); with nothing configured the adapter carrying the egress address is read,
    and every adapter with a WAN address when the route cannot be resolved.
    """
    usable = _wan_interfaces(addrs)
    if configured:
        missing = [name for name in configured if name not in addrs]
        names = [name for name in configured if name in addrs]
        return names, missing
    if egress:
        carriers = [name for name, addresses in usable.items() if egress in addresses]
        if carriers:
            return carriers, []
    return sorted(usable), []


@ServiceRegistry.register(plugin="firewall", depends_on=[ServiceBus, BotService])
class FirewallService(Service):

    def __init__(self, node):
        super().__init__(node, name="Firewall")
        self.bus = None
        self._bot = None
        # Port traffic baselines: key = (server_name, port, protocol)
        # value = dict with running mean, variance (Welford), count
        self._port_baselines: dict[tuple[str, int, str], dict] = {}
        self._port_alert_cooldown: dict[tuple[str, int, str], datetime] = {}
        # Consecutive anomaly counters: key = (server_name, port, protocol)
        self._port_anomaly_streak: dict[tuple[str, int, str], int] = {}
        # DDoS state: key = (server_name, port, protocol) → True if currently under attack
        self._port_ddos_active: dict[tuple[str, int, str], bool] = {}
        # Blocks an owner holds: key = (server_name, port, protocol) →
        # 'manual' | 'simulation'. Only that owner lifts one; a key with no
        # mark was applied by the detection and lifts on its recovery ticks.
        self._block_owners: dict[tuple[str, int, str], str] = {}
        # Node-wide bandwidth baseline: key = node name
        self._node_bw_baselines: dict[str, dict] = {}
        self._node_bw_alert_cooldown: dict[str, datetime] = {}
        # Adapters the node-wide signal reads (resolved once, None until then),
        # the previous tick's per-adapter inbound counters and the monotonic
        # clock of that tick, so a late tick is divided by the real distance.
        self._node_bw_interfaces: list[str] | None = None
        self._node_bw_last_counters: dict[str, int] | None = None
        self._node_bw_last_tick: float | None = None
        # Per-port byte-rate baselines: key = (label, port, protocol)
        self._byte_baselines: dict[tuple[str, int, str], dict] = {}
        self._byte_anomaly_streak: dict[tuple, int] = {}
        self._byte_ddos_active: dict[tuple[str, int, str], bool] = {}
        self._byte_alert_cooldown: dict[tuple[str, int, str], datetime] = {}
        # Anomalous samples of the current run per signal, kept for the migration
        # fold that turns a sustained level into the new baseline centre.
        self._port_anomaly_samples: dict[tuple[str, int, str], list[float]] = {}
        self._byte_anomaly_samples: dict[tuple, list[float]] = {}
        self._node_bw_anomaly_samples: list[float] = []
        # Signals ('port', ...) / ('byte', ...) / ('node', ...) a firewall block
        # was applied against: those never migrate into their baseline.
        self._blocked_signals: set[tuple] = set()
        # Cumulative TCP counters per port from the previous tick
        self._tcp_counters: dict[int, dict[str, int]] = {}
        # Monotonic timestamp of the previous collection tick
        self._last_tick_monotonic: float | None = None
        # Node-wide anomaly streak and DDoS state
        self._node_bw_anomaly_streak: int = 0
        self._node_bw_recovery_count: int = 0
        self._node_ddos_active: bool = False
        # Firewall helper process (Windows firewall rule manager, runs elevated)
        self._fw_helper: psutil.Process | None = None
        self._fw_helper_lock = asyncio.Lock()
        # Dynamic whitelist: IPs seen connecting via TCP during a UDP DDoS block
        # key = (server_name, port) → set of IP strings
        self._dynamic_whitelist: dict[tuple[str, int], set[str]] = {}
        # Node-wide DDoS: set of server names blocked by the node-wide event
        self._node_blocked_servers: set[str] = set()
        # Per-IP connection counts for single-IP flood detection
        # key = (server_name, port) → dict{ip: conn_count}
        self._ip_conn_counts: dict[tuple[str, int], dict[str, int]] = {}
        # Addresses already reported above max_conns_per_ip in alert mode:
        # key = (server_name, port) → set of IPs, so a report costs one line
        # per address per run above the limit, not one per tick.
        self._per_ip_alerted: dict[tuple[str, int], set[str]] = {}
        # (port, protocol) claimed by more than one server at the same priority:
        # key = (port, protocol) → the claiming server names, sorted. A port in
        # here cannot be attributed to one server, so no per-IP block is written
        # for it.
        self._unattributable_ports: dict[tuple[int, str], tuple[str, ...]] = {}
        # Conflicts already named in the log, so each one is named once.
        self._unattributable_warned: set[tuple[int, str, tuple[str, ...]]] = set()
        # Paused detection scopes: 'node' (node-wide bandwidth), 'port' (per-port TCP/UDP), or both
        self._paused_scopes: set[str] = set()
        # Map base rule name → set of generated full rule names (e.g. "DCS" → {"DCS-tcp-1308", "DCS-udp-1308"})
        self._rule_name_map: dict[str, set[str]] = {}
        # Map server_name -> set of Port objects registered by extensions
        self._server_extension_ports: dict[str, set[Port]] = {}
        # The ddos_blocks rows of this node: IP -> the UTC time its automatic
        # block was applied. A copy of the register, rebuilt from the table
        # before anything expires — an automatic block exists only as a row.
        self._auto_blocked_ips: dict[str, datetime] = {}
        # Addresses the persistent block rule holds with no register row: manual
        # blacklist entries and blocks from a release that kept no register.
        # Nothing in here carries an expiry, so nothing in here is lifted
        # automatically.
        self._unrecorded_rule_ips: set[str] = set()
        # Set once the firewall state of an earlier run has been read for this
        # process: the register read and set against the rule, the orphan deny
        # rules reported
        self._auto_blocks_reconciled: bool = False
        self._deny_rules_reconciled: bool = False
        # Per-port lifts whose `restore` did not answer OK: key = (server_name,
        # port, protocol). The deny rule is still in place for each one, so the
        # key stays tracked and the lift is re-issued on every monitoring tick
        # until the helper confirms it, or until that server stops running.
        self._pending_lifts: set[tuple[str, int, str]] = set()
        # Consecutive failed attempts per pending lift, and the keys whose one
        # ERROR a stuck lift already wrote. Both are cleared when the lift lands
        # or a block replaces it.
        self._pending_lift_failures: dict[tuple[str, int, str], int] = {}
        self._pending_lift_reported: set[tuple[str, int, str]] = set()
        # Log tail tasks per server: key = server_name → asyncio.Task
        self._log_tail_tasks: dict[str, asyncio.Task] = {}
        # Regex for DCS log connect lines
        self._re_client_connect = re.compile(
            r'added client\[\d+\] name=.+ addr=(\d+\.\d+\.\d+\.\d+):\d+'
        )

    @property
    def manage_rules(self) -> bool:
        return self.get_config().get('manage_rules', True)

    def read_locals(self) -> dict:
        """
        Read the service config and drop the retired ddos_detection keys.

        A retired key is accepted and dropped rather than refused, so a
        firewall.yaml written for an earlier release keeps loading. Every later
        save_config dumps `locals`, so the key is never written again. The key is
        named in the log once per process, not once per node.
        """
        config = super().read_locals()
        for block in _config_blocks(config):
            ddos = block.get('ddos_detection')
            if not isinstance(ddos, dict):
                continue
            for key in RETIRED_DDOS_KEYS:
                if key not in ddos:
                    continue
                ddos.pop(key)
                if key not in _RETIRED_KEYS_LOGGED:
                    _RETIRED_KEYS_LOGGED.add(key)
                    self.log.warning(
                        "DDoS: the retired key 'ddos_detection.%s' is no longer read — the "
                        "node-wide bandwidth signal only notifies, it no longer blocks. "
                        "The key was dropped from the configuration.", key)
        return config

    async def _load_baselines_from_db(self) -> None:
        """
        Pre-seed baselines from recent port_traffic data so the bot doesn't
        false-positive on startup when a server already has players connected.

        Reads the last `min_samples` rows per (server, port, protocol) and
        initializes the Welford running stats from their mean and variance.
        """
        config = self.get_config().get('ddos_detection', {})
        if not config.get('enabled', False):
            return

        lookback_minutes = config.get('baseline_lookback_minutes', 30)
        min_samples = config.get('min_samples', 30)

        try:
            async with self.apool.connection() as conn:
                # Load per-port baselines for excess connections (TCP)
                rows = await conn.execute("""
                    SELECT server_name, port, protocol,
                           AVG(connections - players) as avg_excess,
                           STDDEV(connections - players) as std_excess,
                           COUNT(*) as cnt
                    FROM port_traffic
                    WHERE node = %s
                      AND protocol = 'tcp'
                      AND under_attack = FALSE
                      AND time > (NOW() AT TIME ZONE 'utc') - interval '%s minutes'
                    GROUP BY server_name, port, protocol
                    HAVING COUNT(*) >= %s
                """, (self.node.name, lookback_minutes, min_samples))

                for row in (await rows.fetchall()):
                    key = (row[0], row[1], row[2])
                    count = row[5]
                    mean = float(row[3]) if row[3] else 0.0
                    std = float(row[4]) if row[4] else 0.0

                    m2 = (std ** 2) * (count - 1) if count > 1 else 0.0

                    self._port_baselines[key] = {
                        'count': count,
                        'mean': mean,
                        'm2': m2,
                    }
                    self.log.info(
                        f"- Loaded baseline for {key[0]} {key[2]}/{key[1]}: "
                        f"excess={mean:.0f}±{std:.0f} ({count} samples)"
                    )

                # Load UDP non-player IP baseline
                udp_rows = await conn.execute("""
                    SELECT server_name, port,
                           AVG(non_player_udp_ips) as avg_udp,
                           STDDEV(non_player_udp_ips) as std_udp,
                           COUNT(*) as cnt
                    FROM port_traffic
                    WHERE node = %s
                      AND protocol = 'udp'
                      AND under_attack = FALSE
                      AND time > (NOW() AT TIME ZONE 'utc') - interval '%s minutes'
                    GROUP BY server_name, port
                    HAVING COUNT(*) >= %s
                """, (self.node.name, lookback_minutes, min_samples))

                for row in (await udp_rows.fetchall()):
                    key = (row[0], row[1], 'udp')
                    count = row[4]
                    mean = float(row[2]) if row[2] else 0.0
                    std = float(row[3]) if row[3] else 0.0
                    m2 = (std ** 2) * (count - 1) if count > 1 else 0.0

                    self._port_baselines[key] = {
                        'count': count,
                        'mean': mean,
                        'm2': m2,
                    }
                    self.log.info(
                        f"- Loaded UDP baseline for {key[0]} udp/{key[1]}: "
                        f"non_player_ips={mean:.0f}±{std:.0f} ({count} samples)"
                    )

                # The node-wide bandwidth signal has no seed: port_traffic.bytes_in
                # is a per-port, per-protocol quantity, while the live check reads
                # the NIC rate for the whole node. Seeding one from the other
                # guaranteed a false positive on the first ticks after a restart,
                # so the node signal learns from the live rate only.

        except Exception as ex:
            self.log.debug(f"Could not load baselines from DB: {ex}")

    # ------------------------------------------------------------------
    # Firewall helper process (Windows firewall rule manager)
    # ------------------------------------------------------------------

    def _firewall_helper_path(self) -> str:
        """Return the absolute path to firewall_helper.py."""
        return os.path.join(os.path.dirname(os.path.abspath(__file__)), 'firewall_helper.py')

    async def _start_firewall_helper(self) -> None:
        """Start the elevated firewall helper process (Windows only)."""
        if sys.platform != 'win32':
            return
        helper_path = self._firewall_helper_path()
        if not os.path.exists(helper_path):
            self.log.warning(f"Firewall helper not found at {helper_path}")
            return
        try:
            # Resolve DCS installation path from node config
            dcs_install = self.node.locals.get('DCS', {}).get('installation', '')
            # Build command line with proper quoting via list2cmdline (same pattern as do_repair)
            cmdline = subprocess.list2cmdline([helper_path, dcs_install])
            self._fw_helper = utils.start_elevated(
                sys.executable, os.getcwd(), cmdline
            )
            if self._fw_helper:
                self.log.info(f"Firewall helper started (PID {self._fw_helper.pid})")
                # Ensure the helper is stopped when the main process exits
                import atexit
                atexit.register(self._stop_firewall_helper_sync)
                try:
                    if self.manage_rules:
                        # Init: disable DCS general rules (base rules created by server startup / extensions)
                        resp = await self._send_helper_command('init')
                        self.log.info(f"Firewall helper init: {resp}")
                    else:
                        self.log.info("Firewall helper started (manual rule management active)")
                except Exception as ex:
                    self.log.warning(f"Firewall helper init failed: {ex}")
                    # Kill the helper if init failed — don't leave it orphaned
                    try:
                        self._fw_helper.kill()
                        self._fw_helper.wait(timeout=5)
                    except Exception:
                        pass
                    self._fw_helper = None
            else:
                self.log.warning("Firewall helper failed to start (no process returned)")
        except Exception as ex:
            self.log.warning(f"Failed to start firewall helper: {ex}")
            self._fw_helper = None

    def _stop_firewall_helper_sync(self) -> None:
        """Synchronous version of _stop_firewall_helper for atexit registration."""
        if self._fw_helper and self._fw_helper.is_running():
            try:
                # Send graceful exit command via named pipe
                self._send_helper_command_win32("exit")
                # Wait for the process to exit cleanly
                self._fw_helper.wait(timeout=5)
            except Exception:
                # Fall back to kill if graceful exit fails
                try:
                    self._fw_helper.kill()
                    self._fw_helper.wait(timeout=5)
                except Exception:
                    pass
            self.log.info("Firewall helper stopped (atexit)")
        self._fw_helper = None

    async def _stop_firewall_helper(self) -> None:
        """Stop the firewall helper process."""
        if self._fw_helper and self._fw_helper.is_running():
            try:
                await self._send_helper_command("exit")
            except Exception:
                pass
            try:
                self._fw_helper.wait(timeout=5)
            except Exception:
                self._fw_helper.kill()
            self.log.info("Firewall helper stopped")
        self._fw_helper = None

    # ------------------------------------------------------------------
    # Persistent state: the rule outlives the process, the register records it
    # ------------------------------------------------------------------

    async def _register_rows(self) -> dict[str, datetime] | None:
        """
        The automatic blocks this node has a register row for, by IP.

        None means the register could not be read: the caller then has no
        authority to expire anything and works from the in-memory copy.
        """
        pool = self.apool
        if pool is None:
            self.log.warning("DDoS: no database pool, so the block register cannot be read.")
            return None
        try:
            async with pool.connection() as conn:
                cursor = await conn.execute(
                    "SELECT ip, applied_at FROM ddos_blocks WHERE node = %s",
                    (self.node.name,))
                rows = await cursor.fetchall()
        except Exception as ex:
            self.log.warning(
                "DDoS: the block register (ddos_blocks) could not be read (%s). Automatic "
                "blocks are expired from the in-memory copy until it is readable.", ex)
            return None
        return {row[0]: _as_utc(row[1]) for row in rows}

    async def _shared_register_ips(self) -> set[str] | None:
        """
        Every address the register holds, for all nodes on this host.

        The persistent block rule is shared by every node, so an address only a
        sibling node's row owns is still a recorded automatic block and must not
        be described as a manual entry. None means the table could not be read.
        """
        pool = self.apool
        if pool is None:
            return None
        try:
            async with pool.connection() as conn:
                cursor = await conn.execute("SELECT ip, applied_at FROM ddos_blocks")
                rows = await cursor.fetchall()
        except Exception as ex:
            self.log.warning(
                "DDoS: the block register (ddos_blocks) could not be read across nodes (%s). "
                "Only this node's rows are known.", ex)
            return None
        return {row[0] for row in rows}

    async def _record_auto_block(self, ip: str, applied_at: datetime) -> bool:
        """Write the register row of one automatic block; False when it could not be written."""
        if self.apool is None:
            self.log.warning(
                "DDoS: no database pool, so the automatic block for %s cannot be recorded. "
                "It carries no expiry — /ddos blacklist remove lifts it.", ip)
            return False
        try:
            async with self.apool.connection() as conn:
                await conn.execute(
                    "INSERT INTO ddos_blocks (node, ip, applied_at) VALUES (%s, %s, %s) "
                    "ON CONFLICT (node, ip) DO NOTHING",
                    (self.node.name, ip, applied_at))
        except Exception as ex:
            self.log.warning(
                "DDoS: the automatic block for %s could not be recorded (%s). It carries no "
                "expiry until it is — /ddos blacklist remove lifts it.", ip, ex)
            return False
        return True

    async def _forget_auto_block(self, ip: str) -> bool:
        """Delete the register row of one block; False when it could not be deleted."""
        if self.apool is None:
            return False
        try:
            async with self.apool.connection() as conn:
                await conn.execute(
                    "DELETE FROM ddos_blocks WHERE node = %s AND ip = %s",
                    (self.node.name, ip))
        except Exception as ex:
            self.log.warning(
                "DDoS: the register row for %s could not be removed (%s). It is dropped once "
                "the block rule no longer holds the address.", ip, ex)
            return False
        return True

    async def _sync_auto_blocks(self) -> bool:
        """Rebuild the in-memory copy from the register; False when it is unreadable."""
        rows = await self._register_rows()
        if rows is None:
            return False
        self._auto_blocked_ips = rows
        return True

    async def _reconcile_persistent_state(self) -> None:
        """
        Reconcile the firewall state an earlier run left behind.

        Both halves run once per process: the register is read and set against
        the persistent block rule, and every per-port deny rule that survived a
        restart is reported. Neither half lifts a rule entry it did not record.
        A half whose source did not answer stays unfinished and is retried from
        the monitoring tick, so a flaky start heals within a minute.
        """
        if not self._fw_helper or not self._fw_helper.is_running():
            return
        if not self._auto_blocks_reconciled:
            self._auto_blocks_reconciled = await self._adopt_registered_blocks()
        if not self._deny_rules_reconciled:
            self._deny_rules_reconciled = await self._warn_orphan_deny_rules()

    async def _adopt_registered_blocks(self) -> bool:
        """
        Read the register and the persistent block rule, and name the difference.

        Only a register row gives a block an owner and an expiry. An address in
        the rule with no row is a manual blacklist entry or a block from a
        release that kept no register: it is reported and left alone, because
        lifting an operator's entry is worse than leaving a stale block visible.
        A row whose address the rule no longer holds is dropped, so the register
        and the rule cannot drift apart.

        Returns False when the register or the helper did not answer, so the
        caller retries.
        """
        if not await self._sync_auto_blocks():
            return False
        try:
            response = await self._send_helper_command('list_blocked')
        except Exception as ex:
            self.log.debug("Could not read the persistent block list: %s", ex)
            return False
        if not response.startswith('OK'):
            self.log.warning(f"Could not read the persistent block list: {response}")
            return False
        payload = response[3:].strip()
        blocked = [] if not payload or payload.lower() == 'no blocked ips' \
            else [ip.strip() for ip in payload.split(',') if ip.strip()]

        stale = [ip for ip in self._auto_blocked_ips if ip not in blocked]
        for ip in stale:
            if await self._forget_auto_block(ip):
                self._auto_blocked_ips.pop(ip, None)
        if stale:
            self.log.info(
                "Persistent firewall state: %d automatic block(s) had no rule entry left and "
                "were dropped from the register: %s", len(stale), ', '.join(stale))

        if self._auto_blocked_ips:
            self.log.info(
                "Persistent firewall state: %d automatic block(s) of the register survived "
                "this start: %s", len(self._auto_blocked_ips), ', '.join(self._auto_blocked_ips))

        # The rule is shared by every node on this host, so an address owned by a
        # sibling node's row is recorded state, not a manual entry.
        shared = await self._shared_register_ips()
        self._unrecorded_rule_ips = {ip for ip in blocked
                                     if ip not in (shared if shared is not None
                                                   else self._auto_blocked_ips)}
        if self._unrecorded_rule_ips:
            self.log.warning(
                "Persistent firewall state: %d block(s) in rule '%s' have no register row: %s. "
                "They are manual blacklist entries or blocks from a release that kept no "
                "register: they do not expire, and only the /ddos commands lift them.",
                len(self._unrecorded_rule_ips), BLOCK_RULE_NAME,
                ', '.join(sorted(self._unrecorded_rule_ips)))
        return True

    async def _warn_orphan_deny_rules(self) -> bool:
        """
        Report every per-port deny rule that this node knows a port for and the
        rule still holds.

        A deny rule outlives a restart; only that server's own start clears it.
        Nothing is lifted here — the warning names the /ddos command that does.

        Returns False when the helper did not answer, so the caller retries.
        """
        orphans: list[str] = []
        for label, port, proto in self._known_game_ports():
            rule = f"DCS-deny-{proto}-{port}"
            try:
                response = await self._send_helper_command(f"rule_exists {rule}")
            except Exception as ex:
                self.log.debug("Could not check the firewall rule %s: %s", rule, ex)
                return False
            if response.startswith('OK'):
                orphans.append(
                    f"{label} port {port} ({proto}) — lift with /ddos unblock server={label}")
        if orphans:
            self.log.warning(
                "Persistent firewall state: %d per-port deny rule(s) survived a restart "
                "and stay in place: %s", len(orphans), '; '.join(orphans))
        return True

    def _known_game_ports(self) -> list[tuple[str, int, str]]:
        """Every (server, DCS port, protocol) this node is configured for."""
        entries: list[tuple[str, int, str]] = []
        seen: set[tuple[str, int]] = set()
        for instance in (getattr(self.node, 'instances', None) or {}).values():
            try:
                label = instance.server_name or instance.name
                port_obj = instance.dcs_port
            except Exception as ex:
                self.log.debug("Could not resolve the DCS port of an instance: %s", ex)
                continue
            if (label, port_obj.port) in seen:
                continue
            seen.add((label, port_obj.port))
            for proto in self._port_protocols(port_obj):
                entries.append((label, port_obj.port, proto))
        return entries

    # ------------------------------------------------------------------
    # DCS update callbacks: pause/resume node-wide bandwidth detection
    # ------------------------------------------------------------------

    async def before_dcs_update(self) -> None:
        """Called before a DCS update starts — pause node-wide bandwidth detection."""
        self.log.info("before_dcs_update: pausing node-wide DDoS detection")
        await self.pause_detection('node')

    async def after_dcs_update(self) -> None:
        """Called after a DCS update finishes — resume node-wide bandwidth detection."""
        self.log.info("after_dcs_update: resuming node-wide DDoS detection")
        await self.resume_detection('node')

    async def _send_helper_command(self, command: str) -> str:
        """
        Send a command to the firewall helper via named pipe.

        Returns the response string.
        """
        if not self._fw_helper or not self._fw_helper.is_running():
            raise RuntimeError("firewall helper is not running")

        if sys.platform == 'win32':
            return await asyncio.to_thread(self._send_helper_command_win32, command)
        raise RuntimeError("firewall helper is only supported on Windows")

    @staticmethod
    def _send_helper_command_win32(command: str) -> str:
        """Synchronous named pipe communication (runs in thread)."""
        import ctypes.wintypes

        GENERIC_READ_WRITE = 0xC0000000
        OPEN_EXISTING = 3
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
        PIPE_NAME = r'\\.\pipe\firewall_helper'
        kernel32 = ctypes.windll.kernel32

        # Retry up to 10 seconds for the pipe to become available
        hPipe = INVALID_HANDLE_VALUE
        for attempt in range(50):
            hPipe = kernel32.CreateFileW(
                PIPE_NAME, GENERIC_READ_WRITE, 0, None, OPEN_EXISTING, 0, None
            )
            if hPipe != INVALID_HANDLE_VALUE:
                break
            time.sleep(0.2)

        if hPipe == INVALID_HANDLE_VALUE:
            raise RuntimeError(f"Cannot connect to firewall helper pipe after 10s (error {ctypes.GetLastError()})")

        try:
            # Send command
            cmd_bytes = (command + '\n').encode('utf-8')
            bytes_written = ctypes.wintypes.DWORD(0)
            if not kernel32.WriteFile(hPipe, cmd_bytes, len(cmd_bytes), ctypes.byref(bytes_written), None):
                raise RuntimeError("Failed to write to pipe")

            # Read response
            buf = ctypes.create_string_buffer(4096)
            bytes_read = ctypes.wintypes.DWORD(0)
            if not kernel32.ReadFile(hPipe, buf, 4096, ctypes.byref(bytes_read), None):
                raise RuntimeError("Failed to read from pipe")

            return buf.value.decode('utf-8', errors='replace').strip()
        finally:
            kernel32.CloseHandle(hPipe)

    @staticmethod
    def _port_protocols(port_obj: Port) -> list[str]:
        """Expand a Port's protocol type into a list of protocol strings."""
        if port_obj.typ == PortType.BOTH:
            return ['tcp', 'udp']
        return [port_obj.typ.value]

    async def ensure_rule(self, port: Port, remote_ips: list[str] | None = None,
                          rule_name: str | None = None,
                          reset_on_existing: bool = False,
                          server: Server | None = None,
                          manage_rules: bool | None = None) -> bool:
        """
        Ensure per-port allow rule(s) exist for a Port object.
        Called by server startup and extensions to register their ports.

        If the rule already exists and reset_on_existing is False (default), it is
        simply re-enabled. If reset_on_existing is True, the rule is deleted and
        recreated with the new specification (updated IP whitelist, etc.).

        Args:
            port: Port object with port number and protocol type (TCP, UDP, or BOTH)
            remote_ips: optional list of IP addresses to whitelist. If provided, the
                        base rule only allows these IPs instead of all traffic.
            rule_name: optional custom rule name prefix. If None, defaults to
                       'DCS-base-{protocol}-{port}'.
            reset_on_existing: if True, delete and recreate existing rules instead
                               of just re-enabling them.
            server: optional Server object to associate this port with. Used for
                    DDoS protection of extension ports.
            manage_rules: optional override for rule management. If None, uses the
                          global manage_rules setting.

        Returns True if all rules were created successfully.
        """
        if server:
            self._server_extension_ports.setdefault(server.name, set()).add(port)
        if manage_rules is None:
            manage_rules = self.manage_rules
        if not port.public or not manage_rules:
            return True
        if not self._fw_helper or not self._fw_helper.is_running():
            self.log.warning("firewall helper not running, cannot ensure rule")
            return False
        all_ok = True
        ip_str = ','.join(remote_ips) if remote_ips else None
        for proto in self._port_protocols(port):
            try:
                parts = ['ensure_base', proto, str(port.port)]
                if ip_str:
                    parts.append(ip_str)
                if rule_name:
                    parts.append(f"{rule_name}-{proto}-{port.port}")
                if reset_on_existing:
                    parts.append('reset')
                cmd = ' '.join(shlex.quote(p) for p in parts)
                resp = await self._send_helper_command(cmd)
                if resp.startswith('OK'):
                    self.log.info(f"Rule ensured: {proto}/{port.port}")
                    # Store the mapping from base rule name to full rule name
                    if rule_name:
                        full_name = f"{rule_name}-{proto}-{port.port}"
                        self._rule_name_map.setdefault(rule_name, set()).add(full_name)
                else:
                    self.log.warning(f"Rule ensure failed: {proto}/{port.port}: {resp}")
                    all_ok = False
            except Exception as ex:
                self.log.error(f"Rule ensure error: {proto}/{port.port}: {ex}")
                all_ok = False
        return all_ok

    async def enable_rule(self, rule_name: str, manage_rules: bool = None) -> bool:
        """
        Enable firewall rule(s) by name.

        If the name matches a stored base rule name (from ensure_rule), all
        generated rules for that base name are enabled. Otherwise the exact
        name is used directly.

        Args:
            rule_name: the base or exact name of the firewall rule(s) to enable.
            manage_rules: optional override for rule management. If None, uses the
                          global manage_rules setting.

        Returns True if all rules were found and enabled successfully.
        """
        if manage_rules is None:
            manage_rules = self.manage_rules
        if not manage_rules:
            return True
        if not self._fw_helper or not self._fw_helper.is_running():
            self.log.warning("firewall helper not running, cannot enable rule")
            return False
        # Resolve base rule name to full rule names if available
        names = self._rule_name_map.get(rule_name, {rule_name})
        all_ok = True
        for name in names:
            try:
                resp = await self._send_helper_command(f"enable \"{name}\"")
                if resp.startswith('OK'):
                    self.log.info(f"Rule enabled: {name}")
                else:
                    self.log.warning(f"Enable rule failed: {name}: {resp}")
                    all_ok = False
            except Exception as ex:
                self.log.error(f"Enable rule error: {name}: {ex}")
                all_ok = False
        return all_ok

    async def disable_rule(self, rule_name: str, manage_rules: bool = None) -> bool:
        """
        Disable firewall rule(s) by name.

        If the name matches a stored base rule name (from ensure_rule), all
        generated rules for that base name are disabled. Otherwise the exact
        name is used directly.

        Args:
            rule_name: the base or exact name of the firewall rule(s) to disable.
            manage_rules: optional override for rule management. If None, uses the
                          global manage_rules setting.

        Returns True if all rules were found and disabled successfully.
        """
        if manage_rules is None:
            manage_rules = self.manage_rules
        if not manage_rules:
            return True
        if not self._fw_helper or not self._fw_helper.is_running():
            self.log.warning("firewall helper not running, cannot disable rule")
            return False
        # Resolve base rule name to full rule names if available
        names = self._rule_name_map.get(rule_name, {rule_name})
        all_ok = True
        for name in names:
            try:
                resp = await self._send_helper_command(f"disable \"{name}\"")
                if resp.startswith('OK'):
                    self.log.info(f"Rule disabled: {name}")
                else:
                    self.log.warning(f"Disable rule failed: {name}: {resp}")
                    all_ok = False
            except Exception as ex:
                self.log.error(f"Disable rule error: {name}: {ex}")
                all_ok = False
        return all_ok

    async def reset_fw_rules(self, server: Server) -> None:
        """
        Reset DDoS firewall rules for a server to clean state on startup:
        1. Remove any active DDoS block rules (deny + allow rules) for DCS + WebGUI ports
        2. Re-create base per-port allow rules for DCS + WebGUI ports
        Extension ports are handled separately when extensions are loaded.
        """
        server_name = server.name
        if not server.instance:
            return

        # Only DCS port + WebGUI port
        locals_dict = dict(server.instance.locals)
        ports_to_register: list[tuple[str, Port]] = []
        for pk, display_name, pk_type in [
            ('dcs_port', 'DCS', PortType.BOTH),
            ('webgui_port', 'WebGUI', PortType.TCP),
        ]:
            port_val = locals_dict.get(pk)
            if port_val:
                ports_to_register.append((display_name, Port(int(port_val), pk_type)))

        if not self.manage_rules:
            for _, port_obj in ports_to_register:
                self._server_extension_ports.setdefault(server.name, set()).add(port_obj)
            return

        if not self._fw_helper or not self._fw_helper.is_running():
            self.log.warning("firewall helper not running, cannot reset firewall rules")
            return

        self.log.info(f"Resetting firewall rules for {server_name}")

        for port_name, port_obj in ports_to_register:
            # Clean up any stale DDoS deny rules for all protocols of this port
            for proto in self._port_protocols(port_obj):
                deny_rule = f"DCS-deny-{proto}-{port_obj.port}"
                base_rule = f"{port_name}-{proto}-{port_obj.port}"
                try:
                    resp = await self._send_helper_command(f"restore {deny_rule} {base_rule}")
                    self.log.info(f"Reset: {resp}")
                except Exception as ex:
                    self.log.debug(f"Reset: {deny_rule} not found: {ex}")
                # Also clean up any per-port allow rules from DDoS blocks
                allow_rule = f"DCS-allow-{proto}-{port_obj.port}-players"
                try:
                    resp = await self._send_helper_command(f"restore {allow_rule} {base_rule}")
                    self.log.info(f"Reset: {resp}")
                except Exception as ex:
                    self.log.debug(f"Reset: {allow_rule} not found: {ex}")
            # Re-create base rules for all protocols (TCP+UDP) in one call
            await self.ensure_rule(port_obj, rule_name=port_name, reset_on_existing=True)

        self.log.info(f"Firewall rules reset complete for {server_name}")

    async def _ddos_block(self, server_name: str, port: int, proto: str,
                          player_ips: list[str]) -> None:
        """
        Per-port DDoS block for a specific protocol:
        1. Disable the base allow-all rule for this port/protocol
        2. Create a deny-all rule on this port
        3. Create per-IP allow rules for known players
        The restrict_rule helper command handles all three steps.

        A confirmed block closes the port again, so every pending lift it
        supersedes is dropped: a retry would otherwise reopen an attacked port.
        """
        # Merge player IPs with configured + dynamic whitelist
        all_ips = self._get_whitelist_ips(server_name, port, player_ips)
        ip_str = ','.join(all_ips)
        # The deny rule name includes protocol to allow per-protocol blocking
        deny_rule = f"DCS-deny-{proto}-{port}"
        try:
            response = await self._send_helper_command(
                f"restrict {deny_rule} {proto} {port} {ip_str}"
            )
            if response.startswith('OK'):
                self.log.info(f"DDoS block {proto}/{port}: {response[3:]}")
            else:
                self.log.warning(f"DDoS block {proto}/{port} failed: {response}")
                return
        except Exception as ex:
            self.log.warning(f"DDoS block {proto}/{port} command failed: {ex}")
            return
        self._discard_pending_lifts(server_name, port, proto)

    def _discard_pending_lifts(self, server_name: str, port: int, proto: str) -> None:
        """
        Drop every pending lift a confirmed block for this port supersedes.

        The block's own key and the extension ports blocked with it are no
        longer leftover rules, so a retried restore would delete the deny rule
        a live attack depends on.
        """
        keys = {(server_name, port, proto)}
        for ext_port in self._server_extension_ports.get(server_name, set()):
            if not ext_port.public:
                continue
            for ext_proto in self._port_protocols(ext_port):
                keys.add((server_name, ext_port.port, ext_proto))
        for key in keys:
            if key not in self._pending_lifts:
                continue
            self._pending_lifts.discard(key)
            self._pending_lift_failures.pop(key, None)
            self._pending_lift_reported.discard(key)
            self.log.info(
                f"DDoS unblock {key[2]}/{key[1]}: the pending lift was dropped, "
                f"a newer block closed {key[2]}/{key[1]} again")

    async def _ddos_unblock(self, server_name: str, port: int, proto: str) -> bool:
        """
        Per-port DDoS unblock:
        1. Remove the deny-all rule and per-IP allow rules for this port/protocol
        2. Re-enable the base allow-all rule for this port/protocol
        The restore_rule helper command handles both steps.

        Returns True only when the helper confirmed the restore. A failed one
        leaves the key in `_pending_lifts`, because the deny rule is still in
        place and would otherwise be firewalled with nothing tracking it; the
        first failure is logged at WARNING, the retries at DEBUG, and the
        successful retry at INFO. After PENDING_LIFT_ALERT_ATTEMPTS consecutive
        failures one ERROR names the port that stays blocked and the command
        that clears it; the lift keeps being retried.
        """
        key = (server_name, port, proto)
        deny_rule = f"DCS-deny-{proto}-{port}"
        base_rule = f"DCS-{proto}-{port}"
        try:
            response = await self._send_helper_command(f"restore {deny_rule} {base_rule}")
        except Exception as ex:
            response = f"ERROR {ex}"
        if response.startswith('OK'):
            was_pending = key in self._pending_lifts
            self._pending_lifts.discard(key)
            self._pending_lift_failures.pop(key, None)
            self._pending_lift_reported.discard(key)
            if was_pending:
                self.log.info(
                    f"DDoS unblock {proto}/{port}: restored on retry: {response[3:]}")
            else:
                self.log.info(f"DDoS unblock {proto}/{port}: {response[3:]}")
            return True
        attempts = self._pending_lift_failures.get(key, 0) + 1
        self._pending_lift_failures[key] = attempts
        if key not in self._pending_lifts:
            self._pending_lifts.add(key)
            self.log.warning(
                f"DDoS unblock {proto}/{port} failed: {response}. The port stays "
                f"firewalled; the lift is retried on every monitoring tick.")
        else:
            self.log.debug(f"DDoS unblock {proto}/{port} retry failed: {response}")
        if attempts >= PENDING_LIFT_ALERT_ATTEMPTS and key not in self._pending_lift_reported:
            self._pending_lift_reported.add(key)
            self.log.error(
                f"DDoS unblock {proto}/{port} of {server_name} is still blocked after "
                f"{attempts} attempts: the deny rule '{deny_rule}' stays in place and "
                f"the port stays unreachable. Clear it with "
                f"/ddos unblock server={server_name}")
        return False

    async def _retry_pending_lifts(self) -> None:
        """
        Re-issue every per-port lift whose restore did not answer OK.

        A key whose server is gone or stopped is dropped with one warning: no
        tick can restore a port nothing is listening on, and the restart
        reconciliation names the deny rule that stays behind.

        A key a block has closed again is skipped, not lifted: the deny rule is
        the live block now, so a restore here would reopen an attacked port. The
        key stays tracked, so the lift resumes when that block ends.
        """
        if not self._pending_lifts:
            return
        if not self._fw_helper or not self._fw_helper.is_running():
            return  # nothing to restore through; the next tick retries
        for server_name, port, proto in list(self._pending_lifts):
            server = self.bus.servers.get(server_name)
            status = getattr(server, 'status', None)
            if server is None or status not in (Status.RUNNING, Status.PAUSED):
                self._pending_lifts.discard((server_name, port, proto))
                self._pending_lift_failures.pop((server_name, port, proto), None)
                self._pending_lift_reported.discard((server_name, port, proto))
                self.log.warning(
                    f"DDoS unblock {proto}/{port}: {server_name} is no longer running, "
                    f"the lift is no longer retried. The deny rule stays: "
                    f"lift it with /ddos unblock server={server_name}")
                continue
            if self._port_signal(server_name, port, proto) in self._blocked_signals \
                    or self._port_ddos_active.get((server_name, port, proto), False):
                self.log.debug(
                    f"DDoS unblock {proto}/{port}: a block is active on this port, "
                    f"the lift waits for it to end")
                continue
            await self._ddos_unblock(server_name, port, proto)

    # ------------------------------------------------------------------
    # Dynamic whitelist: tail dcs.log for new TCP connects during UDP block
    # ------------------------------------------------------------------

    def _get_whitelist_ips(self, server_name: str, port: int,
                           player_ips: list[str]) -> list[str]:
        """Merge player IPs, configured whitelist, and dynamic whitelist."""
        config = self.get_config().get('ddos_detection', {})
        cfg_whitelist = set(config.get('whitelist', []))
        dyn_whitelist = self._dynamic_whitelist.get((server_name, port), set())
        return list(set(player_ips) | cfg_whitelist | dyn_whitelist)

    async def _refresh_block(self, server_name: str, port: int, proto: str) -> None:
        """Re-issue the restrict command with the current IP set (after dynamic whitelist update)."""
        if not self._fw_helper:
            return
        player_ips = await asyncio.to_thread(_get_tcp_player_ips, {port})
        dynamic = self._dynamic_whitelist.get((server_name, port), set())
        all_player = set(player_ips.get(port, set())) | dynamic
        ips = self._get_whitelist_ips(server_name, port, list(all_player))
        if not ips:
            return
        deny_rule = f"DCS-deny-{proto}-{port}"
        try:
            response = await self._send_helper_command(
                f"restrict {deny_rule} {proto} {port} {','.join(ips)}"
            )
            if response.startswith('OK'):
                self.log.info(f"DDoS refresh block: {len(ips)} IPs on {proto}/{port}")
            else:
                self.log.warning(f"DDoS refresh block failed: {response}")
        except Exception as ex:
            self.log.warning(f"DDoS refresh block failed: {ex}")

    async def _tail_dcs_log(self, server_name: str, port: int) -> None:
        """
        Tail the dcs.log file for new TCP client connects.
        When a new IP is found, add it to the dynamic whitelist and refresh the block.
        Runs as a background task until cancelled.
        """
        from core.data.impl.serverimpl import Status
        server = self.bus.servers.get(server_name)
        if not server or not server.instance:
            return
        logfile = os.path.join(server.instance.home, 'Logs', 'dcs.log')

        self.log.info(f"Log tail: watching {logfile} for new connects on {server_name}")
        if not os.path.exists(logfile):
            self.log.warning(f"Log tail: file not found: {logfile}")
            return
        try:
            # Start from end of file
            pos = os.path.getsize(logfile)
            while True:
                try:
                    # Stop if server is no longer running
                    server = self.bus.servers.get(server_name)
                    if server and server.status not in [Status.RUNNING, Status.PAUSED]:
                        self.log.info(f"Log tail: server {server_name} is {server.status}, stopping")
                        return

                    if not os.path.exists(logfile):
                        pos = 0
                        await asyncio.sleep(1)
                        continue

                    current_size = os.path.getsize(logfile)
                    if current_size < pos:
                        # Log rotated
                        pos = 0

                    if current_size > pos:
                        with open(logfile, 'r', encoding='utf-8', errors='ignore') as f:
                            f.seek(pos)
                            new_data = f.read()
                            pos = f.tell()

                        self.log.debug(f"Log tail: read {len(new_data)} bytes from {server_name} log")
                        for line in new_data.splitlines():
                            m = self._re_client_connect.search(line)
                            if m:
                                ip = m.group(1)
                                key = (server_name, port)
                                if ip not in self._dynamic_whitelist.get(key, set()):
                                    self._dynamic_whitelist.setdefault(key, set()).add(ip)
                                    self.log.info(
                                        f"Log tail: new player {ip} on {server_name}, "
                                        f"refreshing block for udp/{port}"
                                    )
                                    await self._refresh_block(server_name, port, 'udp')

                    await asyncio.sleep(0.5)
                except asyncio.CancelledError:
                    raise
                except Exception as ex:
                    self.log.warning(f"Log tail error: {ex}")
                    await asyncio.sleep(2)
        except asyncio.CancelledError:
            pass
        finally:
            self.log.info(f"Log tail: stopped watching {server_name}")

    def _start_log_tail(self, server_name: str, port: int) -> None:
        """Start tailing dcs.log for a server if not already tailing."""
        if server_name in self._log_tail_tasks:
            return
        self._dynamic_whitelist[(server_name, port)] = set()
        task = asyncio.create_task(self._tail_dcs_log(server_name, port))
        self._log_tail_tasks[server_name] = task

    def _stop_log_tail(self, server_name: str) -> None:
        """Stop tailing dcs.log for a server."""
        task = self._log_tail_tasks.pop(server_name, None)
        if task and not task.done():
            task.cancel()
        self._dynamic_whitelist = {
            k: v for k, v in self._dynamic_whitelist.items() if k[0] != server_name
        }

    @property
    def bot(self) -> BotService:
        if not self._bot:
            self._bot = ServiceRegistry.get(BotService)
        return self._bot

    async def start(self):
        await super().start()
        self.bus = cast(ServiceBus, ServiceRegistry.get(ServiceBus))
        # Load historical baselines from DB so we don't false-positive on startup
        await self._load_baselines_from_db()
        # Start firewall helper if management or DDoS detection is enabled (Windows only)
        config = self.get_config().get('ddos_detection', {})
        if self.manage_rules or config.get('enabled', False):
            await self._start_firewall_helper()
            # Adopt a block and report a deny rule that survived an earlier run
            await self._reconcile_persistent_state()
            # Register DCS update callbacks to auto-pause/resume node-wide detection
            if config.get('enabled', False):
                self.node.register_callback('before_dcs_update', self.name, self.before_dcs_update)
                self.node.register_callback('after_dcs_update', self.name, self.after_dcs_update)
        utils.safe_start(self.monitoring)

    async def stop(self):
        await self._stop_firewall_helper()
        # Stop all log tail tasks
        for server_name in list(self._log_tail_tasks.keys()):
            self._stop_log_tail(server_name)
        # Unregister DCS update callbacks (only if DDoS detection is enabled)
        if self.get_config().get('ddos_detection', {}).get('enabled', False):
            self.node.unregister_callback('before_dcs_update', self.name)
            self.node.unregister_callback('after_dcs_update', self.name)
        await utils.safe_cancel(self.monitoring)
        await super().stop()

    async def switch(self, master: bool):
        await super().switch(master)
        self._bot = None

    # ------------------------------------------------------------------
    # Port traffic collection, adaptive baseline, and DDoS detection
    # ------------------------------------------------------------------

    def _collect_port_targets(self) -> list[PortTarget]:
        """
        Build every port this product owns, with the label its rows carry.

        When two owners claim the same (port, protocol), the more specific one
        keeps it: game over web over extension. A web port is labelled
        '<server>:webgui' and the web service port 'service:<name>' so neither
        can be read as a DCS instance.

        Two servers claiming one port at the same priority leave it
        unattributable: the first claimant still labels the rows, but the port
        is recorded in _unattributable_ports so no per-IP block can be written
        against the wrong server, and the conflict is named in the log once.
        """
        priority = {'game': 0, 'web': 1, 'extension': 2}
        entries: dict[tuple[int, str], tuple[str, str, str | None]] = {}
        claimants: dict[tuple[int, str], set[str]] = {}

        def add(label: str, port: int, protocols: tuple[str, ...], kind: str,
                server_name: str | None) -> None:
            for proto in protocols:
                current = entries.get((port, proto))
                if current is None or priority[kind] < priority[current[1]]:
                    entries[(port, proto)] = (label, kind, server_name)
                    claimants.pop((port, proto), None)
                elif priority[kind] == priority[current[1]] and server_name:
                    # Same priority: the first claimant keeps the label, and a
                    # second server makes the port unattributable.
                    if current[2] and current[2] != server_name:
                        claims = claimants.setdefault((port, proto), {current[2]})
                        claims.add(server_name)

        for server in (self.bus.servers.values() if self.bus else []):
            if server.is_remote or server.status != Status.RUNNING or not server.instance:
                continue
            instance_locals = server.instance.locals
            dcs_port = int(instance_locals.get('dcs_port', server.settings.get('port', 10308)))
            add(server.name, dcs_port, ('tcp', 'udp'), 'game', server.name)
            webgui_port = instance_locals.get('webgui_port')
            if webgui_port:
                add(f'{server.name}:webgui', int(webgui_port), ('tcp',), 'web', server.name)
            for port_obj in self._server_extension_ports.get(server.name, set()):
                add(f'{server.name}:extension', port_obj.port,
                    tuple(self._port_protocols(port_obj)), 'extension', server.name)

        web_service = ServiceRegistry.get('WebService')
        if web_service:
            try:
                for port_key, port_obj in web_service.get_ports().items():
                    add(f'service:{port_key}', port_obj.port,
                        tuple(self._port_protocols(port_obj)), 'web', None)
            except Exception as ex:
                self.log.debug("Could not resolve the web service port: %s", ex)

        grouped: dict[tuple[str, int, str, str | None], list[str]] = {}
        for (port, proto), (label, kind, server_name) in entries.items():
            grouped.setdefault((label, port, kind, server_name), []).append(proto)

        self._unattributable_ports = {
            (port, proto): tuple(sorted(names)) for (port, proto), names in claimants.items()
        }
        for (port, proto), names in self._unattributable_ports.items():
            marker = (port, proto, names)
            if marker in self._unattributable_warned:
                continue
            self._unattributable_warned.add(marker)
            self.log.warning(
                "DDoS: %s/%s is claimed by %s. The port cannot be attributed to one server, "
                "so no per-IP block is written for it. Give every server its own port.",
                port, proto, ' and '.join(names))

        return [
            PortTarget(label=label, port=port, protocols=tuple(sorted(protocols)),
                       kind=kind, server_name=server_name)
            for (label, port, kind, server_name), protocols in grouped.items()
        ]

    def _threshold(self, config: dict, kind: str, port: int, key: str,
                   fallback: float | int) -> float | int:
        """
        Resolve one threshold: per-port override, then the global setting, then
        the default for the port's kind, then the caller's fallback.
        """
        overrides = config.get('port_overrides') or {}
        per_port = overrides.get(port, overrides.get(str(port)))
        if isinstance(per_port, dict) and per_port.get(key) is not None:
            return per_port[key]
        if config.get(key) is not None:
            return config[key]
        kind_defaults = PORT_KIND_DEFAULTS.get(kind, {})
        if key in kind_defaults:
            return kind_defaults[key]
        return fallback

    def _tcp_tick_delta(self, port: int, counters: dict[str, int]) -> dict[str, int]:
        """
        Turn one port's cumulative TCP counters into the amount moved since the
        previous tick.

        A port that reports no counters is unmeasured, not idle: its stored
        value is dropped, so the next report starts from zero instead of
        subtracting a stale total. A counter below its previous value belongs
        to a fresh set of connections and is taken as the delta as it stands.
        """
        keys = ('bytes_in', 'bytes_out', 'packets_in', 'packets_out')
        zero = {key: 0 for key in keys}
        current = {key: int(counters.get(key) or 0) for key in keys}
        if not any(current.values()):
            self._tcp_counters.pop(port, None)
            return zero
        previous = self._tcp_counters.get(port)
        self._tcp_counters[port] = current
        if previous is None:
            return zero
        delta = {}
        for key in keys:
            delta[key] = current[key] - previous[key] if current[key] >= previous[key] else current[key]
        return delta

    def _collect_ip_conn_counts(self, game_port_map: dict[int, str]) \
            -> dict[tuple[str, int], dict[str, int]]:
        """Count the TCP connections each remote IP holds on the game ports."""
        counts: dict[tuple[str, int], dict[str, int]] = {}
        try:
            for conn in psutil.net_connections(kind='inet4'):
                if not conn.laddr or not conn.raddr:
                    continue
                server_name = game_port_map.get(conn.laddr.port)
                if not server_name or conn.type != 1:
                    continue
                key = (server_name, conn.laddr.port)
                counts.setdefault(key, {})
                ip = conn.raddr.ip
                counts[key][ip] = counts[key].get(ip, 0) + 1
        except (psutil.AccessDenied, PermissionError):
            self.log.debug("psutil.net_connections() access denied for per-IP counts")
        return counts

    def _player_count(self, server_name: str | None) -> int:
        if not server_name or not self.bus:
            return 0
        server = self.bus.servers.get(server_name)
        if not server:
            return 0
        return len([p for p in server.players.values() if p.connected])

    async def _store_port_traffic(self, target: PortTarget, rows: list[tuple[str, 'PortStats', float]],
                                  players: int, under_attack: bool, now: datetime) -> None:
        try:
            async with self.apool.connection() as conn:
                for proto, ps, _ in rows:
                    await conn.execute("""
                        INSERT INTO port_traffic (
                            node, server_name, port, protocol,
                            bytes_in, bytes_out, packets_in, packets_out,
                            unique_ips, connections, non_player_udp_ips, players,
                            under_attack, time
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """, (
                        self.node.name, target.label, target.port, proto,
                        ps.bytes_in, ps.bytes_out, ps.packets_in, ps.packets_out,
                        ps.unique_ips, ps.tcp_conns if proto == 'tcp' else ps.udp_conns,
                        ps.non_player_udp_ips if proto == 'udp' else 0, players,
                        under_attack, now
                    ))
        except Exception as ex:
            self.log.debug("Failed to insert port_traffic: %s", ex)

    async def _collect_port_traffic(self) -> None:
        """
        Collect the traffic of every port this product owns, store it and run
        the per-port DDoS checks.

        Every port gets a byte series — bytes transferred during this tick — and
        a byte-rate anomaly check. Only game ports run the TCP-excess, UDP
        non-player and per-IP flood checks; a web port carries neither a player
        count nor a meaningful connection count.

        The rate fed into the byte baseline is divided by the measured distance
        between two ticks, so a delayed or backlogged monitoring loop does not
        inflate it.
        """
        config = self.get_config().get('ddos_detection', {})
        if not config.get('enabled', False):
            return

        if 'port' in self._paused_scopes or 'all' in self._paused_scopes:
            return

        targets = self._collect_port_targets()
        if not targets:
            return

        now = datetime.now(timezone.utc)
        tick = time.monotonic()
        elapsed = 0.0 if self._last_tick_monotonic is None else max(0.0, tick - self._last_tick_monotonic)
        self._last_tick_monotonic = tick

        monitored_ports = {t.port for t in targets}
        game_port_map: dict[int, str] = {t.port: t.server_name for t in targets
                                         if t.kind == 'game' and t.server_name}
        sniff_ports = {t.port for t in targets if 'udp' in t.protocols}

        # --- TCP/UDP connections via psutil and the kernel tables ---
        try:
            snapshot = await asyncio.to_thread(collect_port_stats, monitored_ports)
        except Exception as ex:
            self.log.debug("Port stats collection failed: %s", ex)
            snapshot = None

        # --- UDP: non-player source IPs and inbound bytes from one capture ---
        capture = UdpCapture()
        sniff_duration = config.get('udp_sniff_duration', 10)
        sniff_iface = config.get('udp_sniff_iface', None)
        if sniff_ports:
            try:
                tcp_player_ips = await asyncio.to_thread(_get_tcp_player_ips, set(game_port_map))
                capture = await asyncio.to_thread(
                    collect_udp_source_ips, sniff_ports, tcp_player_ips, sniff_duration, sniff_iface
                )
            except Exception as ex:
                self.log.debug("UDP source collection failed: %s", ex)
                capture = UdpCapture()
        udp_elapsed = capture.elapsed if capture.elapsed > 0 else float(sniff_duration)

        # --- Per-IP TCP connection counts, game ports only ---
        self._ip_conn_counts = self._collect_ip_conn_counts(game_port_map)

        for target in targets:
            players = self._player_count(target.server_name)
            rows: list[tuple[str, 'PortStats', float]] = []
            for proto in target.protocols:
                ps = snapshot.stats.get((target.port, proto)) if snapshot else None
                if ps is None:
                    ps = PortStats(port=target.port, protocol=proto)
                if proto == 'tcp':
                    delta = self._tcp_tick_delta(target.port, {
                        'bytes_in': ps.bytes_in, 'bytes_out': ps.bytes_out,
                        'packets_in': ps.packets_in, 'packets_out': ps.packets_out,
                    })
                    ps.bytes_in = delta['bytes_in']
                    ps.bytes_out = delta['bytes_out']
                    ps.packets_in = delta['packets_in']
                    ps.packets_out = delta['packets_out']
                    rate_in = ps.bytes_in / elapsed if elapsed > 0 else 0.0
                else:
                    ps.bytes_in = capture.bytes_in.get(target.port, 0)
                    ps.bytes_out = 0
                    ps.packets_in = capture.packets_in.get(target.port, 0)
                    ps.packets_out = 0
                    ps.non_player_udp_ips = len(capture.non_player_ips.get(target.port, set()))
                    rate_in = ps.bytes_in / udp_elapsed
                rows.append((proto, ps, rate_in))

            under_attack = self._node_ddos_active
            if target.server_name:
                under_attack = (
                    under_attack
                    or self._port_ddos_active.get((target.server_name, target.port, 'tcp'), False)
                    or self._port_ddos_active.get((target.server_name, target.port, 'udp'), False)
                )
            for proto, _, _ in rows:
                under_attack = under_attack or self._byte_ddos_active.get(
                    (target.label, target.port, proto), False)

            await self._store_port_traffic(target, rows, players, under_attack, now)

            # --- Byte rate: every port kind ---
            for proto, ps, rate_in in rows:
                await self._update_byte_baseline_and_check(target, proto, ps, rate_in, now, config)

            checks = PORT_KIND_CHECKS.get(target.kind, set())
            if not target.server_name or not checks:
                continue

            # --- Connection-based checks: game ports only ---
            tcp_ps = next((ps for proto, ps, _ in rows if proto == 'tcp'), None)
            udp_ps = next((ps for proto, ps, _ in rows if proto == 'udp'), None)
            if 'connections' in checks and tcp_ps is not None:
                await self._update_baseline_and_check(
                    target.server_name, target.port, 'tcp', tcp_ps, players, now, config, target.kind
                )
            if 'udp_flood' in checks and udp_ps is not None:
                await self._update_baseline_and_check_udp(
                    target.server_name, target.port, udp_ps, players, now, config,
                    udp_ps.non_player_udp_ips, target.kind
                )
            if 'per_ip' in checks:
                if (target.port, 'tcp') in self._unattributable_ports:
                    continue  # two servers hold the port; no per-IP attribution possible
                await self._check_per_ip_flood(target.server_name, target.port, config, target.kind)

    def _bandwidth_interfaces(self) -> list[str]:
        """
        Adapters the node-wide signal reads, resolved once per process.

        An empty list disables the signal: either a configured name does not exist
        or there is no adapter worth reading. A reading from the wrong adapter is
        worse than no reading, so a configured name that does not exist is worth
        one warning and nothing else.
        """
        if self._node_bw_interfaces is not None:
            return self._node_bw_interfaces
        configured = self.get_config().get('ddos_detection', {}).get('bandwidth_interfaces') or []
        try:
            addrs = psutil.net_if_addrs()
        except Exception as ex:
            self.log.warning("DDoS: the network adapters cannot be listed (%s). "
                             "The node-wide bandwidth signal is disabled.", ex)
            self._node_bw_interfaces = []
            return []
        egress = _egress_address()
        names, missing = resolve_bandwidth_interfaces(configured, addrs, egress)
        if missing:
            self.log.warning(
                "DDoS: ddos_detection.bandwidth_interfaces names %s, which this node does not "
                "have. Available adapters: %s. The node-wide bandwidth signal is disabled.",
                ', '.join(missing), ', '.join(sorted(addrs)) or 'none')
        elif names:
            self.log.info("DDoS: node bandwidth read from %s (egress address %s)",
                          ', '.join(names), egress or 'unknown')
        self._node_bw_interfaces = names
        return names

    @staticmethod
    def _node_bw_counters(interfaces: list[str]) -> dict[str, int] | None:
        """Inbound byte counters of the given adapters, keyed by adapter name."""
        try:
            counters = psutil.net_io_counters(pernic=True)
        except Exception:
            return None
        return {name: int(counters[name].bytes_recv)
                for name in interfaces if name in counters}

    @staticmethod
    def _mbps(value: float) -> str:
        """A byte rate as MB/s, one decimal."""
        return f"{value / (1024 * 1024):.1f} MB/s"

    @staticmethod
    def _byte_rate_floor(mean: float, min_abs_bytes: float) -> tuple[float, str]:
        """
        The rate a per-port byte reading must exceed, and the term that set it.

        Two terms: the port's absolute floor (per-port override, global value or
        kind default) and BYTE_RATE_MEAN_RATIO times the port's learned mean.
        The higher wins, so the floor alone never decides a busy port.
        """
        terms = [
            (float(min_abs_bytes), 'absolute minimum'),
            (float(mean) * BYTE_RATE_MEAN_RATIO,
             f'{BYTE_RATE_MEAN_RATIO:g}x the baseline mean'),
        ]
        return max(terms, key=lambda term: term[0])

    @staticmethod
    def _node_bw_floor(mean: float, std: float, min_abs_bytes: float,
                       threshold_sigma: float) -> tuple[float, str]:
        """
        The rate a reading must exceed, and the term that set it.

        Three terms: the absolute floor, the relative multiple of the baseline
        mean, and the sigma band above the mean. The highest wins, so a near-zero
        spread cannot call a modest burst "3σ".
        """
        terms = [
            (float(min_abs_bytes), 'absolute minimum'),
            (mean * NODE_BW_RATE_MULTIPLE, f'{NODE_BW_RATE_MULTIPLE:g}x the baseline mean'),
            (mean + threshold_sigma * std, f'the baseline mean + {threshold_sigma:g}σ'),
        ]
        return max(terms, key=lambda term: term[0])

    async def _check_node_bandwidth(self) -> None:
        """
        Baseline the inbound rate of the node's WAN adapters and detect a spike.

        Only the adapters resolved by _bandwidth_interfaces are read, so the
        figure the alert names belongs to a named adapter rather than to the sum of
        Ethernet, Wi-Fi, Hyper-V vEthernet and a capture driver's loopback. The
        rate is divided by the monotonic distance between two ticks, so a delayed
        tick reports the same rate as an on-time one. This signal only notifies:
        it never blocks a server.
        """
        config = self.get_config().get('ddos_detection', {})
        if not config.get('enabled', False):
            return

        if 'node' in self._paused_scopes or 'all' in self._paused_scopes:
            return

        interfaces = self._bandwidth_interfaces()
        if not interfaces:
            return

        counters = self._node_bw_counters(interfaces)
        if counters is None:
            return

        tick = time.monotonic()
        previous, last_tick = self._node_bw_last_counters, self._node_bw_last_tick
        self._node_bw_last_counters, self._node_bw_last_tick = counters, tick
        if previous is None or last_tick is None:
            return  # need two samples

        elapsed = tick - last_tick
        if elapsed <= 0:
            return
        rates = {name: max(0, value - previous[name]) / elapsed
                 for name, value in counters.items() if name in previous}
        if not rates:
            return
        bytes_recv_per_sec = int(sum(rates.values()))

        key = self.node.name
        baseline = self._node_bw_baselines.setdefault(
            key, {'count': 0, 'mean_bw': 0.0, 'm2_bw': 0.0})

        # Cooldown check
        cooldown_minutes = config.get('alert_cooldown_minutes', 15)
        last_alert = self._node_bw_alert_cooldown.get(key)

        min_samples = config.get('min_samples', 30)
        if baseline['count'] < min_samples:
            self._update_welford_bw(baseline, bytes_recv_per_sec)
            return

        threshold_sigma = config.get('threshold_sigma', 3.0)
        consecutive_ticks = config.get('consecutive_ticks', 3)
        recovery_ticks = config.get('recovery_ticks', 5)
        min_abs_bytes = config.get('min_abs_recv_mbps', 10) * 1024 * 1024

        std = math.sqrt(baseline['m2_bw'] / baseline['count']) if baseline['count'] > 1 else 0.0
        floor, floor_note = self._node_bw_floor(
            baseline['mean_bw'], std, min_abs_bytes, threshold_sigma)
        reading = NodeBwReading(total=bytes_recv_per_sec, rates=rates,
                                floor=floor, floor_note=floor_note)
        now = datetime.now(timezone.utc)
        is_anomalous = std > 0 and bytes_recv_per_sec > floor and \
                       (bytes_recv_per_sec - baseline['mean_bw']) / std > threshold_sigma

        was_active = self._node_ddos_active

        if is_anomalous:
            self._node_bw_anomaly_streak += 1
            self._record_anomaly_sample(self._node_bw_anomaly_samples, bytes_recv_per_sec)

            if not was_active and self._node_bw_anomaly_streak >= consecutive_ticks:
                self._node_ddos_active = True
                await self._on_node_ddos_start(key, reading, baseline, config)
            elif was_active:
                if not last_alert or (now - last_alert).total_seconds() >= cooldown_minutes * 60:
                    self._node_bw_alert_cooldown[key] = now
                    await self._on_node_ddos_update(key, reading, baseline)
            # A level that stays up without a node block guarding it becomes the
            # new normal, so the alert can end instead of repeating forever.
            if self._migrate_baseline(baseline, 'mean_bw', self._node_signal(key),
                                      self._node_bw_anomaly_samples,
                                      f"node {key} bandwidth", ' B/s'):
                self._node_bw_anomaly_streak = 0
                self._node_bw_anomaly_samples.clear()
        else:
            self._node_bw_anomaly_streak = 0
            self._node_bw_anomaly_samples.clear()

            if was_active:
                rec_count = getattr(self, '_node_bw_recovery_count', 0) + 1
                self._node_bw_recovery_count = rec_count
                if rec_count >= recovery_ticks:
                    self._node_ddos_active = False
                    self._node_bw_recovery_count = 0
                    self._node_bw_alert_cooldown.pop(key, None)
                    await self._on_node_ddos_end(key, bytes_recv_per_sec, baseline)
            else:
                self._node_bw_recovery_count = 0

        # Only update baseline with non-anomalous data
        if not is_anomalous:
            self._update_welford_bw(baseline, bytes_recv_per_sec)

    async def _on_node_ddos_start(self, node_name: str, reading: NodeBwReading, baseline: dict,
                                  config: dict) -> None:
        """
        Called when node-wide DDoS is first confirmed.

        Alerts only. The reading is node-wide — it cannot be attributed to one
        server — so it never blocks: the per-port byte series is the signal that
        acts, because a port and its server are known there.
        """
        total = reading.total
        top = max(reading.rates, key=reading.rates.__getitem__)
        avg = baseline['mean_bw']
        std = math.sqrt(baseline['m2_bw'] / baseline['count']) if baseline['count'] > 1 else 0.0
        z_score = round((total - avg) / std, 1) if std > 0 else 0

        title = f"🔴 Node {node_name}: DDoS START (bandwidth)"
        message = "Node-wide DDoS attack confirmed — notify only, no server was blocked"
        fields = [
            ("Adapter:", f"{top} — {self._mbps(reading.rates[top])}"),
            ("Per adapter:", '\n'.join(f"{name}: {self._mbps(rate)}" for name, rate
                                       in sorted(reading.rates.items(),
                                                 key=lambda item: item[1], reverse=True))),
            ("Inbound (all adapters):", self._mbps(total)),
            ("Effective floor:", f"{self._mbps(reading.floor)} ({reading.floor_note})"),
            ("Baseline avg:", self._mbps(avg)),
            ("StdDev:", self._mbps(std)),
            ("Z-score:", f"{z_score}σ"),
            ("Baseline samples:", f"{baseline['count']}"),
            ("Consecutive anomaly ticks:", f"{config.get('consecutive_ticks', 3)}"),
        ]
        self.log.warning(title)
        try:
            await self.bot.alert(title=title, message=message, server=None, fields=fields)
            await self.bot.audit(f"**DDoS START** on node {node_name}: inbound {self._mbps(total)} "
                                 f"on {top} (floor {self._mbps(reading.floor)}, "
                                 f"{reading.floor_note})")
        except Exception as ex:
            self.log.debug("Failed to send node DDoS start alert: %s", ex)

    async def _on_node_ddos_update(self, node_name: str, reading: NodeBwReading,
                                   baseline: dict) -> None:
        """Periodic update while node-wide DDoS continues."""
        top = max(reading.rates, key=reading.rates.__getitem__)
        avg = baseline['mean_bw']
        std = math.sqrt(baseline['m2_bw'] / baseline['count']) if baseline['count'] > 1 else 0.0

        title = f"⚠️ Node {node_name}: DDoS ongoing (bandwidth)"
        message = "Node-wide DDoS continues — notify only, no server was blocked"
        fields = [
            ("Adapter:", f"{top} — {self._mbps(reading.rates[top])}"),
            ("Inbound (all adapters):", self._mbps(reading.total)),
            ("Effective floor:", f"{self._mbps(reading.floor)} ({reading.floor_note})"),
            ("Baseline avg:", self._mbps(avg)),
            ("StdDev:", self._mbps(std)),
        ]
        self.log.warning(title)
        try:
            await self.bot.alert(title=title, message=message, server=None, fields=fields)
        except Exception as ex:
            self.log.debug("Failed to send node DDoS update: %s", ex)

    async def _on_node_ddos_end(self, node_name: str, bytes_recv_per_sec: int, baseline: dict) -> None:
        """
        Called when node-wide DDoS is confirmed over.

        Alerts only: a node-wide block is never applied by the detection, so this
        path has no server to restore. A block started by hand is lifted by hand.
        """
        self._blocked_signals.discard(self._node_signal(node_name))
        current_mbps = round(bytes_recv_per_sec / (1024 * 1024), 1)
        avg_mbps = round(baseline['mean_bw'] / (1024 * 1024), 1)
        std_mbps = round(math.sqrt(baseline['m2_bw'] / baseline['count']) / (1024 * 1024), 1) if baseline['count'] > 1 else 0

        title = f"🟢 Node {node_name}: DDoS END (bandwidth)"
        message = "Node-wide DDoS ended — bandwidth returned to normal"
        fields = [
            ("Inbound:", f"{current_mbps} MB/s"),
            ("Baseline avg:", f"{avg_mbps} MB/s"),
            ("StdDev:", f"{std_mbps} MB/s\n"),
            ("Baseline samples:", f"{baseline['count']}"),
            ("_ _", "_ _"),
            ("_ _", "_ _")
        ]
        self.log.info(title)
        try:
            await self.bot.alert(title=title, message=message, server=None, fields=fields)
            await self.bot.audit(f"**DDoS END** on node {node_name}: inbound normalized to {current_mbps} MB/s")
        except Exception as ex:
            self.log.debug("Failed to send node DDoS end alert: %s", ex)

    # ------------------------------------------------------------------
    # Manual DDoS block / unblock (can be called via @proxy from Discord)
    # ------------------------------------------------------------------

    @proxy
    async def ensure_firewall_helper(self, node: Node) -> str:
        """
        Start the firewall helper process if it is not already running.
        Returns a status message (empty string on success).
        """
        if self._fw_helper and self._fw_helper.is_running():
            return ""
        try:
            await self._start_firewall_helper()
        except Exception as ex:
            return f"Failed to start firewall helper: {ex}"
        if not self._fw_helper or not self._fw_helper.is_running():
            return "firewall helper failed to start. Check logs for details."
        await self._reconcile_persistent_state()
        return ""

    @proxy
    async def activate_node_block(self, node: Node) -> str:
        """
        Manually activate DDoS blocking for ALL running servers on the node.
        Returns a status message.
        """
        error = await self.ensure_firewall_helper(node)
        if error:
            return error

        config = self.get_config().get('ddos_detection', {})
        await self._ddos_block_all_servers(config)
        blocked = [s.name for s in self.bus.servers.values()
                   if s.status == Status.RUNNING and not s.is_remote]
        return f"Node-wide DDoS block activated. Blocked {len(blocked)} server(s): {', '.join(blocked)}"

    @proxy
    async def deactivate_node_block(self, node: Node) -> str:
        """
        Manually deactivate DDoS blocking for the whole node.
        Returns a status message.
        """
        if not self._fw_helper or not self._fw_helper.is_running():
            return "firewall helper is not running."

        await self._ddos_unblock_all_servers()
        return "Node-wide DDoS block deactivated."

    @proxy
    async def activate_ddos_block(self, server: Server,
                                  protocols: list[str] | None = None) -> str:
        """
        Manually activate DDoS blocking for a specific server.
        protocols: list of 'tcp', 'udp', or 'both'. Defaults to ['tcp', 'udp'].
        Returns a status message.
        """
        error = await self.ensure_firewall_helper(server.node)
        if error:
            return error

        config = self.get_config().get('ddos_detection', {})

        if server.status not in (Status.RUNNING, Status.PAUSED):
            return f"Server {server.name} is not running (status: {server.status})."

        port = int(server.instance.locals.get('dcs_port',
                     server.settings.get('port', 10308)))
        player_ips = [p.ipaddr for p in server.players.values() if p.connected and p.ipaddr]

        if not player_ips:
            self.log.info(f"activate_ddos_block: no player IPs for {server.name}, "
                          f"applying whitelist-only block")

        # Normalize protocols
        if protocols is None:
            protocols = ['tcp', 'udp']
        if 'both' in protocols:
            protocols = ['tcp', 'udp']

        # Mark as under attack, owned by the operator: the recovery ticks of the
        # detection must never lift a block a human applied.
        tcp_key = (server.name, port, 'tcp')
        udp_key = (server.name, port, 'udp')
        if 'tcp' in protocols:
            self._port_ddos_active[tcp_key] = True
            self._block_owners[tcp_key] = 'manual'
        if 'udp' in protocols:
            self._port_ddos_active[udp_key] = True
            self._block_owners[udp_key] = 'manual'

        from .portstats import PortStats
        blocked = []

        if 'tcp' in protocols:
            tcp_ps = PortStats(port=port, protocol='tcp', tcp_conns=len(player_ips))
            await self._on_ddos_start(
                server_name=server.name, port=port, proto='tcp',
                ps=tcp_ps, players=len(player_ips),
                excess_conns=0, baseline={'mean': 0, 'm2': 0, 'count': 1},
                config=config, action_override='block'
            )
            blocked.append('tcp')

        if 'udp' in protocols:
            udp_ps = PortStats(port=port, protocol='udp')
            await self._on_ddos_start_udp(
                server_name=server.name, port=port,
                ps=udp_ps, players=len(player_ips),
                non_player_udp_count=0,
                baseline={'mean': 0, 'm2': 0, 'count': 1},
                config=config, action_override='block'
            )
            blocked.append('udp')

        proto_str = '+'.join(blocked)
        return f"{server.name} blocked ({proto_str}/{port}) with {len(player_ips)} player IPs allowed."

    @proxy
    async def deactivate_ddos_block(self, server: Server) -> str:
        """
        Manually deactivate DDoS blocking for a specific server.
        Returns a status message.
        """
        if not self._fw_helper or not self._fw_helper.is_running():
            return "firewall helper is not running."

        port = int(server.instance.locals.get('dcs_port',
                     server.settings.get('port', 10308)))

        tcp_key = (server.name, port, 'tcp')
        udp_key = (server.name, port, 'udp')

        if not self._port_ddos_active.get(tcp_key, False) and \
           not self._port_ddos_active.get(udp_key, False):
            return f"{server.name} is not currently blocked."

        self._port_ddos_active.pop(tcp_key, None)
        self._port_ddos_active.pop(udp_key, None)
        self._block_owners.pop(tcp_key, None)
        self._block_owners.pop(udp_key, None)

        from .portstats import PortStats
        players = len([p for p in server.players.values() if p.connected]) if server.status in (Status.RUNNING, Status.PAUSED) else 0
        tcp_ps = PortStats(port=port, protocol='tcp', tcp_conns=players)
        udp_ps = PortStats(port=port, protocol='udp')

        await self._on_ddos_end(
            server_name=server.name, port=port, proto='tcp',
            ps=tcp_ps, players=players, excess_conns=0,
            baseline={'mean': 0, 'm2': 0, 'count': 1},
            action_override='block'
        )
        await self._on_ddos_end_udp(
            server_name=server.name, port=port,
            ps=udp_ps, players=players,
            non_player_udp_count=0,
            baseline={'mean': 0, 'm2': 0, 'count': 1},
            action_override='block'
        )
        return f"{server.name} DDoS block deactivated."

    # ------------------------------------------------------------------
    # Manual pause / resume of DDoS detection
    # ------------------------------------------------------------------

    async def pause_detection(self, scope: str) -> str:
        """
        Pause DDoS detection for a given scope.
        Scope: 'node' (node-wide bandwidth), 'port' (per-port TCP/UDP), or 'all'.
        Returns a status message.
        """
        valid_scopes = {'node', 'port', 'all'}
        if scope not in valid_scopes:
            return f"Invalid scope '{scope}'. Use: node, port, all."
        if scope == 'all':
            self._paused_scopes.update({'node', 'port'})
            return "All DDoS detection paused (node + port)."
        if scope in self._paused_scopes:
            return f"DDoS detection for '{scope}' is already paused."
        self._paused_scopes.add(scope)
        self.log.info(f"DDoS detection paused: {scope}")
        return f"DDoS detection paused: {scope}."

    async def resume_detection(self, scope: str) -> str:
        """
        Resume DDoS detection for a given scope.
        Scope: 'node' (node-wide bandwidth), 'port' (per-port TCP/UDP), or 'all'.
        Returns a status message.
        """
        valid_scopes = {'node', 'port', 'all'}
        if scope not in valid_scopes:
            return f"Invalid scope '{scope}'. Use: node, port, all."
        if scope == 'all':
            self._paused_scopes.discard('node')
            self._paused_scopes.discard('port')
            return "All DDoS detection resumed (node + port)."
        if scope not in self._paused_scopes:
            return f"DDoS detection for '{scope}' is not paused."
        self._paused_scopes.discard(scope)
        self.log.info(f"DDoS detection resumed: {scope}")
        return f"DDoS detection resumed: {scope}."

    # ------------------------------------------------------------------
    # Manual baseline reset
    # ------------------------------------------------------------------

    @staticmethod
    def _label_belongs_to(server_name: str, label: str) -> bool:
        """A series label belongs to a server when it is the server or one of its ports."""
        return label == server_name or label.startswith(f'{server_name}:')

    def _reset_port_series(self, server_name: str | None) -> tuple[int, set[str]]:
        """
        Drop every per-port baseline, streak and pending migration sample in scope.

        Returns how many baselines were dropped and the labels they carried.
        """
        dropped, labels = 0, set()
        stores = (
            (self._port_baselines, self._port_anomaly_streak, self._port_anomaly_samples),
            (self._byte_baselines, self._byte_anomaly_streak, self._byte_anomaly_samples),
        )
        for baselines, streaks, samples in stores:
            for key in set(baselines) | set(streaks) | set(samples):
                if server_name and not self._label_belongs_to(server_name, key[0]):
                    continue
                if baselines.pop(key, None) is not None:
                    dropped += 1
                    labels.add(key[0])
                streaks.pop(key, None)
                samples.pop(key, None)
        return dropped, labels

    def _reset_node_series(self) -> bool:
        """Drop the node-wide bandwidth baseline, its streak and pending samples."""
        existed = self._node_bw_baselines.pop(self.node.name, None) is not None
        self._node_bw_anomaly_streak = 0
        self._node_bw_recovery_count = 0
        self._node_bw_anomaly_samples.clear()
        return existed

    @proxy
    async def reset_baseline(self, node: Node, scope: str, server_name: str | None = None) -> str:
        """
        Clear learned DDoS baselines on one node.

        Proxied so the node that owns the series clears its own: scope 'all'
        clears every per-port series and the node-wide bandwidth signal,
        'server' only the per-port series of that server, 'node' only the
        node-wide bandwidth signal. The anomaly streak and the pending migration
        samples go with the baseline; a detection that is currently active keeps
        its flag, so a running alert still ends on its own recovery ticks.
        Returns a sentence naming what was cleared.
        """
        return self._reset_baseline(scope, server_name)

    def _reset_baseline(self, scope: str, server_name: str | None = None) -> str:
        """Clear the baselines in scope. See reset_baseline for the scopes."""
        valid_scopes = {'all', 'server', 'node'}
        if scope not in valid_scopes:
            return f"Invalid scope '{scope}'. Use: all, server, node."
        if scope == 'server' and not server_name:
            return "No server given for the 'server' scope."
        series, labels = (0, set())
        if scope in ('all', 'server'):
            series, labels = self._reset_port_series(server_name)
        node_cleared = self._reset_node_series() if scope in ('all', 'node') else False
        parts = []
        if series:
            parts.append(f"{series} port series ({', '.join(sorted(labels))})")
        if node_cleared:
            parts.append(f"node bandwidth ({self.node.name})")
        if not parts:
            return "No DDoS baseline matched. Nothing was cleared."
        self.log.info(f"DDoS baselines reset ({scope}): {'; '.join(parts)}")
        return f"Cleared DDoS baselines: {'; '.join(parts)}."

    async def _ddos_block_all_servers(self, config: dict) -> None:
        """
        Node-wide DDoS response: block ALL running servers to known player IPs.
        Reuses the existing per-instance _on_ddos_start/_on_ddos_start_udp methods
        so each server gets its own firewall rules, log tails, and dynamic whitelists.
        """
        for server in self.bus.servers.values():
            if server.is_remote or server.status != Status.RUNNING:
                continue
            port = int(server.instance.locals.get('dcs_port',
                         server.settings.get('port', 10308)))
            server_name = server.name

            # Skip if already under individual attack (either TCP or UDP)
            tcp_key = (server_name, port, 'tcp')
            udp_key = (server_name, port, 'udp')
            if self._port_ddos_active.get(tcp_key, False) or \
               self._port_ddos_active.get(udp_key, False):
                self.log.info(f"Node block: {server_name} already under individual attack, skipping")
                continue

            # Mark as under attack so _collect_port_traffic sets under_attack=True in DB.
            # A node-wide block is operator-applied: it is lifted by the command only.
            self._port_ddos_active[tcp_key] = True
            self._port_ddos_active[udp_key] = True
            self._block_owners[tcp_key] = 'manual'
            self._block_owners[udp_key] = 'manual'

            # Collect player IPs from the server's active player list
            player_ips = [p.ipaddr for p in server.players.values() if p.connected and p.ipaddr]

            self.log.info(f"Node block: blocking {server_name} ({port}) with {len(player_ips)} player IPs")

            # Build minimal PortStats for the callbacks
            from .portstats import PortStats
            tcp_ps = PortStats(port=port, protocol='tcp', tcp_conns=len(player_ips))
            udp_ps = PortStats(port=port, protocol='udp')

            # Call existing per-instance methods — they handle firewall rules,
            # log tails, alerts, etc.
            await self._on_ddos_start(
                server_name=server_name, port=port, proto='tcp',
                ps=tcp_ps, players=len(player_ips),
                excess_conns=0, baseline={'mean': 0, 'm2': 0, 'count': 1},
                config=config, action_override='block'
            )
            await self._on_ddos_start_udp(
                server_name=server_name, port=port,
                ps=udp_ps, players=len(player_ips),
                non_player_udp_count=0,
                baseline={'mean': 0, 'm2': 0, 'count': 1},
                config=config, action_override='block'
            )

            self._node_blocked_servers.add(server_name)

        self.log.info(f"Node block complete: {len(self._node_blocked_servers)} servers blocked")

    async def _ddos_unblock_all_servers(self) -> None:
        """
        Node-wide DDoS recovery: unblock all servers that were blocked by the
        node-wide event. Only touches servers in _node_blocked_servers.
        """
        from .portstats import PortStats

        for server_name in list(self._node_blocked_servers):
            server = self.bus.servers.get(server_name)
            if not server:
                # The server left while the node-wide block was up: its port is
                # unknown, so every key it holds goes, or the flags outlive it.
                self.log.warning(
                    f"Node unblock: {server_name} no longer exists, dropping its block state")
                for key in [k for k in self._port_ddos_active if k[0] == server_name]:
                    self._port_ddos_active.pop(key, None)
                for key in [k for k in self._block_owners if k[0] == server_name]:
                    self._block_owners.pop(key, None)
                continue
            port = int(server.instance.locals.get('dcs_port',
                         server.settings.get('port', 10308)))

            self.log.info(f"Node unblock: restoring {server_name} ({port})")

            # Clear attack state
            self._port_ddos_active.pop((server_name, port, 'tcp'), None)
            self._port_ddos_active.pop((server_name, port, 'udp'), None)
            self._block_owners.pop((server_name, port, 'tcp'), None)
            self._block_owners.pop((server_name, port, 'udp'), None)

            # Build minimal PortStats for the end callbacks
            players = len([p for p in server.players.values() if p.connected]) if server.status == Status.RUNNING else 0
            tcp_ps = PortStats(port=port, protocol='tcp', tcp_conns=players)
            udp_ps = PortStats(port=port, protocol='udp')

            await self._on_ddos_end(
                server_name=server_name, port=port, proto='tcp',
                ps=tcp_ps, players=players, excess_conns=0,
                baseline={'mean': 0, 'm2': 0, 'count': 1},
                action_override='block'
            )
            await self._on_ddos_end_udp(
                server_name=server_name, port=port,
                ps=udp_ps, players=players,
                non_player_udp_count=0,
                baseline={'mean': 0, 'm2': 0, 'count': 1},
                action_override='block'
            )

        self._node_blocked_servers.clear()
        self.log.info("Node unblock complete")

    async def _check_per_ip_flood(self, server_name: str, port: int,
                                   config: dict, kind: str = 'game') -> None:
        """
        Check the TCP connections each remote IP holds on one game port.

        A normal player holds exactly 1 TCP connection, so an IP above
        max_conns_per_ip is a single-IP flood / port-opening attack. The count is
        per IP, not per player: several players behind one NAT address add up,
        so a site can reach the limit with no attacker behind it.

        The configured `action` decides the response. `alert` names the address
        once per run above the limit and writes no rule; `block` writes the
        persistent auto-block for it, carrying the time it was applied so the
        rule can be lifted again when it expires.
        """
        max_conns = int(self._threshold(config, kind, port, 'max_conns_per_ip', 3))
        if max_conns <= 0:
            return  # disabled

        key = (server_name, port)
        ip_counts = self._ip_conn_counts.get(key, {})
        over_limit = {ip: count for ip, count in ip_counts.items() if count > max_conns}

        if config.get('action') != 'block':
            warned = self._per_ip_alerted.setdefault(key, set())
            for ip, count in over_limit.items():
                if ip in warned:
                    continue
                warned.add(ip)
                self.log.warning(
                    f"DDoS per-IP: {ip} holds {count} TCP connections to "
                    f"{server_name}:{port} (limit {max_conns}). action is 'alert', "
                    f"no block is written."
                )
            # An address back under the limit can be reported again if it returns.
            warned.intersection_update(over_limit)
            return

        self._per_ip_alerted.pop(key, None)

        for ip, count in over_limit.items():
            if ip in self._auto_blocked_ips:
                continue
            if ip in self._unrecorded_rule_ips:
                # Already in the rule without a register row: a manual blacklist
                # entry or a legacy block. Recording it now would give the
                # operator's entry an expiry.
                continue
            self.log.warning(
                f"Per-IP flood: {ip} has {count} connections to "
                f"{server_name}:{port} (max {max_conns})"
            )
            # Auto-block this IP for the block lifetime
            if self._fw_helper:
                try:
                    response = await self._send_helper_command(f"block_ip {ip}")
                    if not response.startswith('OK'):
                        self.log.warning(f"Auto-block failed for {ip}: {response}")
                        continue
                    if _helper_marker(response) == 'ALREADY_BLOCKED':
                        # The rule already held the address before this call: it
                        # is a manual blacklist entry or a legacy block. A row
                        # would give somebody else's block an expiry, so none is
                        # written and the address is only named once.
                        self._unrecorded_rule_ips.add(ip)
                        self.log.warning(
                            f"Per-IP flood: {ip} has {count} connections to "
                            f"{server_name}:{port} (max {max_conns}) and is already in "
                            f"the block rule with no register row. It is not recorded, "
                            f"so it never expires; lift it with /ddos blacklist remove.")
                        continue
                    applied_at = datetime.now(timezone.utc)
                    recorded = await self._record_auto_block(ip, applied_at)
                    self._auto_blocked_ips[ip] = applied_at
                    self.log.info(
                        f"Auto-blocked IP {ip} ({count} conns to {server_name}:{port}) "
                        f"for {AUTO_BLOCK_TTL_HOURS} h")
                    if recorded:
                        message = (
                            f"**Auto-blocked IP {ip}** — {count} TCP connections "
                            f"to {server_name}:{port} (threshold: {max_conns}), "
                            f"lifted automatically after {AUTO_BLOCK_TTL_HOURS} h")
                    else:
                        message = (
                            f"**Auto-blocked IP {ip}** — {count} TCP connections "
                            f"to {server_name}:{port} (threshold: {max_conns}), NOT recorded "
                            f"in the block register, so nothing lifts it automatically")
                    await self.bot.audit(message)
                except Exception as ex:
                    self.log.warning(f"Auto-block command failed for {ip}: {ex}")

    def _auto_blocked_ages(self) -> list[tuple[str, float]]:
        """The auto-blocked IPs with the age of each block in seconds, oldest first."""
        now = datetime.now(timezone.utc)
        return sorted(((ip, (now - since).total_seconds())
                       for ip, since in self._auto_blocked_ips.items()),
                      key=lambda entry: entry[1], reverse=True)

    async def _lift_auto_block(self, ip: str) -> str:
        """
        Lift one automatic block: the rule entry and the register row go together.

        The block leaves the in-memory copy only when the helper confirms the
        rule is gone, so a failed lift is retried on the next tick. The row is
        then deleted; a row that cannot be deleted is dropped by the next
        reconciliation, which sees the rule no longer holds the address.
        """
        if ip in self._unrecorded_rule_ips:
            return (f"IP {ip} is a manual blacklist entry or a legacy block with no register "
                    f"row, so it never expires. Lift it with /ddos blacklist remove.")
        if ip not in self._auto_blocked_ips:
            return f"IP {ip} is not auto-blocked on this node."
        if not self._fw_helper or not self._fw_helper.is_running():
            return "firewall helper is not running."
        try:
            response = await self._send_helper_command(f"unblock_ip {ip}")
        except Exception as ex:
            return f"Error unblocking {ip}: {ex}"
        if not response.startswith('OK'):
            return f"Failed to unblock {ip}: {response}"
        self._auto_blocked_ips.pop(ip, None)
        self._unrecorded_rule_ips.discard(ip)
        await self._forget_auto_block(ip)
        self.log.info(f"Auto-block lifted for {ip}")
        return f"IP {ip} unblocked. {response[3:]}"

    async def _expire_auto_blocks(self) -> None:
        """
        Lift every automatic block older than AUTO_BLOCK_TTL_HOURS.

        The register is read before anything is compared, so a row written by an
        earlier process expires on time and a block lifted by hand is not
        touched. An unreadable register leaves the in-memory copy in use, which
        only ever holds addresses recorded as automatic.
        """
        if not self._fw_helper or not self._fw_helper.is_running():
            return  # nothing to lift through; the next tick retries
        await self._sync_auto_blocks()
        if not self._auto_blocked_ips:
            return
        now = datetime.now(timezone.utc)
        ttl = timedelta(hours=AUTO_BLOCK_TTL_HOURS)
        for ip, blocked_at in list(self._auto_blocked_ips.items()):
            if now - blocked_at < ttl:
                continue
            result = await self._lift_auto_block(ip)
            if ip in self._auto_blocked_ips:
                self.log.warning(f"Auto-block expiry failed for {ip}: {result}")
                continue
            self.log.info(f"Auto-block expired for {ip} after {AUTO_BLOCK_TTL_HOURS} h")
            try:
                await self.bot.audit(
                    f"**Auto-block expired** for {ip} after {AUTO_BLOCK_TTL_HOURS} h — "
                    f"the firewall rule was lifted")
            except Exception as ex:
                self.log.debug("Failed to audit an expired auto-block: %s", ex)

    def _update_welford_single(self, baseline: dict, value: float) -> None:
        """Welford update for a single scalar value. Uses 'mean'/'m2' keys."""
        baseline['count'] += 1
        n = baseline['count']
        delta = value - baseline['mean']
        baseline['mean'] += delta / n
        delta2 = value - baseline['mean']
        baseline['m2'] += delta * delta2

    def _update_welford_bw(self, baseline: dict, value: float) -> None:
        """Welford update for node bandwidth. Uses 'mean_bw'/'m2_bw' keys."""
        baseline['count'] += 1
        n = baseline['count']
        delta = value - baseline['mean_bw']
        baseline['mean_bw'] += delta / n
        delta2 = value - baseline['mean_bw']
        baseline['m2_bw'] += delta * delta2

    @staticmethod
    def _port_signal(server_name: str, port: int, proto: str) -> tuple:
        """Identity of one per-port connection/UDP signal."""
        return 'port', server_name, port, proto

    @staticmethod
    def _byte_signal(label: str, port: int, proto: str) -> tuple:
        """Identity of one per-port byte-rate signal."""
        return 'byte', label, port, proto

    @staticmethod
    def _node_signal(node_name: str) -> tuple:
        """Identity of the node-wide bandwidth signal."""
        return 'node', node_name

    @staticmethod
    def _record_anomaly_sample(samples: list[float], value: float) -> None:
        """Append one sample of the current anomalous run, keep the last window."""
        samples.append(float(value))
        if len(samples) > BASELINE_MIGRATION_TICKS:
            del samples[:len(samples) - BASELINE_MIGRATION_TICKS]

    def _migrate_baseline(self, baseline: dict, mean_key: str, signal: tuple,
                          samples: list[float], label: str, unit: str = '') -> bool:
        """
        Fold a sustained anomalous level into the baseline as the new normal.

        Only a signal a firewall block guards is exempt: that one is an attack,
        and folding it would teach the baseline to accept attacks. The centre
        moves to the run's mean while the stored spread stays, so the next tick
        has to move by a real margin before it alerts again.
        """
        if signal in self._blocked_signals or len(samples) < BASELINE_MIGRATION_TICKS:
            return False
        old_level = float(baseline[mean_key])
        new_level = sum(samples) / len(samples)
        baseline[mean_key] = new_level
        self.log.info(
            f"- DDoS baseline migrated for {label}: mean {old_level:.0f}{unit} "
            f"-> {new_level:.0f}{unit} after {len(samples)} sustained anomalous ticks "
            f"with no block applied"
        )
        return True

    def _get_baseline(self, key: tuple[str, int, str]) -> dict:
        """Get or initialize the baseline for a (server, port, protocol)."""
        if key not in self._port_baselines:
            self._port_baselines[key] = {
                'count': 0,
                'mean': 0.0,
                'm2': 0.0,
            }
        return self._port_baselines[key]

    async def _update_baseline_and_check(
        self,
        server_name: str,
        port: int,
        proto: str,
        ps: 'PortStats',
        players: int,
        now: datetime,
        config: dict,
        kind: str = 'game',
    ) -> None:
        """
        Update the running baseline (Welford's online algorithm) and check for anomalies.

        Uses a state machine: normal → suspicious (consecutive anomalies) → DDoS detected.
        Fires on_ddos_start callback when DDoS is first confirmed, and on_ddos_end
        callback when traffic returns to normal for a sustained period.

        The core signal is "excess connections": total connections minus the expected
        connections from known players (players × 2 for TCP+UDP). Each player has
        exactly 2 connections. Everything above that is excess — ED probes, port
        scanners, or attack bots. The baseline learns normal excess per server and
        alerts when excess spikes significantly.
        """
        key = (server_name, port, proto)
        baseline = self._get_baseline(key)

        # Each player has 1 TCP connection. Excess is everything above that.
        # UDP is invisible to psutil (connectionless), so we only count TCP.
        expected_conns = players
        excess_conns = max(0, ps.tcp_conns - expected_conns)

        # Need minimum samples before we can detect anomalies
        min_samples = int(self._threshold(config, kind, port, 'min_samples', 30))
        if baseline['count'] < min_samples:
            self._update_welford_single(baseline, excess_conns)
            return

        threshold_sigma = float(self._threshold(config, kind, port, 'threshold_sigma', 3.0))
        consecutive_ticks = int(self._threshold(config, kind, port, 'consecutive_ticks', 3))
        recovery_ticks = int(self._threshold(config, kind, port, 'recovery_ticks', 5))

        # Check if current tick is anomalous based on excess connections
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0
        is_anomalous = False
        min_excess_conns = int(self._threshold(config, kind, port, 'min_excess_conns', 10))
        if std > 0 and excess_conns >= min_excess_conns:
            z_score = (excess_conns - baseline['mean']) / std
            if z_score > threshold_sigma:
                is_anomalous = True

        was_active = self._port_ddos_active.get(key, False)

        if is_anomalous:
            streak = self._port_anomaly_streak.get(key, 0) + 1
            self._port_anomaly_streak[key] = streak
            samples = self._port_anomaly_samples.setdefault(key, [])
            self._record_anomaly_sample(samples, excess_conns)

            if not was_active and streak >= consecutive_ticks:
                self._port_ddos_active[key] = True
                await self._on_ddos_start(server_name, port, proto, ps, players,
                                          excess_conns, baseline, config)
            elif was_active:
                cooldown_minutes = config.get('alert_cooldown_minutes', 15)
                last_alert = self._port_alert_cooldown.get(key)
                if not last_alert or (now - last_alert).total_seconds() >= cooldown_minutes * 60:
                    self._port_alert_cooldown[key] = now
                    await self._raise_ddos_alert(server_name, port, proto, ps, players,
                                                 excess_conns, baseline)
            # A level that stays up without a block guarding it becomes the new
            # normal, so the alert can end instead of repeating forever.
            if self._migrate_baseline(baseline, 'mean', self._port_signal(server_name, port, proto),
                                      samples, f"{server_name} {proto}/{port} excess connections"):
                self._port_anomaly_streak[key] = 0
                self._port_anomaly_samples.pop(key, None)
        else:
            self._port_anomaly_streak[key] = 0
            self._port_anomaly_samples.pop(key, None)

            if was_active:
                recovery_key = key + ('_recovery',)
                if key in self._block_owners:
                    # An owned block outlives quiet traffic: only its owner lifts it.
                    self._port_anomaly_streak.pop(recovery_key, None)
                else:
                    recovery_count = self._port_anomaly_streak.get(recovery_key, 0) + 1
                    self._port_anomaly_streak[recovery_key] = recovery_count
                    if recovery_count >= recovery_ticks:
                        self._port_ddos_active[key] = False
                        self._port_anomaly_streak.pop(recovery_key, None)
                        self._port_alert_cooldown.pop(key, None)
                        await self._on_ddos_end(server_name, port, proto, ps, players,
                                                excess_conns, baseline)
            else:
                self._port_anomaly_streak.pop(key + ('_recovery',), None)

        # Only update baseline with non-anomalous data to prevent contamination
        if not is_anomalous:
            self._update_welford_single(baseline, excess_conns)

    async def _update_baseline_and_check_udp(
        self,
        server_name: str,
        port: int,
        ps: 'PortStats',
        players: int,
        now: datetime,
        config: dict,
        non_player_udp_count: int,
        kind: str = 'game',
    ) -> None:
        """
        Baseline & anomaly check for UDP non-player source IPs (Signal 2).

        This is independent from the TCP excess baseline. A server can have
        a UDP DDoS without a TCP flood, or vice versa.

        The signal is: number of unique source IPs sending UDP to the DCS port
        that are NOT in the TCP player IP set. Normal = a few ED probes.
        DDoS = hundreds/thousands of unique IPs.
        """
        key = (server_name, port, 'udp')
        baseline = self._get_baseline(key)

        min_samples = int(self._threshold(config, kind, port, 'min_samples', 30))
        if baseline['count'] < min_samples:
            self._update_welford_single(baseline, non_player_udp_count)
            return

        threshold_sigma = float(self._threshold(config, kind, port, 'threshold_sigma', 3.0))
        consecutive_ticks = int(self._threshold(config, kind, port, 'consecutive_ticks', 3))
        recovery_ticks = int(self._threshold(config, kind, port, 'recovery_ticks', 5))

        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0
        is_anomalous = False
        min_non_player_ips = int(self._threshold(config, kind, port, 'min_non_player_ips', 10))
        if std > 0 and non_player_udp_count >= min_non_player_ips:
            z_score = (non_player_udp_count - baseline['mean']) / std
            if z_score > threshold_sigma:
                is_anomalous = True

        was_active = self._port_ddos_active.get(key, False)

        if is_anomalous:
            streak = self._port_anomaly_streak.get(key, 0) + 1
            self._port_anomaly_streak[key] = streak
            samples = self._port_anomaly_samples.setdefault(key, [])
            self._record_anomaly_sample(samples, non_player_udp_count)

            if not was_active and streak >= consecutive_ticks:
                self._port_ddos_active[key] = True
                await self._on_ddos_start_udp(server_name, port, ps, players,
                                              non_player_udp_count, baseline, config)
            elif was_active:
                cooldown_minutes = config.get('alert_cooldown_minutes', 15)
                last_alert = self._port_alert_cooldown.get(key)
                if not last_alert or (now - last_alert).total_seconds() >= cooldown_minutes * 60:
                    self._port_alert_cooldown[key] = now
                    await self._raise_ddos_alert_udp(server_name, port, ps, players,
                                                     non_player_udp_count, baseline)
            # A level that stays up without a block guarding it becomes the new
            # normal, so the alert can end instead of repeating forever.
            if self._migrate_baseline(baseline, 'mean', self._port_signal(server_name, port, 'udp'),
                                      samples, f"{server_name} udp/{port} non-player sources"):
                self._port_anomaly_streak[key] = 0
                self._port_anomaly_samples.pop(key, None)
        else:
            self._port_anomaly_streak[key] = 0
            self._port_anomaly_samples.pop(key, None)

            if was_active:
                recovery_key = key + ('_recovery',)
                if key in self._block_owners:
                    # An owned block outlives quiet traffic: only its owner lifts it.
                    self._port_anomaly_streak.pop(recovery_key, None)
                else:
                    recovery_count = self._port_anomaly_streak.get(recovery_key, 0) + 1
                    self._port_anomaly_streak[recovery_key] = recovery_count
                    if recovery_count >= recovery_ticks:
                        self._port_ddos_active[key] = False
                        self._port_anomaly_streak.pop(recovery_key, None)
                        self._port_alert_cooldown.pop(key, None)
                        await self._on_ddos_end_udp(server_name, port, ps, players,
                                                    non_player_udp_count, baseline)
            else:
                self._port_anomaly_streak.pop(key + ('_recovery',), None)

        if not is_anomalous:
            self._update_welford_single(baseline, non_player_udp_count)

    async def _update_byte_baseline_and_check(self, target: PortTarget, proto: str, ps: 'PortStats',
                                              rate_in: float, now: datetime, config: dict) -> None:
        """
        Welford baseline over one port's inbound byte rate, with the same
        state machine as the connection checks: a run of anomalous ticks
        confirms an attack, a run of normal ticks ends it.

        The rate arrives already divided by the measured tick interval, so a
        delayed or backlogged monitoring loop cannot make traffic look faster
        than it was. A tick is anomalous only when the rate clears both the
        absolute floor and BYTE_RATE_MEAN_RATIO times the learned mean, and its
        z-score is above threshold_sigma.
        """
        key = (target.label, target.port, proto)
        baseline = self._byte_baselines.setdefault(key, {'count': 0, 'mean': 0.0, 'm2': 0.0})

        min_samples = int(self._threshold(config, target.kind, target.port, 'min_samples', 30))
        if baseline['count'] < min_samples:
            self._update_welford_single(baseline, rate_in)
            return

        threshold_sigma = float(self._threshold(config, target.kind, target.port, 'threshold_sigma', 3.0))
        consecutive_ticks = int(self._threshold(config, target.kind, target.port, 'consecutive_ticks', 3))
        recovery_ticks = int(self._threshold(config, target.kind, target.port, 'recovery_ticks', 5))
        min_abs_bytes = float(self._threshold(config, target.kind, target.port,
                                             'min_abs_bytes_per_sec', 0))

        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0.0
        floor, _floor_note = self._byte_rate_floor(baseline['mean'], min_abs_bytes)
        is_anomalous = False
        if std > 0 and rate_in >= floor:
            is_anomalous = (rate_in - baseline['mean']) / std > threshold_sigma

        was_active = self._byte_ddos_active.get(key, False)

        if is_anomalous:
            streak = self._byte_anomaly_streak.get(key, 0) + 1
            self._byte_anomaly_streak[key] = streak
            samples = self._byte_anomaly_samples.setdefault(key, [])
            self._record_anomaly_sample(samples, rate_in)

            if not was_active and streak >= consecutive_ticks:
                self._byte_ddos_active[key] = True
                await self._on_byte_ddos_start(target, proto, ps, rate_in, baseline, config)
            elif was_active:
                cooldown_minutes = config.get('alert_cooldown_minutes', 15)
                last_alert = self._byte_alert_cooldown.get(key)
                if not last_alert or (now - last_alert).total_seconds() >= cooldown_minutes * 60:
                    self._byte_alert_cooldown[key] = now
                    await self._raise_byte_ddos_alert(target, proto, ps, rate_in, baseline)
            # This signal applies no firewall block, so a sustained level is the
            # new normal: fold it and let the recovery ticks end the alert.
            if self._migrate_baseline(baseline, 'mean', self._byte_signal(target.label, target.port, proto),
                                      samples, f"{target.label} {proto}/{target.port} byte rate", ' B/s'):
                self._byte_anomaly_streak[key] = 0
                self._byte_anomaly_samples.pop(key, None)
        else:
            self._byte_anomaly_streak[key] = 0
            self._byte_anomaly_samples.pop(key, None)

            if was_active:
                recovery_key = key + ('_recovery',)
                recovery_count = self._byte_anomaly_streak.get(recovery_key, 0) + 1
                self._byte_anomaly_streak[recovery_key] = recovery_count
                if recovery_count >= recovery_ticks:
                    self._byte_ddos_active[key] = False
                    self._byte_anomaly_streak.pop(recovery_key, None)
                    self._byte_alert_cooldown.pop(key, None)
                    await self._on_byte_ddos_end(target, proto, ps, rate_in, baseline)
            else:
                self._byte_anomaly_streak.pop(key + ('_recovery',), None)

        # Only update the baseline with non-anomalous data to prevent contamination
        if not is_anomalous:
            self._update_welford_single(baseline, rate_in)

    async def _on_byte_ddos_start(self, target: PortTarget, proto: str, ps: 'PortStats',
                                  rate_in: float, baseline: dict, config: dict) -> None:
        """Alert on a confirmed byte-rate attack on one port."""
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0.0
        z_score = (rate_in - baseline['mean']) / std if std > 0 else 0.0
        current_mbps = rate_in / (1024 * 1024)
        avg_mbps = baseline['mean'] / (1024 * 1024)
        min_abs_bytes = float(self._threshold(config, target.kind, target.port,
                                             'min_abs_bytes_per_sec', 0))
        floor, floor_note = self._byte_rate_floor(baseline['mean'], min_abs_bytes)

        title = f"🔴 DDoS START on {target.label}\n({proto.upper()} port {target.port}, byte rate)"
        fields = [
            ("Inbound:", f"{current_mbps:.2f} MB/s"),
            ("Bytes this tick:", f"{ps.bytes_in}"),
            ("Baseline avg:", f"{avg_mbps:.2f} MB/s"),
            ("StdDev:", f"{std / (1024 * 1024):.2f} MB/s"),
            ("Z-score:", f"{z_score:.1f}σ"),
            ("Byte floor:", f"{self._mbps(floor)} ({floor_note})"),
            ("Mean multiple:", f"{BYTE_RATE_MEAN_RATIO:g}x the baseline mean"),
            ("Port kind:", f"{target.kind}"),
            ("Baseline samples:", f"{baseline['count']}"),
            ("Consecutive anomaly ticks:", f"{self._threshold(config, target.kind, target.port, 'consecutive_ticks', 3)}")
        ]
        self.log.warning(title.replace('\n', ' '))
        try:
            server = self.bus.servers.get(target.server_name) if self.bus and target.server_name else None
            await self.bot.alert(title=title,
                                 message="DDoS attack confirmed on the inbound byte rate",
                                 server=server, fields=fields)
            await self.bot.audit(
                f"**DDoS START** on {target.label} ({proto.upper()} {target.port}): "
                f"inbound {current_mbps:.2f} MB/s (baseline {avg_mbps:.2f} MB/s)"
            )
        except Exception as ex:
            self.log.debug("Failed to send byte-rate DDoS start alert: %s", ex)

    async def _raise_byte_ddos_alert(self, target: PortTarget, proto: str, ps: 'PortStats',
                                     rate_in: float, baseline: dict) -> None:
        """Repeat alert while a byte-rate attack on one port continues."""
        current_mbps = rate_in / (1024 * 1024)
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0.0

        title = f"⚠️ DDoS ongoing on {target.label}\n({proto.upper()} port {target.port}, byte rate)"
        fields = [
            ("Inbound:", f"{current_mbps:.2f} MB/s"),
            ("Baseline avg:", f"{baseline['mean'] / (1024 * 1024):.2f} MB/s"),
            ("StdDev:", f"{std / (1024 * 1024):.2f} MB/s")
        ]
        self.log.warning(title.replace('\n', ' '))
        try:
            server = self.bus.servers.get(target.server_name) if self.bus and target.server_name else None
            await self.bot.alert(title=title, message="Byte-rate DDoS continues", server=server, fields=fields)
        except Exception as ex:
            self.log.debug("Failed to send byte-rate DDoS update: %s", ex)

    async def _on_byte_ddos_end(self, target: PortTarget, proto: str, ps: 'PortStats',
                                rate_in: float, baseline: dict) -> None:
        """Alert when the byte rate on a port has returned to normal."""
        current_mbps = rate_in / (1024 * 1024)
        title = f"🟢 DDoS END on {target.label}\n({proto.upper()} port {target.port}, byte rate)"
        fields = [
            ("Inbound:", f"{current_mbps:.2f} MB/s"),
            ("Baseline avg:", f"{baseline['mean'] / (1024 * 1024):.2f} MB/s"),
            ("Baseline samples:", f"{baseline['count']}")
        ]
        self.log.info(title.replace('\n', ' '))
        try:
            server = self.bus.servers.get(target.server_name) if self.bus and target.server_name else None
            await self.bot.alert(title=title,
                                 message="Byte rate on the port returned to normal",
                                 server=server, fields=fields)
            await self.bot.audit(
                f"**DDoS END** on {target.label} ({proto.upper()} {target.port}): "
                f"inbound normalised to {current_mbps:.2f} MB/s"
            )
        except Exception as ex:
            self.log.debug("Failed to send byte-rate DDoS end alert: %s", ex)

    async def _on_ddos_start(
        self,
        server_name: str,
        port: int,
        proto: str,
        ps: 'PortStats',
        players: int,
        excess_conns: int,
        baseline: dict,
        config: dict,
        action_override: str | None = None,
    ) -> None:
        """Called when a DDoS attack is first confirmed on a port. Override for custom actions."""
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0

        title = f"🔴 DDoS START on {server_name}\n({proto.upper()} port {port})"
        message = "DDoS attack confirmed"
        fields = [
            ("Active players:", f"{players}"),
            ("TCP connections:", f"{ps.tcp_conns}"),
            ("Expected (players):", f"{players}"),
            ("Excess connections:", f"{excess_conns}"),
            ("Baseline excess avg:", f"{round(baseline['mean'], 1)}"),
            ("StdDev:", f"{round(std, 1)}"),
            ("Baseline samples:", f"{baseline['count']}"),
            ("Consecutive anomaly ticks:", f"{config.get('consecutive_ticks', 3)}")
        ]
        self.log.warning(title)
        try:
            server = self.bus.servers.get(server_name)
            await self.bot.alert(title=title, message=message, server=server, fields=fields)
            await self.bot.audit(
                f"**DDoS START** on {server_name} ({proto.upper()} {port}): "
                f"{ps.tcp_conns} TCP conns, {players} players, {excess_conns} excess"
            )
        except Exception as ex:
            self.log.debug("Failed to send DDoS start alert: %s", ex)
        # Firewall blocking (action='block')
        _action = action_override or self.get_config().get('ddos_detection', {}).get('action')
        if self._fw_helper and _action == 'block':
            # A blocked signal stays an attack: its level must never be folded
            # into the baseline, or the baseline would learn to accept attacks.
            self._blocked_signals.add(self._port_signal(server_name, port, proto))
            try:
                player_ips = await asyncio.to_thread(_get_tcp_player_ips, {port})
                ips = list(player_ips.get(port, set()))
                if ips:
                    await self._ddos_block(server_name, port, proto, ips)
                    self.log.info(f"DDoS block: {len(ips)} player IPs allowed on {proto}/{port}")
                else:
                    self.log.info(f"DDoS block: no player IPs online for {proto}/{port}, creating block with whitelist only")
                    await self._ddos_block(server_name, port, proto, [])

                # Protect extension ports associated with this server
                for ext_port in self._server_extension_ports.get(server_name, set()):
                    if not ext_port.public:
                        continue
                    for ext_proto in self._port_protocols(ext_port):
                        await self._ddos_block(server_name, ext_port.port, ext_proto, ips)
                        self.log.info(f"DDoS block: extension port {ext_proto}/{ext_port.port} protected for {server_name}")

                # Start tailing dcs.log for new TCP connects (UDP block only)
                if proto == 'udp':
                    self._start_log_tail(server_name, port)
            except Exception as ex:
                self.log.warning(f"DDoS block failed: {ex}")

    async def _on_ddos_end(
        self,
        server_name: str,
        port: int,
        proto: str,
        ps: 'PortStats',
        players: int,
        excess_conns: int,
        baseline: dict,
        action_override: str | None = None,
    ) -> None:
        """Called when a DDoS attack is confirmed over on a port. Override for custom actions."""
        self._blocked_signals.discard(self._port_signal(server_name, port, proto))
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0

        title = f"🟢 DDoS END on {server_name}\n({proto.upper()} port {port})"
        message = "DDoS attack ended — traffic returned to normal"
        fields = [
            ("Active players:", f"{players}"),
            ("TCP connections:", f"{ps.tcp_conns}"),
            ("Expected (players):", f"{players}"),
            ("Excess connections:", f"{excess_conns}"),
            ("Baseline excess avg:", f"{round(baseline['mean'], 1)}"),
            ("StdDev:", f"{round(std, 1)}"),
            ("Baseline samples:", f"{baseline['count']}")
        ]
        self.log.info(title)
        try:
            server = self.bus.servers.get(server_name)
            await self.bot.alert(title=title, message=message, server=server, fields=fields)
            await self.bot.audit(
                f"**DDoS END** on {server_name} ({proto.upper()} {port}): "
                f"traffic normalized ({ps.tcp_conns} TCP conns, {excess_conns} excess)"
            )
        except Exception as ex:
            self.log.debug("Failed to send DDoS end alert: %s", ex)
        # Firewall unblock (action='block')
        _action = action_override or self.get_config().get('ddos_detection', {}).get('action')
        if self._fw_helper and _action == 'block':
            try:
                await self._ddos_unblock(server_name, port, proto)

                # Unprotect extension ports
                for ext_port in self._server_extension_ports.get(server_name, set()):
                    if not ext_port.public:
                        continue
                    for ext_proto in self._port_protocols(ext_port):
                        await self._ddos_unblock(server_name, ext_port.port, ext_proto)
            except Exception as ex:
                self.log.warning(f"DDoS unblock failed: {ex}")

    async def _raise_ddos_alert(
        self,
        server_name: str,
        port: int,
        proto: str,
        ps: 'PortStats',
        players: int,
        excess_conns: int,
        baseline: dict,
    ) -> None:
        """Send a periodic DDoS update alert (while an attack is ongoing)."""
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0

        title = f"⚠️ DDoS ongoing on {server_name} ({proto.upper()} port {port})"
        message = "DDoS attack continues"
        fields = [
            ("Active players:", f"{players}"),
            ("TCP connections:", f"{ps.tcp_conns}"),
            ("Expected (players):", f"{players}"),
            ("Excess connections:", f"{excess_conns}"),
            ("Baseline excess avg:", f"{round(baseline['mean'], 1)}"),
            ("StdDev:", f"{round(std, 1)}"),
        ]
        self.log.warning(title)
        try:
            server = self.bus.servers.get(server_name)
            await self.bot.alert(title=title, message=message, server=server, fields=fields)
        except Exception as ex:
            self.log.debug("Failed to send DDoS update alert: %s", ex)

    async def _raise_ddos_alert_udp(
        self,
        server_name: str,
        port: int,
        ps: 'PortStats',
        players: int,
        non_player_udp_count: int,
        baseline: dict,
    ) -> None:
        """Send a periodic UDP DDoS update alert (while an attack is ongoing)."""
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0

        title = f"⚠️ DDoS ongoing on {server_name} (UDP port {port})"
        message = "UDP DDoS attack continues"
        fields = [
            ("Active players:", f"{players}"),
            ("UDP sources (non-player):", f"{non_player_udp_count}"),
            ("Baseline avg:", f"{round(baseline['mean'], 1)}"),
            ("StdDev:", f"{round(std, 1)}"),
        ]
        self.log.warning(title)
        try:
            server = self.bus.servers.get(server_name)
            await self.bot.alert(title=title, message=message, server=server, fields=fields)
        except Exception as ex:
            self.log.debug("Failed to send UDP DDoS update alert: %s", ex)

    # ------------------------------------------------------------------
    # UDP DDoS alert methods (Signal 2: non-player UDP source IPs)
    # ------------------------------------------------------------------

    async def _on_ddos_start_udp(
        self,
        server_name: str,
        port: int,
        ps: 'PortStats',
        players: int,
        non_player_udp_count: int,
        baseline: dict,
        config: dict,
        action_override: str | None = None,
    ) -> None:
        """Called when UDP DDoS is first confirmed on a port."""
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0

        title = f"🔴 DDoS START on {server_name}\n(UDP port {port})"
        message = "UDP DDoS attack confirmed — non-player flood detected"
        fields = [
            ("Active players:", f"{players}"),
            ("TCP player IPs:", f"{players}"),
            ("UDP sources (non-player):", f"{non_player_udp_count}"),
            ("Baseline avg:", f"{round(baseline['mean'], 1)}"),
            ("StdDev:", f"{round(std, 1)}"),
            ("Baseline samples:", f"{baseline['count']}"),
            ("Consecutive anomaly ticks:", f"{config.get('consecutive_ticks', 3)}"),
        ]
        self.log.warning(title)
        try:
            server = self.bus.servers.get(server_name)
            await self.bot.alert(title=title, message=message, server=server, fields=fields)
            await self.bot.audit(
                f"**DDoS START** on {server_name} (UDP {port}): "
                f"{non_player_udp_count} non-player UDP sources "
                f"(baseline {round(baseline['mean'], 1)}±{round(std, 1)})"
            )
        except Exception as ex:
            self.log.debug("Failed to send UDP DDoS start alert: %s", ex)
        # Firewall blocking (action='block')
        _action = action_override or self.get_config().get('ddos_detection', {}).get('action')
        if self._fw_helper and _action == 'block':
            # A blocked signal stays an attack: its level must never be folded
            # into the baseline, or the baseline would learn to accept attacks.
            self._blocked_signals.add(self._port_signal(server_name, port, 'udp'))
            try:
                player_ips = await asyncio.to_thread(_get_tcp_player_ips, {port})
                ips = list(player_ips.get(port, set()))
                if ips:
                    await self._ddos_block(server_name, port, 'udp', ips)
                    self.log.info(f"DDoS block UDP: {len(ips)} player IPs allowed on udp/{port}")
                else:
                    self.log.info(f"DDoS block UDP: no player IPs online for udp/{port}, creating block with whitelist only")
                    await self._ddos_block(server_name, port, 'udp', [])

                # Protect extension ports associated with this server
                for ext_port in self._server_extension_ports.get(server_name, set()):
                    if not ext_port.public:
                        continue
                    for ext_proto in self._port_protocols(ext_port):
                        await self._ddos_block(server_name, ext_port.port, ext_proto, ips)
                        self.log.info(f"DDoS block UDP: extension port {ext_proto}/{ext_port.port} protected for {server_name}")

                # Start tailing dcs.log for new TCP connects
                self._start_log_tail(server_name, port)
            except Exception as ex:
                self.log.warning(f"DDoS block UDP failed: {ex}")

    async def _on_ddos_end_udp(
        self,
        server_name: str,
        port: int,
        ps: 'PortStats',
        players: int,
        non_player_udp_count: int,
        baseline: dict,
        action_override: str | None = None,
    ) -> None:
        """Called when UDP DDoS is confirmed over on a port."""
        self._blocked_signals.discard(self._port_signal(server_name, port, 'udp'))
        std = math.sqrt(baseline['m2'] / baseline['count']) if baseline['count'] > 1 else 0

        title = f"🟢 DDoS END on {server_name}\n(UDP port {port})"
        message = "UDP DDoS ended — non-player UDP sources returned to normal"
        fields = [
            ("Active players:", f"{players}"),
            ("UDP sources (non-player):", f"{non_player_udp_count}"),
            ("Baseline avg:", f"{round(baseline['mean'], 1)}"),
            ("StdDev:", f"{round(std, 1)}"),
            ("Baseline samples:", f"{baseline['count']}"),
        ]
        self.log.info(title)
        try:
            server = self.bus.servers.get(server_name)
            await self.bot.alert(title=title, message=message, server=server, fields=fields)
            await self.bot.audit(
                f"**DDoS END** on {server_name} (UDP {port}): "
                f"non-player UDP sources normalized to {non_player_udp_count}"
            )
        except Exception as ex:
            self.log.debug("Failed to send UDP DDoS end alert: %s", ex)
        # Firewall unblock (action='block')
        _action = action_override or self.get_config().get('ddos_detection', {}).get('action')
        if self._fw_helper and _action == 'block':
            try:
                await self._ddos_unblock(server_name, port, 'udp')

                # Unprotect extension ports
                for ext_port in self._server_extension_ports.get(server_name, set()):
                    if not ext_port.public:
                        continue
                    for ext_proto in self._port_protocols(ext_port):
                        await self._ddos_unblock(server_name, ext_port.port, ext_proto)
            except Exception as ex:
                self.log.warning(f"DDoS unblock UDP failed: {ex}")
        # Stop tailing dcs.log
        self._stop_log_tail(server_name)

    @proxy
    async def simulate_ddos(self, server: Server, port: int, protocol: str = 'udp',
                            duration: int = 30) -> dict:
        """
        Simulate a DDoS attack on a port for testing.
        Triggers the full DDoS detection callback (alert + block + log tail)
        without needing real attack traffic.
        """
        server_name = server.name
        if protocol == 'udp':
            if (server_name, port, 'udp') in self._port_ddos_active:
                return {"status": "already_active", "server": server_name, "port": port, "protocol": "udp"}
        else:
            if (server_name, port, 'tcp') in self._port_ddos_active:
                return {"status": "already_active", "server": server_name, "port": port, "protocol": "tcp"}

        key = (server_name, port, protocol)
        # The simulation owns the block it creates: the active flag and the
        # guard are set here, so the stop paths find it and the baseline never
        # folds the simulated attack in.
        self._port_ddos_active[key] = True
        self._block_owners[key] = 'simulation'
        self._blocked_signals.add(self._port_signal(server_name, port, protocol))

        # Build a fake PortStats object with simulated values
        ps = PortStats(
            port=port,
            protocol=protocol,
            tcp_conns=50 if protocol == 'tcp' else 4,
            udp_conns=0 if protocol == 'tcp' else 50,
            bytes_in=999999,
            bytes_out=999999,
            non_player_udp_ips=50 if protocol == 'udp' else 0,
        )

        # Fake baseline (low mean so the fake values look anomalous)
        baseline = {'mean': 5.0, 'm2': 10.0, 'count': 10}

        if protocol == 'udp':
            await self._on_ddos_start_udp(
                server_name=server_name,
                port=port,
                ps=ps,
                players=4,
                non_player_udp_count=ps.non_player_udp_ips,
                baseline=baseline,
                config=self.get_config().get('ddos_detection', {}),
                action_override='block',
            )
        else:
            excess = ps.tcp_conns - 4
            await self._on_ddos_start(
                server_name=server_name,
                port=port,
                proto=protocol,
                ps=ps,
                players=4,
                excess_conns=excess,
                baseline=baseline,
                config=self.get_config().get('ddos_detection', {}),
                action_override='block',
            )

        # Schedule auto-stop if duration > 0
        if duration > 0:
            asyncio.create_task(self._auto_stop_simulate(server_name, port, protocol, duration))

        return {
            "status": "started",
            "server": server_name,
            "port": port,
            "protocol": protocol,
            "auto_stop_seconds": duration if duration > 0 else None,
        }

    @proxy
    async def stop_simulate(self, server: Server, protocol: str = 'udp') -> dict:
        """
        Manually stop a running simulation.
        """
        server_name = server.name
        # Find the port whose simulation this is: a manual block or a detected
        # attack is not a simulation and is not stopped by this command.
        def _simulation_key(proto: str) -> tuple[str, int, str] | None:
            for key in self._port_ddos_active:
                if key[0] == server_name and key[2] == proto \
                        and self._block_owners.get(key) == 'simulation':
                    return key
            return None

        if protocol == 'udp':
            key_to_stop = _simulation_key('udp')
            if key_to_stop is None:
                return {"status": "not_found", "server": server_name, "protocol": protocol}
            port = key_to_stop[1]
            self._port_ddos_active.pop(key_to_stop, None)
            self._block_owners.pop(key_to_stop, None)
            ps = PortStats(port=port, protocol='udp', tcp_conns=4, udp_conns=2,
                           non_player_udp_ips=2)
            await self._on_ddos_end_udp(
                server_name=server_name,
                port=port,
                ps=ps,
                players=4,
                non_player_udp_count=2,
                baseline={'mean': 5.0, 'm2': 10.0, 'count': 10},
                action_override='block'
            )
        else:
            key_to_stop = _simulation_key('tcp')
            if key_to_stop is None:
                return {"status": "not_found", "server": server_name, "protocol": protocol}
            port = key_to_stop[1]
            self._port_ddos_active.pop(key_to_stop, None)
            self._block_owners.pop(key_to_stop, None)
            ps = PortStats(port=port, protocol='tcp', tcp_conns=4, udp_conns=0)
            await self._on_ddos_end(
                server_name=server_name,
                port=port,
                proto=protocol,
                ps=ps,
                players=4,
                excess_conns=0,
                baseline={'mean': 5.0, 'm2': 10.0, 'count': 10},
                action_override='block'
            )
        return {"status": "stopped", "server": server_name, "port": port, "protocol": protocol}

    @proxy
    async def ddos_whitelist(self, node: Node, ip: str) -> str:
        """
        Add an IP to the in-memory DDoS whitelist on this node.
        """
        config = self.get_config()
        ddos_cfg = config.setdefault('ddos_detection', {})
        whitelist = ddos_cfg.setdefault('whitelist', [])
        if ip in whitelist:
            return f"IP {ip} is already whitelisted."
        whitelist.append(ip)
        return f"IP {ip} whitelisted."

    @proxy
    async def ddos_unwhitelist(self, node: Node, ip: str) -> str:
        """
        Remove an IP from the in-memory DDoS whitelist on this node.
        """
        config = self.get_config()
        ddos_cfg = config.get('ddos_detection', {})
        whitelist = ddos_cfg.get('whitelist', [])
        if ip not in whitelist:
            return f"IP {ip} is not in the whitelist."
        whitelist.remove(ip)
        return f"IP {ip} removed from whitelist."

    @proxy
    async def ddos_blacklist(self, node: Node, ip: str) -> str:
        """
        Permanently block an IP address via Windows Firewall on this node.

        A blacklist entry belongs to the operator, not to the detection, so any
        automatic block on the same address is withdrawn from the register: the
        address must not expire 24 h later.
        """
        error = await self.ensure_firewall_helper(node)
        if error:
            return error
        try:
            response = await self._send_helper_command(f"block_ip {ip}")
            if response.startswith('OK'):
                self._auto_blocked_ips.pop(ip, None)
                await self._forget_auto_block(ip)
                self._unrecorded_rule_ips.add(ip)
                return f"IP {ip} permanently blocked. {response[3:]}"
            else:
                return f"Failed to block {ip}: {response}"
        except Exception as ex:
            return f"Error blocking {ip}: {ex}"

    @proxy
    async def ddos_unblacklist(self, node: Node, ip: str) -> str:
        """
        Remove an IP from the permanent block list on this node.

        The address leaves the register with it, so no expired row is left
        pointing at a rule entry that is gone.
        """
        if not self._fw_helper or not self._fw_helper.is_running():
            return "firewall helper is not running."
        try:
            response = await self._send_helper_command(f"unblock_ip {ip}")
            if response.startswith('OK'):
                self._auto_blocked_ips.pop(ip, None)
                self._unrecorded_rule_ips.discard(ip)
                await self._forget_auto_block(ip)
                return f"IP {ip} unblocked. {response[3:]}"
            else:
                return f"Failed to unblock {ip}: {response}"
        except Exception as ex:
            return f"Error unblocking {ip}: {ex}"

    @proxy
    async def auto_blocked(self, node: Node) -> dict:
        """
        The block register of this node for /ddos blocked.

        `rows` are the register entries with the age of each block in seconds,
        `unrecorded` the addresses the persistent rule holds without a row, and
        `error` a sentence naming the half that could not be read.
        """
        rows = await self._register_rows()
        if rows is None:
            return {'rows': [], 'unrecorded': [], 'error': 'the block register could not be read'}
        self._auto_blocked_ips = rows
        try:
            response = await self._send_helper_command('list_blocked')
        except Exception as ex:
            return {'rows': self._auto_blocked_ages(), 'unrecorded': [],
                    'error': f'the block rule could not be read: {ex}'}
        if not response.startswith('OK'):
            return {'rows': self._auto_blocked_ages(), 'unrecorded': [],
                    'error': f'the block rule could not be read: {response}'}
        payload = response[3:].strip()
        blocked = [] if not payload or payload.lower() == 'no blocked ips' \
            else [ip.strip() for ip in payload.split(',') if ip.strip()]
        shared = await self._shared_register_ips()
        known = shared if shared is not None else set(self._auto_blocked_ips)
        self._unrecorded_rule_ips = {ip for ip in blocked if ip not in known}
        return {'rows': self._auto_blocked_ages(),
                'unrecorded': sorted(self._unrecorded_rule_ips), 'error': None}

    @proxy
    async def lift_auto_block(self, node: Node, ip: str) -> str:
        """Lift one automatic block on this node and return a status sentence."""
        await self._sync_auto_blocks()
        return await self._lift_auto_block(ip)

    async def _auto_stop_simulate(self, server_name: str, port: int, protocol: str, delay: int):
        """Auto-stop a simulated DDoS after delay seconds."""
        await asyncio.sleep(delay)
        key = (server_name, port, protocol)
        # Only this timer lifts its own simulation: a block the operator applied
        # or the detection raised in the meantime has a different owner.
        if self._block_owners.get(key) != 'simulation':
            return
        self._port_ddos_active.pop(key, None)
        self._block_owners.pop(key, None)
        if protocol == 'udp':
            ps = PortStats(port=port, protocol='udp', tcp_conns=4, udp_conns=2,
                           non_player_udp_ips=2)
            await self._on_ddos_end_udp(
                server_name=server_name,
                port=port,
                ps=ps,
                players=4,
                non_player_udp_count=2,
                baseline={'mean': 5.0, 'm2': 10.0, 'count': 10},
                action_override='block'
            )
        else:
            ps = PortStats(port=port, protocol='tcp', tcp_conns=4, udp_conns=0)
            await self._on_ddos_end(
                server_name=server_name,
                port=port,
                proto=protocol,
                ps=ps,
                players=4,
                excess_conns=0,
                baseline={'mean': 5.0, 'm2': 10.0, 'count': 10},
                action_override='block'
            )

    @tasks.loop(minutes=1.0)
    async def monitoring(self):
        await self._monitoring_tick()

    async def _monitoring_tick(self):
        try:
            # A start whose helper did not answer leaves the reconciliation
            # unfinished; retrying it here heals that within one tick. It runs
            # ahead of the collectors so it never interleaves with a block a
            # collector writes this tick. Both calls are no-ops once done.
            await self._reconcile_persistent_state()
            await self._retry_pending_lifts()

            tasks = []
            config = self.get_config().get('ddos_detection', {})
            if config.get('enabled', False):
                tasks.append(self._collect_port_traffic())
                tasks.append(self._check_node_bandwidth())
            # An automatic block outlives a disabled detection: its rule is lifted
            # on the tick it expires, whether or not anything is being detected.
            tasks.append(self._expire_auto_blocks())

            # Run all tasks concurrently
            await asyncio.gather(*tasks)
        except Exception as ex:
            self.log.exception(ex)

    @monitoring.before_loop
    async def before_loop(self):
        if self.node.master and self.bot and self.bot.bot:
            await self.bot.bot.wait_until_ready()
