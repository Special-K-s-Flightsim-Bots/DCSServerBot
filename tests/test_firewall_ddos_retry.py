"""
The two persistent-rule families heal after a transient helper failure.

A start whose helper did not answer must not leave the block register
unreconciled for the life of the process: the monitoring tick retries it. A
per-IP block the helper reports as already in the rule belongs to somebody
else, so it gets no register row and never expires. And a per-port lift whose
`restore` did not answer OK stays tracked and is retried until the helper
confirms it, or until that server stops running.

Every pin here drives the real service methods; the helper answers scripted
replies and the ddos_blocks table is a double.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import types
from datetime import datetime, timedelta, timezone

import pytest

from core import Port, PortType, Status
from core.const import DEFAULT_TAG
from services.firewall.service import PENDING_LIFT_ALERT_ATTEMPTS, FirewallService


# ---------------------------------------------------------------------------
# Harness
# ---------------------------------------------------------------------------

class Register:
    """The ddos_blocks table as the service sees it: three statements, one dict."""

    def __init__(self, rows: dict[str, datetime] | None = None):
        self.rows: dict[str, datetime] = dict(rows or {})
        self.statements: list[tuple[str, tuple | None]] = []

    def connection(self):
        return _ConnectionContext(self)

    def inserts(self) -> list[tuple[str, tuple | None]]:
        return [entry for entry in self.statements
                if entry[0].startswith('INSERT INTO ddos_blocks')]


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
    """
    A firewall helper that answers a scripted reply per command.

    `restore_replies` is consumed one per `restore` command; `blocked` answers
    `list_blocked`, `blocked_answer` answers `block_ip`.
    """

    def __init__(self, blocked: str = 'OK No blocked IPs',
                 blocked_answer: str = 'OK rule updated',
                 restore_replies: list[str] | None = None,
                 rules=(), running: bool = True):
        self.blocked = blocked
        self.blocked_answer = blocked_answer
        self.restore_replies = list(restore_replies or [])
        self.rules = set(rules)
        self.commands: list[str] = []
        self.running = running

    def is_running(self) -> bool:
        return self.running

    async def send(self, command: str) -> str:
        self.commands.append(command)
        if command == 'list_blocked':
            return self.blocked
        if command.startswith('block_ip '):
            return self.blocked_answer
        if command.startswith('restore '):
            if self.restore_replies:
                return self.restore_replies.pop(0)
            return 'OK'
        if command.startswith('rule_exists '):
            name = command.split(' ', 1)[1]
            return 'OK' if name in self.rules else 'ERROR Rule does not exist'
        return 'OK'

    def restore_count(self) -> int:
        return len([command for command in self.commands if command.startswith('restore ')])


def instance(server: str, port: int) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        name=f'DCS.{server}', server_name=server,
        dcs_port=Port(port, PortType.BOTH))


def make_service(instances: dict | None = None,
                 register: Register | None = None,
                 ddos: dict | None = None) -> FirewallService:
    node = types.SimpleNamespace(
        name='test-node',
        config={'validation': 'lazy'},
        config_dir='/nonexistent-config-dir',
        pool=None,
        apool=register if register is not None else Register(),
        instances=instances or {},
    )
    service = FirewallService(node)
    service.locals = {DEFAULT_TAG: {'ddos_detection': {**(ddos or {})}}}
    service.bus = types.SimpleNamespace(servers={})
    service._fw_helper = None
    return service


def attach_helper(service: FirewallService, monkeypatch, helper: Helper) -> Helper:
    service._fw_helper = helper
    monkeypatch.setattr(service, '_send_helper_command', helper.send)
    return helper


def add_server(service: FirewallService, name: str = 'Server 1', port: int = 10308,
               status=Status.RUNNING):
    server = types.SimpleNamespace(
        name=name, is_remote=False, status=status, players={},
        settings={'port': port},
        instance=types.SimpleNamespace(locals={'dcs_port': port, 'webgui_port': None}))
    service.bus.servers[name] = server
    return server


class Capture(logging.Handler):
    """Collects the service's own log lines with their level."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[tuple[int, str]] = []

    def emit(self, record):
        self.records.append((record.levelno, record.getMessage()))

    def at(self, level: int, text: str = '') -> list[str]:
        return [message for levelno, message in self.records
                if levelno >= level and text in message]


@contextlib.contextmanager
def capture(service: FirewallService):
    """Collect every line the service logs, at DEBUG, for the block's duration."""
    handler = Capture()
    service.log.addHandler(handler)
    previous = service.log.level
    service.log.setLevel(logging.DEBUG)
    try:
        yield handler
    finally:
        service.log.removeHandler(handler)
        service.log.setLevel(previous)


def ago(hours: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


# ---------------------------------------------------------------------------
# 1. A start that could not reconcile heals on the next monitoring tick
# ---------------------------------------------------------------------------

def test_reconciliation_is_retried_on_the_monitoring_tick(monkeypatch):
    applied_at = ago(2)
    register = Register({'203.0.113.7': applied_at})
    service = make_service(instances={}, register=register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='ERROR pipe closed'))
    with capture(service) as tick:
        asyncio.run(service._reconcile_persistent_state())

        assert service._auto_blocks_reconciled is False, "the helper did not answer"
        assert service._unrecorded_rule_ips == set(), "the rule was never read"

        helper.blocked = 'OK 203.0.113.7'
        asyncio.run(service._monitoring_tick())

    assert service._auto_blocks_reconciled is True, "the tick must finish the start's work"
    assert service._auto_blocked_ips == {'203.0.113.7': applied_at}
    assert service._unrecorded_rule_ips == set()
    assert tick.at(logging.WARNING, 'no register row') == [], \
        "a recorded block is not reported as an unowned one"


def test_a_reconciled_process_does_not_read_the_rule_again(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service(instances={}, register=register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))

    asyncio.run(service._monitoring_tick())
    after_first = len(helper.commands)
    inserts_after_first = len(register.inserts())
    asyncio.run(service._monitoring_tick())

    assert len(helper.commands) == after_first, "the pass runs once per process"
    assert len(register.inserts()) == inserts_after_first


# ---------------------------------------------------------------------------
# 2. An address already in the rule is not recorded and never expires
# ---------------------------------------------------------------------------

def test_an_address_already_in_the_rule_gets_no_row_and_never_expires(monkeypatch):
    register = Register()
    service = make_service(register=register, ddos={'action': 'block'})
    helper = attach_helper(service, monkeypatch, Helper(
        blocked_answer='OK ALREADY_BLOCKED IP 203.0.113.7 is already in the block list'))
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}
    config = service.get_config()['ddos_detection']
    with capture(service) as tick:
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, config))
        asyncio.run(service._check_per_ip_flood('Server 1', 10308, config))

    assert helper.commands == ['block_ip 203.0.113.7'], \
        "the rule is asked once; the answer marks the address as unowned"
    assert register.inserts() == [], "somebody else's block gets no register row"
    assert register.rows == {}
    assert service._auto_blocked_ips == {}, "nothing here carries an expiry"
    assert service._unrecorded_rule_ips == {'203.0.113.7'}, \
        "the address is tracked as an unowned rule entry, so a later gather sees it"

    lines = tick.at(logging.WARNING, 'already in the block rule')
    assert len(lines) == 1, f"named once, not once per tick: {lines}"
    assert '203.0.113.7' in lines[0] and '/ddos' in lines[0]

    asyncio.run(service._expire_auto_blocks())
    assert [command for command in helper.commands
            if command.startswith('unblock_ip ')] == [], \
        "a manual blacklist entry must never be lifted by the expiry"


def test_a_block_this_process_applied_is_still_recorded(monkeypatch):
    register = Register()
    service = make_service(register=register, ddos={'action': 'block'})
    helper = attach_helper(service, monkeypatch, Helper())
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}
    config = service.get_config()['ddos_detection']

    class Bot:
        def __init__(self):
            self.audits: list[str] = []

        async def audit(self, message, *args, **kwargs):
            self.audits.append(message)

    service._bot = Bot()

    asyncio.run(service._check_per_ip_flood('Server 1', 10308, config))

    assert helper.commands == ['block_ip 203.0.113.7']
    assert len(register.inserts()) == 1, "a block this process applied owns a row"
    assert set(service._auto_blocked_ips) == {'203.0.113.7'}
    assert service._unrecorded_rule_ips == set()


# ---------------------------------------------------------------------------
# 3. A failed per-port lift is retried until it answers OK
# ---------------------------------------------------------------------------

def test_a_failed_lift_is_retried_and_eventually_lifts(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    helper = attach_helper(service, monkeypatch, Helper(
        restore_replies=['ERROR access denied', 'ERROR access denied', 'OK rule restored']))
    key = ('Server 1', 10308, 'tcp')
    with capture(service) as tick:
        assert asyncio.run(service._ddos_unblock('Server 1', 10308, 'tcp')) is False
        assert key in service._pending_lifts, "the port stays firewalled, so the key stays"
        first = tick.at(logging.WARNING, 'DDoS unblock tcp/10308')
        assert len(first) == 1 and 'retried' in first[0], \
            "the first failure is a warning that names the retry"

        asyncio.run(service._monitoring_tick())
        assert key in service._pending_lifts
        assert len(tick.at(logging.WARNING, 'DDoS unblock tcp/10308')) == 1, \
            "a repeated failure is not another warning"

        asyncio.run(service._monitoring_tick())

    assert key not in service._pending_lifts, "the confirmed restore clears the key"
    assert helper.restore_count() == 3
    success = tick.at(logging.INFO, 'DDoS unblock tcp/10308')
    assert any('restored on retry' in line for line in success), success


def test_a_pending_lift_stops_when_the_server_stops_running(monkeypatch):
    service = make_service()
    server = add_server(service, 'Server 1', 10308, status=Status.STOPPED)
    helper = attach_helper(service, monkeypatch, Helper(restore_replies=['ERROR access denied']))
    key = ('Server 1', 10308, 'tcp')
    service._pending_lifts.add(key)

    with capture(service) as tick:
        asyncio.run(service._monitoring_tick())

    assert key not in service._pending_lifts
    assert helper.restore_count() == 0, "nothing is restored for a server that is not running"
    lines = tick.at(logging.WARNING, 'no longer running')
    assert len(lines) == 1 and 'Server 1' in lines[0], lines
    assert any('/ddos' in line for line in lines), \
        "the warning names how the leftover rule is lifted"


def test_a_pending_lift_waits_while_the_helper_is_down(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    helper = attach_helper(service, monkeypatch, Helper(running=False))
    key = ('Server 1', 10308, 'tcp')
    service._pending_lifts.add(key)

    asyncio.run(service._monitoring_tick())

    assert key in service._pending_lifts, "the next tick with a live helper retries"
    assert helper.commands == []


# ---------------------------------------------------------------------------
# 4. A pending lift never reopens a port a newer block closed
# ---------------------------------------------------------------------------

def test_a_newer_block_discards_the_pending_lift_and_no_restore_is_sent(monkeypatch):
    """
    Attack A ends while the helper errors, so its lift stays pending; attack B
    on the same server/port/protocol is then detected and blocked. The retry
    must not send A's restore, which would delete B's deny rule.
    """
    service = make_service()
    add_server(service, 'Server 1', 10308)
    helper = attach_helper(service, monkeypatch, Helper(
        restore_replies=['ERROR access denied']))
    key = ('Server 1', 10308, 'tcp')

    with capture(service) as tick:
        # Attack A: detected and blocked.
        asyncio.run(service._ddos_block('Server 1', 10308, 'tcp', ['203.0.113.7']))
        service._blocked_signals.add(service._port_signal('Server 1', 10308, 'tcp'))
        # Attack A ends while the helper errors: the lift is pending.
        assert asyncio.run(service._ddos_unblock('Server 1', 10308, 'tcp')) is False
        assert key in service._pending_lifts
        restores_after_a = helper.restore_count()

        # Attack B on the same server/port/proto is detected and blocked.
        asyncio.run(service._ddos_block('Server 1', 10308, 'tcp', ['203.0.113.7']))
        assert key not in service._pending_lifts, \
            "the newer block replaces the stale lift"
        asyncio.run(service._retry_pending_lifts())

    assert helper.restore_count() == restores_after_a, \
        "no restore is sent for the port attack B closed"
    assert helper.commands.count('restrict DCS-deny-tcp-10308 tcp 10308 203.0.113.7') == 2, \
        "both attacks were blocked"
    dropped = tick.at(logging.INFO, 'the pending lift was dropped')
    assert len(dropped) == 1 and 'tcp/10308' in dropped[0], dropped


def test_the_retry_skips_a_lift_whose_signal_is_blocked_again(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    helper = attach_helper(service, monkeypatch, Helper())
    key = ('Server 1', 10308, 'tcp')
    service._pending_lifts.add(key)
    service._blocked_signals.add(service._port_signal('Server 1', 10308, 'tcp'))

    with capture(service) as tick:
        asyncio.run(service._retry_pending_lifts())

        assert helper.restore_count() == 0, "a blocked signal is a live block, not a leftover"
        assert key in service._pending_lifts, \
            "the key stays tracked, so the lift resumes when the block ends"
        assert tick.at(logging.WARNING, 'DDoS unblock tcp/10308') == []

        # The attack ends: the block signal is gone, so the lift runs again.
        service._blocked_signals.discard(service._port_signal('Server 1', 10308, 'tcp'))
        asyncio.run(service._retry_pending_lifts())

    assert helper.restore_count() == 1
    assert key not in service._pending_lifts


def test_the_retry_skips_a_lift_whose_port_is_detected_active(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    helper = attach_helper(service, monkeypatch, Helper())
    key = ('Server 1', 10308, 'udp')
    service._pending_lifts.add(key)
    service._port_ddos_active[key] = True

    asyncio.run(service._retry_pending_lifts())

    assert helper.restore_count() == 0, "a detected attack keeps the port closed"
    assert key in service._pending_lifts


def test_a_block_on_the_main_port_drops_a_pending_extension_port_lift(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    helper = attach_helper(service, monkeypatch, Helper())
    extension = Port(5002, PortType.TCP, public=True)
    service._server_extension_ports['Server 1'] = {extension}
    main = ('Server 1', 10308, 'tcp')
    ext = ('Server 1', 5002, 'tcp')
    service._pending_lifts.update({main, ext})

    asyncio.run(service._ddos_block('Server 1', 10308, 'tcp', []))

    assert main not in service._pending_lifts and ext not in service._pending_lifts, \
        "the extension ports are blocked with the main port, so their lifts go too"
    assert helper.restore_count() == 0


def test_a_failed_block_discards_nothing(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    helper = attach_helper(service, monkeypatch, Helper())
    key = ('Server 1', 10308, 'tcp')
    service._pending_lifts.add(key)

    async def refuse_restrict(command: str) -> str:
        helper.commands.append(command)
        return 'ERROR access denied' if command.startswith('restrict ') else 'OK'

    monkeypatch.setattr(service, '_send_helper_command', refuse_restrict)

    asyncio.run(service._ddos_block('Server 1', 10308, 'tcp', []))

    assert key in service._pending_lifts, \
        "a block the helper refused leaves the earlier lift tracked"


# ---------------------------------------------------------------------------
# 5. A lift that never lands is named once, with the command that clears it
# ---------------------------------------------------------------------------

def test_a_stuck_lift_is_named_once_in_an_error_with_the_clearing_command(monkeypatch):
    service = make_service()
    add_server(service, 'Server 1', 10308)
    failures = PENDING_LIFT_ALERT_ATTEMPTS + 3
    helper = attach_helper(service, monkeypatch, Helper(
        restore_replies=['ERROR access denied'] * failures))
    key = ('Server 1', 10308, 'tcp')
    service._pending_lifts.add(key)

    with capture(service) as tick:
        for _ in range(failures):
            asyncio.run(service._retry_pending_lifts())

    assert helper.restore_count() == failures, "the lift keeps being retried"
    assert key in service._pending_lifts, "an unconfirmed lift stays tracked"
    errors = tick.at(logging.ERROR, 'is still blocked after')
    assert len(errors) == 1, f"named once, not once per attempt: {errors}"
    assert f'tcp/10308' in errors[0] and 'DCS-deny-tcp-10308' in errors[0]
    assert '/ddos unblock server=Server 1' in errors[0], \
        "the ERROR names the command that clears the leftover rule"
