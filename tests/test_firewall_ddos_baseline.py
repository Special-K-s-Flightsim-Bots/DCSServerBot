"""
Baseline migration, the /ddos baseline reset and the dropped bandwidth seed.

A traffic level that steps up and stays up becomes the new normal once no
firewall block guards it, so a sustained change ends its alert instead of
alerting forever. A signal a block was applied against never migrates: an
attack must not teach the baseline to accept itself.
"""
from __future__ import annotations

import asyncio
import logging
import types

import pytest

from core.const import DEFAULT_TAG
from services.firewall import service as fw_service
from services.firewall.portstats import PortStats
from services.firewall.service import FirewallService

# The connection/UDP series key on (server, port, proto); the byte series key on
# (label, port, proto), and a game port's label IS the server name.
KEY = ('Server 1', 10308, 'tcp')
BYTE_KEY = KEY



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


def make_service(ddos: dict | None = None) -> FirewallService:
    node = types.SimpleNamespace(
        name='test-node',
        config={'validation': 'lazy'},
        config_dir='/nonexistent-config-dir',
        pool=None,
        apool=FakePool(),
    )
    service = FirewallService(node)
    service.locals = {DEFAULT_TAG: {'ddos_detection': {'enabled': True, **(ddos or {})}}}
    service.bus = types.SimpleNamespace(servers={})
    service._fw_helper = None
    return service


async def _noop(*args, **kwargs) -> None:
    return None


def stub_bot(service: FirewallService) -> None:
    service._bot = types.SimpleNamespace(alert=_noop, audit=_noop)


NOW = fw_service.datetime.now(fw_service.timezone.utc)


def tick_byte(service: FirewallService, target: fw_service.PortTarget, config: dict,
              rate: float) -> None:
    ps = PortStats(port=target.port, protocol='tcp')
    asyncio.run(service._update_byte_baseline_and_check(target, 'tcp', ps, rate, NOW, config))


def tick_tcp(service: FirewallService, config: dict, conns: int, players: int = 0) -> None:
    ps = PortStats(port=10308, protocol='tcp', tcp_conns=conns)
    asyncio.run(service._update_baseline_and_check(
        'Server 1', 10308, 'tcp', ps, players, NOW, config, 'game'))


def byte_target() -> fw_service.PortTarget:
    return fw_service.PortTarget(label='Server 1', port=10308, protocols=('tcp',),
                                 kind='game', server_name='Server 1')


QUIET_RATES = (1000, 1100, 900, 1000, 1050)


# ---------------------------------------------------------------------------
# 1. A sustained step becomes the new normal and the alert ENDS
# ---------------------------------------------------------------------------

def _byte_run(monkeypatch, migration_ticks: int, step_ticks: int) -> tuple[list[str], dict, FirewallService]:
    service = make_service({'min_samples': 3, 'consecutive_ticks': 2, 'recovery_ticks': 2,
                            'threshold_sigma': 3.0, 'min_abs_bytes_per_sec': 1024})
    monkeypatch.setattr(fw_service, 'BASELINE_MIGRATION_TICKS', migration_ticks)
    events: list[str] = []

    async def spy_start(target, proto, ps, rate_in, baseline, config):
        events.append('start')

    async def spy_ongoing(target, proto, ps, rate_in, baseline):
        events.append('ongoing')

    async def spy_end(target, proto, ps, rate_in, baseline):
        events.append('end')

    monkeypatch.setattr(service, '_on_byte_ddos_start', spy_start)
    monkeypatch.setattr(service, '_raise_byte_ddos_alert', spy_ongoing)
    monkeypatch.setattr(service, '_on_byte_ddos_end', spy_end)

    target, config = byte_target(), service.get_config()['ddos_detection']
    for rate in QUIET_RATES:
        tick_byte(service, target, config, rate)
    for _ in range(step_ticks):
        tick_byte(service, target, config, 50_000)
    return events, service._byte_baselines[BYTE_KEY], service


def test_the_pre_change_behaviour_never_ends_a_sustained_step(monkeypatch):
    """Control: without a fold the level never becomes normal, so END never fires."""
    events, baseline, service = _byte_run(monkeypatch, migration_ticks=10_000, step_ticks=40)

    assert events[0] == 'start'
    assert 'end' not in events
    assert service._byte_ddos_active[BYTE_KEY] is True
    # the centre is still the pre-attack level: 40 anomalous ticks learned nothing
    assert baseline['mean'] == pytest.approx(1010.0, rel=0.01)


def test_a_sustained_byte_step_migrates_into_the_baseline_and_the_alert_ends(monkeypatch):
    events, baseline, service = _byte_run(monkeypatch, migration_ticks=5, step_ticks=7)

    assert events[0] == 'start'
    assert events[-1] == 'end'
    assert service._byte_ddos_active[BYTE_KEY] is False
    # the new centre is the sustained level itself, not the old one
    assert baseline['mean'] == pytest.approx(50_000.0, rel=0.01)
    # the fold consumed the run, so a following step starts a fresh streak
    assert BYTE_KEY not in service._byte_anomaly_samples
    assert service._byte_anomaly_streak.get(BYTE_KEY, 0) == 0


def test_the_migration_logs_the_old_mean_and_the_new_level(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger='services.firewall.service.FirewallService')
    _byte_run(monkeypatch, migration_ticks=5, step_ticks=7)

    migrated = [record.getMessage() for record in caplog.records
                if 'baseline migrated' in record.getMessage()]
    assert len(migrated) == 1
    line = migrated[0]
    assert record_level(caplog) == logging.INFO
    assert 'Server 1 tcp/10308 byte rate' in line
    assert '1010 B/s' in line          # the old mean
    assert '50000 B/s' in line         # the new level
    assert '5 sustained anomalous ticks' in line


def record_level(caplog) -> int:
    """The level of the migration record (one INFO line, not a debug trace)."""
    return next(record.levelno for record in caplog.records
                if 'baseline migrated' in record.getMessage())


def test_a_sustained_node_bandwidth_step_migrates_and_ends(monkeypatch):
    service = make_service({'min_samples': 3, 'consecutive_ticks': 2, 'recovery_ticks': 2,
                            'threshold_sigma': 3.0, 'min_abs_recv_mbps': 0})
    monkeypatch.setattr(fw_service, 'BASELINE_MIGRATION_TICKS', 5)
    counter = {'bytes': 0}
    clock = {'t': 1000.0}
    monkeypatch.setattr(fw_service.psutil, 'net_io_counters',
                        lambda pernic=True: {'Ethernet': types.SimpleNamespace(
                            bytes_recv=counter['bytes'])})
    monkeypatch.setattr(fw_service.psutil, 'net_if_addrs',
                        lambda: {'Ethernet': [types.SimpleNamespace(
                            family=fw_service.socket.AF_INET, address='192.0.2.10')]})
    monkeypatch.setattr(fw_service, '_egress_address', lambda: '192.0.2.10')
    monkeypatch.setattr(fw_service.time, 'monotonic', lambda: clock['t'])
    events: list[str] = []

    async def spy_start(node_name, reading, baseline, config):
        events.append('start')

    async def spy_update(node_name, reading, baseline):
        events.append('ongoing')

    async def spy_end(node_name, bytes_recv_per_sec, baseline):
        events.append('end')

    monkeypatch.setattr(service, '_on_node_ddos_start', spy_start)
    monkeypatch.setattr(service, '_on_node_ddos_update', spy_update)
    monkeypatch.setattr(service, '_on_node_ddos_end', spy_end)

    def tick(rate: int) -> None:
        counter['bytes'] += rate * 60        # one minute of traffic at that rate
        clock['t'] += 60                     # ... over a measured minute
        asyncio.run(service._check_node_bandwidth())

    tick(1000)                               # the first tick only stores the counter
    for rate in (900, 1100, 1000, 1050):
        tick(rate)
    assert events == [], "a quiet node must not alert"
    assert service._node_bw_baselines['test-node']['mean_bw'] == pytest.approx(1012.5, rel=0.01)

    for _ in range(7):
        tick(50_000)

    assert events[0] == 'start'
    assert events[-1] == 'end'
    assert service._node_bw_baselines['test-node']['mean_bw'] == pytest.approx(50_000.0, rel=0.01)
    assert service._node_bw_anomaly_streak == 0
    assert service._node_ddos_active is False


# ---------------------------------------------------------------------------
# 2. A blocked signal never migrates
# ---------------------------------------------------------------------------

def test_a_blocked_port_signal_never_teaches_the_baseline_to_accept_it(monkeypatch):
    service = make_service({'min_samples': 3, 'consecutive_ticks': 2, 'recovery_ticks': 2,
                            'threshold_sigma': 3.0, 'min_excess_conns': 10, 'action': 'block'})
    monkeypatch.setattr(fw_service, 'BASELINE_MIGRATION_TICKS', 5)
    service._fw_helper = object()          # the helper runs, so a block is applied
    stub_bot(service)
    blocked: list[tuple] = []
    ends: list[tuple] = []

    async def fake_block(server_name, port, proto, ips):
        blocked.append((server_name, port, proto))

    async def spy_end(server_name, port, proto, ps, players, excess_conns, baseline,
                      action_override=None):
        ends.append((server_name, port, proto))

    monkeypatch.setattr(service, '_ddos_block', fake_block)
    monkeypatch.setattr(service, '_on_ddos_end', spy_end)
    monkeypatch.setattr(fw_service, '_get_tcp_player_ips',
                        lambda ports: {port: {'10.9.9.9'} for port in ports})

    config = service.get_config()['ddos_detection']
    for conns in (0, 1, 0, 1, 0):
        tick_tcp(service, config, conns)
    for _ in range(20):
        tick_tcp(service, config, 100)

    assert blocked == [('Server 1', 10308, 'tcp')]
    assert ends == []
    assert service._port_ddos_active[KEY] is True
    assert service._blocked_signals == {('port', 'Server 1', 10308, 'tcp')}
    # the baseline kept its old centre; the attack was never folded in
    assert service._port_baselines[KEY]['mean'] == pytest.approx(0.4, rel=0.01)
    # ... and the run is capped at the migration window, not an unbounded list
    assert len(service._port_anomaly_samples[KEY]) == 5


def test_the_end_of_an_attack_releases_the_block_guard(monkeypatch):
    service = make_service({'action': 'block'})
    stub_bot(service)
    service._blocked_signals.add(('port', 'Server 1', 10308, 'tcp'))
    service._blocked_signals.add(('port', 'Server 1', 10308, 'udp'))
    service._blocked_signals.add(('node', 'test-node'))

    ps = PortStats(port=10308, protocol='tcp')
    asyncio.run(service._on_ddos_end(
        server_name='Server 1', port=10308, proto='tcp', ps=ps, players=0,
        excess_conns=0, baseline={'mean': 0, 'm2': 0, 'count': 1}))
    asyncio.run(service._on_ddos_end_udp(
        server_name='Server 1', port=10308, ps=PortStats(port=10308, protocol='udp'),
        players=0, non_player_udp_count=0, baseline={'mean': 0, 'm2': 0, 'count': 1}))
    asyncio.run(service._on_node_ddos_end(
        'test-node', 0, {'mean_bw': 0, 'm2_bw': 0, 'count': 1}))

    assert service._blocked_signals == set()


def test_a_fold_needs_the_full_window_of_anomalous_ticks(monkeypatch):
    """One tick short of the window keeps the old centre and the running alert."""
    service = make_service({'min_samples': 3, 'consecutive_ticks': 2, 'recovery_ticks': 2,
                            'threshold_sigma': 3.0, 'min_abs_bytes_per_sec': 1024})
    monkeypatch.setattr(fw_service, 'BASELINE_MIGRATION_TICKS', 5)
    ends: list[str] = []

    async def spy_start(target, proto, ps, rate_in, baseline, config):
        return None

    async def spy_ongoing(target, proto, ps, rate_in, baseline):
        return None

    async def spy_end(target, proto, ps, rate_in, baseline):
        ends.append('end')

    monkeypatch.setattr(service, '_on_byte_ddos_start', spy_start)
    monkeypatch.setattr(service, '_raise_byte_ddos_alert', spy_ongoing)
    monkeypatch.setattr(service, '_on_byte_ddos_end', spy_end)

    target, config = byte_target(), service.get_config()['ddos_detection']
    for rate in QUIET_RATES:
        tick_byte(service, target, config, rate)
    for _ in range(4):                      # window is 5: four ticks are not enough
        tick_byte(service, target, config, 50_000)

    assert service._byte_baselines[BYTE_KEY]['mean'] == pytest.approx(1010.0, rel=0.01)
    assert service._byte_anomaly_streak[BYTE_KEY] == 4
    assert ends == []


# ---------------------------------------------------------------------------
# 3. /ddos baseline reset
# ---------------------------------------------------------------------------

def _seed_series(service: FirewallService) -> None:
    service._port_baselines[KEY] = {'count': 10, 'mean': 5.0, 'm2': 4.0}
    service._port_anomaly_streak[KEY] = 7
    service._port_anomaly_samples[KEY] = [1.0, 2.0]
    service._port_ddos_active[KEY] = True          # a running alert
    service._port_baselines[('Server 2', 10309, 'tcp')] = {'count': 10, 'mean': 1.0, 'm2': 1.0}
    service._byte_baselines[('Server 1:webgui', 8088, 'tcp')] = {'count': 10, 'mean': 9.0, 'm2': 9.0}
    service._byte_anomaly_streak[('Server 1:webgui', 8088, 'tcp')] = 3
    service._byte_baselines[('Server 2', 10309, 'tcp')] = {'count': 10, 'mean': 2.0, 'm2': 2.0}
    service._node_bw_baselines['test-node'] = {'count': 30, 'mean_bw': 1_000_000.0,
                                               'm2_bw': 1e10}
    service._node_bw_anomaly_streak = 9
    service._node_bw_anomaly_samples.extend([1.0, 2.0, 3.0])
    service._node_ddos_active = True


def test_reset_of_one_server_clears_its_baselines_and_streaks_only():
    service = make_service()
    _seed_series(service)

    sentence = service._reset_baseline('server', 'Server 1')

    assert 'Server 1' in sentence and 'Server 1:webgui' in sentence
    assert '2 port series' in sentence
    assert 'node bandwidth' not in sentence
    assert KEY not in service._port_baselines
    assert KEY not in service._port_anomaly_streak
    assert KEY not in service._port_anomaly_samples
    assert ('Server 1:webgui', 8088, 'tcp') not in service._byte_baselines
    assert ('Server 1:webgui', 8088, 'tcp') not in service._byte_anomaly_streak
    # the other server and the node signal are untouched
    assert ('Server 2', 10309, 'tcp') in service._port_baselines
    assert ('Server 2', 10309, 'tcp') in service._byte_baselines
    assert 'test-node' in service._node_bw_baselines
    assert service._node_bw_anomaly_streak == 9
    # the running alert keeps its flag and its recovery ticks can still end it
    assert service._port_ddos_active[KEY] is True
    assert service._node_ddos_active is True


def test_reset_of_the_node_bandwidth_touches_only_that_signal():
    service = make_service()
    _seed_series(service)

    sentence = service._reset_baseline('node')

    assert 'node bandwidth (test-node)' in sentence
    assert service._node_bw_baselines == {}
    assert service._node_bw_anomaly_streak == 0
    assert service._node_bw_anomaly_samples == []
    assert KEY in service._port_baselines
    assert ('Server 1:webgui', 8088, 'tcp') in service._byte_baselines
    assert service._node_ddos_active is True


def test_reset_all_names_every_series_it_cleared_and_nothing_survives():
    service = make_service()
    _seed_series(service)

    sentence = service._reset_baseline('all')

    assert '4 port series' in sentence
    assert 'node bandwidth (test-node)' in sentence
    assert service._port_baselines == {}
    assert service._port_anomaly_streak == {}
    assert service._port_anomaly_samples == {}
    assert service._byte_baselines == {}
    assert service._byte_anomaly_streak == {}
    assert service._node_bw_baselines == {}
    assert service._node_bw_anomaly_streak == 0


def test_reset_refuses_an_unknown_scope_and_a_missing_server():
    service = make_service()
    _seed_series(service)

    assert 'Invalid scope' in service._reset_baseline('ports')
    assert "No server given" in service._reset_baseline('server')
    assert KEY in service._port_baselines


def test_reset_with_nothing_learned_says_so():
    service = make_service()

    assert service._reset_baseline('all') == \
        "No DDoS baseline matched. Nothing was cleared."


def test_the_command_entry_point_answers_for_a_local_node():
    """The proxied entry the command calls resolves on the node that owns the series."""
    service = make_service({'action': 'alert'})
    _seed_series(service)

    sentence = asyncio.run(service.reset_baseline(types.SimpleNamespace(is_remote=False), 'node'))

    assert 'node bandwidth (test-node)' in sentence
    assert service._node_bw_baselines == {}


# ---------------------------------------------------------------------------
# 4. The node-bandwidth seed is gone, the per-port seeds stay
# ---------------------------------------------------------------------------

def test_the_node_bandwidth_baseline_is_not_seeded_from_port_traffic():
    service = make_service()

    asyncio.run(service._load_baselines_from_db())

    statements = [sql for sql, _params in service.apool.calls]
    assert statements, "the per-port seeds must still be issued"
    assert all('bytes_in' not in sql for sql in statements)
    # the two per-port seeds the live checks read are unchanged
    assert any('connections - players' in sql for sql in statements)
    assert any('non_player_udp_ips' in sql for sql in statements)
    assert service._node_bw_baselines == {}


def test_a_server_baseline_cannot_be_confused_with_a_node_named_like_it():
    """The reset scope keys on the label, so a node name never matches a server."""
    service = make_service()
    service._byte_baselines[('test-node:webgui', 8088, 'tcp')] = {'count': 5, 'mean': 1.0, 'm2': 1.0}

    sentence = service._reset_baseline('server', 'test-node')

    assert 'test-node:webgui' in sentence
    assert service._byte_baselines == {}
