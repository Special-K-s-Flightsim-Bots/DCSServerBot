"""
The automatic per-IP block: its action gate, its attribution, its residue.

The per-IP signal counts TCP connections per remote IP on a game port. Three
things follow from that: only `block` mode writes a firewall rule, a port two
servers share cannot be attributed to either of them, and a node-wide block
must not leave flags behind when a server disappears while it is up.

Every pin here drives the real service methods; psutil, the socket probe and
the monitor helpers are replaced.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import types

from pathlib import Path

import pytest
import yaml

from core import Status, Port, PortType
from core.const import DEFAULT_TAG
from services.firewall import service as fw_service
from services.firewall.portstats import PerPortSnapshot, PortStats, UdpCapture
from services.firewall.service import PORT_KIND_DEFAULTS, FirewallService

SCHEMA = Path(__file__).resolve().parents[1] / 'services' / 'firewall' / 'schemas' / 'firewall_schema.yaml'
README = Path(__file__).resolve().parents[1] / 'services' / 'firewall' / 'README.md'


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
               webgui_port: int | None = None):
    server = types.SimpleNamespace(
        name=name,
        is_remote=False,
        status=Status.RUNNING,
        players={},
        settings={'port': dcs_port},
        instance=types.SimpleNamespace(locals={'dcs_port': dcs_port, 'webgui_port': webgui_port}),
    )
    service.bus.servers[name] = server
    return server


class Helper:
    """A firewall helper that records every command and answers OK."""

    def __init__(self):
        self.commands: list[str] = []

    def is_running(self) -> bool:
        return True


def with_helper(service: FirewallService, monkeypatch) -> Helper:
    helper = Helper()
    service._fw_helper = helper

    async def send(command: str) -> str:
        helper.commands.append(command)
        return 'OK rule updated'

    monkeypatch.setattr(service, '_send_helper_command', send)

    class Bot:
        def __init__(self):
            self.audits: list[str] = []

        async def audit(self, message, *args, **kwargs):
            self.audits.append(message)

    service._bot = Bot()
    return helper


@contextlib.contextmanager
def warnings_of(service: FirewallService):
    """Collect the WARNING+ lines the service's own logger emits."""
    records: list[str] = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record.getMessage())

    handler = Capture(level=logging.WARNING)
    service.log.addHandler(handler)
    previous = service.log.level
    service.log.setLevel(logging.WARNING)
    try:
        yield records
    finally:
        service.log.removeHandler(handler)
        service.log.setLevel(previous)


def per_ip_records(records: list[str]) -> list[str]:
    """The per-IP lines among the captured warnings."""
    return [line for line in records if 'per-IP' in line]


# ---------------------------------------------------------------------------
# 1. The action gate: alert reports, block writes a rule
# ---------------------------------------------------------------------------

def test_alert_mode_names_the_address_once_and_writes_no_rule(monkeypatch):
    service = make_service({'action': 'alert'})
    helper = with_helper(service, monkeypatch)
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}

    with warnings_of(service) as records:
        for _ in range(3):
            asyncio.run(service._check_per_ip_flood('Server 1', 10308, service.get_config()['ddos_detection']))

    assert helper.commands == [], "alert mode must not touch the firewall helper"
    assert service._auto_blocked_ips == {}, "alert mode must not register a block"
    assert service._bot.audits == [], "alert mode must not audit a block"
    lines = per_ip_records(records)
    assert len(lines) == 1, f"one warning per address, not one per tick: {lines}"
    assert '203.0.113.7' in lines[0]
    assert '9' in lines[0]
    assert '3' in lines[0], "the warning must carry the limit"


def test_alert_mode_names_a_second_address_separately(monkeypatch):
    service = make_service({'action': 'alert'})
    with_helper(service, monkeypatch)
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9, '198.51.100.4': 7}

    with warnings_of(service) as records:
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, service.get_config()['ddos_detection']))

    lines = per_ip_records(records)
    assert len(lines) == 2
    assert any('203.0.113.7' in line and '9' in line for line in lines)
    assert any('198.51.100.4' in line and '7' in line for line in lines)


def test_an_address_back_under_the_limit_is_reported_again_when_it_returns(monkeypatch):
    service = make_service({'action': 'alert'})
    with_helper(service, monkeypatch)
    config = service.get_config()['ddos_detection']
    key = ('Server 1', 10308)

    with warnings_of(service) as records:
        service._ip_conn_counts[key] = {'203.0.113.7': 9}
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, config))
        service._ip_conn_counts[key] = {'203.0.113.7': 1}
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, config))
        service._ip_conn_counts[key] = {'203.0.113.7': 9}
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, config))

    assert len(per_ip_records(records)) == 2, "the run that fell back must clear the marker"


def test_block_mode_still_writes_the_rule_and_registers_the_block(monkeypatch):
    service = make_service({'action': 'block'})
    helper = with_helper(service, monkeypatch)
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}

    with warnings_of(service):
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, service.get_config()['ddos_detection']))

    assert helper.commands == ['block_ip 203.0.113.7']
    assert set(service._auto_blocked_ips) == {'203.0.113.7'}


def test_an_unset_action_never_writes_a_rule(monkeypatch):
    """No action configured means the documented default, alert."""
    service = make_service()
    helper = with_helper(service, monkeypatch)
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}

    with warnings_of(service):
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, service.get_config()['ddos_detection']))

    assert helper.commands == []
    assert service._auto_blocked_ips == {}


def test_a_zero_limit_disables_the_check_in_both_modes(monkeypatch):
    service = make_service({'action': 'block', 'max_conns_per_ip': 0})
    helper = with_helper(service, monkeypatch)
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 99}

    with warnings_of(service) as records:
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, service.get_config()['ddos_detection']))

    assert helper.commands == []
    assert per_ip_records(records) == []


# ---------------------------------------------------------------------------
# 2. A port two servers claim is attributed to neither
# ---------------------------------------------------------------------------

def test_two_servers_on_one_port_make_it_unattributable(monkeypatch):
    service = make_service({'action': 'block', 'max_conns_per_ip': 1})
    add_server(service, 'Server 1', 10308)
    add_server(service, 'Server 2', 10308)
    monkeypatch.setattr(fw_service.ServiceRegistry, 'get', classmethod(lambda cls, key: None))

    with warnings_of(service) as records:
        targets = service._collect_port_targets()

    game = [t for t in targets if t.kind == 'game']
    assert len(game) == 1, "the port still gets one row set"
    assert service._unattributable_ports == {(10308, 'tcp'): ('Server 1', 'Server 2'), (10308, 'udp'): ('Server 1', 'Server 2')}
    lines = [line for line in records if '10308' in line]
    assert len(lines) == 2, "one warning per protocol, naming the port"
    for line in lines:
        assert 'Server 1' in line and 'Server 2' in line, f"both servers must be named: {line}"


def test_the_conflict_is_named_once_across_ticks(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    add_server(service, 'Server 2', 10308)
    monkeypatch.setattr(fw_service.ServiceRegistry, 'get', classmethod(lambda cls, key: None))

    with warnings_of(service) as records:
        for _ in range(3):
            service._collect_port_targets()

    assert len([line for line in records if '10308' in line]) == 2, "the conflict is logged once, not once per tick"


def test_a_single_claimant_leaves_the_port_attributable(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    add_server(service, 'Server 2', 10309)
    monkeypatch.setattr(fw_service.ServiceRegistry, 'get', classmethod(lambda cls, key: None))

    with warnings_of(service) as records:
        service._collect_port_targets()

    assert service._unattributable_ports == {}
    assert records == []


def test_a_shared_port_never_reaches_the_per_ip_block(monkeypatch):
    """Nine connections from one IP on a shared port write no rule."""
    service = make_service({'action': 'block', 'max_conns_per_ip': 3})
    helper = with_helper(service, monkeypatch)
    add_server(service, 'Server 1', 10308)
    add_server(service, 'Server 2', 10308)

    monkeypatch.setattr(fw_service.ServiceRegistry, 'get', classmethod(lambda cls, key: None))
    monkeypatch.setattr(fw_service, '_get_tcp_player_ips', lambda ports: {port: set() for port in ports})
    monkeypatch.setattr(fw_service, 'collect_udp_source_ips',
                        lambda ports, players, duration, iface: UdpCapture(
                            non_player_ips={port: set() for port in ports},
                            bytes_in={port: 0 for port in ports},
                            packets_in={port: 0 for port in ports},
                            elapsed=5.0))
    monkeypatch.setattr(fw_service, 'collect_port_stats',
                        lambda ports: PerPortSnapshot(stats={(10308, 'tcp'): PortStats(
                            port=10308, protocol='tcp', tcp_conns=9)}))
    conns = [types.SimpleNamespace(
        laddr=types.SimpleNamespace(port=10308),
        raddr=types.SimpleNamespace(ip='203.0.113.7', port=5000),
        type=1) for _ in range(9)]
    monkeypatch.setattr(fw_service.psutil, 'net_connections', lambda kind=None: conns)

    with warnings_of(service) as records:
        asyncio.run(service._collect_port_traffic())

    assert helper.commands == [], "an unattributable port must write no per-IP rule"
    assert service._auto_blocked_ips == {}
    conflict = [line for line in records if 'claimed by' in line]
    assert conflict, "the skip is explained once"
    assert all('Per-IP flood' not in line for line in records)


# ---------------------------------------------------------------------------
# 3. A server that vanished leaves no block flags behind
# ---------------------------------------------------------------------------

def test_a_vanished_server_loses_its_block_flags():
    service = make_service()
    service.bus.servers = {}
    service._node_blocked_servers = {'Gone'}
    service._port_ddos_active = {('Gone', 10308, 'tcp'): True, ('Gone', 10308, 'udp'): True,
                                 ('Kept', 10309, 'tcp'): True}
    service._block_owners = {('Gone', 10308, 'tcp'): 'manual', ('Gone', 10308, 'udp'): 'manual',
                             ('Kept', 10309, 'tcp'): 'manual'}

    with warnings_of(service) as records:
        asyncio.run(service._ddos_unblock_all_servers())

    assert [key for key in service._port_ddos_active if key[0] == 'Gone'] == [], \
        "a vanished server must not keep an active flag"
    assert [key for key in service._block_owners if key[0] == 'Gone'] == []
    assert ('Kept', 10309, 'tcp') in service._port_ddos_active, "only the vanished server is touched"
    assert any('Gone' in line for line in records), "the dropped state is reported"


def test_a_vanished_server_does_not_stop_the_live_ones(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    with_helper(service, monkeypatch)
    service._node_blocked_servers = {'Gone', 'Server 1'}
    service._port_ddos_active = {('Gone', 10310, 'tcp'): True, ('Server 1', 10308, 'tcp'): True}
    service._block_owners = {('Server 1', 10308, 'tcp'): 'manual'}
    ended: list[str] = []

    async def on_end(**kwargs):
        ended.append(kwargs['server_name'])

    async def on_end_udp(**kwargs):
        ended.append(kwargs['server_name'] + '/udp')

    monkeypatch.setattr(service, '_on_ddos_end', on_end)
    monkeypatch.setattr(service, '_on_ddos_end_udp', on_end_udp)

    with warnings_of(service):
        asyncio.run(service._ddos_unblock_all_servers())

    assert 'Server 1' in ended and 'Server 1/udp' in ended, "the live server is still unblocked"
    assert service._port_ddos_active == {}, "no flag survives the unblock"
    assert service._node_blocked_servers == set()


# ---------------------------------------------------------------------------
# 4. Schema examples follow the code defaults
# ---------------------------------------------------------------------------

def _ddos_schema() -> dict:
    document = yaml.safe_load(SCHEMA.read_text(encoding='utf-8'))
    return document['schema;element_schema']['mapping']['ddos_detection']['mapping']


@pytest.mark.parametrize('key,default', [
    ('max_conns_per_ip', 3),
    ('min_abs_bytes_per_sec', PORT_KIND_DEFAULTS['game']['min_abs_bytes_per_sec']),
])
def test_the_schema_example_is_the_code_default(key, default):
    example = _ddos_schema()[key]['example']
    assert int(example) == default, f"{key} example {example} drifts from the default {default}"


# ---------------------------------------------------------------------------
# 5. The README states the two rules the operator has to know
# ---------------------------------------------------------------------------

def test_the_readme_gates_the_block_on_block_mode_and_warns_about_nat():
    text = README.read_text(encoding='utf-8')
    section = text.split('#### Automatic per-IP blocking')[1].split('####')[0]
    assert 'action: block' in section
    assert 'alert' in section
    assert 'NAT' in section and 'per IP' in section


def test_the_readme_says_an_extension_port_reuses_the_game_port_player_list():
    text = README.read_text(encoding='utf-8')
    section = text.split('#### Extension ports during a block')[1].split('####')[0]
    assert 'player IP list' in section
    assert 'game port' in section
