"""Plugin config pages for a shipped schema whose YAML does not exist yet — created on first save.

Pins the acceptance end-to-end through the real application:

* a plugin with ``plugins/<name>/schemas/<name>_schema.yaml`` and NO ``config/plugins/<name>.yaml``
  gets its cogwheel on the Settings landing and a working generated page (GET 200, schema fields
  EMPTY, DEFAULT tab, editable, no file written);
* the FIRST save creates ``config/plugins/<name>.yaml`` with the posted values, validates against
  the plugin's schema, leaves the usual banner and the Apply-now offer;
* a plugin with no schema keeps no cogwheel and answers 404; an unknown name and a traversal name
  answer 404.
"""
from __future__ import annotations

import re
import types
from pathlib import Path

import pytest
from fastapi import HTTPException

from conftest import asgi_client
from services.webservice.pages import settings as settings_page
from test_webui_dashboard import BOT_YAML, _build, _hash, _login

REPO_ROOT = Path(__file__).resolve().parents[1]

MAIN_YAML = """\
guild_id: 112233445566
guild_name: My Server
language: en
plugins:
  - mission
opt_plugins:
  - foothold
  - logbook
  - backup
"""

NODES_YAML = """\
dcs-a-01:
  listen_address: 127.0.0.1
  listen_port: 10042
  instances:
    Syria:
      home: /home/a-syria
"""

SERVERS_YAML = """\
SRS-1:
  node: dcs-a-01
"""


@pytest.fixture
def config_dir(tmp_path):
    """A config dir with main/nodes/servers/bot configs and NO config/plugins directory yet."""
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    (tmp_path / "main.yaml").write_text(MAIN_YAML, encoding="utf-8")
    (tmp_path / "nodes.yaml").write_text(NODES_YAML, encoding="utf-8")
    (tmp_path / "servers.yaml").write_text(SERVERS_YAML, encoding="utf-8")
    assert not (tmp_path / "plugins").exists()
    return tmp_path


@pytest.fixture
def node_data(config_dir, monkeypatch):
    """Make the bot's validator read THIS config dir's nodes.yaml/servers.yaml."""
    import core.commandline as commandline
    from core.utils import validators

    saved_argv = getattr(commandline, "COMMAND_LINE_ARGS", None)
    saved_instance = validators.NodeData._instance
    argv = types.SimpleNamespace(node="master", config=str(config_dir))
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS", argv, raising=False)
    monkeypatch.setattr(validators, "COMMAND_LINE_ARGS", argv, raising=False)
    validators.NodeData._instance = None
    yield
    validators.NodeData._instance = saved_instance
    monkeypatch.setattr(commandline, "COMMAND_LINE_ARGS", saved_argv, raising=False)


def _app(config_dir):
    return _build(config_dir, users=[{"username": "staff", "password_hash": _hash(),
                                     "roles": ["Admin"]}])[0]


def _plugin_url(name: str) -> str:
    return settings_page.SETTINGS_FILE_PATH.format(kind=settings_page.KIND_PLUGIN, name=name)


def _save_url(name: str) -> str:
    return settings_page.SETTINGS_FILE_SAVE_PATH.format(kind=settings_page.KIND_PLUGIN, name=name)


def _csrf_and_revision(page: str) -> tuple[str, str]:
    csrf = re.search(r'name="_csrf_token" value="([^"]*)"', page).group(1)
    revision = re.search(r'name="_revision" value="([^"]*)"', page).group(1)
    return csrf, revision


# --------------------------------------------------- 1. the landing tile carries its cogwheel


@pytest.mark.asyncio
async def test_the_landing_draws_the_cog_for_a_schema_plugin_with_no_yaml(config_dir):
    """The owner's case: foothold is in opt_plugins, ships a schema, has no config/plugins file."""
    app = _app(config_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        response = await client.get(settings_page.SETTINGS_PATH)
    assert response.status_code == 200, response.text[:400]
    tiles = re.findall(r'<article class="st-tile plugin[^"]*"[^>]*>.*?</article>',
                       response.text, re.S)
    foothold = next((tile for tile in tiles if '<h3 class="st-name">foothold</h3>' in tile), None)
    assert foothold is not None
    assert 'class="st-cog"' in foothold and '/settings/plugin/foothold' in foothold
    backup = next((tile for tile in tiles if '<h3 class="st-name">backup</h3>' in tile), None)
    assert backup is not None
    assert 'class="st-cog"' not in backup, "a schema-less plugin was given a cogwheel"


# ----------------------------------------- 2. GET renders the empty schema page and writes nothing


@pytest.mark.asyncio
async def test_get_renders_empty_editable_schema_fields_and_never_writes(config_dir):
    app = _app(config_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        response = await client.get(_plugin_url("foothold"))
    assert response.status_code == 200, response.text[:400]
    page = response.text
    assert "foothold.yaml" in page
    assert 'class="st-tabs"' in page
    assert 'class="t on def"' in page, "the DEFAULT tab is not the active tab"
    # the schema's fields are rendered EMPTY and EDITABLE
    box = re.search(r'<input\b[^>]*name="f\.DEFAULT\.channel_id"[^>]*>', page)
    assert box is not None, "a foothold schema field is missing from the generated page"
    assert 'value=""' in box.group(0) or "value=" not in box.group(0)
    assert "readonly" not in box.group(0) and "disabled" not in box.group(0)
    # normal chrome: the Save control is offered and there is no parse-error banner
    assert 'class="st-btn pri"' in page
    assert "could not be read" not in page
    assert settings_page.NO_SCHEMA_BANNER not in page
    # GET must not create the file or its directory
    assert not (config_dir / "plugins" / "foothold.yaml").exists()
    assert not (config_dir / "plugins").exists()


# ---------------------------------------------------- 3. save / validate / hints URLs work


@pytest.mark.asyncio
async def test_the_validate_and_hints_urls_work_for_the_missing_file(config_dir, node_data):
    app = _app(config_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        page = (await client.get(_plugin_url("logbook"))).text
        csrf, _revision = _csrf_and_revision(page)
        hints = await client.get(
            settings_page.SETTINGS_HINTS_FILE_PATH.format(
                kind=settings_page.KIND_PLUGIN, name="logbook"))
        validate_url = settings_page.SETTINGS_VALIDATE_FILE_PATH.format(
            kind=settings_page.KIND_PLUGIN, name="logbook")
        ok = await client.post(validate_url, data={
            "_csrf_token": csrf, "_yaml": "DEFAULT:\n  enabled: true\n"})
        bad = await client.post(validate_url, data={
            "_csrf_token": csrf, "_yaml": "DEFAULT:\n  enabled: [1, 2]\n"})
    assert hints.status_code == 200, hints.text[:300]
    assert "paths" in hints.json()
    assert ok.status_code == 200 and ok.json().get("ok") is True, ok.text[:300]
    assert bad.status_code == 200 and bad.json().get("ok") is False, bad.text[:300]


# ------------------------------------------- 4. the first save creates the file with the values


@pytest.mark.asyncio
async def test_the_first_save_creates_the_file_with_the_posted_values(config_dir, node_data):
    path = config_dir / "plugins" / "logbook.yaml"
    app = _app(config_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        page = (await client.get(_plugin_url("logbook"))).text
        assert not path.exists(), "GET created the config file"
        csrf, revision = _csrf_and_revision(page)
        assert revision == ""
        response = await client.post(_save_url("logbook"), data={
            "f.DEFAULT.enabled": "1",
            "f.DEFAULT.auto_qualifications": "1",
            "_csrf_token": csrf, "_revision": revision, "_expert": "0"})
        assert response.status_code == 303
        assert path.is_file(), "the first save did not create config/plugins/logbook.yaml"
        assert not (config_dir / "plugins" / "logbook.yaml.bak").exists()
        from core.utils.configwrite import load_config_file
        assert load_config_file(path) == {
            "DEFAULT": {"enabled": True, "auto_qualifications": True}}
        landed = await client.get(_plugin_url("logbook"))
        assert landed.status_code == 200
        banner = re.search(r'notice-msg">([^<]*)<', landed.text)
        assert banner and banner.group(1) == settings_page.SAVED_RESTART
        assert 'class="notice-apply"' in landed.text, "the Apply-now offer is missing after first save"
    # the created file is now part of the ordinary discovery listing
    assert any(entry.kind == settings_page.KIND_PLUGIN and entry.name == "logbook"
               for entry in settings_page.discover_files(config_dir))


# ------------------------------------------------------- 5. no schema / unknown / traversal 404


@pytest.mark.asyncio
async def test_a_schema_less_or_unknown_plugin_stays_a_404(config_dir):
    app = _app(config_dir)
    async with asgi_client(app) as client:
        await _login(client, "staff")
        assert (await client.get(_plugin_url("backup"))).status_code == 404
        assert (await client.get(_plugin_url("does_not_exist"))).status_code == 404
        assert (await client.get(_plugin_url("foo..bar"))).status_code == 404
        assert (await client.post(_save_url("backup"), data={"f.x": "1"})).status_code in (403, 404)


def test_a_traversal_name_is_refused_by_resolve_file(config_dir):
    request = types.SimpleNamespace(
        app=types.SimpleNamespace(state=types.SimpleNamespace(
            webui_config_dir=str(config_dir))))
    for name in ("../foothold", "..\\foothold", "a/b", ".."):
        with pytest.raises(HTTPException) as excinfo:
            settings_page.resolve_file(request, settings_page.KIND_PLUGIN, name)
        assert excinfo.value.status_code == 404
    resolved = settings_page.resolve_file(request, settings_page.KIND_PLUGIN, "foothold")
    assert resolved.name == "foothold"
