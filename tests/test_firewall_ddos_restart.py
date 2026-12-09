"""
The firewall state an earlier run leaves behind.

A block lives in a persistent firewall rule, and the register that expires it
lives in the ddos_blocks table. At startup the two are set against each other:
a register row is a block this service may lift, an address the rule holds
without a row is a manual blacklist entry or a legacy block and is only
reported. A per-port deny rule that survived a restart is reported once and
left in place: only an operator lifts it.

Every pin here drives the real service methods; the helper process answers
scripted replies and the table is a double.
"""
from __future__ import annotations

import asyncio
import logging
import types
from datetime import datetime, timedelta, timezone

import pytest

from core import Port, PortType
from core.const import DEFAULT_TAG
from services.firewall import firewall_helper
from services.firewall import service as fw_service
from services.firewall.service import FirewallService


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class Register:
    """The ddos_blocks table as the service sees it: three statements, one dict."""

    def __init__(self, rows: dict[str, datetime] | None = None):
        self.rows: dict[str, datetime] = dict(rows or {})
        self.statements: list[tuple[str, tuple | None]] = []
        self.fail: Exception | None = None

    def connection(self):
        return _ConnectionContext(self)


class _ConnectionContext:

    def __init__(self, register: Register):
        self._register = register

    async def __aenter__(self):
        return _Connection(self._register)

    async def __aexit__(self, *exc):
        return False


class _Cursor:

    def __init__(self, rows: list):
        self._rows = rows

    async def fetchall(self):
        return list(self._rows)


class _Connection:

    def __init__(self, register: Register):
        self._register = register

    async def execute(self, sql: str, params: tuple | None = None):
        command = ' '.join(sql.split())
        self._register.statements.append((command, params))
        if self._register.fail is not None:
            raise self._register.fail
        if command.startswith('SELECT ip, applied_at FROM ddos_blocks'):
            return _Cursor([(ip, applied) for ip, applied in self._register.rows.items()])
        assert params is not None
        if command.startswith('INSERT INTO ddos_blocks'):
            _node, ip, applied_at = params
            self._register.rows.setdefault(ip, applied_at)
            return _Cursor([])
        if command.startswith('DELETE FROM ddos_blocks'):
            _node, ip = params
            self._register.rows.pop(ip, None)
            return _Cursor([])
        raise AssertionError(f'unexpected statement: {command}')


class Helper:
    """A firewall helper that answers a scripted reply per command."""

    def __init__(self, blocked: str = 'OK No blocked IPs', rules=()):
        self.blocked = blocked
        self.rules = set(rules)
        self.commands: list[str] = []

    def is_running(self) -> bool:
        return True

    async def send(self, command: str) -> str:
        self.commands.append(command)
        if command == 'list_blocked':
            return self.blocked
        if command.startswith('rule_exists '):
            name = command.split(' ', 1)[1]
            return 'OK' if name in self.rules else 'ERROR Rule does not exist'
        return 'OK'


def instance(server: str, port: int) -> types.SimpleNamespace:
    """One node instance: its server name and its DCS port."""
    return types.SimpleNamespace(
        name=f'DCS.{server}', server_name=server,
        dcs_port=Port(port, PortType.BOTH))


def make_service(instances: dict | None = None,
                 register: Register | None = None) -> FirewallService:
    node = types.SimpleNamespace(
        name='test-node',
        config={'validation': 'lazy'},
        config_dir='/nonexistent-config-dir',
        pool=None,
        apool=register if register is not None else Register(),
        instances=instances or {},
    )
    service = FirewallService(node)
    service.locals = {DEFAULT_TAG: {'ddos_detection': {'enabled': True}}}
    service.bus = types.SimpleNamespace(servers={})
    service._fw_helper = None
    return service


class Bot:
    """Records the audits a service sends."""

    def __init__(self):
        self.audits: list[str] = []

    async def audit(self, message, *args, **kwargs):
        self.audits.append(message)


def attach_helper(service: FirewallService, monkeypatch,
                  helper: Helper) -> tuple[Helper, Bot]:
    service._fw_helper = helper
    monkeypatch.setattr(service, '_send_helper_command', helper.send)
    bot = Bot()
    service._bot = bot
    return helper, bot


def warnings_for(caplog, text: str) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING and text in record.getMessage()]


def ago(hours: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


# ---------------------------------------------------------------------------
# 1. A registered block survives a restart and still expires
# ---------------------------------------------------------------------------

def test_a_registered_block_survives_a_restart_and_expires(monkeypatch, caplog):
    applied_at = ago(2)
    register = Register({'203.0.113.7': applied_at})
    service = make_service(register=register)
    helper, _bot = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())
        adopted = warnings_for(caplog, 'no register row')

    assert service._auto_blocked_ips == {'203.0.113.7': applied_at}, \
        "the row keeps the time the block was applied"
    assert service._unrecorded_rule_ips == set()
    assert adopted == [], "a recorded block is not reported as an unowned one"
    ages = dict(service._auto_blocked_ages())
    assert ages['203.0.113.7'] == pytest.approx(2 * 3600, abs=60)

    service._auto_blocked_ips['203.0.113.7'] = ago(25)
    register.rows['203.0.113.7'] = ago(25)
    asyncio.run(service._expire_auto_blocks())

    assert service._auto_blocked_ips == {}
    assert register.rows == {}
    assert [command for command in helper.commands
            if command.startswith('unblock_ip ')] == ['unblock_ip 203.0.113.7']


def test_a_rule_entry_without_a_row_is_reported_and_not_adopted(monkeypatch, caplog):
    register = Register()
    service = make_service(register=register)
    helper, bot = attach_helper(service, monkeypatch, Helper(
        blocked='OK 203.0.113.7, 198.51.100.4'))

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())
        reported = warnings_for(caplog, 'no register row')

    assert service._auto_blocked_ips == {}, "a block with no row is not ours to expire"
    assert service._unrecorded_rule_ips == {'203.0.113.7', '198.51.100.4'}
    assert len(reported) == 1, "one warning for the whole set, not one per address"
    assert '203.0.113.7' in reported[0] and '198.51.100.4' in reported[0]
    assert 'manual' in reported[0] and 'never lifted' not in reported[0]
    assert '/ddos' in reported[0]
    assert bot.audits == [], "a manual entry is not a state change worth an audit"

    changed = [command for command in helper.commands
               if command.split(' ', 1)[0] in ('unblock_ip', 'block_ip')]
    assert changed == []


def test_a_helper_that_does_not_answer_leaves_the_state_alone(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service(register=register)
    _helper, bot = attach_helper(service, monkeypatch, Helper(blocked='ERROR pipe closed'))

    asyncio.run(service._reconcile_persistent_state())

    assert service._auto_blocks_reconciled is False, \
        "the read failed, so the next start of the helper must retry"
    assert service._unrecorded_rule_ips == set(), "nothing was compared"
    assert bot.audits == []


def test_an_unreadable_register_leaves_the_state_alone(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    register.fail = RuntimeError('connection refused')
    service = make_service(register=register)
    helper, _bot = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))

    asyncio.run(service._reconcile_persistent_state())

    assert service._auto_blocks_reconciled is False
    assert service._auto_blocked_ips == {}
    assert helper.commands == [], "the rule is not read when the register is not"


def test_a_row_whose_rule_entry_is_gone_is_dropped(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service(register=register)
    attach_helper(service, monkeypatch, Helper(blocked='OK No blocked IPs'))

    asyncio.run(service._reconcile_persistent_state())

    assert register.rows == {}
    assert service._auto_blocked_ips == {}


# ---------------------------------------------------------------------------
# 2. An orphan deny rule is reported once and never lifted
# ---------------------------------------------------------------------------

def test_an_orphan_deny_rule_is_reported_once_and_left_in_place(monkeypatch, caplog):
    service = make_service({'DCS.Server 1': instance('Server 1', 10308)})
    helper, bot = attach_helper(service, monkeypatch, Helper(
        rules={'DCS-deny-tcp-10308'}))

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())
        first = warnings_for(caplog, 'deny rule')
        commands_after_first = list(helper.commands)
        asyncio.run(service._reconcile_persistent_state())
        second = warnings_for(caplog, 'deny rule')

    assert len(first) == 1, "one warning for the whole set"
    assert 'Server 1' in first[0]
    assert '10308' in first[0]
    assert '/ddos unblock server=Server 1' in first[0]
    assert 'udp' not in first[0], "only the rule that exists is reported"
    assert len(second) == 1, "the warning fires once per process"
    assert helper.commands == commands_after_first, \
        "a second pass must not ask the helper again"

    assert 'rule_exists DCS-deny-tcp-10308' in helper.commands
    assert 'rule_exists DCS-deny-udp-10308' in helper.commands
    changed = [command for command in helper.commands
               if command.split(' ', 1)[0] in ('restrict', 'restore', 'unblock_ip', 'block_ip')]
    assert changed == [], "the reconciliation must never lift or create a rule"
    assert bot.audits == [], "reporting a deny rule is not an audit-worthy state change"


def test_no_deny_rule_means_no_warning(monkeypatch, caplog):
    service = make_service({'DCS.Server 1': instance('Server 1', 10308)})
    attach_helper(service, monkeypatch, Helper())

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())

    assert warnings_for(caplog, 'deny rule') == []
    assert service._deny_rules_reconciled is True


def test_reconciliation_does_nothing_while_the_helper_is_down(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service({'DCS.Server 1': instance('Server 1', 10308)}, register=register)
    helper = Helper(blocked='OK 203.0.113.7', rules={'DCS-deny-tcp-10308'})
    monkeypatch.setattr(service, '_send_helper_command', helper.send)
    service._fw_helper = None

    asyncio.run(service._reconcile_persistent_state())

    assert helper.commands == []
    assert register.statements == [], "the register is not read without a helper to match it"
    assert service._auto_blocked_ips == {}


def test_every_protocol_of_a_known_port_is_checked(monkeypatch):
    service = make_service({'DCS.Server 1': instance('Server 1', 10308)})

    ports = service._known_game_ports()

    assert ports == [('Server 1', 10308, 'tcp'), ('Server 1', 10308, 'udp')]


# ---------------------------------------------------------------------------
# 3. The helper answers rule_exists
# ---------------------------------------------------------------------------

def test_the_helper_answers_whether_a_rule_exists(monkeypatch):
    monkeypatch.setattr(firewall_helper, '_COM_AVAILABLE', True)
    monkeypatch.setattr(firewall_helper, 'rule_exists',
                        lambda name: name == 'DCS-deny-tcp-10308')

    assert firewall_helper.handle_command('rule_exists DCS-deny-tcp-10308') == 'OK'
    assert firewall_helper.handle_command('rule_exists DCS-deny-udp-10308') == \
        'ERROR Rule does not exist'


def test_the_helper_reports_when_it_cannot_check_a_rule(monkeypatch):
    monkeypatch.setattr(firewall_helper, '_COM_AVAILABLE', False)

    answer = firewall_helper.handle_command('rule_exists DCS-deny-tcp-10308')

    assert answer.startswith('ERROR')
    assert 'comtypes' in answer
