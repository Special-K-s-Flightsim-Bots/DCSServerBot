import asyncio
import importlib.util
import logging
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from foothold_report_helpers import commands, make_plugin

_spec = importlib.util.spec_from_file_location(
    "foothold_migration", Path(__file__).resolve().parents[1] / "plugins" / "foothold" / "migration.py")
migration = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(migration)

OLD = ('# fh_report.yaml — Fh_Report Plugin Configuration\r\nDEFAULT:\r\n  show_new_release: true\r\n'
       '  player_cmd_hint_text: "Type /fh_report player"\r\n')


def _run(tmp_path, legacy=False):
    config, old_plugin = tmp_path / "config", tmp_path / "fh_report"
    (config / "plugins").mkdir(parents=True, exist_ok=True)
    old_plugin.mkdir(exist_ok=True)
    (config / "plugins" / "fh_report.yaml").write_bytes(OLD.encode("utf-8"))
    (old_plugin / "message_ids.json").write_text('{"n/i": 5}')
    ids = tmp_path / "legacy_ids.json"
    if legacy:
        ids.write_text("{}")
    done = migration.migrate_from_fh_report(str(config), str(old_plugin), str(ids), logging.getLogger("test"))
    return done, config / "plugins"


@pytest.mark.parametrize("version, expected", [
    ("0.1", "1.0"), ("v0.1", "1.0"), (None, None), ("1.0", "1.0"), ("1.1", "1.1")
])
def test_legacy_version_is_bridged_before_core_install(version, expected, tmp_path, monkeypatch):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE plugins (plugin TEXT PRIMARY KEY, version TEXT)")
    db.execute("INSERT INTO plugins VALUES ('other', '0.1')")
    if version:
        db.execute("INSERT INTO plugins VALUES ('foothold', ?)", (version,))

    async def execute(query, params):
        db.execute(query.replace("%s", "?"), params)

    async def install(self):
        rows = dict(db.execute("SELECT plugin, version FROM plugins"))
        assert rows.get("foothold") == expected
        assert rows["other"] == "0.1"
        return expected is None

    monkeypatch.setattr(commands.Plugin, "install", install, raising=False)
    plugin = make_plugin(plugin_name="foothold", node=MagicMock(config={}, config_dir=str(tmp_path)), apool=MagicMock())
    plugin.apool.connection.return_value.__aenter__.return_value.execute = execute
    try:
        assert asyncio.run(plugin.install()) is (expected is None)
        writes = db.total_changes
        assert asyncio.run(plugin.install()) is (expected is None)
        assert db.total_changes == writes
    finally:
        db.close()


def test_config_and_message_ids_are_taken_over_once(tmp_path):
    done, plugins = _run(tmp_path)
    assert done
    text = (plugins / "foothold.yaml").read_bytes().decode("utf-8")
    assert text.startswith("# foothold.yaml") and "/foothold player" in text and "\r\n" in text
    assert "show_new_release" not in text
    assert (plugins / "foothold" / "message_ids.json").read_text() == '{"n/i": 5}'
    assert (plugins / "fh_report.yaml").read_bytes() == OLD.encode("utf-8")
    (plugins / "foothold.yaml").write_text("mine")
    done, _ = _run(tmp_path)
    assert not done and (plugins / "foothold.yaml").read_text() == "mine"


def test_the_foothold_message_ids_win(tmp_path):
    done, plugins = _run(tmp_path, legacy=True)
    assert done and not (plugins / "foothold" / "message_ids.json").exists()


def test_nothing_happens_without_fh_report(tmp_path):
    assert not migration.migrate_from_fh_report(str(tmp_path), str(tmp_path), str(tmp_path / "x"),
                                                logging.getLogger("test"))
    assert list(tmp_path.iterdir()) == []


def test_a_foothold_yaml_without_a_report_is_kept_and_reported(tmp_path, caplog):
    done, plugins = _run(tmp_path)
    (plugins / "foothold.yaml").write_text("DEFAULT:\n  uploads:\n    enabled: true\n")
    caplog.clear()
    done, _ = _run(tmp_path)
    assert not done and "uploads" in (plugins / "foothold.yaml").read_text()
    assert "no channel_id" in caplog.text


def test_a_configured_report_is_not_reported(tmp_path, caplog):
    done, plugins = _run(tmp_path)
    (plugins / "foothold.yaml").write_text("DCS.a:\n  channel_id: 1\n")
    caplog.clear()
    _run(tmp_path)
    assert "no channel_id" not in caplog.text


def test_command_overrides_follow_the_new_group_name():
    text = migration.convert_config("commands:\n  fh_report:\n    player:\n      roles: [Admin]\n")
    assert text == "commands:\n  foothold:\n    player:\n      roles: [Admin]\n"
