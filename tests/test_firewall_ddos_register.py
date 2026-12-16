"""
The register of automatic blocks: the ddos_blocks table, not a dict, decides
which block may expire.

An automatic block writes one row when its firewall rule is applied. The shared
'DCS-blocked' rule carries addresses only — a manual blacklist entry looks
exactly like an automatic one — so a rule entry with no row is a block this
service must not lift: it belongs to an operator, or to a release that kept no
register.

Every pin drives the real service methods. The helper process answers scripted
replies and the table is a double, so no Windows and no database is needed.
"""
from __future__ import annotations

import asyncio
import logging
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from core import Port, PortType
from core.const import DEFAULT_TAG
from services.firewall import service as fw_service
from services.firewall.service import FirewallService

REPO = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# Harness: the ddos_blocks table and the firewall helper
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

    def __init__(self, blocked: str = 'OK No blocked IPs', answers: dict | None = None):
        self.blocked = blocked
        self.answers = answers or {}
        self.commands: list[str] = []

    def is_running(self) -> bool:
        return True

    async def send(self, command: str) -> str:
        self.commands.append(command)
        if command == 'list_blocked':
            return self.blocked
        if command.startswith('rule_exists '):
            return 'ERROR Rule does not exist'
        return self.answers.get(command.split(' ', 1)[0], 'OK')

    def unblocks(self) -> list[str]:
        return [command for command in self.commands if command.startswith('unblock_ip ')]


class Bot:
    """Records the audits a service sends."""

    def __init__(self):
        self.audits: list[str] = []

    async def audit(self, message, *args, **kwargs):
        self.audits.append(message)


def make_service(register: Register | None = None) -> FirewallService:
    node = types.SimpleNamespace(
        name='test-node',
        config={'validation': 'lazy'},
        config_dir='/nonexistent-config-dir',
        pool=None,
        apool=register if register is not None else Register(),
        instances={},
    )
    service = FirewallService(node)
    service.locals = {DEFAULT_TAG: {'ddos_detection': {'enabled': True, 'action': 'block'}}}
    service.bus = types.SimpleNamespace(servers={})
    service._fw_helper = None
    return service


def local_node() -> types.SimpleNamespace:
    """The node a proxied call comes from: not remote, so it runs in place."""
    return types.SimpleNamespace(name='test-node', is_remote=False)


def attach_helper(service: FirewallService, monkeypatch, helper: Helper) -> Helper:
    service._fw_helper = helper
    monkeypatch.setattr(service, '_send_helper_command', helper.send)
    service._bot = Bot()
    return helper


def warnings_for(caplog, text: str) -> list[str]:
    return [record.getMessage() for record in caplog.records
            if record.levelno >= logging.WARNING and text in record.getMessage()]


def ago(hours: float) -> datetime:
    return datetime.now(timezone.utc) - timedelta(hours=hours)


# ---------------------------------------------------------------------------
# 1. An automatic block expires with its row
# ---------------------------------------------------------------------------

def test_an_expired_registered_block_is_lifted_with_its_row(monkeypatch):
    register = Register({'203.0.113.7': ago(25)})
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))

    asyncio.run(service._expire_auto_blocks())

    assert helper.unblocks() == ['unblock_ip 203.0.113.7']
    assert register.rows == {}, "the register row goes with the rule entry"
    assert service._auto_blocked_ips == {}
    deletes = [sql for sql, _ in register.statements if sql.startswith('DELETE FROM ddos_blocks')]
    assert len(deletes) == 1


def test_a_block_inside_its_lifetime_is_left_alone(monkeypatch):
    register = Register({'203.0.113.7': ago(1)})
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))

    asyncio.run(service._expire_auto_blocks())

    assert helper.unblocks() == []
    assert set(register.rows) == {'203.0.113.7'}


def test_a_failed_lift_keeps_both_the_row_and_the_entry(monkeypatch):
    register = Register({'203.0.113.7': ago(30)})
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(
        blocked='OK 203.0.113.7', answers={'unblock_ip': 'ERROR the rule is in use'}))

    asyncio.run(service._expire_auto_blocks())

    assert helper.unblocks() == ['unblock_ip 203.0.113.7']
    assert set(register.rows) == {'203.0.113.7'}, "the rule still stands, so the row stays"
    assert set(service._auto_blocked_ips) == {'203.0.113.7'}
    assert not [sql for sql, _ in register.statements if sql.startswith('DELETE FROM ddos_blocks')]


def test_a_row_stored_without_a_timezone_still_expires(monkeypatch):
    # PostgreSQL returns a TIMESTAMP column naive; comparing it to an aware now
    # would raise instead of expiring the block.
    naive = (datetime.now(timezone.utc) - timedelta(hours=25)).replace(tzinfo=None)
    register = Register({'203.0.113.7': naive})
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))

    asyncio.run(service._expire_auto_blocks())

    assert helper.unblocks() == ['unblock_ip 203.0.113.7']
    assert register.rows == {}


def test_the_register_decides_even_when_the_in_memory_copy_disagrees(monkeypatch):
    register = Register()                       # no row: this block is not ours
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))
    service._auto_blocked_ips = {'203.0.113.7': ago(30)}   # a stale copy

    asyncio.run(service._expire_auto_blocks())

    assert helper.unblocks() == [], "an address without a row is not lifted"
    assert service._auto_blocked_ips == {}, "the copy is rebuilt from the table"


def test_an_unreadable_register_keeps_the_copy_and_lifts_nothing_new(monkeypatch):
    register = Register({'203.0.113.7': ago(30)})
    register.fail = RuntimeError('connection refused')
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))
    service._auto_blocked_ips = {'198.51.100.4': ago(30)}

    asyncio.run(service._expire_auto_blocks())

    assert helper.unblocks() == ['unblock_ip 198.51.100.4'], \
        "the in-memory copy only ever holds recorded blocks, so it stays usable"


# ---------------------------------------------------------------------------
# 2. A manual blacklist entry is not ours and never expires
# ---------------------------------------------------------------------------

def test_a_manual_blacklist_entry_is_reported_and_never_lifted(monkeypatch, caplog):
    register = Register()
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 198.51.100.4'))

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())
        reported = warnings_for(caplog, 'no register row')

    assert service._auto_blocked_ips == {}, "an unrecorded address is never adopted"
    assert service._unrecorded_rule_ips == {'198.51.100.4'}
    assert len(reported) == 1, "one warning for the whole set, not one per address"
    assert '198.51.100.4' in reported[0]
    assert 'manual' in reported[0]
    assert '/ddos' in reported[0], "the warning names what does lift it"

    # The rule entry outlives any number of expiry ticks...
    for _ in range(3):
        asyncio.run(service._expire_auto_blocks())
    assert helper.unblocks() == []

    # ...and a direct lift refuses instead of removing it.
    answer = asyncio.run(service.lift_auto_block(local_node(), '198.51.100.4'))
    assert 'blacklist' in answer
    assert helper.unblocks() == []


def test_a_flooding_manual_entry_is_not_given_a_register_row(monkeypatch):
    register = Register()
    service = make_service(register)
    helper = attach_helper(service, monkeypatch, Helper(blocked='OK 198.51.100.4'))
    asyncio.run(service._reconcile_persistent_state())
    service._ip_conn_counts[('Server 1', 10308)] = {'198.51.100.4': 9}

    asyncio.run(service._check_per_ip_flood('Server 1', 10308,
                                            service.get_config()['ddos_detection'], 'game'))

    assert register.rows == {}, "a row here would give the operator's entry an expiry"
    assert 'block_ip 198.51.100.4' not in helper.commands
    assert service._auto_blocked_ips == {}


def test_a_blacklist_add_withdraws_an_automatic_block_from_the_register(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7'))
    asyncio.run(service._sync_auto_blocks())

    asyncio.run(service.ddos_blacklist(local_node(), '203.0.113.7'))

    assert register.rows == {}, "the operator owns the block now, so it must not expire"
    assert service._auto_blocked_ips == {}
    assert '203.0.113.7' in service._unrecorded_rule_ips


# ---------------------------------------------------------------------------
# 3. A row survives a restart
# ---------------------------------------------------------------------------

def test_a_register_row_survives_a_simulated_restart(monkeypatch):
    register = Register()
    first = make_service(register)
    attach_helper(first, monkeypatch, Helper())
    first._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}
    asyncio.run(first._check_per_ip_flood('Server 1', 10308,
                                          first.get_config()['ddos_detection'], 'game'))
    applied_at = first._auto_blocked_ips['203.0.113.7']
    assert set(register.rows) == {'203.0.113.7'}

    # A fresh object over the same table is what a restart looks like.
    second = make_service(register)
    helper = attach_helper(second, monkeypatch, Helper(blocked='OK 203.0.113.7'))
    asyncio.run(second._reconcile_persistent_state())

    assert second._auto_blocked_ips['203.0.113.7'] == applied_at, \
        "the block keeps the time it was applied, not the time it was read"
    assert second._unrecorded_rule_ips == set()

    register.rows['203.0.113.7'] = ago(25)
    asyncio.run(second._expire_auto_blocks())

    assert helper.unblocks() == ['unblock_ip 203.0.113.7']
    assert register.rows == {}


def test_a_row_whose_rule_entry_is_gone_is_dropped(monkeypatch, caplog):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper(blocked='OK No blocked IPs'))

    with caplog.at_level(logging.WARNING, logger=FirewallService.__module__):
        asyncio.run(service._reconcile_persistent_state())
        reported = warnings_for(caplog, 'no register row')

    assert register.rows == {}
    assert service._auto_blocked_ips == {}
    assert service._unrecorded_rule_ips == set()
    assert reported == []


def test_a_detection_block_is_recorded_with_the_time_it_was_applied(monkeypatch):
    register = Register()
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper())
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}

    asyncio.run(service._check_per_ip_flood('Server 1', 10308,
                                            service.get_config()['ddos_detection'], 'game'))

    assert set(register.rows) == {'203.0.113.7'}
    assert register.rows['203.0.113.7'].tzinfo is not None
    assert service._auto_blocked_ips['203.0.113.7'] == register.rows['203.0.113.7']
    assert any('203.0.113.7' in audit and '24 h' in audit for audit in service._bot.audits)


def test_an_alert_mode_check_records_nothing(monkeypatch):
    register = Register()
    service = make_service(register)
    service.locals = {DEFAULT_TAG: {'ddos_detection': {'enabled': True, 'action': 'alert'}}}
    helper = attach_helper(service, monkeypatch, Helper())
    service._ip_conn_counts[('Server 1', 10308)] = {'203.0.113.7': 9}

    asyncio.run(service._check_per_ip_flood('Server 1', 10308,
                                            service.get_config()['ddos_detection'], 'game'))

    assert register.rows == {}
    assert helper.commands == []


# ---------------------------------------------------------------------------
# 4. /ddos blocked shows both halves
# ---------------------------------------------------------------------------

def test_the_report_lists_register_rows_and_the_unrecorded_entries(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper(blocked='OK 203.0.113.7, 198.51.100.4'))

    report = asyncio.run(service.auto_blocked(local_node()))

    assert [ip for ip, _age in report['rows']] == ['203.0.113.7']
    assert report['rows'][0][1] == pytest.approx(2 * 3600, abs=60)
    assert report['unrecorded'] == ['198.51.100.4']
    assert report['error'] is None


def test_the_report_names_the_half_that_could_not_be_read(monkeypatch):
    register = Register()
    register.fail = RuntimeError('connection refused')
    service = make_service(register)
    attach_helper(service, monkeypatch, Helper())

    report = asyncio.run(service.auto_blocked(local_node()))

    assert report['rows'] == []
    assert report['unrecorded'] == []
    assert 'register' in report['error']


def test_the_report_survives_a_dead_helper(monkeypatch):
    register = Register({'203.0.113.7': ago(2)})
    service = make_service(register)
    service._fw_helper = None

    async def send(command: str) -> str:
        raise RuntimeError("firewall helper is not running")

    monkeypatch.setattr(service, '_send_helper_command', send)

    report = asyncio.run(service.auto_blocked(local_node()))

    assert [ip for ip, _age in report['rows']] == ['203.0.113.7']
    assert 'rule' in report['error']


# ---------------------------------------------------------------------------
# 5. The table ships with the plugin
# ---------------------------------------------------------------------------

def test_the_plugin_ships_the_register_table():
    tables = (REPO / 'plugins' / 'firewall' / 'db' / 'tables.sql').read_text(encoding="utf-8")
    assert 'CREATE TABLE IF NOT EXISTS ddos_blocks' in tables
    assert 'UNIQUE (node, ip)' in tables


def test_the_migration_is_named_after_the_installed_version():
    # core/plugin.py derives its first hop from the version a plugin row already
    # holds, so a firewall installed at 1.0 reads ddos_blocks from update_v1.0.sql.
    update = (REPO / 'plugins' / 'firewall' / 'db' / 'update_v1.0.sql')
    assert update.exists(), "an installed 1.0 plugin has no other way to the table"
    assert 'CREATE TABLE IF NOT EXISTS ddos_blocks' in update.read_text(encoding="utf-8")
    assert 'UNIQUE (node, ip)' in update.read_text(encoding="utf-8")


def test_the_plugin_version_is_past_the_migration():
    from plugins.firewall import __version__
    assert __version__ == '1.1'


def test_the_register_is_a_copy_of_the_table_not_the_authority():
    source = (REPO / 'services' / 'firewall' / 'service.py').read_text(encoding="utf-8")
    body = source.split('async def _expire_auto_blocks', 1)[1].split('def _update_welford_single', 1)[0]
    assert 'await self._sync_auto_blocks()' in body, \
        "an expiry must read the register first, not only the copy"
    assert '_record_auto_block(' in source
    assert '_forget_auto_block(' in source


def test_the_age_helper_still_reads_the_copy():
    service = make_service()
    service._auto_blocked_ips = {'203.0.113.7': ago(2)}
    ages = dict(service._auto_blocked_ages())
    assert ages['203.0.113.7'] == pytest.approx(2 * 3600, abs=60)


def test_the_rule_name_is_the_shared_one():
    assert fw_service.BLOCK_RULE_NAME == 'DCS-blocked'


# ---------------------------------------------------------------------------
# 6. /ddos blocked renders both halves
# ---------------------------------------------------------------------------

class _NodeService:
    """The one method the report calls on the service."""

    def __init__(self, reports: dict):
        self.reports = reports

    async def auto_blocked(self, node):
        return self.reports[node.name]


def render_report(reports: dict) -> str:
    """Render the /ddos blocked body against a service that answers per node."""
    from plugins.firewall.commands import Firewall

    nodes = {name: types.SimpleNamespace(name=name) for name in reports}
    fake = types.SimpleNamespace(
        bot=types.SimpleNamespace(node=types.SimpleNamespace(all_nodes=nodes)),
        service=_NodeService(reports),
        _age_text=Firewall._age_text)
    return asyncio.run(Firewall._auto_blocked_report(fake))


def test_the_command_lists_rows_with_their_age_and_counts_the_unrecorded():
    text = render_report({'node1': {
        'rows': [('203.0.113.7', 7200)], 'unrecorded': ['198.51.100.4'], 'error': None}})

    assert '`203.0.113.7`' in text
    assert '2 h 0 m' in text, "the age of the block, not its timestamp"
    assert '1 block(s)' in text
    assert '`198.51.100.4`' in text
    assert '/ddos blacklist remove' in text


def test_the_command_says_so_when_the_register_is_empty():
    text = render_report({'node1': {'rows': [], 'unrecorded': [], 'error': None}})
    assert text.startswith('No IP is auto-blocked')


def test_the_command_names_a_register_that_could_not_be_read():
    text = render_report({'node1': {
        'rows': [], 'unrecorded': [],
        'error': 'the block register could not be read'}})
    assert '⚠️' in text
    assert 'register' in text
