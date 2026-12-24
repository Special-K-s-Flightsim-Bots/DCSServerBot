"""The customer-facing embed widget: the shipped ``static/embed.js``, pinned by its own harness.

WHAT THIS SUITE PINS
--------------------
* the file is SHIPPED and served: ``/static/embed.js`` answers the repo's bytes through the real
  application's public asset frontend;
* the widget, driven by ``tests/embed_harness.js`` against a DOM stub (the same pattern as
  ``site_search_harness.js`` — the REAL file, no copy):
  - one host becomes ONE iframe whose ``src`` is the host URL plus ``?embed=1``, theme appended only
    when the attribute names one, an existing query string preserved in place;
  - ``title`` from ``data-title`` else the URL host, ``loading="lazy"``, the block style, the
    ``data-height`` (default 420) and the ``data-dcssb-frame`` marker;
  - a SECOND evaluation builds no second iframe and binds no second listener;
  - a ``dcssb-embed-height`` message resizes only the frame that SENT it, and only when the origin
    is that frame's own origin; a wrong source, a spoofed origin, a wrong type and a non-numeric
    height change nothing; the value is clamped to 120..4000;
  - a window resize posts one ``dcssb-embed-resize`` per frame, at that frame's own origin, after
    the throttle;
  - a document with no ``[data-dcssb]`` host builds nothing and binds nothing (the zero-cost case on
    our own site, where the script is not loaded at all), and a script that runs while the document
    is loading waits for ``DOMContentLoaded``.

NOT PINNED HERE: a real third-party page in a real browser. The harness is a DOM stub; whether the
browser lays the iframe out and re-reports its height on a width change is the owner's manual check.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
from pathlib import Path

import pytest

from conftest import asgi_client, run_node_harness
from test_webui_site_overview import (  # noqa: F401 - fixtures imported on purpose
    SERVERS_YAML, build, bus, config_dir, site_config,
)

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "services" / "webservice" / "static" / "embed.js"
HARNESS = Path(__file__).resolve().parent / "embed_harness.js"
TEMPLATES = REPO / "services" / "webservice" / "templates"

#: the snippet the design record shows a customer, and the src it must produce.
HOST_URL = "https://host/group1/leaderboard"
HOST_SRC = "https://host/group1/leaderboard?embed=1&theme=light"

requires_node = pytest.mark.skipif(shutil.which("node") is None,
                                   reason="node is not installed: the shipped script cannot be run")


def get(app, path: str, **kwargs):
    """One GET through the real application, in process."""

    async def run():
        async with asgi_client(app) as client:
            return await client.get(path, **kwargs)

    return asyncio.run(run())


# --------------------------------------------------------------------------- shipped and served


def test_the_widget_is_served_from_the_public_asset_path(config_dir, bus):
    """``/static/embed.js`` answers the repo's own bytes, so the customer's URL exists."""
    app, _ = build(config_dir, site_config())
    response = get(app, "/static/embed.js")
    assert response.status_code == 200, "the widget's URL is not served"
    body = response.text
    assert body == SCRIPT.read_bytes().decode("utf-8"), "the served file is not the shipped file"
    assert "javascript" in response.headers["content-type"]


def test_the_widget_is_a_single_iife_and_our_own_site_never_loads_it():
    """One IIFE, no export: nothing to collide with on a host's page, and no cost on ours."""
    text = SCRIPT.read_text(encoding="utf-8")
    assert len(re.findall(r"(?m)^\(function \(\) \{$", text)) == 1, \
        "the file is not exactly one IIFE"
    assert text.rstrip().endswith("})();"), "the IIFE is not closed"
    for name in ("base.html", "site_base.html"):
        markup = (TEMPLATES / name).read_text(encoding="utf-8")
        assert "embed.js" not in markup, f"{name} loads the third-party widget in our own pages"


# --------------------------------------------------------------------------- the shipped script


@pytest.fixture(scope="module")
def outcome() -> dict:
    """The harness's cases and the shipped script's own answers."""
    assert HARNESS.is_file(), "the harness that drives the shipped script is missing"
    assert SCRIPT.is_file(), "the shipped embed script is missing"
    done = run_node_harness(["node", str(HARNESS), str(SCRIPT)])
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@requires_node
def test_every_harness_case_passes(outcome):
    """The harness's own verdict, case by case."""
    assert outcome["cases"], "the harness ran no case"
    failed = [case for case in outcome["cases"] if not case["ok"]]
    assert not failed, "\n".join(f"{case['case']}: {'; '.join(case['failures'])}" for case in failed)


@requires_node
def test_the_snippet_builds_one_iframe_with_the_documented_src(outcome):
    """The design record's two lines become exactly one framed document."""
    built = outcome["states"]["built"]
    assert built["src"] == HOST_SRC, "the src the snippet builds is " + built["src"]
    assert built["title"] == "host", "the title did not default to the URL host"
    assert built["loading"] == "lazy"
    assert built["style"] == "width:100%;border:0;display:block"
    assert built["height"] == "420px", "the default height is not 420"
    assert built["marker"] is True, "the built iframe carries no data-dcssb-frame marker"
    assert built["attached"] is True, "the iframe is not inside the host element"


@requires_node
def test_a_second_run_builds_nothing_and_binds_once(outcome):
    """The tag served twice is still one widget and one listener."""
    twice = outcome["states"]["twice"]
    assert twice["frames"] == 1, "a second evaluation built another iframe"
    assert twice["children"] == 1, "the host holds more than one child"
    assert twice["message"] == 1, f"message bound {twice['message']} times"
    assert twice["resize"] == 1, f"resize bound {twice['resize']} times"


@requires_node
def test_an_absent_theme_omits_the_param_and_a_query_survives(outcome):
    """No theme attribute means no theme param; an existing query is kept, not replaced."""
    theme = outcome["states"]["theme"]
    assert theme["absent"] == "https://host/group1/leaderboard?embed=1", theme["absent"]
    assert theme["preserved"] == \
        "https://host/group1/leaderboard?page=2&sort=name&embed=1&theme=dark", theme["preserved"]


@requires_node
def test_only_the_sending_frame_is_resized(outcome):
    """The message's source picks the frame; a second widget on the page is untouched."""
    resized = outcome["states"]["right_source"]
    assert resized["first"] == "900px"
    assert resized["second"] == "420px", "a widget was resized by another frame's message"


@requires_node
def test_a_wrong_source_origin_or_type_changes_nothing(outcome):
    """Not our frame, not our origin, not our message, not a number: every one is ignored."""
    assert outcome["states"]["wrong"]["height"] == "420px"


@requires_node
def test_the_height_is_clamped_to_the_range(outcome):
    """A height below 120 and one above 4000 are held to the range."""
    assert outcome["states"]["clamp"] == {"low": "120px", "high": "4000px"}


@requires_node
def test_a_resize_asks_each_frame_once_at_its_own_origin(outcome):
    """Throttled: one request per frame per burst, and each goes to that frame's own origin."""
    resize = outcome["states"]["resize"]
    assert resize["posts"] == 4, "two bursts over two frames should post four times"
    assert resize["targets"] == ["https://host", "https://other.example", "https://host",
                                 "https://other.example"]
    assert set(resize["types"]) == {"dcssb-embed-resize"}


@requires_node
def test_a_document_with_no_hosts_cost_nothing(outcome):
    """Our own site does not load the file; if it did, an empty document would still do nothing."""
    empty = outcome["states"]["empty"]
    assert empty == {"frames": 0, "message": 0, "resize": 0}, empty


@requires_node
def test_the_widget_waits_for_dom_content_loaded_and_honours_its_attributes(outcome):
    """A deferred/async tag on a loading document builds after parsing; height and title are read."""
    deferred = outcome["states"]["deferred"]
    assert deferred == {"before": 0, "after": 1}, deferred
    attributes = outcome["states"]["attributes"]
    assert attributes["height"] == "640px"
    assert attributes["title"] == "Group One — Leaderboard"
