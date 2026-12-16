"""
Per-port byte rate as the DDoS primary signal.

The ports the product owns carry the byte series; traffic from other software
on the host reaches no baseline. Web ports feed the byte series only — never the
connection checks, where a browser opening several parallel connections per
page would look like a flood.
"""
from __future__ import annotations

import asyncio
import json
import types

from pathlib import Path

import pytest
from pykwalify.errors import SchemaError

from core import Status, Port, PortType
from core.const import DEFAULT_TAG
from core.utils import validators
from services.firewall import service as fw_service
from services.firewall.portstats import PerPortSnapshot, PortStats, UdpCapture, UdpCaptureState
from services.firewall.service import FirewallService

SCHEMA = 'services/firewall/schemas/firewall_schema.yaml'


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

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


def add_server(service: FirewallService, name: str = 'Server 1', dcs_port: int = 10308,
               webgui_port: int | None = 8088, players: int = 0):
    server = types.SimpleNamespace(
        name=name,
        is_remote=False,
        status=Status.RUNNING,
        players={i: types.SimpleNamespace(connected=True) for i in range(players)},
        settings={'port': dcs_port},
        instance=types.SimpleNamespace(locals={'dcs_port': dcs_port, 'webgui_port': webgui_port}),
    )
    service.bus.servers[name] = server
    return server


def row_params(service: FirewallService, port: int, protocol: str) -> list[tuple]:
    """The parameter tuples of the port_traffic inserts for one port and protocol."""
    return [params for _sql, params in service.apool.calls
            if params and params[2] == port and params[3] == protocol]


def _conn(local_port: int, remote_ip: str, remote_port: int):
    return types.SimpleNamespace(
        laddr=types.SimpleNamespace(port=local_port),
        raddr=types.SimpleNamespace(ip=remote_ip, port=remote_port),
        type=1,
    )


@pytest.fixture
def no_io(monkeypatch):
    """No real sockets, no real capture, no real web service."""
    monkeypatch.setattr(fw_service, '_get_tcp_player_ips',
                        lambda ports: {port: set() for port in ports})
    monkeypatch.setattr(fw_service, 'collect_udp_source_ips',
                        lambda ports, players, duration, iface: UdpCapture(
                            non_player_ips={port: set() for port in ports},
                            bytes_in={port: 0 for port in ports},
                            packets_in={port: 0 for port in ports},
                            elapsed=5.0))
    monkeypatch.setattr(fw_service.psutil, 'net_connections', lambda kind=None: [])
    monkeypatch.setattr(fw_service.ServiceRegistry, 'get', classmethod(lambda cls, key: None))
    yield


def _tcp_snapshot(port: int, bytes_in: int, bytes_out: int, packets_in: int, packets_out: int,
                  conns: int = 1) -> PerPortSnapshot:
    return PerPortSnapshot(stats={(port, 'tcp'): PortStats(
        port=port, protocol='tcp', bytes_in=bytes_in, bytes_out=bytes_out,
        packets_in=packets_in, packets_out=packets_out, tcp_conns=conns)})


# ---------------------------------------------------------------------------
# 1. TCP counters are cumulative — the stored value must be the delta
# ---------------------------------------------------------------------------

def test_tcp_bytes_are_the_delta_of_two_cumulative_snapshots(no_io, monkeypatch):
    service = make_service()
    add_server(service)
    snapshots = [
        _tcp_snapshot(10308, bytes_in=5000, bytes_out=1000, packets_in=50, packets_out=10),
        _tcp_snapshot(10308, bytes_in=8000, bytes_out=1500, packets_in=80, packets_out=15),
    ]
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: snapshots.pop(0))

    asyncio.run(service._collect_port_traffic())
    asyncio.run(service._collect_port_traffic())

    rows = row_params(service, 10308, 'tcp')
    assert len(rows) == 2
    # params: node, label, port, proto, bytes_in, bytes_out, packets_in, packets_out, ...
    first, second = rows
    assert (first[4], first[5], first[6], first[7]) == (0, 0, 0, 0)
    assert (second[4], second[5], second[6], second[7]) == (3000, 500, 30, 5)

    stored = [(params[4], params[5]) for params in rows]
    assert (5000, 1000) not in stored
    assert (8000, 1500) not in stored
    assert max(value for pair in stored for value in pair) == 3000


def test_a_port_reporting_no_counters_is_unmeasured_not_zero_delta(no_io, monkeypatch):
    service = make_service()
    add_server(service)
    snapshots = [
        _tcp_snapshot(10308, bytes_in=4000, bytes_out=400, packets_in=40, packets_out=4),
        PerPortSnapshot(),
        _tcp_snapshot(10308, bytes_in=900, bytes_out=90, packets_in=9, packets_out=1),
    ]
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: snapshots.pop(0))

    for _ in range(3):
        asyncio.run(service._collect_port_traffic())

    rows = row_params(service, 10308, 'tcp')
    # tick 1 (first sight, no delta), tick 2 (unmeasured), tick 3 (counter restarted)
    assert [params[4] for params in rows] == [0, 0, 0]


def test_a_counter_below_its_previous_value_is_taken_as_the_delta(no_io, monkeypatch):
    service = make_service()
    add_server(service)
    snapshots = [
        _tcp_snapshot(10308, bytes_in=4000, bytes_out=400, packets_in=40, packets_out=4),
        _tcp_snapshot(10308, bytes_in=900, bytes_out=90, packets_in=9, packets_out=1),
    ]
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: snapshots.pop(0))

    for _ in range(2):
        asyncio.run(service._collect_port_traffic())

    rows = row_params(service, 10308, 'tcp')
    assert [params[4] for params in rows] == [0, 900]


# ---------------------------------------------------------------------------
# 2. Web ports never reach the connection checks
# ---------------------------------------------------------------------------

def test_web_port_holding_six_connections_from_one_ip_never_reaches_the_per_ip_flood(
        no_io, monkeypatch):
    service = make_service()
    add_server(service, dcs_port=10308, webgui_port=8088)
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: PerPortSnapshot())
    connections = [_conn(8088, '10.9.9.9', 4000 + i) for i in range(6)]
    connections.append(_conn(10308, '10.9.9.9', 5000))
    monkeypatch.setattr(fw_service.psutil, 'net_connections', lambda kind=None: connections)

    flood_checks: list[tuple] = []
    excess_checks: list[tuple] = []

    async def spy_flood(server_name, port, config, kind='game'):
        flood_checks.append((server_name, port, kind))

    async def spy_excess(server_name, port, proto, ps, players, now, config, kind='game'):
        excess_checks.append((server_name, port, proto))

    monkeypatch.setattr(service, '_check_per_ip_flood', spy_flood)
    monkeypatch.setattr(service, '_update_baseline_and_check', spy_excess)

    asyncio.run(service._collect_port_traffic())

    assert flood_checks == [('Server 1', 10308, 'game')]
    assert excess_checks == [('Server 1', 10308, 'tcp')]
    # The six connections exist, they are simply not counted against the web port
    assert ('Server 1', 8088) not in service._ip_conn_counts
    assert service._ip_conn_counts[('Server 1', 10308)] == {'10.9.9.9': 1}
    # ... and the web port still feeds the byte series
    assert ('Server 1:webgui', 8088, 'tcp') in service._byte_baselines


def test_web_port_byte_series_carries_its_own_label(no_io, monkeypatch):
    service = make_service()
    add_server(service)
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: PerPortSnapshot())

    asyncio.run(service._collect_port_traffic())

    labels = {params[1] for _sql, params in service.apool.calls if params}
    assert labels == {'Server 1', 'Server 1:webgui'}


def test_the_webservice_port_is_resolved_and_labelled_as_a_service(no_io, monkeypatch):
    service = make_service()
    add_server(service)
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: PerPortSnapshot())
    fake_web = types.SimpleNamespace(get_ports=lambda: {'WebService': Port(9876, PortType.TCP)})
    monkeypatch.setattr(fw_service.ServiceRegistry, 'get',
                        classmethod(lambda cls, key: fake_web if key == 'WebService' else None))

    asyncio.run(service._collect_port_traffic())

    labels = {params[1] for _sql, params in service.apool.calls if params}
    assert 'service:WebService' in labels
    assert ('service:WebService', 9876, 'tcp') in service._byte_baselines
    assert row_params(service, 9876, 'tcp')[0][1] == 'service:WebService'


# ---------------------------------------------------------------------------
# 3. Port list: game, webgui, extension, webservice — each exactly once
# ---------------------------------------------------------------------------

def test_port_list_covers_every_owned_port_once_with_the_most_specific_kind(no_io, monkeypatch):
    service = make_service()
    add_server(service)
    service._server_extension_ports['Server 1'] = {
        Port(10308, PortType.BOTH),   # already the game port
        Port(8088, PortType.TCP),     # already the webgui port
        Port(42674, PortType.TCP),    # a real extension port
    }
    fake_web = types.SimpleNamespace(get_ports=lambda: {'WebService': Port(9876, PortType.TCP)})
    monkeypatch.setattr(fw_service.ServiceRegistry, 'get',
                        classmethod(lambda cls, key: fake_web if key == 'WebService' else None))

    targets = {(t.label, t.port, t.kind): t.protocols for t in service._collect_port_targets()}

    assert targets == {
        ('Server 1', 10308, 'game'): ('tcp', 'udp'),
        ('Server 1:webgui', 8088, 'web'): ('tcp',),
        ('Server 1:extension', 42674, 'extension'): ('tcp',),
        ('service:WebService', 9876, 'web'): ('tcp',),
    }


# ---------------------------------------------------------------------------
# 4. UDP bytes come from the capture
# ---------------------------------------------------------------------------

def _udp_packet(size: int, dport: int, src: str):
    from scapy.all import IP, UDP, Raw
    payload = b'x' * (size - 28)
    raw = bytes(IP(src=src, dst='192.0.2.10') / UDP(sport=5000, dport=dport) / Raw(payload))
    return IP(raw)


def test_udp_capture_counts_each_datagram_per_destination_port():
    state = UdpCaptureState({10308, 10309}, {10308: {'192.0.2.1'}})
    packets = [
        _udp_packet(200, 10308, '192.0.2.1'),      # a player
        _udp_packet(300, 10308, '198.51.100.7'),   # a stranger
        _udp_packet(100, 10309, '198.51.100.9'),   # a second port
        _udp_packet(50, 1, '198.51.100.9'),        # not a target port
    ]
    assert [len(bytes(pkt)) for pkt in packets] == [200, 300, 100, 50]

    for packet in packets:
        state.add(packet)

    capture = state.result(elapsed=2.0)
    assert capture.bytes_in[10308] == 500
    assert capture.bytes_in[10309] == 100
    assert capture.packets_in[10308] == 2
    assert capture.packets_in[10309] == 1
    assert capture.non_player_ips[10308] == {'198.51.100.7'}
    assert capture.non_player_ips[10309] == {'198.51.100.9'}
    assert capture.elapsed == 2.0


def test_udp_bytes_and_rate_reach_the_udp_row(no_io, monkeypatch):
    service = make_service()
    add_server(service)
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: PerPortSnapshot())
    monkeypatch.setattr(fw_service, 'collect_udp_source_ips',
                        lambda ports, players, duration, iface: UdpCapture(
                            non_player_ips={port: set() for port in ports},
                            bytes_in={port: 60000 for port in ports},
                            packets_in={port: 60 for port in ports},
                            elapsed=30.0))

    asyncio.run(service._collect_port_traffic())

    udp_rows = row_params(service, 10308, 'udp')
    assert udp_rows[0][4] == 60000
    assert udp_rows[0][5] == 0
    assert udp_rows[0][6] == 60
    # 60000 bytes over the capture's measured 30 s
    assert service._byte_baselines[('Server 1', 10308, 'udp')]['mean'] == pytest.approx(2000.0)


# ---------------------------------------------------------------------------
# 5. Byte rate: measured elapsed time and the Welford state machine
# ---------------------------------------------------------------------------

def test_byte_rate_divides_by_the_measured_tick_interval(no_io, monkeypatch):
    import time

    service = make_service()
    add_server(service, players=1)
    snapshots = [
        _tcp_snapshot(10308, bytes_in=1000, bytes_out=0, packets_in=1, packets_out=0),
        _tcp_snapshot(10308, bytes_in=6_001_000, bytes_out=0, packets_in=6001, packets_out=0),
    ]
    monkeypatch.setattr(fw_service, 'collect_port_stats', lambda ports: snapshots.pop(0))

    asyncio.run(service._collect_port_traffic())
    service._last_tick_monotonic = time.monotonic() - 60.0
    asyncio.run(service._collect_port_traffic())

    baseline = service._byte_baselines[('Server 1', 10308, 'tcp')]
    # Tick 1 is the baseline start (no earlier counter) and enters as 0 B/s; tick 2
    # moved 6,000,000 bytes over the 60 s that actually passed, i.e. 100,000 B/s.
    assert baseline['count'] == 2
    assert baseline['mean'] == pytest.approx(50_000.0, rel=0.01)


def test_byte_rate_attack_needs_consecutive_ticks_and_ends_after_recovery(monkeypatch):
    service = make_service({'min_samples': 3, 'consecutive_ticks': 2, 'recovery_ticks': 2,
                            'threshold_sigma': 3.0, 'min_abs_bytes_per_sec': 1024})
    alerts: list[str] = []

    async def spy_start(target, proto, ps, rate_in, baseline, config):
        alerts.append('start')

    async def spy_ongoing(target, proto, ps, rate_in, baseline):
        alerts.append('ongoing')

    async def spy_end(target, proto, ps, rate_in, baseline):
        alerts.append('end')

    monkeypatch.setattr(service, '_on_byte_ddos_start', spy_start)
    monkeypatch.setattr(service, '_raise_byte_ddos_alert', spy_ongoing)
    monkeypatch.setattr(service, '_on_byte_ddos_end', spy_end)

    target = fw_service.PortTarget(label='Server 1', port=10308, protocols=('tcp',),
                                   kind='game', server_name='Server 1')
    config = service.get_config()['ddos_detection']
    now = fw_service.datetime.now(fw_service.timezone.utc)
    ps = PortStats(port=10308, protocol='tcp')

    def tick(rate):
        asyncio.run(service._update_byte_baseline_and_check(target, 'tcp', ps, rate, now, config))

    # Quiet baseline
    for rate in (1000, 1100, 900, 1000, 1050):
        tick(rate)
    assert alerts == []
    assert service._byte_ddos_active.get(('Server 1', 10308, 'tcp')) is None

    # One anomalous tick is not an attack
    tick(50_000)
    assert alerts == []
    # ... the second one confirms it
    tick(50_000)
    assert alerts == ['start']
    assert service._byte_ddos_active[('Server 1', 10308, 'tcp')] is True

    # One normal tick is not a recovery
    tick(1000)
    assert alerts == ['start']
    tick(1000)
    assert alerts == ['start', 'end']
    assert service._byte_ddos_active[('Server 1', 10308, 'tcp')] is False


# ---------------------------------------------------------------------------
# 6. Thresholds: per-port override, global setting, kind default
# ---------------------------------------------------------------------------

def test_thresholds_resolve_per_port_then_global_then_kind_then_fallback(no_io):
    service = make_service({
        'threshold_sigma': 4.5,
        'port_overrides': {10308: {'threshold_sigma': 5.5}, '8088': {'min_samples': 5}},
    })
    config = service.get_config()['ddos_detection']

    assert service._threshold(config, 'game', 10308, 'threshold_sigma', 3.0) == 5.5
    assert service._threshold(config, 'game', 20000, 'threshold_sigma', 3.0) == 4.5
    assert service._threshold(config, 'web', 8088, 'min_samples', 30) == 5
    # no global key: the web kind default
    assert service._threshold(config, 'web', 20001, 'min_samples', 30) == 30
    assert service._threshold(config, 'web', 20001, 'min_abs_bytes_per_sec', 0) == 8 * 1024 * 1024
    assert service._threshold(config, 'game', 20001, 'min_abs_bytes_per_sec', 0) == 4 * 1024 * 1024
    # not a known threshold anywhere: the caller's fallback
    assert service._threshold(config, 'game', 20001, 'max_conns_per_ip', 3) == 3


def test_schema_accepts_the_new_keys_and_refuses_an_out_of_range_override(tmp_path, monkeypatch):
    # The validator reads nodes.yaml/servers.yaml from ./config on first use, so
    # the test runs in a scratch directory that has the two files it needs.
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'nodes.yaml').write_text(json.dumps({'TestNode': {'instances': {}}}), encoding="utf-8")
    (tmp_path / 'config' / 'servers.yaml').write_text(json.dumps({'Server 1': {}}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    schema = str(Path(__file__).resolve().parents[1] / SCHEMA)

    good = {
        'DEFAULT': {
            'manage_rules': True,
            'ddos_detection': {
                'enabled': True,
                'threshold_sigma': 3.0,
                'min_abs_bytes_per_sec': 2097152,
                'port_overrides': {
                    10308: {'threshold_sigma': 4.0, 'min_abs_bytes_per_sec': 8388608,
                            'consecutive_ticks': 5, 'min_samples': 60},
                    9876: {'min_samples': 60},
                },
            },
        },
    }
    candidate = tmp_path / 'firewall.yaml'
    candidate.write_text(json.dumps(good), encoding='utf-8')
    validators.validate(str(candidate), [schema], raise_exception=True)

    bad = {'DEFAULT': {'manage_rules': True, 'ddos_detection': {
        'enabled': True, 'port_overrides': {10308: {'threshold_sigma': 99.0}}}}}
    candidate.write_text(json.dumps(bad), encoding='utf-8')
    with pytest.raises(SchemaError):
        validators.validate(str(candidate), [schema], raise_exception=True)


def test_the_shipped_sample_config_still_validates(tmp_path, monkeypatch):
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'nodes.yaml').write_text(json.dumps({'TestNode': {'instances': {}}}), encoding="utf-8")
    (tmp_path / 'config' / 'servers.yaml').write_text(json.dumps({'Server 1': {}}), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    root = Path(__file__).resolve().parents[1]

    validators.validate(str(root / 'samples' / 'services' / 'firewall.yaml'),
                        [str(root / SCHEMA)], raise_exception=True)


# ---------------------------------------------------------------------------
# 7. The byte floor is a floor: the relative rule decides
# ---------------------------------------------------------------------------

def _byte_target(port: int = 10308, kind: str = 'game') -> fw_service.PortTarget:
    return fw_service.PortTarget(label='Server 1', port=port, protocols=('tcp',),
                                 kind=kind, server_name='Server 1')


def _spy_byte_alerts(monkeypatch, service: FirewallService) -> list[str]:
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
    return events


def _byte_ticks(service: FirewallService, target: fw_service.PortTarget,
                rates) -> None:
    config = service.get_config()['ddos_detection']
    now = fw_service.datetime.now(fw_service.timezone.utc)
    ps = PortStats(port=target.port, protocol='tcp')
    for rate in rates:
        asyncio.run(service._update_byte_baseline_and_check(
            target, 'tcp', ps, rate, now, config))


def test_a_rate_above_the_floor_but_below_twice_the_mean_does_not_fire(no_io, monkeypatch):
    service = make_service({'min_samples': 3, 'consecutive_ticks': 1,
                            'threshold_sigma': 3.0, 'min_abs_bytes_per_sec': 1024})
    events = _spy_byte_alerts(monkeypatch, service)
    target = _byte_target()

    # Learned mean is 2000 B/s; the floor of 1024 B/s is far below it.
    _byte_ticks(service, target, (1900, 2000, 2100, 1950, 2050))
    # 3000 B/s clears the absolute floor and 3σ, but is under 2 x 2000 B/s.
    _byte_ticks(service, target, (3000, 3000, 3000))

    key = ('Server 1', 10308, 'tcp')
    assert events == []
    assert service._byte_ddos_active.get(key) is None
    assert service._byte_anomaly_streak.get(key, 0) == 0
    # the ticks were treated as normal, so the centre followed them
    assert service._byte_baselines[key]['mean'] > 2000.0


def test_a_rate_above_twice_the_mean_and_the_sigma_threshold_fires(no_io, monkeypatch):
    service = make_service({'min_samples': 3, 'consecutive_ticks': 1,
                            'threshold_sigma': 3.0, 'min_abs_bytes_per_sec': 1024})
    events = _spy_byte_alerts(monkeypatch, service)
    target = _byte_target()

    _byte_ticks(service, target, (1900, 2000, 2100, 1950, 2050))
    _byte_ticks(service, target, (9000,))

    key = ('Server 1', 10308, 'tcp')
    assert events == ['start']
    assert service._byte_ddos_active[key] is True


def test_a_busy_port_still_fires_on_a_genuine_multiple(no_io, monkeypatch):
    # No global floor: the game kind default (4 MiB/s) applies.
    service = make_service({'min_samples': 3, 'consecutive_ticks': 1,
                            'threshold_sigma': 3.0})
    events = _spy_byte_alerts(monkeypatch, service)
    target = _byte_target()

    mib = 1024 * 1024
    quiet = tuple(8 * mib + offset for offset in (-80_000, -40_000, 0, 40_000, 80_000))
    _byte_ticks(service, target, quiet)

    # 10 MiB/s clears the absolute floor but not 2 x the 8 MiB/s mean.
    _byte_ticks(service, target, (10 * mib,))
    assert events == []

    # 20 MiB/s clears both.
    _byte_ticks(service, target, (20 * mib,))
    assert events == ['start']


def test_min_abs_bytes_resolves_per_port_then_global_then_kind(no_io):
    service = make_service({
        'min_abs_bytes_per_sec': 2_000_000,
        'port_overrides': {10308: {'min_abs_bytes_per_sec': 1_000_000}},
    })
    config = service.get_config()['ddos_detection']

    # per-port override wins over the global value
    assert service._threshold(config, 'game', 10308, 'min_abs_bytes_per_sec', 0) == 1_000_000
    # a global value wins over every kind default
    assert service._threshold(config, 'game', 20000, 'min_abs_bytes_per_sec', 0) == 2_000_000
    assert service._threshold(config, 'web', 20001, 'min_abs_bytes_per_sec', 0) == 2_000_000
    assert service._threshold(config, 'extension', 20002, 'min_abs_bytes_per_sec', 0) == 2_000_000

    # with neither set, the kind default applies
    bare = make_service()
    bare_config = bare.get_config()['ddos_detection']
    assert bare._threshold(bare_config, 'game', 20000, 'min_abs_bytes_per_sec', 0) == 4 * 1024 * 1024
    assert bare._threshold(bare_config, 'extension', 20000, 'min_abs_bytes_per_sec', 0) == 4 * 1024 * 1024
    assert bare._threshold(bare_config, 'web', 20001, 'min_abs_bytes_per_sec', 0) == 8 * 1024 * 1024


def test_the_start_alert_names_the_floor_and_the_ratio(no_io):
    service = make_service({'min_abs_bytes_per_sec': 1024})
    captured: dict = {}

    async def fake_alert(**kwargs):
        captured.update(kwargs)

    async def fake_audit(_message):
        return None

    service._bot = types.SimpleNamespace(alert=fake_alert, audit=fake_audit)
    baseline = {'count': 10, 'mean': 1_000_000.0, 'm2': 1e10}
    ps = PortStats(port=10308, protocol='tcp', bytes_in=12345)
    config = service.get_config()['ddos_detection']

    asyncio.run(service._on_byte_ddos_start(_byte_target(), 'tcp', ps, 3_000_000.0,
                                            baseline, config))

    fields = dict(captured['fields'])
    assert fields['Byte floor:'] == '1.9 MB/s (2x the baseline mean)'
    assert fields['Mean multiple:'] == '2x the baseline mean'
