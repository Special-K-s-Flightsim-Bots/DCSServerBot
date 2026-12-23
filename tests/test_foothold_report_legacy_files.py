"""The fhr_ prefix on files in saves_dir/.fhc, and living with the old names of the
two daily files: read the old file until the fhr_ one exists, delete the old one only
on a LATER read of a good fhr_ file, and only from the updater."""
import asyncio
import json
import os
import shutil

from foothold_report_helpers import FIXTURES, FileNode, commands, make_plugin
from test_foothold_report_update_server import _Bot, _Channel, _Server

OLD = {"date": "2026-09-01", "snapshot": {"x": 1}}
NEW = {"date": "2026-09-02", "snapshot": {"x": 2}}


def _fhc(tmp_path):
    d = tmp_path / "Saves" / ".fhc"
    d.mkdir(parents=True)
    return d


def _read(node, saves, name, cleanup=False):
    return asyncio.run(commands._read_fhr_json(node, saves, name, cleanup))


def test_fhr_prefix_names():
    assert commands._fhr_path("/s", "daily_snapshot.json") == os.path.join("/s", ".fhc", "fhr_daily_snapshot.json")
    plugin = make_plugin()
    assert plugin._get_daily_file("/s").endswith("fhr_daily_snapshot.json")
    assert plugin._get_history_file("/s").endswith("fhr_daily_history.json")


def test_shared_waypoint_file_keeps_its_fhc_name(tmp_path):
    fhc = _fhc(tmp_path)
    (fhc / "fhc_waypoints.lua").write_text('WaypointList = {\n  ["Alpha"] = "3",\n}\n', encoding="utf-8", newline="")
    assert asyncio.run(commands.load_waypoint_list(str(tmp_path / "Saves"), FileNode())) == {"Alpha": 3}


def test_old_file_is_read_until_the_new_one_exists(tmp_path):
    fhc, saves = _fhc(tmp_path), str(tmp_path / "Saves")
    (fhc / "daily_snapshot.json").write_text(json.dumps(OLD), encoding="utf-8", newline="")
    assert _read(FileNode(), saves, "daily_snapshot.json", cleanup=True) == OLD
    assert (fhc / "daily_snapshot.json").exists()           # reading the old file never deletes it


def test_new_file_wins_and_old_is_deleted_only_on_cleanup(tmp_path):
    fhc, saves = _fhc(tmp_path), str(tmp_path / "Saves")
    (fhc / "daily_snapshot.json").write_text(json.dumps(OLD), encoding="utf-8", newline="")
    (fhc / "fhr_daily_snapshot.json").write_text(json.dumps(NEW), encoding="utf-8", newline="")
    assert _read(FileNode(), saves, "daily_snapshot.json", cleanup=False) == NEW
    assert (fhc / "daily_snapshot.json").exists()           # e.g. /foothold player: read-only
    assert _read(FileNode(), saves, "daily_snapshot.json", cleanup=True) == NEW
    assert not (fhc / "daily_snapshot.json").exists()       # updater, new file read back OK


def test_bad_new_file_falls_back_and_keeps_the_old_one(tmp_path):
    fhc, saves = _fhc(tmp_path), str(tmp_path / "Saves")
    (fhc / "daily_snapshot.json").write_text(json.dumps(OLD), encoding="utf-8", newline="")
    for bad in ("{not json", "", "[]"):
        (fhc / "fhr_daily_snapshot.json").write_text(bad, encoding="utf-8", newline="")
        assert _read(FileNode(), saves, "daily_snapshot.json", cleanup=True) == OLD
        assert (fhc / "daily_snapshot.json").exists()


def test_nothing_anywhere_is_empty(tmp_path):
    assert _read(FileNode(), str(tmp_path / "Saves"), "daily_history.json", cleanup=True) == {}


class _RemoteNode:
    """A node whose files only exist on the other machine."""
    def __init__(self, files):
        self.files, self.reads = files, []

    async def read_file(self, path):
        path = path.replace("\\", "/")
        self.reads.append(path)
        if path not in self.files:
            raise FileNotFoundError(path)
        return self.files[path]


def test_remote_node_old_file_is_left_alone_and_nothing_is_created_here(tmp_path):
    saves = "/remote-agent/Saves"
    old, new = f"{saves}/.fhc/daily_snapshot.json", f"{saves}/.fhc/fhr_daily_snapshot.json"
    node = _RemoteNode({old: json.dumps(OLD).encode()})
    assert _read(node, saves, "daily_snapshot.json", cleanup=True) == OLD
    node.files[new] = json.dumps(NEW).encode()
    assert _read(node, saves, "daily_snapshot.json", cleanup=True) == NEW
    assert old in node.files and not os.path.exists("/remote-agent")


# ── end to end through the updater ────────────────────────────────────────────

def _cycle(plugin, saves, layout="D", force=None):
    asyncio.run(plugin._update_server(_Server(), {"saves_dir": saves, "channel_id": 5,
                                                  "campaign_name": "C", "report_layout": layout}, force=force))


def _updater_plugin(tmp_path):
    return make_plugin(bot=_Bot(_Channel({})), _message_ids_file=str(tmp_path / "ids.json"))


def _saves_with_legacy_snapshot(tmp_path):
    """A saves folder as an older version left it: daily state under the old name."""
    saves = tmp_path / "Saves"
    saves.mkdir()
    shutil.copy(os.path.join(FIXTURES, "ranks_new.lua"), saves / "Foothold_Ranks.lua")
    shutil.copy(os.path.join(FIXTURES, "foothold_new.lua"), saves / "foothold_x.lua")
    _cycle(_updater_plugin(tmp_path), str(saves))
    (saves / ".fhc" / "fhr_daily_snapshot.json").rename(saves / ".fhc" / "daily_snapshot.json")
    return saves


def test_updater_migrates_snapshot_and_deletes_old_on_a_later_cycle(tmp_path):
    saves = _saves_with_legacy_snapshot(tmp_path)
    fhc, plugin = saves / ".fhc", _updater_plugin(tmp_path)
    legacy = json.loads((fhc / "daily_snapshot.json").read_text(encoding="utf-8"))
    (saves / "foothold_x.lua").write_text(
        (saves / "foothold_x.lua").read_text(encoding="utf-8").replace('["Points"]=150', '["Points"]=250'), encoding="utf-8", newline="")

    _cycle(plugin, str(saves))                               # first cycle: old read, new written
    assert (fhc / "fhr_daily_snapshot.json").exists() and (fhc / "daily_snapshot.json").exists()
    migrated = json.loads((fhc / "fhr_daily_snapshot.json").read_text(encoding="utf-8"))
    assert migrated["date"] == legacy["date"]                # baseline carried over, not restarted
    assert migrated["players"] != legacy["players"]          # and today's progress was recorded

    _cycle(plugin, str(saves), force="later read")           # later cycle: new read back OK
    assert not (fhc / "daily_snapshot.json").exists()
    assert (fhc / "fhr_daily_snapshot.json").exists()


def test_player_command_never_deletes_the_old_file(tmp_path):
    saves = _saves_with_legacy_snapshot(tmp_path)
    fhc = saves / ".fhc"
    (fhc / "fhr_daily_snapshot.json").write_text((fhc / "daily_snapshot.json").read_text(encoding="utf-8"), encoding="utf-8", newline="")
    plugin = _updater_plugin(tmp_path)
    asyncio.run(plugin._load_daily_snapshot(str(saves), FileNode()))             # what /foothold player does
    assert (fhc / "daily_snapshot.json").exists()


from foothold_report_helpers import *  # noqa: F401,F403
from foothold_report_helpers import _fresh_run_state, saves_dir  # noqa: F401
