"""
The node-wide bandwidth signal and the automatic per-IP block.

The node-wide figure is read from the adapter that carries the egress route, so
the number an alert prints belongs to a named adapter rather than to the sum of
every adapter on the box. The rate is divided by the measured distance between
two ticks. The signal only notifies. An automatic per-IP block expires.

Every pin here drives the real service methods; only psutil, the socket probe and
the monotonic clock are replaced.
"""
from __future__ import annotations

import asyncio
import json
import logging
import types

import pytest

from core.const import DEFAULT_TAG
from services.firewall import service as fw_service
from services.firewall.service import FirewallService

MB = 1024 * 1024


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class FakePool:
    """A pool that has nothing to say; these paths never reach the database."""

    def connection(self):
        raise AssertionError("the node signal must not touch the database")


class _Helper:
    """A firewall helper process that is up and answers every command."""

    def __init__(self, answered: str = 'OK rule updated'):
        self.commands: list[str] = []
        self.answered = answered

    def is_running(self) -> bool:
        return True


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


class Bot:
    """Records the alerts and audits a service sends."""

    def __init__(self):
        self.alerts: list[dict] = []
        self.audits: list[str] = []

    async def alert(self, **kwargs):
        self.alerts.append(kwargs)

    async def audit(self, message, *args, **kwargs):
        self.audits.append(message)


def stub_bot(service: FirewallService) -> Bot:
    bot = Bot()
    service._bot = bot
    return bot


class Adapter:
    """One psutil.net_if_addrs entry."""

    def __init__(self, address: str, family: int = -1):
        self.address = address
        self.family = family if family != -1 else fw_service.socket.AF_INET


def adapter_addrs(**adapters: str) -> dict:
    """psutil.net_if_addrs() shape, one IPv4 address per adapter."""
    return {name: [Adapter(address)] for name, address in adapters.items()}


class Node:
    """The node signal's inputs: one adapter counter and one monotonic clock."""

    def __init__(self, service: FirewallService, adapter: str = 'Ethernet',
                 egress: str = '192.0.2.10'):
        self.service = service
        self.adapter = adapter
        self.counters = {adapter: 0}
        self.clock = 1000.0
        self.egress = egress

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(fw_service.psutil, 'net_if_addrs',
                            lambda: adapter_addrs(**{
                                name: ('192.0.2.10' if name == self.adapter else '172.28.0.1')
                                for name in self.counters}))
        monkeypatch.setattr(fw_service, '_egress_address', lambda: self.egress)
        monkeypatch.setattr(fw_service.time, 'monotonic', lambda: self.clock)

        def net_io_counters(pernic: bool = False):
            assert pernic, "the node signal must read per-adapter counters"
            return {name: types.SimpleNamespace(bytes_recv=value)
                    for name, value in self.counters.items()}

        monkeypatch.setattr(fw_service.psutil, 'net_io_counters', net_io_counters)

    def tick(self, service: FirewallService, rate: float, seconds: float = 60.0) -> None:
        """One monitoring tick: `rate` bytes/sec for `seconds` of measured time."""
        for name in self.counters:
            self.counters[name] += int(rate * seconds) if name == self.adapter else 0
        self.clock += seconds
        asyncio.run(service._check_node_bandwidth())


def quiet_baseline(service: FirewallService, mean: float, std: float, count: int = 50) -> None:
    """A learned baseline for this node: `count` samples around `mean`."""
    service._node_bw_baselines['test-node'] = {
        'count': count,
        'mean_bw': mean,
        'm2_bw': (std ** 2) * count,
    }


def collect_start(service: FirewallService, monkeypatch, events: list) -> None:
    """Record every reported reading instead of alerting."""

    async def spy_start(node_name, reading, baseline, config):
        events.append(('start', reading))

    async def spy_update(node_name, reading, baseline):
        events.append(('ongoing', reading))

    async def spy_end(node_name, bytes_recv_per_sec, baseline):
        events.append(('end', bytes_recv_per_sec))

    monkeypatch.setattr(service, '_on_node_ddos_start', spy_start)
    monkeypatch.setattr(service, '_on_node_ddos_update', spy_update)
    monkeypatch.setattr(service, '_on_node_ddos_end', spy_end)


def hot_config(**overrides) -> dict:
    """A signal that confirms on the first anomalous tick, with no absolute floor."""
    return {'min_samples': 5, 'consecutive_ticks': 1, 'recovery_ticks': 1,
            'threshold_sigma': 3.0, 'min_abs_recv_mbps': 0, **overrides}


# ---------------------------------------------------------------------------
# 1. The adapter is resolved by address
# ---------------------------------------------------------------------------

def test_the_adapter_is_resolved_by_address_not_by_name():
    addrs = adapter_addrs(**{
        'Ethernet': '192.0.2.10',                    # the WAN adapter
        'vEthernet (WSL)': '172.28.0.1',             # Hyper-V virtual switch
        'Loopback Pseudo-Interface 1': '127.0.0.1',  # installed by the capture driver
        'Ethernet 2': '169.254.10.5',                # link local, no route
    })
    names, missing = fw_service.resolve_bandwidth_interfaces(None, addrs, '192.0.2.10')

    assert names == ['Ethernet']
    assert missing == []


def test_a_renamed_wifi_adapter_is_still_found_by_its_address():
    addrs = adapter_addrs(**{'Wi-Fi': '192.0.2.10', 'Ethernet': '10.0.0.4'})
    names, _ = fw_service.resolve_bandwidth_interfaces(None, addrs, '192.0.2.10')
    assert names == ['Wi-Fi']


def test_loopback_and_link_local_adapters_are_excluded_by_address():
    """With no route to resolve, every adapter is a candidate but the unusable ones."""
    addrs = adapter_addrs(**{
        'Ethernet': '192.0.2.10',
        'vEthernet (WSL)': '172.28.0.1',
        'Loopback Pseudo-Interface 1': '127.0.0.1',
        'Ethernet 2': '169.254.10.5',
    })
    names, _ = fw_service.resolve_bandwidth_interfaces(None, addrs, None)
    assert names == ['Ethernet', 'vEthernet (WSL)']


def test_a_loopback_adapter_named_ethernet_is_excluded_by_its_address():
    """The exclusion follows the address, so a name proves nothing."""
    addrs = adapter_addrs(**{'Ethernet': '127.0.0.1', 'Wi-Fi': '192.0.2.10'})
    names, _ = fw_service.resolve_bandwidth_interfaces(None, addrs, None)
    assert names == ['Wi-Fi']


def test_a_configured_adapter_list_is_read_as_given():
    addrs = adapter_addrs(**{'Ethernet': '192.0.2.10', 'Wi-Fi': '10.0.0.4'})
    names, missing = fw_service.resolve_bandwidth_interfaces(['Wi-Fi'], addrs, '192.0.2.10')
    assert names == ['Wi-Fi']
    assert missing == []


# ---------------------------------------------------------------------------
# 2. The rate is measured, not assumed
# ---------------------------------------------------------------------------

def _rate_one_tick(monkeypatch, service: FirewallService, seq: Node, seconds: float) -> int:
    """Seed a quiet baseline, take one anomalous tick, return the reported rate."""
    monkeypatch.setattr(fw_service, 'NODE_BW_RATE_MULTIPLE', 2.0)
    quiet_baseline(service, mean=100_000.0, std=1_000.0)
    events: list = []
    collect_start(service, monkeypatch, events)

    seq.tick(service, rate=100_000.0)          # first tick only stores the counter
    seq.tick(service, rate=3 * MB, seconds=seconds)

    starts = [reading for kind, reading in events if kind == 'start']
    assert starts, "a 3 MB/s burst over a quiet baseline must report a start"
    return starts[0].total


def test_a_late_tick_reports_the_same_rate_as_an_on_time_tick(monkeypatch):
    on_time = make_service(hot_config())
    on_time_seq = Node(on_time)
    on_time_seq.install(monkeypatch)
    on_time_rate = _rate_one_tick(monkeypatch, on_time, on_time_seq, 60.0)

    late = make_service(hot_config())
    late_seq = Node(late)
    late_seq.install(monkeypatch)
    late_rate = _rate_one_tick(monkeypatch, late, late_seq, 300.0)

    assert on_time_rate == 3 * MB
    assert late_rate == 3 * MB, "a five-minute tick must not report five times the rate"


def test_the_rate_divides_by_the_measured_distance(monkeypatch):
    service = make_service(hot_config())
    seq = Node(service)
    seq.install(monkeypatch)
    quiet_baseline(service, mean=100_000.0, std=1_000.0)
    events: list = []
    collect_start(service, monkeypatch, events)

    seq.tick(service, rate=100_000.0)
    seq.tick(service, rate=2 * MB, seconds=90.0)

    assert events[0][1].total == 2 * MB


# ---------------------------------------------------------------------------
# 3. A name that does not resolve disables the signal
# ---------------------------------------------------------------------------

def test_a_configured_adapter_that_does_not_exist_disables_the_signal(monkeypatch, caplog):
    service = make_service(hot_config(bandwidth_interfaces=['No Such Adapter']))
    stub_bot(service)
    seq = Node(service)
    seq.install(monkeypatch)

    with caplog.at_level(logging.WARNING, logger=service.log.name):
        for _ in range(4):
            seq.tick(service, rate=50 * MB)

    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1, "the mismatch is named once, not once per tick"
    message = warnings[0].getMessage()
    assert 'No Such Adapter' in message
    assert 'Ethernet' in message, "the warning must name the adapters that do exist"
    assert 'disabled' in message
    assert service._node_bw_baselines == {}, "a disabled signal learns nothing"
    assert service._node_bw_last_counters is None
    assert service._bot.alerts == [], "a disabled signal never alerts"


def test_an_unlistable_adapter_set_disables_the_signal(monkeypatch, caplog):
    service = make_service(hot_config())
    stub_bot(service)

    def broken():
        raise OSError("no such interface")

    monkeypatch.setattr(fw_service.psutil, 'net_if_addrs', broken)

    with caplog.at_level(logging.WARNING, logger=service.log.name):
        asyncio.run(service._check_node_bandwidth())
        asyncio.run(service._check_node_bandwidth())

    assert service._node_bw_interfaces == []
    assert len([record for record in caplog.records
                if record.levelno == logging.WARNING]) == 1
    assert service._node_bw_baselines == {}


def test_a_counter_read_failure_skips_the_tick_without_alerting(monkeypatch):
    service = make_service(hot_config())
    stub_bot(service)
    Node(service).install(monkeypatch)
    service._node_bw_interfaces = ['Ethernet']

    def broken(pernic: bool = False):
        raise OSError("counter read failed")

    monkeypatch.setattr(fw_service.psutil, 'net_io_counters', broken)

    asyncio.run(service._check_node_bandwidth())

    assert service._node_bw_last_counters is None
    assert service._node_bw_baselines == {}
    assert service._bot.alerts == []


def test_an_adapter_without_a_wan_address_leaves_the_signal_off(monkeypatch, caplog):
    service = make_service(hot_config())
    stub_bot(service)
    monkeypatch.setattr(fw_service.psutil, 'net_if_addrs',
                        lambda: adapter_addrs(**{'Loopback Pseudo-Interface 1': '127.0.0.1'}))
    monkeypatch.setattr(fw_service, '_egress_address', lambda: None)
    monkeypatch.setattr(fw_service.psutil, 'net_io_counters',
                        lambda pernic=True: {'Loopback Pseudo-Interface 1':
                                             types.SimpleNamespace(bytes_recv=0)})

    with caplog.at_level(logging.WARNING, logger=service.log.name):
        for _ in range(3):
            asyncio.run(service._check_node_bandwidth())

    assert service._node_bw_interfaces == []
    assert service._node_bw_baselines == {}
    assert service._bot.alerts == []


# ---------------------------------------------------------------------------
# 4. The node signal notifies only
# ---------------------------------------------------------------------------

def test_the_node_start_path_blocks_no_server(monkeypatch):
    service = make_service(hot_config(action='block', node_block=True))
    stub_bot(service)
    service._fw_helper = _Helper()
    seq = Node(service)
    seq.install(monkeypatch)
    quiet_baseline(service, mean=100_000.0, std=1_000.0)

    async def must_not_block():
        pytest.fail("the node-wide signal must never block a server")

    monkeypatch.setattr(service, '_ddos_block_all_servers', must_not_block)

    for _ in range(6):
        seq.tick(service, rate=50 * MB)

    assert len(service._bot.alerts) >= 1
    assert service._node_blocked_servers == set()
    assert service._blocked_signals == set(), "nothing guards this signal now"
    assert service._node_ddos_active is True


def test_the_start_alert_names_the_adapter_the_rate_and_the_floor(monkeypatch):
    service = make_service(hot_config())
    bot = stub_bot(service)
    seq = Node(service)
    seq.install(monkeypatch)
    quiet_baseline(service, mean=100_000.0, std=1_000.0)

    for _ in range(4):
        seq.tick(service, rate=50 * MB)

    start = next(alert for alert in bot.alerts if 'START' in alert['title'])
    fields = dict(start['fields'])
    assert fields['Adapter:'] == f"Ethernet — {FirewallService._mbps(50 * MB)}"
    assert fields['Per adapter:'] == f"Ethernet: {FirewallService._mbps(50 * MB)}"
    assert fields['Inbound (all adapters):'] == FirewallService._mbps(50 * MB)
    assert fields['Effective floor:'] == (
        f"{FirewallService._mbps(100_000.0 * fw_service.NODE_BW_RATE_MULTIPLE)} "
        f"(2x the baseline mean)")
    assert 'no server was blocked' in start['message']


# ---------------------------------------------------------------------------
# 5. The relative floor
# ---------------------------------------------------------------------------

def test_the_floor_is_the_highest_of_its_three_terms():
    mean, std = 100 * MB, 1.0
    floor, note = FirewallService._node_bw_floor(mean, std, 0, 3.0)
    assert floor == mean * fw_service.NODE_BW_RATE_MULTIPLE
    assert note == '2x the baseline mean'

    floor, note = FirewallService._node_bw_floor(1 * MB, 1 * MB, 0, 3.0)
    assert floor == pytest.approx(4 * MB)
    assert note == 'the baseline mean + 3σ'

    floor, note = FirewallService._node_bw_floor(0.0, 0.0, 10 * MB, 3.0)
    assert floor == 10 * MB
    assert note == 'absolute minimum'


def test_a_burst_below_the_relative_floor_does_not_alert(monkeypatch):
    """1.5x the mean is far outside the sigma band, but below the 2x multiple."""
    service = make_service(hot_config())
    stub_bot(service)
    seq = Node(service)
    seq.install(monkeypatch)
    quiet_baseline(service, mean=1 * MB, std=1.0, count=50)

    seq.tick(service, rate=1.0)
    for _ in range(5):
        seq.tick(service, rate=1.5 * MB)

    assert service._bot.alerts == []
    assert service._node_ddos_active is False


def test_a_burst_above_both_floors_alerts(monkeypatch):
    service = make_service(hot_config())
    stub_bot(service)
    seq = Node(service)
    seq.install(monkeypatch)
    quiet_baseline(service, mean=1 * MB, std=1.0, count=50)

    seq.tick(service, rate=1.0)
    for _ in range(3):
        seq.tick(service, rate=3 * MB)

    assert any('START' in alert['title'] for alert in service._bot.alerts)


def test_the_absolute_floor_still_gates_the_signal(monkeypatch):
    """A quiet node with a generous baseline must not fire on a small step."""
    service = make_service(hot_config(min_abs_recv_mbps=10))
    stub_bot(service)
    seq = Node(service)
    seq.install(monkeypatch)
    quiet_baseline(service, mean=100_000.0, std=1_000.0)

    seq.tick(service, rate=100_000.0)
    for _ in range(4):
        seq.tick(service, rate=5 * MB)          # 5 MB/s, floor is 10 MB/s

    assert service._bot.alerts == []


# ---------------------------------------------------------------------------
# 6. An automatic block expires
# ---------------------------------------------------------------------------

def _expiring_service() -> tuple[FirewallService, _Helper]:
    # The automatic block is a block-mode response; alert mode only reports.
    service = make_service({'action': 'block'})
    helper = _Helper()
    service._fw_helper = helper
    stub_bot(service)
    return service, helper


def test_an_expired_auto_block_is_lifted_and_a_live_one_is_not(monkeypatch):
    service, helper = _expiring_service()
    lifted: list[str] = []

    async def send(command: str) -> str:
        lifted.append(command)
        return 'OK rule updated'

    monkeypatch.setattr(service, '_send_helper_command', send)
    now = fw_service.datetime.now(fw_service.timezone.utc)
    service._auto_blocked_ips = {
        '203.0.113.7': now - fw_service.timedelta(hours=25),
        '198.51.100.4': now - fw_service.timedelta(hours=23),
    }

    asyncio.run(service._expire_auto_blocks())

    assert lifted == ['unblock_ip 203.0.113.7']
    assert set(service._auto_blocked_ips) == {'198.51.100.4'}
    assert any('203.0.113.7' in audit for audit in service._bot.audits)


def test_a_live_block_survives_the_tick_that_checks_it(monkeypatch):
    service, _helper = _expiring_service()
    now = fw_service.datetime.now(fw_service.timezone.utc)
    service._auto_blocked_ips = {'203.0.113.7': now}

    asyncio.run(service._expire_auto_blocks())

    assert set(service._auto_blocked_ips) == {'203.0.113.7'}


def test_a_failed_lift_keeps_the_entry_for_the_next_tick(monkeypatch):
    service, _helper = _expiring_service()

    async def send(command: str) -> str:
        return 'ERROR the rule is in use'

    monkeypatch.setattr(service, '_send_helper_command', send)
    now = fw_service.datetime.now(fw_service.timezone.utc)
    service._auto_blocked_ips = {'203.0.113.7': now - fw_service.timedelta(hours=30)}

    asyncio.run(service._expire_auto_blocks())

    assert set(service._auto_blocked_ips) == {'203.0.113.7'}, \
        "the rule still stands, so the entry must stay to be retried"


def test_an_expired_block_is_left_alone_while_the_helper_is_down(monkeypatch):
    service, _helper = _expiring_service()
    service._fw_helper = None
    now = fw_service.datetime.now(fw_service.timezone.utc)
    service._auto_blocked_ips = {'203.0.113.7': now - fw_service.timedelta(hours=30)}

    asyncio.run(service._expire_auto_blocks())

    assert set(service._auto_blocked_ips) == {'203.0.113.7'}


def test_the_ttl_is_a_day():
    assert fw_service.AUTO_BLOCK_TTL_HOURS == 24


def test_the_block_register_reports_the_age_of_each_entry():
    service, _helper = _expiring_service()
    now = fw_service.datetime.now(fw_service.timezone.utc)
    service._auto_blocked_ips = {
        '203.0.113.7': now - fw_service.timedelta(hours=2),
        '198.51.100.4': now - fw_service.timedelta(hours=6),
    }

    ages = dict(service._auto_blocked_ages())

    assert ages['203.0.113.7'] == pytest.approx(2 * 3600, abs=5)
    assert ages['198.51.100.4'] == pytest.approx(6 * 3600, abs=5)


def test_a_per_ip_flood_is_blocked_with_an_expiry(monkeypatch):
    service, _helper = _expiring_service()
    sent: list[str] = []

    async def send(command: str) -> str:
        sent.append(command)
        return 'OK rule updated'

    monkeypatch.setattr(service, '_send_helper_command', send)
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}
    config = service.get_config()['ddos_detection']

    asyncio.run(service._check_per_ip_flood('Server 1', 10308, config, 'game'))

    assert sent == ['block_ip 203.0.113.7']
    assert set(service._auto_blocked_ips) == {'203.0.113.7'}

    # ... and it is lifted when the lifetime is over
    service._auto_blocked_ips['203.0.113.7'] -= fw_service.timedelta(hours=25)
    asyncio.run(service._expire_auto_blocks())
    assert service._auto_blocked_ips == {}


def test_lifting_one_auto_block_by_hand_reports_the_helper_answer(monkeypatch):
    service, _helper = _expiring_service()

    async def send(command: str) -> str:
        return 'OK IP 203.0.113.7 removed, rule deleted'

    monkeypatch.setattr(service, '_send_helper_command', send)
    now = fw_service.datetime.now(fw_service.timezone.utc)
    service._auto_blocked_ips = {'203.0.113.7': now}

    result = asyncio.run(service._lift_auto_block('203.0.113.7'))

    assert service._auto_blocked_ips == {}
    assert 'rule deleted' in result


def test_a_manual_block_is_not_an_automatic_one():
    service, _helper = _expiring_service()
    result = asyncio.run(service._lift_auto_block('203.0.113.7'))
    assert 'not auto-blocked' in result


# ---------------------------------------------------------------------------
# 7. test_node_block is retired
# ---------------------------------------------------------------------------

def _config_dir(tmp_path, monkeypatch) -> str:
    """A config tree the service can read, with the two files the validator needs."""
    (tmp_path / 'config').mkdir()
    (tmp_path / 'config' / 'nodes.yaml').write_text(json.dumps({'TestNode': {'instances': {}}}), encoding="utf-8")
    (tmp_path / 'config' / 'servers.yaml').write_text(json.dumps({'Server 1': {}}), encoding="utf-8")
    (tmp_path / 'services').mkdir()
    monkeypatch.chdir(tmp_path)
    return str(tmp_path)


def _retiring_node(config_dir: str):
    return types.SimpleNamespace(
        name='TestNode', config={'validation': 'lazy'}, config_dir=config_dir,
        pool=None, apool=FakePool())


def _retiring_config() -> dict:
    return {
        DEFAULT_TAG: {'manage_rules': True, 'ddos_detection': {
            'enabled': True, 'node_block': True, 'action': 'block',
            'bandwidth_interfaces': ['Ethernet']}},
        'TestNode': {'Instance 1': {'ddos_detection': {'enabled': True, 'node_block': False}}},
    }


def test_the_retired_node_block_is_accepted_named_once_and_dropped_on_save(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(fw_service, '_RETIRED_KEYS_LOGGED', set())
    config_dir = _config_dir(tmp_path, monkeypatch)
    (tmp_path / 'services' / 'firewall.yaml').write_text(
        json.dumps(_retiring_config()), encoding='utf-8')

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        service = FirewallService(_retiring_node(config_dir))
        second = FirewallService(_retiring_node(config_dir))

    for instance in (service.locals, second.locals):
        assert 'node_block' not in instance[DEFAULT_TAG]['ddos_detection']
        assert 'node_block' not in instance['TestNode']['Instance 1']['ddos_detection']
    # the rest of the block survived
    assert service.locals[DEFAULT_TAG]['ddos_detection']['bandwidth_interfaces'] == ['Ethernet']

    retired = [record.getMessage() for record in caplog.records
               if 'retired key' in record.getMessage()]
    assert len(retired) == 1, "one warning per key per process, not one per node"
    assert 'node_block' in retired[0]

    service.save_config()
    written = (tmp_path / 'services' / 'firewall.yaml').read_text(encoding='utf-8')
    assert 'node_block' not in written
    assert 'bandwidth_interfaces' in written


def test_a_config_without_the_retired_key_does_not_warn(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(fw_service, '_RETIRED_KEYS_LOGGED', set())
    config_dir = _config_dir(tmp_path, monkeypatch)
    block = {'manage_rules': True, 'ddos_detection': {'enabled': True}}
    (tmp_path / 'services' / 'firewall.yaml').write_text(
        json.dumps({DEFAULT_TAG: block}), encoding='utf-8')

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        FirewallService(_retiring_node(config_dir))

    assert not [record for record in caplog.records if 'retired' in record.getMessage()]
