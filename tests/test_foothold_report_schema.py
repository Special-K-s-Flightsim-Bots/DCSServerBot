"""The Foothold report plugin configuration schema and sample.

``plugins/foothold/schemas/foothold_schema.yaml`` is the settings form the console builds;
``samples/plugins/foothold.yaml`` is the documented sample. Pinned here: every option the
report reads exists in the schema, the schema accepts the sample and the node/instance forms
it documents, and the removed self-update option stays gone.
"""
import os
import re
import subprocess
import sys

import pytest
import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCHEMA = os.path.join(ROOT, "plugins", "foothold", "schemas", "foothold_schema.yaml")
SAMPLE = os.path.join(ROOT, "samples", "plugins", "foothold.yaml")
REPORT = os.path.join(ROOT, "plugins", "foothold", "report.py")


def _element_keys() -> set:
    with open(SCHEMA, encoding="utf-8", newline="") as f:
        doc = yaml.safe_load(f)
    return set(doc["schema;element_schema"]["mapping"])


def test_every_option_the_plugin_reads_is_in_the_schema():
    with open(REPORT, encoding="utf-8", newline="") as f:
        code = f.read()
    used = set(re.findall(r'cfg\.get\(\s*"(\w+)"', code)) | {f"points_detail_{r}" for r in "DSR"}
    keys = _element_keys() - {"disable_updates"}          # the old name, kept as deprecated
    assert used <= keys, sorted(used - keys)
    # Read through helpers rather than `cfg.get("...")`, but still part of the config surface.
    for key in ("max_pilots", "max_pilots_R", "max_pilots_S", "max_pilots_D", "update_interval",
                "session_history_count", "session_history_latest_top", "session_history_top",
                "session_history_min_points"):
        assert key in keys, key


def test_the_removed_self_update_option_is_not_in_the_schema_or_sample():
    assert "show_new_release" not in _element_keys()
    with open(SCHEMA, encoding="utf-8", newline="") as f:
        assert "show_new_release" not in f.read()
    with open(SAMPLE, encoding="utf-8", newline="") as f:
        text = f.read()
    assert "show_new_release" not in text
    assert text.splitlines()[0] == "# config/plugins/foothold.yaml"


def test_report_layout_pattern_takes_letters_and_comma_separated_groups():
    with open(SCHEMA, encoding="utf-8", newline="") as f:
        pat = yaml.safe_load(f)["schema;element_schema"]["mapping"]["report_layout"]["pattern"]
    for ok in ("R", "DPSR", "DPSRH", "RD", "DP, SR", "dp,sr", "DP,SR,R", "H"):
        assert re.match(pat, ok), ok
    for bad in ("", "XYZ", "DPSRHD", "DP,", ",R", "D P"):
        assert not re.match(pat, bad), bad


DCSSB = os.environ.get("DCSSB_DIR", ROOT)
CHECK = r'''
import sys, types, os
tmp, dcssb, schema, *files = sys.argv[1:]
os.makedirs(tmp + "/core", exist_ok=True); os.makedirs(tmp + "/conf", exist_ok=True)
open(tmp + "/core/__init__.py", "w").close()
open(tmp + "/core/const.py", "w").write("DEFAULT_TAG = 'DEFAULT'")
open(tmp + "/core/commandline.py", "w").write("import types\nCOMMAND_LINE_ARGS = types.SimpleNamespace(config=%r, node='Master')" % (tmp + "/conf"))
open(tmp + "/conf/nodes.yaml", "w").write("Master:\n  instances:\n    DCS_Server: {}\n    DCS_Server_2: {}\nAgent:\n  instances:\n    DCS_Remote: {}\n")
open(tmp + "/conf/servers.yaml", "w").write("Srv1: {}\n")
sys.path.insert(0, tmp); os.chdir(dcssb)
from pykwalify.core import Core
from pykwalify.errors import PyKwalifyException
for f in files:
    c = Core(source_file=f, schema_files=[schema, dcssb + "/schemas/commands_schema.yaml"], file_encoding="utf-8",
             extensions=[dcssb + "/core/utils/validators.py"])
    try:
        c.validate(raise_exception=True); print(os.path.basename(f), "OK")
    except PyKwalifyException:
        print(os.path.basename(f), "INVALID")
'''


def _validate(tmp_path, **docs) -> dict:
    files = []
    for name, text in docs.items():
        p = tmp_path / f"{name}.yaml"
        p.write_text(text, encoding="utf-8", newline="")
        files.append(str(p))
    out = subprocess.run([sys.executable, "-c", CHECK, str(tmp_path / "h"), DCSSB, SCHEMA, *files],
                         capture_output=True, text=True, encoding="utf-8", timeout=120)
    return dict(line.split()[:2] for line in out.stdout.splitlines() if line.endswith(("OK", "INVALID")))


@pytest.mark.skipif(not os.path.isdir(DCSSB) or subprocess.run([sys.executable, "-c", "import pykwalify, ruamel.yaml"],
                                                                capture_output=True).returncode != 0,
                    reason="needs pykwalify and a DCSServerBot checkout (DCSSB_DIR)")
def test_the_schema_accepts_our_config_forms_and_refuses_mistakes(tmp_path):
    example = open(SAMPLE, encoding="utf-8", newline="").read()
    by_node = ("DEFAULT:\n  report_layout: \"DP, SR\"\n  update_interval: 120\n"
               "  admin: Admin\nMaster:\n  DCS_Server:\n"
               "    channel_id: 123456789012345678\n    campaign_name: A\n"
               "    daily_reset_schedule: {sat: \"7:00\", sun: 7:30}\n"
               "    commands_channel_id: [111, 222]\n    admin: [Admin, Bob]\n"
               "Agent:\n  DCS_Remote:\n"
               "    channel_id: [123456789012345679]\n    commands_channel_id: \"111,222\"\n"
               "    campaign_name: B\n    admin: Admin\n")
    got = _validate(tmp_path, example=example, by_node=by_node,
                    bad_layout="DEFAULT:\n  report_layout: XYZ\n",
                    bad_number="DEFAULT:\n  update_interval: fast\n",
                    unknown="DEFAULT:\n  bogus: 1\n")
    assert got == {"example.yaml": "OK", "by_node.yaml": "OK", "bad_layout.yaml": "INVALID",
                   "bad_number.yaml": "INVALID", "unknown.yaml": "INVALID"}
