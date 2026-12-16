"""Console saves for an instance name containing a dot (encoded form field tokens).

An instance name may carry a ``.`` (the shipped sample instance name does). Form field names are
``f.`` + the field's dot-joined path, so a raw token splits into two on the save side. Pinned here
over the REAL app with an instance named ``DCS.dcs_serverrelease``:

* the rendered form field names carry the encoded token (``%2E``);
* an extension-page instance-tab save writes the value and leaves every other block byte-identical;
* a node-page instance-tab save writes a setting;
* a trashed field is removed with the acknowledgement the render minted;
* control: an ordinary instance name still saves identically on both pages;
* control: a posted field naming a foreign node/instance is still refused with the file byte-identical.
"""
from __future__ import annotations

import html
import re
from pathlib import Path

import pytest

from conftest import asgi_client
from services.webservice.pages import node_settings as node_settings_page
from test_webui_dashboard import _login
from test_webui_node_page import _app  # noqa: F401  (fixtures node_dir / node_data)
from test_webui_node_page import _extension_block, node_data, node_dir  # noqa: F401
from test_webui_settings_node_scope import _block, _csrf, _revision

BOT_YAML = """\
roles:
  Admin:
    - specialk
"""

DOTTED_NODES = """\
dcs-a-01:
  listen_address: 127.0.0.1
  listen_port: 10042
  instances:
    DCS.dcs_serverrelease:
      home: /home/a-dcs
      bot_port: 6666
      webgui_port: 8086
      dcs_port: 10306
      extensions:
        Trackfile:
          enabled: true
          target: /opt/track
        LogAnalyser:
          enabled: true
          restart_on_unlist: true
    Ordinary:
      home: /home/a-ordinary
      bot_port: 6667
      webgui_port: 8087
      dcs_port: 10307
      extensions:
        Trackfile:
          enabled: true
          target: /opt/track-ordinary
dcs-b-01:
  listen_address: 127.0.0.1
  listen_port: 10043
  instances:
    Nevada:
      home: /home/b-nevada
      bot_port: 6669
      webgui_port: 8089
      dcs_port: 10309
"""

SERVERS_YAML = """\
SRS-1:
  node: dcs-a-01
"""

DOTTED = "DCS.dcs_serverrelease"
DOTTED_TOKEN = "DCS%2Edcs_serverrelease"


@pytest.fixture
def dotted_dir(node_dir):
    (node_dir / "services").mkdir(exist_ok=True)
    (node_dir / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    (node_dir / "nodes.yaml").write_text(DOTTED_NODES, encoding="utf-8")
    (node_dir / "servers.yaml").write_text(SERVERS_YAML, encoding="utf-8")
    return node_dir


async def _get(client, path: str) -> str:
    response = await client.get(path)
    assert response.status_code == 200, (path, response.status_code, response.text[:300])
    return response.text


def _node_url(tab: int) -> str:
    return f"{node_settings_page.node_page_url('dcs-a-01')}?tab={tab}"


def _ext_url(name: str, tab: int) -> str:
    return f"{node_settings_page.node_extension_url('dcs-a-01', name)}?tab={tab}"


def _field_names(page: str) -> set[str]:
    body = re.sub(r"<template\b.*?</template>", "", page, flags=re.S)
    return set(re.findall(r'name="(f\.[^"]*)"', body))


def _rendered_name(page: str, suffix: str) -> str:
    matches = [name for name in _field_names(page) if name.endswith(suffix)]
    assert len(matches) == 1, (suffix, matches)
    return matches[0]


def _remove_ack(page: str) -> str:
    match = re.search(r'name="f\.__remove_ack" value="([^"]*)"', page)
    return html.unescape(match.group(1)) if match else ""


def _notice(page: str) -> str:
    found = re.search(r'notice-msg">([^<]*)<', page)
    assert found is not None, "no notice was rendered"
    return html.unescape(found.group(1))


async def _post(client, url: str, data: dict, *, scope: str | None = None,
                page_url: str | None = None):
    page = await _get(client, page_url or url)
    body = {"_csrf_token": _csrf(page), "_revision": _revision(page), **data}
    if scope is not None:
        body["_scope"] = scope
    return await client.post(url, data=body)


def _instance_block(text: str, node: str, instance: str) -> str:
    body = _block(text, node)
    found = re.search(rf"(?m)^[ ]{{4}}{re.escape(instance)}:\n(?:[ ]{{6,}}.*\n|\n)*", body)
    assert found is not None, f"no block for {node}.{instance}"
    return found.group(0)


# ============================================================ the rendered form field names

@pytest.mark.asyncio
async def test_the_rendered_form_uses_the_encoded_instance_token(dotted_dir, node_data):  # noqa: F811
    app = _app(dotted_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        node_page = await _get(client, _node_url(1))
        ext_page = await _get(client, _ext_url("Trackfile", 1))
    assert f'name="f.dcs-a-01.instances.{DOTTED_TOKEN}.bot_port"' in node_page
    assert f'name="f.dcs-a-01.instances.{DOTTED}.bot_port"' not in node_page
    assert (f'name="f.dcs-a-01.instances.{DOTTED_TOKEN}.extensions.Trackfile.target"'
            in ext_page)


# ============================================================ extension page instance-tab save

@pytest.mark.asyncio
async def test_extension_page_instance_tab_save_writes_the_value(dotted_dir, node_data):  # noqa: F811
    path: Path = dotted_dir / "nodes.yaml"
    before = path.read_text(encoding="utf-8")
    app = _app(dotted_dir)
    url = _ext_url("Trackfile", 1)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        page = await _get(client, url)
        target = _rendered_name(page, ".extensions.Trackfile.target")
        reply = await client.post(url, data={
            "_csrf_token": _csrf(page), "_revision": _revision(page),
            target: "/opt/track-new",
        })
    assert reply.status_code == 303, reply.text
    after = path.read_text(encoding="utf-8")
    assert "target: /opt/track-new" in _instance_block(after, "dcs-a-01", DOTTED)
    assert _instance_block(after, "dcs-a-01", "Ordinary") == \
        _instance_block(before, "dcs-a-01", "Ordinary")
    assert _block(after, "dcs-b-01") == _block(before, "dcs-b-01")


# ============================================================ node page instance-tab save

@pytest.mark.asyncio
async def test_node_page_instance_tab_save_writes_the_setting(dotted_dir, node_data):  # noqa: F811
    path: Path = dotted_dir / "nodes.yaml"
    before = path.read_text(encoding="utf-8")
    app = _app(dotted_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        page = await _get(client, _node_url(1))
        port = _rendered_name(page, ".bot_port")
        reply = await client.post(_node_url(1), data={
            "_csrf_token": _csrf(page), "_revision": _revision(page),
            "_scope": f"instance:{DOTTED}", port: "7000",
        })
    assert reply.status_code == 303, reply.text
    after = path.read_text(encoding="utf-8")
    assert "bot_port: 7000" in _instance_block(after, "dcs-a-01", DOTTED)
    assert _instance_block(after, "dcs-a-01", "Ordinary") == \
        _instance_block(before, "dcs-a-01", "Ordinary")
    assert _block(after, "dcs-b-01") == _block(before, "dcs-b-01")


# ============================================================ acknowledged trashed field

@pytest.mark.asyncio
async def test_a_trashed_field_is_removed_with_the_render_acknowledgement(dotted_dir,
                                                                           node_data):  # noqa: F811
    path: Path = dotted_dir / "nodes.yaml"
    app = _app(dotted_dir)
    url = _ext_url("LogAnalyser", 1)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        page = await _get(client, url)
        ack = _remove_ack(page)
        assert ack, "the render minted no removal acknowledgement for a removable field"
        reply = await client.post(url, data={
            "_csrf_token": _csrf(page), "_revision": _revision(page),
            "f.__remove": f"dcs-a-01.instances.{DOTTED_TOKEN}.extensions.LogAnalyser.enabled",
            "f.__remove_ack": ack,
        })
    assert reply.status_code == 303, reply.text
    after = path.read_text(encoding="utf-8")
    block = _instance_block(after, "dcs-a-01", DOTTED)
    found = re.search(r"(?m)^[ ]{8}LogAnalyser:\n(?:[ ]{10,}.*\n|\n)*", block)
    assert found is not None, block
    analysed = found.group(0)
    assert "enabled: true" not in analysed
    assert "restart_on_unlist: true" in analysed


# ============================================================ control: ordinary instance names

@pytest.mark.asyncio
async def test_an_ordinary_instance_name_still_saves_on_both_pages(dotted_dir, node_data):  # noqa: F811
    path: Path = dotted_dir / "nodes.yaml"
    app = _app(dotted_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        node_page = await _get(client, _node_url(2))
        port = _rendered_name(node_page, ".bot_port")
        first = await client.post(_node_url(2), data={
            "_csrf_token": _csrf(node_page), "_revision": _revision(node_page),
            "_scope": "instance:Ordinary", port: "7001",
        })
        assert first.status_code == 303, first.text
        ext_page = await _get(client, _ext_url("Trackfile", 2))
        target = _rendered_name(ext_page, ".extensions.Trackfile.target")
        second = await client.post(_ext_url("Trackfile", 2), data={
            "_csrf_token": _csrf(ext_page), "_revision": _revision(ext_page),
            target: "/opt/track-new",
        })
        assert second.status_code == 303, second.text
    after = path.read_text(encoding="utf-8")
    block = _instance_block(after, "dcs-a-01", "Ordinary")
    assert "bot_port: 7001" in block
    assert "target: /opt/track-new" in block


# ============================================================ control: plugin settings_scope

@pytest.mark.asyncio
async def test_a_plugin_scope_with_a_dotted_instance_saves(dotted_dir, node_data):  # noqa: F811
    (dotted_dir / "plugins").mkdir(exist_ok=True)
    plugin = dotted_dir / "plugins" / "mission.yaml"
    plugin.write_text(
        'DEFAULT:\n  messages:\n    ban_username: "banned"\n'
        'DCS.dcs_serverrelease:\n  messages:\n    ban_username: "dotted banned"\n',
        encoding="utf-8")
    app = _app(dotted_dir)
    url = "/settings/plugin/mission?tab=1"
    async with asgi_client(app) as client:
        await _login(client, "staff")
        page = await _get(client, url)
        name = _rendered_name(page, ".messages.ban_username")
        assert name == f"f.{DOTTED_TOKEN}.messages.ban_username"
        reply = await client.post("/actions/settings/config/plugin/mission", data={
            "_csrf_token": _csrf(page), "_revision": _revision(page),
            "_expert": "0", name: "changed",
        })
    assert reply.status_code == 303, reply.text
    text = plugin.read_text(encoding="utf-8")
    assert 'ban_username: "changed"' in text
    assert 'ban_username: "banned"' in text


# ============================================================ control: foreign scope refused

@pytest.mark.asyncio
async def test_a_foreign_node_field_is_still_refused_byte_identical(dotted_dir, node_data):  # noqa: F811
    path: Path = dotted_dir / "nodes.yaml"
    before = path.read_bytes()
    app = _app(dotted_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        reply = await _post(client, _node_url(1), {
            "f.dcs-b-01.listen_port": "9999",
        }, scope=f"instance:{DOTTED}")
        landed = await _get(client, _node_url(1))
    assert reply.status_code == 303
    assert path.read_bytes() == before
    assert _notice(landed) == node_settings_page.SAVE_REFUSED_FOREIGN_SCOPE


@pytest.mark.asyncio
async def test_a_foreign_instance_field_is_still_refused_byte_identical(dotted_dir,
                                                                        node_data):  # noqa: F811
    path: Path = dotted_dir / "nodes.yaml"
    before = path.read_bytes()
    app = _app(dotted_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        reply = await _post(client, _node_url(1), {
            "f.dcs-a-01.instances.Ordinary.bot_port": "9999",
        }, scope=f"instance:{DOTTED}")
        landed = await _get(client, _node_url(1))
    assert reply.status_code == 303
    assert path.read_bytes() == before
    assert _notice(landed) == node_settings_page.SAVE_REFUSED_FOREIGN_SCOPE


@pytest.mark.asyncio
async def test_a_foreign_instance_field_on_the_extension_page_is_refused_byte_identical(
        dotted_dir, node_data):  # noqa: F811
    path: Path = dotted_dir / "nodes.yaml"
    before = path.read_bytes()
    app = _app(dotted_dir)
    url = _ext_url("Trackfile", 1)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        reply = await _post(client, url, {
            "f.dcs-a-01.instances.Ghost.extensions.Trackfile.target": "/opt/evil",
        })
        landed = await _get(client, url)
    assert reply.status_code == 303
    assert path.read_bytes() == before
    assert _notice(landed) == node_settings_page.SAVE_REFUSED_FOREIGN_SCOPE
