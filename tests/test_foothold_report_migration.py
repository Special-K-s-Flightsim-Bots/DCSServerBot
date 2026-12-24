import importlib.util
import logging
from pathlib import Path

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
    (old_plugin / "message_ids.json").write_text('{"n/i": 5}', encoding="utf-8", newline="")
    ids = tmp_path / "legacy_ids.json"
    if legacy:
        ids.write_text("{}", encoding="utf-8", newline="")
    done = migration.migrate_from_fh_report(str(config), str(old_plugin), str(ids), logging.getLogger("test"))
    return done, config / "plugins"


def test_config_and_message_ids_are_taken_over_once(tmp_path):
    done, plugins = _run(tmp_path)
    assert done
    text = (plugins / "foothold.yaml").read_bytes().decode("utf-8")
    assert text.startswith("# foothold.yaml") and "/foothold player" in text and "\r\n" in text
    assert "show_new_release" not in text
    assert (plugins / "foothold" / "message_ids.json").read_text(encoding="utf-8") == '{"n/i": 5}'
    assert (plugins / "fh_report.yaml").read_bytes() == OLD.encode("utf-8")
    (plugins / "foothold.yaml").write_text("mine", encoding="utf-8", newline="")
    done, _ = _run(tmp_path)
    assert not done and (plugins / "foothold.yaml").read_text(encoding="utf-8") == "mine"


def test_the_foothold_message_ids_win(tmp_path):
    done, plugins = _run(tmp_path, legacy=True)
    assert done and not (plugins / "foothold" / "message_ids.json").exists()


def test_nothing_happens_without_fh_report(tmp_path):
    assert not migration.migrate_from_fh_report(str(tmp_path), str(tmp_path), str(tmp_path / "x"),
                                                logging.getLogger("test"))
    assert list(tmp_path.iterdir()) == []


def test_a_foothold_yaml_without_a_report_is_kept_and_reported(tmp_path, caplog):
    done, plugins = _run(tmp_path)
    (plugins / "foothold.yaml").write_text("DEFAULT:\n  uploads:\n    enabled: true\n", encoding="utf-8", newline="")
    caplog.clear()
    done, _ = _run(tmp_path)
    assert not done and "uploads" in (plugins / "foothold.yaml").read_text(encoding="utf-8")
    assert "no channel_id" in caplog.text


def test_a_configured_report_is_not_reported(tmp_path, caplog):
    done, plugins = _run(tmp_path)
    (plugins / "foothold.yaml").write_text("DCS.a:\n  channel_id: 1\n", encoding="utf-8", newline="")
    caplog.clear()
    _run(tmp_path)
    assert "no channel_id" not in caplog.text


def test_command_overrides_follow_the_new_group_name():
    text = migration.convert_config("commands:\n  fh_report:\n    player:\n      roles: [Admin]\n")
    assert text == "commands:\n  foothold:\n    player:\n      roles: [Admin]\n"
