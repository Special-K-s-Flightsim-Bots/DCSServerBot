"""Merge shape of the Foothold report: one plugin, report commands, no self-update."""
import os
import re

from foothold_report_helpers import commands

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PLUGIN_DIR = os.path.join(ROOT, "plugins", "foothold")

COMMANDS = ("player", "podium", "sessions", "session_close", "session_delete",
            "session_reopen", "session_edit", "update")


def _source(name):
    with open(os.path.join(PLUGIN_DIR, name), encoding="utf-8", newline="") as f:
        return f.read()


def test_version_is_the_database_schema_and_plugin_release_constant():
    ns = {}
    exec(compile(_source("version.py"), "version.py", "exec"), ns)
    assert ns["__version__"] == "1.0"
    assert ns["PLUGIN_RELEASE"] == "1.0"
    assert "FH_REPORT_RELEASE" not in _source("version.py")


def test_report_module_keeps_the_inherited_commands_and_drops_upgrade():
    for name in COMMANDS:
        assert callable(getattr(commands.Foothold, name)), name
    assert not hasattr(commands.Foothold, "upgrade")
    assert not hasattr(commands, "Fh_Report")
    for gone in ("FH_REPORT_RELEASE", "_NEW_RELEASE", "_UpgradeView", "_DevWarningView",
                 "_RestartView", "UpgradeError", "_release_version", "_pick_release",
                 "_read_release_zip", "_install_release_files", "UPGRADE_REPO"):
        assert not hasattr(commands, gone), gone


def test_report_source_has_no_self_update_or_old_module_path():
    text = _source("report.py")
    for bad in ("FH_REPORT_RELEASE", "show_new_release", 'name="upgrade"', "/foothold upgrade",
                "UPGRADE_", "_upgrade_", "UpgradeError", "_UpgradeView", "_DevWarningView",
                "_RestartView", "_finish_restart_notice", "_restart_notice", "plugins/fh_report",
                "migrate_config", "install.cmd"):
        assert bad not in text, bad
    declared = set(re.findall(r'@foothold\.command\(name="([a-z_]+)"', text))
    assert declared == set(COMMANDS)
    assert 'name="foothold"' in text
    assert 'name="fh_report"' not in text


def test_report_commands_are_registered_under_the_foothold_group():
    assert commands.Foothold.foothold.name == "foothold"
    assert not hasattr(commands.Foothold, "fh_report")


def test_commands_module_is_a_thin_setup_around_the_report_plugin():
    text = _source("commands.py")
    assert "from .report import Foothold" in text
    assert "from .listener import FootholdEventListener" in text
    assert "Foothold(bot, FootholdEventListener)" in text
    assert "registers no slash commands" not in text
    listener = _source("listener.py")
    assert "from .report import Foothold" in listener
