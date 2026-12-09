"""
The shared 'DCS-blocked' rule: addresses are never dropped, a lost update is
named, and the startup warning tells the truth when two nodes share a host.

The helper's COM calls cannot run off Windows, so these pins drive the pure
state functions (find_blocked_rule, read_blocked_state, missing_after_write)
and block_ip/unblock_ip against a stub policy of stub rules. The register pins
drive the real service methods with a table double and scripted helper replies.
"""
from __future__ import annotations

import asyncio
import logging
import types
from datetime import datetime, timedelta, timezone

import pytest

from core.const import DEFAULT_TAG
from services.firewall import firewall_helper as fw_helper
from services.firewall.service import FirewallService

BLOCKED = fw_helper.BLOCKED_RULE_NAME


# ---------------------------------------------------------------------------
# Harness: a firewall policy of stub rules
# ---------------------------------------------------------------------------

class StubRule:
    """One firewall rule as COM hands it out: Name, Enabled, RemoteAddresses."""

    def __init__(self, name: str, addresses: str = '', enabled: bool = True, policy=None):
        self.Name = name
        self.Enabled = enabled
        self._addresses = addresses
        self._policy = policy

    @property
    def RemoteAddresses(self) -> str:
        return self._addresses

    @RemoteAddresses.setter
    def RemoteAddresses(self, value: str) -> None:
        self._addresses = value
        if self._policy is not None:
            self._policy.after_write(self)

    def add_address(self, ip: str) -> None:
        """Append one address the way a second writer would, without a write hook."""
        addresses = fw_helper._split_addresses(self._addresses)
        addresses.append(ip)
        self._addresses = ','.join(addresses)


class Rules(list):
    """The policy's rule collection: iterate, Add(rule), Remove(name)."""

    def Add(self, rule) -> None:
        self.append(rule)

    def Remove(self, name: str) -> None:
        for index, rule in enumerate(self):
            if rule.Name == name:
                del self[index]
                return
        raise RuntimeError(f"rule '{name}' not found")


class StubPolicy:
    """A firewall policy whose rules are stub objects, with optional race hooks."""

    def __init__(self, rules=None, after_write=None, on_read=None):
        self._rules = Rules(rules or [])
        self.after_write_hook = after_write
        self.on_read_hook = on_read
        self.reads = 0
        self.created: list[tuple[str, bool]] = []
        self.deleted: list[str] = []
        for rule in self._rules:
            rule._policy = self

    @property
    def Rules(self):
        self.reads += 1
        if self.on_read_hook is not None:
            self.on_read_hook(self.reads, self)
        return self._rules

    def after_write(self, rule) -> None:
        if self.after_write_hook is not None:
            self.after_write_hook(rule, self)

    def block_rule(self):
        return fw_helper.find_blocked_rule(self._rules)


def install_policy(monkeypatch, policy: StubPolicy) -> StubPolicy:
    """Make the helper read and write `policy` instead of the Windows firewall."""
    monkeypatch.setattr(fw_helper, '_COM_AVAILABLE', True)
    monkeypatch.setattr(fw_helper, '_get_fw_policy', lambda: policy)

    def fake_create(rule_name, direction, action, protocol, local_port=None,
                    remote_ips=None, program=None, enabled=True, description=""):
        rule = StubRule(rule_name, remote_ips or '', enabled, policy)
        policy._rules.Add(rule)
        policy.created.append((rule_name, enabled))
        return True, f"Rule '{rule_name}' created"

    def fake_delete(rule_name):
        policy.deleted.append(rule_name)
        policy._rules.Remove(rule_name)
        return True, f"Rule '{rule_name}' deleted"

    monkeypatch.setattr(fw_helper, '_fw_create_rule', fake_create)
    monkeypatch.setattr(fw_helper, '_fw_delete_rule', fake_delete)
    return policy


@pytest.fixture
def warnings(caplog):
    """The helper's own logger does not propagate; route its records to caplog."""
    caplog.set_level(logging.DEBUG, logger='firewall_helper')
    fw_helper._logger.propagate = True
    yield caplog
    fw_helper._logger.propagate = False


def helper_warnings(caplog, text: str) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING and text in record.getMessage()]


# ---------------------------------------------------------------------------
# 1. A disabled rule keeps its addresses
# ---------------------------------------------------------------------------

def test_a_disabled_rule_is_read_like_an_enabled_one():
    rules = [StubRule(BLOCKED, '198.51.100.4,198.51.100.5', enabled=False)]

    assert fw_helper.read_blocked_state(rules) == (['198.51.100.4', '198.51.100.5'], False)


def test_a_listed_disabled_rule_shows_its_addresses(monkeypatch):
    policy = StubPolicy([StubRule(BLOCKED, '198.51.100.4,198.51.100.5', enabled=False)])
    install_policy(monkeypatch, policy)

    assert fw_helper.list_blocked_ips() == (True, '198.51.100.4, 198.51.100.5'), \
        "a disabled rule still holds its addresses"


def test_a_disabled_rule_keeps_its_addresses_through_a_block_ip(monkeypatch):
    policy = install_policy(monkeypatch, StubPolicy([
        StubRule(BLOCKED, '198.51.100.4,198.51.100.5', enabled=False)]))

    ok, _msg = fw_helper.block_ip('203.0.113.9')

    rule = policy.block_rule()
    assert rule is not None, "the rule is edited in place, not rebuilt"
    assert ok
    assert fw_helper._split_addresses(rule.RemoteAddresses) == [
        '198.51.100.4', '198.51.100.5', '203.0.113.9'], "no listed address is dropped"
    assert rule.Enabled is False, "the state the rule was found in is kept"
    assert policy.created == [], "the rule is edited in place, not rebuilt"
    assert policy.deleted == []


def test_a_disabled_rule_keeps_its_state_through_an_unblock_ip(monkeypatch):
    policy = install_policy(monkeypatch, StubPolicy([
        StubRule(BLOCKED, '198.51.100.4,203.0.113.9', enabled=False)]))

    ok, _msg = fw_helper.unblock_ip('203.0.113.9')

    rule = policy.block_rule()
    assert rule is not None
    assert ok
    assert fw_helper._split_addresses(rule.RemoteAddresses) == ['198.51.100.4']
    assert rule.Enabled is False
    assert policy.created == []


def test_an_absent_rule_is_created_enabled(monkeypatch):
    policy = install_policy(monkeypatch, StubPolicy())

    ok, _msg = fw_helper.block_ip('203.0.113.9')

    assert ok
    assert policy.created == [(BLOCKED, True)]


def test_an_unreadable_rule_is_not_rewritten(monkeypatch):
    def refuse():
        raise RuntimeError('COM error 0x800706BA')

    monkeypatch.setattr(fw_helper, '_COM_AVAILABLE', True)
    monkeypatch.setattr(fw_helper, '_get_fw_policy', refuse)

    ok, msg = fw_helper.block_ip('203.0.113.9')

    assert ok is False
    assert 'refusing to rewrite' in msg, "an unreadable rule must not be rebuilt from one address"


# ---------------------------------------------------------------------------
# 2. A lost update is reported
# ---------------------------------------------------------------------------

def test_a_lost_update_is_reported_once_naming_the_address(monkeypatch, warnings):
    def other_writer_wins(rule, policy):
        # A second process rewrites the shared rule right after our write.
        rule._addresses = '198.51.100.4'

    policy = install_policy(monkeypatch, StubPolicy(
        [StubRule(BLOCKED, '198.51.100.4')], after_write=other_writer_wins))

    ok, _msg = fw_helper.block_ip('203.0.113.9')

    reported = helper_warnings(warnings, 'no longer holds')
    assert ok, "the write itself succeeded"
    assert len(reported) == 1, "one warning per write, not one per address"
    assert '203.0.113.9' in reported[0]
    assert '198.51.100.4' not in reported[0], "only the lost address is named"
    assert fw_helper._get_blocked_ips() == ['198.51.100.4'], \
        "the other writer's list is kept, not forced back"


def test_a_write_that_survives_reports_nothing(monkeypatch, warnings):
    policy = install_policy(monkeypatch, StubPolicy([StubRule(BLOCKED, '198.51.100.4')]))

    ok, _msg = fw_helper.block_ip('203.0.113.9')

    assert ok
    assert helper_warnings(warnings, 'no longer holds') == []


def test_an_unblock_lost_update_is_reported(monkeypatch, warnings):
    def other_writer_wins(rule, policy):
        # A second process rewrites the rule right after our write and drops the
        # address we just kept.
        rule._addresses = '203.0.113.9'

    install_policy(monkeypatch, StubPolicy(
        [StubRule(BLOCKED, '198.51.100.4,203.0.113.9')], after_write=other_writer_wins))

    ok, _msg = fw_helper.unblock_ip('203.0.113.9')

    reported = helper_warnings(warnings, 'no longer holds')
    assert ok
    assert len(reported) == 1
    assert '198.51.100.4' in reported[0]
    assert fw_helper._get_blocked_ips() == ['203.0.113.9']


def test_unblocking_the_last_address_keeps_an_address_added_meanwhile(monkeypatch):
    rule = StubRule(BLOCKED, '203.0.113.9')

    def second_reader_adds(count, policy):
        # Between the read and the delete a second writer adds an address.
        if count == 2:
            rule.add_address('198.51.100.4')

    policy = install_policy(monkeypatch, StubPolicy([rule], on_read=second_reader_adds))

    ok, msg = fw_helper.unblock_ip('203.0.113.9')

    assert ok
    assert policy.block_rule() is rule, "the rule is kept for the other writer's address"
    assert policy.deleted == []
    assert fw_helper._split_addresses(rule.RemoteAddresses) == ['198.51.100.4']
    assert 'another writer' in msg


def test_missing_after_write_names_only_the_gone_addresses():
    assert fw_helper.missing_after_write(['a', 'b', 'c'], ['c', 'a']) == ['b']
    assert fw_helper.missing_after_write(['a'], []) == ['a']
    assert fw_helper.missing_after_write([], ['a']) == []


# ---------------------------------------------------------------------------
# Harness: the ddos_blocks table with a node column
# ---------------------------------------------------------------------------

class SharedRegister:
    """The ddos_blocks table of the whole host: rows are (node, ip, applied_at)."""

    def __init__(self, rows=None):
        self.rows: list[tuple[str, str, datetime]] = list(rows or [])
        self.statements: list[tuple[str, tuple | None]] = []
        self.fail: Exception | None = None

    def connection(self):
        return _ConnectionContext(self)

    def ips(self, node: str | None = None) -> set[str]:
        return {ip for name, ip, _applied in self.rows
                if node is None or name == node}


class _ConnectionContext:

    def __init__(self, register: SharedRegister):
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

    def __init__(self, register: SharedRegister):
        self._register = register

    async def execute(self, sql: str, params: tuple | None = None):
        command = ' '.join(sql.split())
        self._register.statements.append((command, params))
        if self._register.fail is not None:
            raise self._register.fail
        if command == 'SELECT ip, applied_at FROM ddos_blocks WHERE node = %s':
            assert params is not None
            node = params[0]
            return _Cursor([(ip, applied) for name, ip, applied in self._register.rows
                            if name == node])
        if command == 'SELECT ip, applied_at FROM ddos_blocks':
            return _Cursor([(ip, applied) for _name, ip, applied in self._register.rows])
        if command.startswith('INSERT INTO ddos_blocks'):
            assert params is not None
            node, ip, applied_at = params
            if (node, ip) not in {(name, addr) for name, addr, _ in self._register.rows}:
                self._register.rows.append((node, ip, applied_at))
            return _Cursor([])
        if command.startswith('DELETE FROM ddos_blocks'):
            assert params is not None
            node, ip = params
            self._register.rows = [row for row in self._register.rows
                                   if not (row[0] == node and row[1] == ip)]
            return _Cursor([])
        raise AssertionError(f'unexpected statement: {command}')


class Helper:
    """A firewall helper that answers a scripted reply per command."""

    def __init__(self, blocked: str = 'OK No blocked IPs'):
        self.blocked = blocked
        self.commands: list[str] = []

    def is_running(self) -> bool:
        return True

    async def send(self, command: str) -> str:
        self.commands.append(command)
        if command == 'list_blocked':
            return self.blocked
        return 'OK'


def make_service(register: SharedRegister) -> FirewallService:
    node = types.SimpleNamespace(
        name='test-node',
        config={'validation': 'lazy'},
        config_dir='/nonexistent-config-dir',
        pool=None,
        apool=register,
        instances={},
    )
    service = FirewallService(node)
    service.locals = {DEFAULT_TAG: {'ddos_detection': {'enabled': True, 'action': 'block'}}}
    service.bus = types.SimpleNamespace(servers={})
    service._fw_helper = None
    return service


def local_node() -> types.SimpleNamespace:
    return types.SimpleNamespace(name='test-node', is_remote=False)


def attach_helper(service: FirewallService, monkeypatch, helper: Helper) -> Helper:
    service._fw_helper = helper
    monkeypatch.setattr(service, '_send_helper_command', helper.send)
    return helper


def warnings_for(caplog, text: str) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING and text in record.getMessage()]


def ago(hours: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


# ---------------------------------------------------------------------------
# 3. The unknown-address listing is not node-scoped
# ---------------------------------------------------------------------------

def test_a_sibling_nodes_block_is_not_called_a_manual_entry(monkeypatch, caplog):
    register = SharedRegister([('sibling-node', '203.0.113.9', ago(2))])
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.9,198.51.100.4'))

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())
        reported = warnings_for(caplog, 'no register row')

    assert service._unrecorded_rule_ips == {'198.51.100.4'}, \
        "an address another node's row owns is recorded state"
    assert len(reported) == 1
    assert '198.51.100.4' in reported[0]
    assert '203.0.113.9' not in reported[0]
    assert register.ips('sibling-node') == {'203.0.113.9'}, "a sibling's row is never deleted"


def test_this_nodes_own_row_is_still_the_one_that_expires(monkeypatch, caplog):
    register = SharedRegister([('test-node', '203.0.113.9', ago(2))])
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.9'))

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())
        reported = warnings_for(caplog, 'no register row')

    assert service._auto_blocked_ips == {'203.0.113.9': register.rows[0][2]}
    assert service._unrecorded_rule_ips == set()
    assert reported == []


def test_the_block_listing_does_not_name_a_sibling_owned_address(monkeypatch):
    register = SharedRegister([('sibling-node', '203.0.113.9', ago(2))])
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.9,198.51.100.4'))

    listing = asyncio.run(service.auto_blocked(local_node()))

    assert listing['unrecorded'] == ['198.51.100.4']
    assert listing['error'] is None


# ---------------------------------------------------------------------------
# 4. A block_ip answer carries a structured marker
# ---------------------------------------------------------------------------

def test_an_address_already_present_answers_the_structured_marker(monkeypatch):
    install_policy(monkeypatch, StubPolicy([StubRule(BLOCKED, '203.0.113.9')]))

    ok, msg = fw_helper.block_ip('203.0.113.9')

    assert ok
    assert msg.split()[0] == 'ALREADY_BLOCKED', msg
    assert fw_helper.handle_command('block_ip 203.0.113.9') == f'OK {msg}', \
        "the wire answer carries the marker right after OK"


def test_a_block_ip_this_call_applied_carries_no_marker(monkeypatch):
    install_policy(monkeypatch, StubPolicy([StubRule(BLOCKED, '198.51.100.4')]))

    answer = fw_helper.handle_command('block_ip 203.0.113.9')

    assert answer.startswith('OK ')
    assert answer.split()[1] != 'ALREADY_BLOCKED', \
        "a plain OK path is unchanged, so a block this call applied is recorded"


# ---------------------------------------------------------------------------
# 5. restore_rule answers the failure and names the step that failed
# ---------------------------------------------------------------------------

def test_restore_answers_a_failed_deny_delete(monkeypatch):
    install_policy(monkeypatch, StubPolicy([StubRule('DCS-deny-tcp-10308')]))
    monkeypatch.setattr(fw_helper, '_fw_delete_rule',
                        lambda name: (False, f"Failed to delete rule '{name}'"))

    ok, msg = fw_helper.restore_rule('DCS-deny-tcp-10308')

    assert ok is False, "a delete that did not land is not a restore"
    assert 'DCS-deny-tcp-10308' in msg and 'was not removed' in msg
    assert fw_helper.handle_command('restore DCS-deny-tcp-10308').startswith('ERROR '), \
        "the wire answer starts with ERROR, so the service's retry does not stop"


def test_restore_answers_a_failed_re_enable_naming_the_base_rule(monkeypatch):
    install_policy(monkeypatch, StubPolicy([
        StubRule('DCS-deny-tcp-10308'), StubRule('DCS-base-tcp-10308')]))
    monkeypatch.setattr(fw_helper, '_set_rule_enabled',
                        lambda name, enabled: (False, f"Failed to set rule '{name}'"))

    ok, msg = fw_helper.restore_rule('DCS-deny-tcp-10308', 'DCS-base-tcp-10308')

    assert ok is False, "the port is still blocked when the base rule stays disabled"
    assert 'DCS-base-tcp-10308' in msg and 'was not re-enabled' in msg
    assert 'DCS-deny-tcp-10308' not in msg, "only the failing step is named"


def test_a_complete_restore_still_answers_ok(monkeypatch):
    policy = install_policy(monkeypatch, StubPolicy([
        StubRule('DCS-deny-tcp-10308'), StubRule('DCS-base-tcp-10308', enabled=False)]))

    ok, msg = fw_helper.restore_rule('DCS-deny-tcp-10308', 'DCS-base-tcp-10308')

    assert ok, msg
    assert policy.deleted == ['DCS-deny-tcp-10308']
    assert policy.block_rule() is None


# ---------------------------------------------------------------------------
# 6. The last-address delete re-reads, so it cannot drop an address silently
# ---------------------------------------------------------------------------

def test_unblocking_the_last_address_reports_a_rule_that_survived_the_delete(monkeypatch):
    install_policy(monkeypatch, StubPolicy([StubRule(BLOCKED, '203.0.113.9')]))
    monkeypatch.setattr(fw_helper, '_fw_delete_rule',
                        lambda name: (True, f"Rule '{name}' deleted"))

    ok, msg = fw_helper.unblock_ip('203.0.113.9')

    assert ok is False, "a delete that answered OK but left the address is a failure"
    assert 'still in' in msg and '203.0.113.9' in msg
    assert fw_helper._get_blocked_ips() == ['203.0.113.9']


def test_a_rule_recreated_after_the_delete_is_named_not_deleted_again(monkeypatch):
    policy = install_policy(monkeypatch, StubPolicy([StubRule(BLOCKED, '203.0.113.9')]))

    def delete_then_other_writer(name):
        policy.deleted.append(name)
        policy._rules.Remove(name)
        policy._rules.Add(StubRule(BLOCKED, '198.51.100.4', policy=policy))
        return True, f"Rule '{name}' deleted"

    monkeypatch.setattr(fw_helper, '_fw_delete_rule', delete_then_other_writer)

    ok, msg = fw_helper.unblock_ip('203.0.113.9')

    assert ok
    assert '198.51.100.4' in msg and 'another writer' in msg
    assert policy.deleted == [BLOCKED], "the other writer's rule is not deleted as well"
    assert fw_helper._get_blocked_ips() == ['198.51.100.4']


def test_unblocking_the_last_address_reports_the_kept_address_lost(monkeypatch, warnings):
    rule = StubRule(BLOCKED, '203.0.113.9')

    def second_reader_adds(count, policy):
        if count == 2:
            rule.add_address('198.51.100.4')

    def third_writer_wins(written, policy):
        written._addresses = '203.0.113.9'

    install_policy(monkeypatch, StubPolicy(
        [rule], after_write=third_writer_wins, on_read=second_reader_adds))

    ok, _msg = fw_helper.unblock_ip('203.0.113.9')

    reported = helper_warnings(warnings, 'no longer holds')
    assert ok
    assert len(reported) == 1, reported
    assert '198.51.100.4' in reported[0]
