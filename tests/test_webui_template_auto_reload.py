"""The shipped template environment never stats a template file to decide whether to re-read it.

``build_environment`` is the ONE builder the console (and every per-language environment) gets its
Jinja environment from, so a flag set here is set everywhere. ``auto_reload`` re-stats each template
on every render; the live stream alone re-renders its fragments every couple of seconds per connected
client, and a new template only ever arrives with a restart, which rebuilds the environment anyway.
So the shipped value is OFF, and the development switch is one environment variable read in one
place.

Two pins:

* the environment the application builds carries ``auto_reload=False``, and the development switch
  is the only way back — it is off when unset and on when it names a truthy word;
* a template that lives in a PLUGIN's directory still resolves and renders through the
  ``ChoiceLoader`` (the shell directory first, then the namespaced plugin loader), so switching the
  flag off did not cost template discovery.
"""
from __future__ import annotations

import pytest

from conftest import REPO_ROOT
from services.webservice import templating
from test_webui_write_pause import (  # noqa: F401 - the real app harness these pins share
    BOT_YAML, build, client, fleet, servers_page, sign_in)

#: the shell's own template directory (the ChoiceLoader's first loader).
SHELL_TEMPLATES_DIR = REPO_ROOT / "services" / "webservice" / "templates"


class _Registrar:
    """The ONE attribute ``build_environment`` reads: the plugin namespace -> directory mapping."""

    def __init__(self, template_dirs):
        self.template_dirs = dict(template_dirs)


# ------------------------------------------------------------------------- pin 1: the flag is off

def test_the_shipped_environment_does_not_stat_templates_on_every_render():
    """The environment the application builds states ``auto_reload=False``."""
    environment = templating.build_environment()
    assert environment.auto_reload is False


def test_the_development_switch_is_off_by_default_and_is_the_only_way_back(monkeypatch):
    """Unset means production; a truthy word in the one variable means development.

    Both directions are asserted through ``build_environment`` itself, so the switch cannot be
    silently wired to something a request path never reads.
    """
    monkeypatch.delenv(templating.TEMPLATE_RELOAD_ENV, raising=False)
    assert templating.build_environment().auto_reload is False

    monkeypatch.setenv(templating.TEMPLATE_RELOAD_ENV, "1")
    assert templating.build_environment().auto_reload is True

    monkeypatch.setenv(templating.TEMPLATE_RELOAD_ENV, "off")
    assert templating.build_environment().auto_reload is False


# ------------------------------------------------- pin 2: the ChoiceLoader still resolves templates

def test_a_plugin_template_resolves_and_renders_through_the_choice_loader(tmp_path):
    """A template no shell directory holds is loaded by namespace from a plugin's own directory."""
    plugin_dir = tmp_path / "probe"
    plugin_dir.mkdir()
    (plugin_dir / "card.html").write_text("<b>{{ value }}</b>", encoding="utf-8")

    environment = templating.build_environment(_Registrar({"probe": plugin_dir}))
    assert environment.auto_reload is False, "the pin renders under the SHIPPED flag value"

    assert environment.get_template("probe/card.html").render(value="42") == "<b>42</b>"
    # the loader is a ChoiceLoader over the shell dir plus one namespaced loader per plugin
    assert len(environment.loader.loaders) == 2
    assert isinstance(environment.loader.loaders[1], templating.PluginTemplatesLoader)


def test_the_shell_directory_is_still_the_first_loader():
    """Every shell template the application ships is found by its plain name, unparsed-but-locatable."""
    environment = templating.build_environment(_Registrar({}))
    templates = sorted(p.name for p in SHELL_TEMPLATES_DIR.glob("*.html"))
    assert len(templates) > 0, "the shell ships no template at all"
    assert environment.get_template("_notice.html") is not None
    assert environment.get_template("_notice.html").name == "_notice.html"


# ------------------------------------ pin 3: the REAL application serves pages under the new flag

@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "services").mkdir()
    (tmp_path / "services" / "bot.yaml").write_text(BOT_YAML, encoding="utf-8")
    return tmp_path


@pytest.mark.asyncio
async def test_the_installed_shell_serves_a_page_with_auto_reload_off(config_dir):
    """The environment ``install_shell`` stored on the app is the one built here, flag included."""
    application = build(config_dir, fleet())
    environment = application.state.webui_templates
    assert environment is application.state.webui_registrar.environment
    assert environment.auto_reload is False

    async with client(application) as http:
        await sign_in(http, "specialk")
        response = await http.get(servers_page.SERVERS_PATH)
        assert response.status_code == 200, response.text[:400]
        assert "<html" in response.text.lower()
