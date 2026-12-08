"""The global legacy off-switch: ``legacy.enabled``, and its independence from ``versioned.enabled``.

Pinned here:

* the switch off registers NO legacy route at all, while every ``/api/v1`` row the discovery
  declares is still mounted — the point of two switches is that one never moves the other;
* the key absent (and the key present as ``true``) leaves the legacy surface exactly as it was, so
  the guard cannot have been written as ``not config.get('legacy')``;
* ``endpoints.<path>.enabled: false`` still answers "Not found" with the legacy surface ON, which is
  the behaviour the switch sits above and must not replace;
* both switches off leave no route under ``/api`` at all;
* the off-switch logs ONCE for the whole surface, not once per route.
"""
from __future__ import annotations

import logging
from typing import Any, cast

import pytest
from fastapi import FastAPI

from conftest import asgi_client, permissions
import plugins.restapi.api_v1 as api_v1
from core import DEFAULT_TAG
from test_restapi_api_v1 import OPEN_LOCAL, ServerDouble, mounted, rows as _v1_rows

#: legacy paths that must be registered with the surface on and absent with it off
LEGACY_PROBES = ("/servers", "/instance/missions", "/airbases", "/airbase", "/mission/upload")


@pytest.fixture
def rows():
    """The mission plugin's rows, through the discovery fixture of the v1 suite."""
    yield from _v1_rows.__wrapped__()


def app_paths(app: FastAPI) -> list[str]:
    """Every path the app answers, through the include wrappers."""
    return [route.path for route in permissions._walk_routes(app)]


#: the framework's own documentation routes, which are on every FastAPI app and belong to neither
#: surface — what the switches govern is the routes the plugin registers
FRAMEWORK_PATHS = {"/docs", "/docs/oauth2-redirect", "/redoc", "/openapi.json"}


def legacy_paths(app: FastAPI) -> set[str]:
    """Every registered path outside ``/api/v1`` — the legacy surface's own addresses."""
    return {path for path in app_paths(app)
            if not path.startswith(api_v1.PREFIX) and path not in FRAMEWORK_PATHS}


def api_paths(app: FastAPI) -> set[str]:
    """Every path under ``/api``, which is what both switches together must remove."""
    return {path for path in app_paths(app) if path.startswith("/api")}


def mount(config: dict) -> tuple[FastAPI, Any]:
    return mounted(config=config, servers=[ServerDouble("SRS-1")])


# --------------------------------------------------- 1. the switch off: no legacy route, v1 intact

def test_the_switch_off_registers_no_legacy_route_and_keeps_every_v1_row(rows, caplog):
    """One switch, one surface: the legacy routes vanish, the v1 rows do not."""
    _, baseline_api = mount(dict(OPEN_LOCAL))
    baseline = legacy_paths(baseline_api.app)
    assert set(LEGACY_PROBES) <= baseline, "the reference mount must carry the legacy surface"

    config = dict(OPEN_LOCAL, legacy={"enabled": False})
    with caplog.at_level(logging.INFO):
        app, api = mount(config)

    assert legacy_paths(app) == set(), "the switch left a legacy route registered"
    assert {path for path in app_paths(app) if path.startswith(api_v1.PREFIX)}, \
        "the legacy switch also removed the v1 surface"
    assert api._included_v1, "the v1 mount must still be recorded for the next reload to remove"

    off_logs = [record for record in caplog.records if "legacy.enabled" in record.getMessage()]
    assert len(off_logs) == 1, [record.getMessage() for record in off_logs]
    assert off_logs[0].levelno == logging.INFO


def test_the_switch_off_is_read_from_the_same_block_the_defaults_use():
    """The Default block is the only place read: a per-route key cannot undo the switch."""
    config = dict(OPEN_LOCAL, legacy={"enabled": False},
                  endpoints={"servers": {"enabled": True}})
    app, _ = mount(config)

    assert "/servers" not in app_paths(app)


# ------------------------------------------- 2. the key absent: nothing changes on the legacy side

@pytest.mark.parametrize("config_name,config", [
    ("absent", dict(OPEN_LOCAL)),
    ("explicit_true", dict(OPEN_LOCAL, legacy={"enabled": True})),
    ("empty_block", dict(OPEN_LOCAL, legacy={})),
])
def test_an_absent_or_true_key_registers_the_legacy_routes_as_before(rows, config_name, config):
    """``not config.get('legacy')`` would pass the switch-off test and fail this one."""
    app, _ = mount(config)

    paths = set(app_paths(app))
    for probe in LEGACY_PROBES:
        assert probe in paths, f"{config_name}: {probe} is not registered"


def test_the_default_surface_is_the_one_shipped_and_the_v1_rows_compare_by_path(rows):
    """The legacy surface's size on a default mount, recorded so a silent shrink is visible.

    49 distinct paths: a set, so a path served by two methods counts once.
    """
    app, _ = mount(dict(OPEN_LOCAL))

    assert len(legacy_paths(app)) == 49, sorted(legacy_paths(app))
    assert api_paths(app) == {f"{api_v1.PREFIX}{row.path}" for row in rows}


# ------------------------------- 3. the per-endpoint switch still works with the surface on

@pytest.mark.asyncio
async def test_a_per_endpoint_disable_still_answers_not_found_with_the_surface_on(rows):
    config = dict(OPEN_LOCAL, endpoints={"instance/missions": {"enabled": False}})
    app, _ = mount(config)

    assert "/instance/missions" not in app_paths(app)
    assert "/servers" in app_paths(app), "one key disabled more than its own route"
    async with asgi_client(app) as client:
        response = await client.get("/instance/missions", params={"server_name": "SRS-1"})

    assert response.status_code == 404
    assert response.json()["detail"] == "Not Found", "the route was never registered"


# --------------------------------------- 4. both switches off: no route under /api at all

def test_both_switches_off_leave_no_route_under_api(rows):
    config = dict(OPEN_LOCAL, legacy={"enabled": False}, versioned={"enabled": False})
    app, api = mount(config)

    assert api_paths(app) == set(), sorted(api_paths(app))
    assert api._included_v1 == []


# ------------------------------------- 5. the switch is read per registration, not per process

def test_a_second_registration_rereads_the_switch_in_both_directions(rows, caplog):
    """A reload reads the key again: off removes the surface, on brings all of it back."""
    config = dict(OPEN_LOCAL)
    app, api = mount(config)
    assert len(legacy_paths(app)) == 49

    api.locals[DEFAULT_TAG]["legacy"] = {"enabled": False}
    with caplog.at_level(logging.INFO):
        api.register_routes()
        assert legacy_paths(app) == set()
        api.register_routes()
        assert legacy_paths(app) == set()
    off_logs = [record for record in caplog.records if "legacy.enabled" in record.getMessage()]
    assert len(off_logs) == 2, "one line per off registration, not one per process or per route"

    api.locals[DEFAULT_TAG]["legacy"] = {"enabled": True}
    api.register_routes()
    assert len(legacy_paths(app)) == 49


@pytest.mark.asyncio
async def test_the_legacy_path_answers_404_when_the_surface_is_off(rows):
    """What is NOT solved: a client on a legacy path gets a plain 404, as today."""
    app, _ = mount(dict(OPEN_LOCAL, legacy={"enabled": False}))

    async with asgi_client(app) as client:
        response = await client.get("/servers")

    assert response.status_code == 404
    assert response.json()["detail"] == "Not Found"
