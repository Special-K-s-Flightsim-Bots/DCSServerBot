"""The optional sections (`name:`) and index (`class: 'index'`) of a scoped config page."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from conftest import asgi_client
from services.webservice import configgen, scopes
from services.webservice.pages import settings as settings_page
from test_webui_dashboard import _login
from test_webui_settings_scope import _app, node_data, scope_dir  # noqa: F401  (fixtures)

_REPO = Path(__file__).resolve().parents[1]
FOOTHOLD = _REPO / "plugins/foothold/schemas/foothold_schema.yaml"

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
