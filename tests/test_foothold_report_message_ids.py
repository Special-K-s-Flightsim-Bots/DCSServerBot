"""message_ids.json lives in the bot config dir; an old file next to report.py is migrated once."""
import json
import logging
import os

from foothold_report_helpers import commands


class _Node:
    def __init__(self, config_dir):
        self.config_dir = str(config_dir)


def _bot(config_dir):
    return type("Bot", (), {"node": _Node(config_dir)})()


def test_message_ids_file_defaults_to_the_bot_config_dir(tmp_path):
    plugin = commands.Foothold(_bot(tmp_path / "config"))
    assert plugin._message_ids_file == os.path.join(
        str(tmp_path / "config"), "plugins", "foothold", "message_ids.json")


def test_legacy_message_ids_are_read_then_migrated_and_never_written_again(
        tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    legacy = tmp_path / "legacy_message_ids.json"
    legacy.write_text(json.dumps({"Node/inst": 77}), encoding="utf-8", newline="")
    monkeypatch.setattr(commands, "_MESSAGE_IDS_LEGACY_FILE", str(legacy))

    plugin = commands.Foothold(_bot(config_dir))
    plugin._message_ids = plugin._load_message_ids()
    assert plugin._message_ids == {"Node/inst": 77}

    plugin._migrate_message_ids_file()
    new_file = config_dir / "plugins" / "foothold" / "message_ids.json"
    assert json.loads(new_file.read_text(encoding="utf-8")) == {"Node/inst": 77}
    assert not legacy.exists()

    # A later save goes to the config dir and does not recreate the source-dir file.
    plugin._message_ids["Node/other"] = 88
    plugin._save_message_ids()
    assert json.loads(new_file.read_text(encoding="utf-8")) == {"Node/inst": 77, "Node/other": 88}
    assert not legacy.exists()


def test_legacy_is_only_migrated_after_a_successful_new_save(tmp_path, monkeypatch):
    config_dir = tmp_path / "config"
    legacy = tmp_path / "legacy_message_ids.json"
    legacy.write_text(json.dumps({"Node/inst": 5}), encoding="utf-8", newline="")
    monkeypatch.setattr(commands, "_MESSAGE_IDS_LEGACY_FILE", str(legacy))

    plugin = commands.Foothold(_bot(config_dir))
    plugin.log = logging.getLogger("foothold.tests")
    plugin._message_ids = plugin._load_message_ids()
    real_makedirs = os.makedirs

    def _fail_makedirs(*args, **kwargs):
        raise OSError("read-only config dir")

    monkeypatch.setattr(commands.os, "makedirs", _fail_makedirs)
    plugin._save_message_ids()
    monkeypatch.setattr(commands.os, "makedirs", real_makedirs)

    assert legacy.exists(), "the old file must survive a failed new save"
    assert not (config_dir / "plugins" / "foothold" / "message_ids.json").exists()
