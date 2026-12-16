"""The versioned surface's config: ``versioned.enabled`` and ``versioned.versions``.

``versioned`` names the SURFACE and ``versions`` says what is mounted, so a new version never needs
another top-level key. Pinned here:

* the block absent, the block empty, or ``enabled: true`` mounts every versioned route, and the
  legacy surface is untouched;
* ``versioned.enabled: false`` mounts nothing under the versioned prefix and is logged ONCE at INFO,
  naming the key — the legacy routes still mount (and ``legacy.enabled: false`` leaves the
  versioned surface mounted: independence both ways);
* ``versions: []`` mounts nothing and is logged at INFO as an empty list, never read back as the
  default;
* an unknown version in the list is ONE ERROR naming it and the known versions, costs only that
  version, and leaves the bot and the v1 paths standing;
* a leftover ``api_v1`` block mounts NOTHING and is ONE ERROR naming the rename — the old key most
  likely said ``enabled: false``;
* ``endpoints.v1/<path>.enabled: false`` still unregisters exactly that one row with the surface on;
* a module called DIRECTLY refuses a version ``versioned.versions`` does not list, so ``install()``
  stays honest for a caller that skips the registry's loop.
"""
from __future__ import annotations

import logging
import types
from typing import Any

import pytest

import plugins.restapi.api_v1 as api_v1
from services.webservice.api_auth import ApiAuthPolicy, ApiVerifier
from test_restapi_api_v1 import OPEN_LOCAL, ServerDouble, mounted, rows as _v1_rows
from test_restapi_legacy_switch import LEGACY_PROBES, api_paths, app_paths, legacy_paths


@pytest.fixture
def rows():
    """The mission plugin's rows, through the discovery fixture of the v1 suite."""
    yield from _v1_rows.__wrapped__()


def mount(config: dict) -> tuple[Any, Any]:
    return mounted(config=config, servers=[ServerDouble("SRS-1")])


def versioned_paths(app) -> set[str]:
    """Every mounted path under the versioned prefix."""
    return {path for path in app_paths(app) if path.startswith(api_v1.PREFIX)}


def row_paths(rows) -> set[str]:
    """The versioned paths *rows* declare — what a mount of these rows serves."""
    return {f"{api_v1.PREFIX}{row.path}" for row in rows}


# ------------------------------------------- 1. absent / true: the surface is on, both ways

@pytest.mark.parametrize("config_name,versioned", [
    ("absent", None),
    ("empty_block", {}),
    ("enabled_true", {"enabled": True}),
    ("versions_only", {"versions": ["v1"]}),
])
def test_the_versioned_surface_is_on_by_default(rows, config_name, versioned):
    config = dict(OPEN_LOCAL) if versioned is None else dict(OPEN_LOCAL, versioned=versioned)
    app, api = mount(config)

    assert versioned_paths(app) == row_paths(rows), config_name
    assert api._included_v1, f"{config_name}: the include must be recorded for a reload to remove"
    for probe in LEGACY_PROBES:
        assert probe in app_paths(app), f"{config_name}: the legacy surface shrank ({probe})"


# ---------------------------------------------- 2. the switch off: nothing versioned, legacy intact

def test_the_switch_off_mounts_no_versioned_route_and_logs_once(rows, caplog):
    with caplog.at_level(logging.INFO):
        app, api = mount(dict(OPEN_LOCAL, versioned={"enabled": False}))

    assert versioned_paths(app) == set(), sorted(versioned_paths(app))
    assert api._included_v1 == []
    assert set(LEGACY_PROBES) <= legacy_paths(app), "the versioned switch moved the legacy surface"

    off_logs = [record for record in caplog.records if "versioned.enabled" in record.getMessage()]
    assert len(off_logs) == 1, [record.getMessage() for record in off_logs]
    assert off_logs[0].levelno == logging.INFO


def test_the_legacy_switch_off_leaves_the_versioned_surface_mounted(rows):
    app, _ = mount(dict(OPEN_LOCAL, legacy={"enabled": False}))

    assert versioned_paths(app) == row_paths(rows)


# --------------------------------------------------------- 3. an empty list is empty, not [v1]

def test_an_empty_version_list_mounts_nothing_and_is_logged(rows, caplog):
    with caplog.at_level(logging.INFO):
        app, api = mount(dict(OPEN_LOCAL, versioned={"enabled": True, "versions": []}))

    assert versioned_paths(app) == set(), sorted(versioned_paths(app))
    assert api._included_v1 == []

    empty_logs = [record for record in caplog.records
                  if "versioned.versions" in record.getMessage()]
    assert len(empty_logs) == 1, [record.getMessage() for record in empty_logs]
    assert empty_logs[0].levelno == logging.INFO
    assert "empty" in empty_logs[0].getMessage()


# --------------------------------------- 4. an unknown version costs that version, not the bot

def test_an_unknown_version_is_one_error_and_the_known_one_still_mounts(rows, caplog):
    config = dict(OPEN_LOCAL, versioned={"enabled": True, "versions": ["v1", "v2"]})
    with caplog.at_level(logging.INFO):
        app, _ = mount(config)

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1, [record.getMessage() for record in errors]
    message = errors[0].getMessage()
    assert "'v2'" in message, message
    assert "v1" in message, message

    assert versioned_paths(app) == row_paths(rows), "the unknown version took the known one with it"


# -------------------------------------------- 5. a leftover api_v1 block mounts NOTHING

def test_a_leftover_api_v1_block_mounts_nothing_and_names_the_rename(rows, caplog):
    with caplog.at_level(logging.INFO):
        app, api = mount(dict(OPEN_LOCAL, api_v1={"enabled": False}))

    assert api_paths(app) == set(), sorted(api_paths(app))
    assert api._included_v1 == []
    assert set(LEGACY_PROBES) <= legacy_paths(app), "the legacy surface is not the old key's to move"

    errors = [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert len(errors) == 1, [record.getMessage() for record in errors]
    message = errors[0].getMessage()
    assert "api_v1" in message and "versioned" in message, message


# ------------------------------- 6. the per-row switch still works with the surface on

def test_a_per_row_disable_still_unregisters_that_one_row(rows):
    config = dict(OPEN_LOCAL, endpoints={"v1/servers": {"enabled": False}})
    app, _ = mount(config)

    paths = versioned_paths(app)
    assert f"{api_v1.PREFIX}/servers" not in paths
    assert f"{api_v1.PREFIX}/servers/{{server_name}}" in paths, "one key disabled more than its row"
    assert paths < row_paths(rows)


# -------------------------- 7. a module called directly refuses an unlisted version

@pytest.mark.parametrize("block", [
    {"versioned": {"enabled": False}},
    {"versioned": {"enabled": True, "versions": []}},
    {"versioned": {"enabled": True, "versions": ["v2"]}},
    {"api_v1": {"enabled": False}},
])
def test_install_called_directly_refuses_a_version_the_config_does_not_list(rows, caplog, block):
    from fastapi import FastAPI

    plugin = types.SimpleNamespace(get_config=lambda: block)
    verifier = ApiVerifier(ApiAuthPolicy.from_plugin_config({}), log=logging.getLogger(__name__))
    app = FastAPI()
    with caplog.at_level(logging.INFO):
        included = api_v1.install(app, plugin=plugin, verifier=verifier, rows=rows)

    assert included == [], block
    assert versioned_paths(app) == set() and legacy_paths(app) == set(), sorted(app_paths(app))
    assert any("versioned" in record.getMessage() for record in caplog.records), block
