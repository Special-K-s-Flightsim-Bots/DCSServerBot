"""
Block ownership: a simulation lifts its own block, a manual block is lifted by
the command only, and an entry with no mark still lifts on recovery ticks.

Every block the service applies carries an owner in `_block_owners`:
'simulation' for /ddos test start, 'manual' for /ddos block (per server and
node-wide). The recovery ticks of the detection lift only an unmarked block —
the one the detection itself raised.
"""
from __future__ import annotations

import asyncio
import types

import pytest

from core import Status
from core.const import DEFAULT_TAG
from services.firewall import service as fw_service
from services.firewall.portstats import PortStats
from services.firewall.service import FirewallService

SERVER = 'Server 1'
PORT = 10308
UDP_KEY = (SERVER, PORT, 'udp')
TCP_KEY = (SERVER, PORT, 'tcp')

QUIET_CONNS = 4
QUIET_PLAYERS = 4


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class _Rows:
    """Result of one statement: no rows unless the test seeds some."""

    def __init__(self, rows: list[tuple] | None = None):
        self._rows = rows or []

    async def fetchall(self):
        return self._rows

    async def fetchone(self):
        return self._rows[0] if self._rows else None


class FakePool:
    """Records every statement the service executes."""

    def __init__(self):
        self.calls: list[tuple[str, tuple | None]] = []

    def connection(self):
        return _ConnectionContext(self)


class _ConnectionContext:

    def __init__(self, pool: FakePool):
        self._pool = pool

    async def __aenter__(self):
        return _Connection(self._pool)

    async def __aexit__(self, *exc):
        return False


class _Connection:

    def __init__(self, pool: FakePool):
        self._pool = pool

    async def execute(self, sql: str, params: tuple | None = None):
        self._pool.calls.append((' '.join(sql.split()), params))
        return _Rows()


class Helper:
    """A firewall helper that answers `is_running` without a process."""

    def __init__(self, running: bool = True):
        self.running = running

    def is_running(self) -> bool:
        return self.running


def make_service(ddos: dict | None = None) -> FirewallService:
    node = types.SimpleNamespace(
        name='test-node',
        config={'validation': 'lazy'},
        config_dir='/nonexistent-config-dir',
        pool=None,
        apool=FakePool(),
        is_remote=False,
    )
    service = FirewallService(node)
    service.locals = {DEFAULT_TAG: {'ddos_detection': {'enabled': True, **(ddos or {})}}}
    service.bus = types.SimpleNamespace(servers={})
    return service


def make_server(name: str = SERVER, port: int = PORT,
                status: Status = Status.RUNNING) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        name=name,
        node=types.SimpleNamespace(name='test-node', is_remote=False),
        status=status,
        players={},
        settings={'port': port},
        instance=types.SimpleNamespace(locals={'dcs_port': port}),
        is_remote=False,
    )


async def _noop(*args, **kwargs) -> None:
    return None


class Recorder:
    """Records what the block and unblock paths were asked to do."""

    def __init__(self):
        self.blocked: list[tuple[int, str]] = []
        self.unblocked: list[tuple[int, str]] = []
        self.ends: list[tuple[str, int, str]] = []

    async def block(self, server_name, port, proto, ips):
        self.blocked.append((port, proto))

    async def unblock(self, server_name, port, proto):
        self.unblocked.append((port, proto))


def wire(service: FirewallService, monkeypatch, action: str = 'block') -> Recorder:
    """Give the service a running helper and record what it applies."""
    recorder = Recorder()
    service._fw_helper = Helper()
    service._bot = types.SimpleNamespace(alert=_noop, audit=_noop)
    service._ddos_block = recorder.block
    service._ddos_unblock = recorder.unblock
    service._start_log_tail = lambda *args, **kwargs: None
    service._stop_log_tail = lambda *args, **kwargs: None
    monkeypatch.setattr(fw_service, '_get_tcp_player_ips', lambda ports: {})
    service.get_config()['ddos_detection']['action'] = action
    return recorder


def wrap_end(service: FirewallService, protocol: str, recorder: Recorder):
    """Record every call to the end callback while keeping the real behaviour."""
    original = service._on_ddos_end_udp if protocol == 'udp' else service._on_ddos_end

    async def spy(*args, **kwargs):
        name = args[0] if args else kwargs.get('server_name')
        port = args[1] if len(args) > 1 else kwargs.get('port')
        recorder.ends.append((name, port, protocol))
        return await original(*args, **kwargs)

    if protocol == 'udp':
        service._on_ddos_end_udp = spy
    else:
        service._on_ddos_end = spy


# ---------------------------------------------------------------------------
# 1. The simulation owns its state and its stop lifts the block
# ---------------------------------------------------------------------------

@pytest.mark.parametrize('protocol,key', [('udp', UDP_KEY), ('tcp', TCP_KEY)])
def test_simulate_records_the_state_it_owns(monkeypatch, protocol, key):
    service = make_service()
    wire(service, monkeypatch)

    result = asyncio.run(service.simulate_ddos(make_server(), PORT, protocol, duration=0))

    assert result['status'] == 'started'
    assert service._port_ddos_active.get(key) is True, "the active flag is what the stop paths look up"
    assert service._block_owners.get(key) == 'simulation'
    assert service._port_signal(SERVER, PORT, protocol) in service._blocked_signals


@pytest.mark.parametrize('protocol,key', [('udp', UDP_KEY), ('tcp', TCP_KEY)])
def test_stop_simulate_lifts_through_the_end_path(monkeypatch, protocol, key):
    service = make_service()
    recorder = wire(service, monkeypatch)
    wrap_end(service, protocol, recorder)

    asyncio.run(service.simulate_ddos(make_server(), PORT, protocol, duration=0))
    result = asyncio.run(service.stop_simulate(make_server(), protocol))

    assert result['status'] == 'stopped'
    assert result['port'] == PORT
    assert key not in service._port_ddos_active, "the flag is cleared by the stop"
    assert key not in service._block_owners
    assert service._port_signal(SERVER, PORT, protocol) not in service._blocked_signals
    assert recorder.ends == [(SERVER, PORT, protocol)], "the end callback ran once"
    assert recorder.unblocked == [(PORT, protocol)], "the deny rule was lifted"


def test_the_auto_stop_timer_lifts_its_own_simulation(monkeypatch):
    service = make_service()
    recorder = wire(service, monkeypatch)
    wrap_end(service, 'udp', recorder)

    asyncio.run(service.simulate_ddos(make_server(), PORT, 'udp', duration=0))
    asyncio.run(service._auto_stop_simulate(SERVER, PORT, 'udp', 0))

    assert UDP_KEY not in service._port_ddos_active
    assert UDP_KEY not in service._block_owners
    assert service._port_signal(SERVER, PORT, 'udp') not in service._blocked_signals
    assert recorder.ends == [(SERVER, PORT, 'udp')]
    assert recorder.unblocked == [(PORT, 'udp')]


def test_the_auto_stop_timer_never_lifts_a_manual_block(monkeypatch):
    service = make_service()
    recorder = wire(service, monkeypatch)
    service._port_ddos_active[UDP_KEY] = True
    service._block_owners[UDP_KEY] = 'manual'

    asyncio.run(service._auto_stop_simulate(SERVER, PORT, 'udp', 0))

    assert service._port_ddos_active.get(UDP_KEY) is True
    assert service._block_owners.get(UDP_KEY) == 'manual'
    assert recorder.ends == []
    assert recorder.unblocked == []


def test_stop_simulate_does_not_lift_a_manual_block(monkeypatch):
    service = make_service()
    wire(service, monkeypatch)
    service._port_ddos_active[UDP_KEY] = True
    service._block_owners[UDP_KEY] = 'manual'

    result = asyncio.run(service.stop_simulate(make_server(), 'udp'))

    assert result['status'] == 'not_found'
    assert service._port_ddos_active.get(UDP_KEY) is True


# ---------------------------------------------------------------------------
# 2. A manual block is lifted by the command, never by recovery ticks
# ---------------------------------------------------------------------------

RECOVERY_CONFIG = {'min_samples': 3, 'consecutive_ticks': 2, 'recovery_ticks': 3,
                   'threshold_sigma': 3.0, 'min_excess_conns': 10}


def _seed_quiet_baseline(service: FirewallService, key: tuple[str, int, str]) -> None:
    """Teach the connection baseline a quiet level so normal ticks are normal."""
    service._port_baselines[key] = {'count': 30, 'mean': float(QUIET_CONNS), 'm2': 1.0}


def _quiet_tick(service: FirewallService, ticks: int) -> None:
    now = fw_service.datetime.now(fw_service.timezone.utc)
    for _ in range(ticks):
        ps = PortStats(port=PORT, protocol='tcp', tcp_conns=QUIET_CONNS)
        asyncio.run(service._update_baseline_and_check(
            SERVER, PORT, 'tcp', ps, QUIET_PLAYERS, now, RECOVERY_CONFIG, 'game'))


def _activate_manual(service: FirewallService, monkeypatch) -> Recorder:
    recorder = wire(service, monkeypatch)
    service.bus.servers = {SERVER: make_server()}
    result = asyncio.run(service.activate_ddos_block(make_server(), ['tcp']))
    assert result.startswith(f"{SERVER} blocked"), result
    assert service._block_owners.get(TCP_KEY) == 'manual'
    return recorder


def test_activate_block_marks_the_block_manual(monkeypatch):
    service = make_service(RECOVERY_CONFIG)
    recorder = _activate_manual(service, monkeypatch)

    assert service._port_ddos_active.get(TCP_KEY) is True
    assert recorder.blocked == [(PORT, 'tcp')]


def test_a_manual_block_survives_more_than_recovery_ticks(monkeypatch):
    service = make_service(RECOVERY_CONFIG)
    recorder = _activate_manual(service, monkeypatch)
    _seed_quiet_baseline(service, TCP_KEY)

    _quiet_tick(service, RECOVERY_CONFIG['recovery_ticks'] + 5)

    assert service._port_ddos_active.get(TCP_KEY) is True, "quiet traffic must not lift a manual block"
    assert service._block_owners.get(TCP_KEY) == 'manual'
    assert recorder.ends == []
    assert recorder.unblocked == []


def test_the_command_lifts_a_manual_block(monkeypatch):
    service = make_service(RECOVERY_CONFIG)
    recorder = _activate_manual(service, monkeypatch)
    _seed_quiet_baseline(service, TCP_KEY)
    _quiet_tick(service, RECOVERY_CONFIG['recovery_ticks'] + 5)

    result = asyncio.run(service.deactivate_ddos_block(make_server()))

    assert result == f"{SERVER} DDoS block deactivated."
    assert TCP_KEY not in service._port_ddos_active
    assert TCP_KEY not in service._block_owners, "the command clears the mark"
    # The command lifts the server's block for both protocols.
    assert recorder.unblocked == [(PORT, 'tcp'), (PORT, 'udp')]


def test_a_node_wide_block_is_manual_too(monkeypatch):
    service = make_service(RECOVERY_CONFIG)
    recorder = wire(service, monkeypatch)
    service.bus.servers = {SERVER: make_server()}

    asyncio.run(service.activate_node_block(service.node))

    assert service._block_owners.get(TCP_KEY) == 'manual'
    assert service._block_owners.get(UDP_KEY) == 'manual'

    asyncio.run(service.deactivate_node_block(service.node))

    assert recorder.unblocked == [(PORT, 'tcp'), (PORT, 'udp')]
    assert service._block_owners.get(TCP_KEY) is None
    assert service._block_owners.get(UDP_KEY) is None


# ---------------------------------------------------------------------------
# 3. An entry with no mark is automatic and still lifts on recovery ticks
# ---------------------------------------------------------------------------

def test_an_unmarked_block_still_auto_lifts(monkeypatch):
    service = make_service(RECOVERY_CONFIG)
    recorder = wire(service, monkeypatch)
    wrap_end(service, 'tcp', recorder)
    _seed_quiet_baseline(service, TCP_KEY)
    # A block created before ownership existed carries no mark.
    service._port_ddos_active[TCP_KEY] = True

    _quiet_tick(service, RECOVERY_CONFIG['recovery_ticks'])

    assert service._port_ddos_active.get(TCP_KEY) is False
    assert recorder.ends == [(SERVER, PORT, 'tcp')]
    assert recorder.unblocked == [(PORT, 'tcp')]


def test_an_unmarked_block_lifts_only_after_recovery_ticks(monkeypatch):
    service = make_service(RECOVERY_CONFIG)
    recorder = wire(service, monkeypatch)
    _seed_quiet_baseline(service, TCP_KEY)
    service._port_ddos_active[TCP_KEY] = True

    _quiet_tick(service, RECOVERY_CONFIG['recovery_ticks'] - 1)

    assert service._port_ddos_active.get(TCP_KEY) is True
    assert recorder.unblocked == []


def test_a_manual_udp_block_survives_recovery_ticks(monkeypatch):
    service = make_service(RECOVERY_CONFIG)
    recorder = wire(service, monkeypatch)
    service.bus.servers = {SERVER: make_server()}
    asyncio.run(service.activate_ddos_block(make_server(), ['udp']))
    service._port_baselines[UDP_KEY] = {'count': 30, 'mean': float(QUIET_CONNS), 'm2': 1.0}

    now = fw_service.datetime.now(fw_service.timezone.utc)
    for _ in range(RECOVERY_CONFIG['recovery_ticks'] + 5):
        ps = PortStats(port=PORT, protocol='udp')
        asyncio.run(service._update_baseline_and_check_udp(
            SERVER, PORT, ps, QUIET_PLAYERS, now, RECOVERY_CONFIG, 0, 'game'))

    assert service._port_ddos_active.get(UDP_KEY) is True
    assert recorder.unblocked == []
