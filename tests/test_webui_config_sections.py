"""The optional sections (`name:`) and index (`class: 'index'`) of a scoped config page."""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest

from conftest import asgi_client, run_node_harness
from services.webservice import configgen, scopes
from services.webservice.pages import settings as settings_page
from test_webui_dashboard import _login
from test_webui_settings_scope import _app, node_data, scope_dir  # noqa: F401  (fixtures)

_REPO = Path(__file__).resolve().parents[1]
FOOTHOLD = _REPO / "plugins/foothold/schemas/foothold_schema.yaml"
SECTIONS_JS = _REPO / "services" / "webservice" / "static" / "settings-sections.js"
SECTIONS_HARNESS = Path(__file__).resolve().parent / "settings_sections_harness.js"
FOOTHOLD_YAML = "DEFAULT:\n  report_layout: DPS\n  max_pilots: 20\n"

_requires_node = pytest.mark.skipif(shutil.which("node") is None,
                                   reason="node is not installed: the shipped script cannot be run")

SCHEMA = """\
type: map
{index}mapping:
  a: {{type: str, name: 'One'}}
  b: {{type: int}}
  c: {{type: int, name: 'Two'}}
  d: {{type: str, name: 'One'}}
  e: {{type: int}}
"""


def _fields(tmp_path, index=""):
    path = tmp_path / "x_schema.yaml"
    path.write_text(SCHEMA.format(index=index), encoding="utf-8")
    return configgen.describe(configgen.load_schema(path, schema_files=[str(path)]))


def test_fields_and_their_add_choices_go_to_their_section(tmp_path):
    tree = _fields(tmp_path)
    vis = configgen.visibility(tree, tree, {"a": "x", "b": 1})
    sections = configgen.grouped(tree.children, vis["hidden"], vis["picks"][""])
    assert [(s["title"], [f.key for f in s["fields"]], [o["key"] for o in s["options"]]) for s in sections] == [
        ("", ["b"], []), ("One", ["a"], ["d"]), ("Two", [], ["c"]),
        ("", [], ["e"])]


def test_the_index_is_the_schema_authors_choice(tmp_path):
    assert not any(field.indexed for field in _fields(tmp_path).children)
    assert all(field.indexed for field in _fields(tmp_path, "class: 'index'\n").children)


def test_every_foothold_option_is_in_a_section():
    tree = configgen.describe(configgen.load_schema(FOOTHOLD))
    for scope in scopes.build_scopes(tree, {"Syria": {}}, ["dcs-a-01"]):
        plain = [f.key for f in scope["fields"] if not f.group and f.key not in ("commands", "chat_commands")]
        assert plain == []


@pytest.mark.asyncio
async def test_only_a_schema_that_asks_for_it_gets_sections(scope_dir, node_data):  # noqa: F811
    (scope_dir / "plugins" / "foothold.yaml").write_text(
        "DEFAULT:\n  report_layout: DPS\n  podium_days: 7\n", encoding="utf-8")
    async with asgi_client(_app(scope_dir)) as client:
        await _login(client, username="staff")
        page = (await client.get(settings_page.SETTINGS_FILE_PATH.format(kind="plugin", name="foothold"))).text
        other = (await client.get(settings_page.SETTINGS_FILE_PATH.format(kind="plugin", name="mission"))).text
    titles = re.findall(r'<span class="gt">([^<]+)</span>', page)
    assert titles[:3] == ["Server", "Refresh and reset", "Tables"] and "Podium" in titles
    index = re.search(r'<nav class="cfg-nav st-index".*?</nav>', page, re.S).group(0)
    assert re.findall(r">([^<>\n]+)</a>", index) == titles
    podium = page[page.index('<span class="gt">Podium'):page.index('<span class="gt">Session history')]
    assert 'name="f.DEFAULT.podium_days"' in podium and "podium_top" in podium
    assert "st-group" not in other and "st-index" not in other and "settings-sections.js" not in other


@pytest.mark.asyncio
async def test_a_section_badge_counts_its_set_fields_plus_its_add_choices(scope_dir, node_data):  # noqa: F811
    """The badge is the number of settings the section holds: set rows PLUS its `+ Add` entries.

    The expected number is computed from the SAME pipeline the page renders with
    (``describe`` -> ``build_scopes`` -> ``scope_view`` -> ``visibility`` -> ``grouped``), so the
    pin holds whatever the foothold schema declares.
    """
    from core.utils import configwrite

    (scope_dir / "plugins" / "foothold.yaml").write_text(FOOTHOLD_YAML, encoding="utf-8")
    async with asgi_client(_app(scope_dir)) as client:
        await _login(client, username="staff")
        page = (await client.get(settings_page.SETTINGS_FILE_PATH.format(
            kind="plugin", name="foothold"))).text

    document = configwrite.load_config_text(FOOTHOLD_YAML)
    tree = configgen.describe(configgen.load_schema(FOOTHOLD))
    active = scopes.build_scopes(tree, document, ["dcs-a-01"])[0]
    view = scopes.scope_view(active["fields"], document)
    vis = configgen.visibility(view.root, view.root, document)
    groups = configgen.grouped(active["fields"], vis["hidden"], vis["picks"].get("", []))
    expected = {group["title"]: len(group["fields"]) + len(group["options"])
                for group in groups if group["title"]}

    rendered = {match.group(1): int(match.group(2)) for match in re.finditer(
        r'<span class="gt">([^<]+)</span>.*?<span class="st-badge">(\d+)</span>', page, re.S)}
    pivots = next(group for group in groups if group["title"] == "Pilots")
    assert expected["Pilots"] == len(pivots["fields"]) + len(pivots["options"])
    assert pivots["fields"], "the foothold document sets no Pilots field: the sum is not exercised"
    assert expected["Pilots"] > len(pivots["options"]), "the Pilots badge adds nothing to the set row"
    assert rendered["Pilots"] == expected["Pilots"]
    assert rendered == {title: expected[title] for title in rendered}


@_requires_node
def test_the_shipped_section_script_opens_deep_links_and_keys_storage_by_section_id():
    """The REAL ``settings-sections.js`` driven over a minimal DOM stub by ``settings_sections_harness.js``."""
    done = run_node_harness(["node", str(SECTIONS_HARNESS), str(SECTIONS_JS)])
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout)

    click = result["indexClick"]
    assert click["first"]["open"] == [False, True, False]
    assert click["first"]["ariaCurrent"] == [None, "true", None]
    assert click["first"]["dataOpen"] == [False, True, False]
    assert click["second"]["open"] == [False, True, True]
    assert click["second"]["ariaCurrent"] == [None, None, "true"]

    stored = result["storageKey"]["stored"]
    assert stored == ["st-sec-1", "st-sec-3"]
    assert not any(value in result["storageKey"]["titles"] for value in stored)

    assert result["restored"]["open"] == [False, True, False]
    assert result["restored"]["dataOpen"] == [False, True, False]
    assert result["missingStored"]["open"] == [False, False, False]

    assert result["hashPreset"]["open"] == [False, True, False]
    assert result["hashChange"]["revealed"]["open"] == [False, False, True]
    assert result["hashChange"]["afterMissing"]["open"] == [False, False, True]

    assert result["invalid"]["open"] == [False, True, False]
    assert result["invalid"]["dataOpen"] == [False, True, False]

    close = result["closeClears"]
    assert close["clicked"]["ariaCurrent"] == ["true", None, None]
    assert close["closed"]["open"] == [False, False, False]
    assert close["closed"]["ariaCurrent"] == [None, None, None]
    assert close["closed"]["dataOpen"] == [False, False, False]
