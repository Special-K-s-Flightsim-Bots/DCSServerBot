"""The anti-cheat review page contributed by the anticheat plugin.

The page is driven through the real registrar, the real templates and the real capability gate, with
the plugin's six actions installed as doubles at the ``core.actions`` seam (no database). One section
per acceptance item: registration and capability map, the gate and the rail, the queue, the finding
detail with its evidence and screenshot viewer, the decision POST, the screenshot bytes route, the
incidents view, the sprite glyph and the colour-blind notation.
"""
from __future__ import annotations

import html
import re
from datetime import datetime

import pytest

from core import actions as actions_module
from core.action_results import NOT_FOUND, ActionResult
from conftest import contributors, stub_identity
from plugins.anticheat import webui as anticheat_page
from services.webservice import i18n, permissions

from test_webui_write_pause import (  # noqa: F401 - fixtures imported on purpose
    Cluster, build, clean_registry, client, config_dir, sign_in, token_of,
)

FALCON = "8e9d1c2a-4b77-4f0e-9a11-6d2c9f0b1a24"
HAWKEYE = "9c2a4e18-77d3-4c01-9be8-2f5d6a1c0b73"

FLAGS = [
    {
        "id": 1042, "ucid": FALCON, "player_name": "Falcon-7",
        "server_name": "5th Guards | Caucasus", "mission_name": "Foothold v3.2",
        "severity": "critical", "score": 3.0, "status": "open",
        "opened": datetime(2026, 12, 27, 19, 42),
        "detectors": ["displacement", "envelope", "fuel"], "screenshots": 3,
    },
    {
        "id": 1043, "ucid": FALCON, "player_name": "Falcon-7",
        "server_name": "91st | Syria", "mission_name": "Red Flag 1-1",
        "severity": "critical", "score": 1.5, "status": "open",
        "opened": datetime(2026, 12, 26, 21, 8),
        "detectors": ["fuel_flatline", "gun_range"], "screenshots": 0,
    },
    {
        "id": 1044, "ucid": HAWKEYE, "player_name": "Hawkeye",
        "server_name": "91st | Syria", "mission_name": "Red Flag 1-1",
        "severity": "statistical", "score": 1.0, "status": "open",
        "opened": datetime(2026, 12, 27, 17, 22),
        "detectors": ["hit_without_shot"], "screenshots": 2,
    },
]

EVIDENCE = [
    {
        "id": 2, "detector": "envelope", "severity": "critical", "mission_time": 755.5,
        "created": datetime(2026, 12, 27, 19, 42),
        "measured": {"type": "Su-27", "samples": 40, "load_factor_g": 11.4,
                     "samples_over_limit": 5, "speed_ms": 214.0},
        "expected": {"limit_g": 9.0, "assumed_airframe_limit_g": 7.5},
        "detail": "Peak 11.4 g implied by turn rate, 5 samples over 9.0 g in 40 s.",
        "evidence_ref": "ac_samples:9481:755",
    },
    {
        "id": 1, "detector": "fuel", "severity": "critical", "mission_time": 742.0,
        "created": datetime(2026, 12, 27, 19, 41),
        "measured": {"fuel": 0.94, "baseline": 0.78, "rise": 0.16},
        "expected": {"max_rise": 0.02,
                     "allowed": "ground refuelling, tanker contact or a new aircraft"},
        "detail": "Fuel rose by 0.1600 of capacity in the air with no tanker contact.",
        "evidence_ref": "ac_samples:9481:742",
    },
]

SCREENSHOTS = [
    {"id": 42, "path": "Screenshots/anticheat/session-9481/takeoff-0042.jpg",
     "mission_time": 42.0, "created": datetime(2026, 12, 27, 19, 12)},
    {"id": 43, "path": "Screenshots/anticheat/session-9481/takeoff-0043.jpg",
     "mission_time": 47.0, "created": datetime(2026, 12, 27, 19, 12)},
]

FINDING = {
    "flag": {
        "id": 1042, "ucid": FALCON, "session_id": 9481, "severity": "critical", "score": 3.0,
        "status": "open", "opened": datetime(2026, 12, 27, 19, 42), "closed": None,
        "reviewer": None, "decision": None, "note": "Fuel rise | Envelope exceedance",
        "review_note": None,
    },
    "session": {
        "id": 9481, "ucid": FALCON, "server_name": "5th Guards | Caucasus",
        "mission_name": "Foothold v3.2", "started": datetime(2026, 12, 27, 19, 12),
        "ended": datetime(2026, 12, 27, 19, 48), "samples": 4820,
        "agent_state": "ok", "agent_version": "0.4",
    },
    "player": {"ucid": FALCON, "name": "Falcon-7"},
    "evidence": EVIDENCE,
    "screenshots": SCREENSHOTS,
}

INCIDENTS = [
    {
        "id": 7, "server_name": "5th Guards | Caucasus", "mission_name": "Foothold v3.2",
        "detector": "injected_spawn", "severity": "critical", "mission_time": 1832.4,
        "created": datetime(2026, 12, 27, 20, 5), "status": "open",
        "detail": "7 objects were born in 10 s with no initiator, so the mission did not create them",
        "payload": {"mission_time": 1832.4,
                    "candidates": [{"name": "Viper", "ucid": "6b1e9c2f-0000-0000-0000-000000000000"},
                                   {"name": "Sundowner",
                                    "ucid": "b5e6f012-0000-0000-0000-000000000000"}]},
        "candidates": [{"name": "Viper", "ucid": "6b1e9c2f-0000-0000-0000-000000000000"},
                       {"name": "Sundowner", "ucid": "b5e6f012-0000-0000-0000-000000000000"}],
    },
    {
        "id": 8, "server_name": "91st | Syria", "mission_name": "Red Flag 1-1",
        "detector": "injected_spawn", "severity": "critical", "mission_time": 412.0,
        "created": datetime(2026, 12, 26, 22, 40), "status": "open",
        "detail": "5 objects were born in 10 s with no initiator, so the mission did not create them",
        "payload": {"mission_time": 412.0, "candidates": []},
        "candidates": [],
    },
]

SCREENSHOT_BYTES = b"\x89PNG\r\n\x1a\nfake-frame-bytes"


class _Stub:
    """The plugin's six actions as doubles at the ``core.actions`` seam."""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.decide_refuse: str | None = None
        self.shot_content_type = "image/png"
        self.shot_failure = None
        self.shot_raises = False

    async def anticheat_queue(self, ctx, **kwargs):
        self.calls.append(("anticheat_queue", kwargs))
        rows = list(FLAGS)
        status = str(kwargs.get("status") or "open").lower()
        if status and status != "any":
            rows = [row for row in rows if row["status"] == status]
        severity = str(kwargs.get("severity") or "").lower()
        if severity:
            rows = [row for row in rows if row["severity"] == severity]
        server = str(kwargs.get("server") or "")
        if server:
            rows = [row for row in rows if row["server_name"] == server]
        query = str(kwargs.get("q") or "").lower()
        if query:
            rows = [row for row in rows
                    if query in str(row["player_name"]).lower()
                    or query in row["ucid"].lower()]
        return _ok({"flags": rows})

    async def anticheat_finding(self, ctx, **kwargs):
        self.calls.append(("anticheat_finding", kwargs))
        if int(kwargs.get("flag_id") or 0) != FINDING["flag"]["id"]:
            return _fail("No finding with id %s." % kwargs.get("flag_id"), NOT_FOUND)
        return _ok(FINDING)

    async def anticheat_incidents(self, ctx, **kwargs):
        self.calls.append(("anticheat_incidents", kwargs))
        server = str(kwargs.get("server") or "")
        rows = [row for row in INCIDENTS if not server or row["server_name"] == server]
        return _ok({"incidents": rows})

    async def anticheat_servers(self, ctx, **kwargs):
        self.calls.append(("anticheat_servers", kwargs))
        return _ok({"servers": ["5th Guards | Caucasus", "91st | Syria"]})

    async def anticheat_screenshot(self, ctx, **kwargs):
        self.calls.append(("anticheat_screenshot", kwargs))
        if self.shot_raises:
            raise RuntimeError("the database is not available")
        if self.shot_failure is not None:
            return self.shot_failure
        key = int(kwargs.get("screenshot_id") or 0)
        if key not in {shot["id"] for shot in SCREENSHOTS}:
            return _fail("No screenshot with id %s." % key, NOT_FOUND)
        return _shot_ok(SCREENSHOT_BYTES, self.shot_content_type, key)

    async def anticheat_decide(self, ctx, **kwargs):
        self.calls.append(("anticheat_decide", kwargs))
        if self.decide_refuse:
            return _fail(self.decide_refuse)
        decision = str(kwargs.get("decision") or "")
        messages = {
            "dismiss": "Finding %s was dismissed.",
            "watch": "Finding %s is on watch; the player was added to the watchlist.",
            "confirm": "Finding %s was confirmed.",
        }
        return _ok({"flag_id": kwargs.get("flag_id"), "decision": decision},
                   message=messages.get(decision, "Finding %s was recorded.") % kwargs.get("flag_id"))


from dataclasses import dataclass


@dataclass
class _ShotResult(ActionResult):
    content: bytes = b""
    content_type: str = ""
    screenshot_id: int = 0


def _ok(data, *, message=""):
    return ActionResult(success=True, message=message, data=data)


def _shot_ok(content, content_type, screenshot_id):
    return _ShotResult(success=True, content=content, content_type=content_type,
                       screenshot_id=screenshot_id)


def _fail(message, code=""):
    return ActionResult(success=False, message=message, data={}, code=code)


READS = ("anticheat_queue", "anticheat_finding", "anticheat_incidents", "anticheat_servers",
         "anticheat_screenshot")
WRITES = ("anticheat_decide",)


def _install(stub: _Stub) -> None:
    for name in READS:
        actions_module._ACTIONS[name] = getattr(stub, name)
        actions_module._ACTION_KINDS[name] = "read"
    for name in WRITES:
        actions_module._ACTIONS[name] = getattr(stub, name)
        actions_module._ACTION_KINDS[name] = "write"


@pytest.fixture(autouse=True)
def clean_contributors():
    contributors.set_contributors({})
    yield
    contributors.set_contributors({})


def _app(config_dir, stub: _Stub):
    contributors.set_contributors({anticheat_page.OWNER: anticheat_page.register_pages})
    app = build(config_dir, Cluster([]))
    _install(stub)
    return app


async def _page(http, path=anticheat_page.QUEUE_PATH):
    response = await http.get(path)
    return response


# ------------------------------------------------------------ registration, gate and rail

def test_register_pages_lands_the_nav_entry_and_the_capability_map(config_dir):
    stub = _Stub()
    app = _app(config_dir, stub)
    registrar = app.state.webui_registrar
    assert anticheat_page.OWNER in registrar.owners
    assert anticheat_page.QUEUE_PATH in registrar.page_paths
    items = [item for item in registrar.nav if item.capability == anticheat_page.CAPABILITY_VIEW]
    assert items, "the anti-cheat page contributed no nav item"
    item = items[0]
    assert item.label == anticheat_page.NAV_LABEL
    assert item.group == "Control"
    assert item.glyph == "shield"
    assert item.url == anticheat_page.QUEUE_PATH
    assert set(anticheat_page.capabilities().values()) == {
        anticheat_page.CAPABILITY_VIEW, anticheat_page.CAPABILITY_DECIDE}
    assert permissions.roles_for_capability(anticheat_page.CAPABILITY_VIEW) == ("Admin", "DCS Admin")
    assert permissions.roles_for_capability(anticheat_page.CAPABILITY_DECIDE) == (
        "Admin", "DCS Admin")


def test_both_capabilities_are_placed_in_the_access_matrix():
    from services.webservice.pages import access as access_page

    grouped = {capability for _label, members in access_page.GROUPS for capability in members}
    for name in (anticheat_page.CAPABILITY_VIEW, anticheat_page.CAPABILITY_DECIDE):
        assert name in grouped, f"{name} is not placed in the access matrix"
        assert access_page.DESCRIPTIONS.get(name), f"{name} has no description"


@pytest.mark.asyncio
async def test_the_page_renders_for_a_dcs_admin_and_a_role_without_the_capability_is_403(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "mod1")                 # DCS Admin: allowed
        allowed = await _page(http)
    assert allowed.status_code == 200, allowed.text[:400]
    stub_identity({"GameMaster"})                    # no capability
    async with client(app) as http:
        refused = await _page(http)
        detail = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
        style = await _page(http, anticheat_page.STYLE_PATH)
    assert refused.status_code == 403
    assert detail.status_code == 403
    assert style.status_code == 403
    offered = permissions.visible_nav(app.state.webui_registrar.nav, {"GameMaster"})
    assert anticheat_page.QUEUE_PATH not in [item.url for item in offered]
    offered_admin = permissions.visible_nav(app.state.webui_registrar.nav, {"Admin"})
    assert anticheat_page.QUEUE_PATH in [item.url for item in offered_admin]


# ----------------------------------------------------------------------- the review queue

@pytest.mark.asyncio
async def test_the_queue_renders_the_grouped_rows_and_the_player_links(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http)
    assert response.status_code == 200, response.text[:600]
    assert response.headers.get("cache-control") == "no-store"
    body = html.unescape(response.text)
    assert "Falcon-7" in body and "Hawkeye" in body
    assert "3.00" in body and "1.50" in body and "1.00" in body
    assert "Foothold v3.2" in body and "Red Flag 1-1" in body
    assert "5th Guards | Caucasus" in body and "91st | Syria" in body
    assert "displacement" in body and "envelope" in body and "fuel" in body
    assert "hit_without_shot" in body
    assert f'<a class="who-name ac-plink" href="/players/{FALCON}">Falcon-7</a>' in body
    assert f'<a class="uc ac-plink" href="/players/{FALCON}">{FALCON}</a>' in body
    assert f'<a class="who-name ac-plink" href="/players/{HAWKEYE}">Hawkeye</a>' in body
    assert 'href="/anticheat/finding/1042"' in body
    assert "2 open sessions" in body and "1 open session" in body
    assert "top score 3.00" in body
    assert "3 screenshots" in body and "none stored" in body
    assert "3 open findings across 2 players and 2 servers, highest score first." in body
    # the filter band is a GET form and the incidents card sits below the queue
    assert '<form class="ac-filters" method="get" action="/anticheat">' in body
    assert "Server incidents — not attributed to a player" in body
    assert 'href="/anticheat/incidents"' in body
    read = [kwargs for name, kwargs in stub.calls if name == "anticheat_queue"]
    assert len(read) == 1
    assert read[0] == {"server": "", "severity": "", "status": "open", "q": "", "order": "score"}


@pytest.mark.asyncio
async def test_the_queue_filters_are_passed_to_the_read(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await http.get(
            anticheat_page.QUEUE_PATH
            + "?server=91st%20%7C%20Syria&severity=critical&status=any&q=hawk&order=newest")
    assert response.status_code == 200
    read = [kwargs for name, kwargs in stub.calls if name == "anticheat_queue"][-1]
    assert read == {"server": "91st | Syria", "severity": "critical", "status": "any",
                    "q": "hawk", "order": "newest"}


@pytest.mark.asyncio
async def test_the_empty_queue_renders_the_mock_s_empty_state(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)

    async def empty_queue(ctx, **kwargs):
        stub.calls.append(("anticheat_queue", kwargs))
        return _ok({"flags": []})

    actions_module._ACTIONS["anticheat_queue"] = empty_queue
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http)
    body = html.unescape(response.text)
    assert "No open findings" in body
    assert "Nothing is waiting for review across the servers you can see." in body
    assert "Show resolved findings" in body
    assert "0 open findings." in body
    assert "Server incidents — not attributed to a player" in body


# ---------------------------------------------------------------------- one finding

@pytest.mark.asyncio
async def test_the_finding_renders_evidence_screenshots_and_the_decision_form(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
    assert response.status_code == 200, response.text[:800]
    body = html.unescape(response.text)
    assert "Finding 1042" in body
    assert f'<a class="ac-plink" href="/players/{FALCON}">Falcon-7</a>' in body
    assert "Foothold v3.2" in body
    assert "Finding 1042 · session 9481 · one connection on 5th Guards | Caucasus." in body
    # evidence: newest first, measured/expected pairs, time and reference
    assert body.index("envelope") < body.index("Fuel rose by")
    assert "Measured" in body and "Expected" in body
    assert "<dt>load_factor_g</dt><dd>11.4</dd>" in body
    assert "<dt>limit_g</dt><dd>9.0</dd>" in body
    assert "Allowed: ground refuelling, tanker contact or a new aircraft." in body
    assert "T+12:35 · mission time 755.5 s" in body
    assert "ref ac_samples:9481:755" in body
    assert "5 entries" not in body and "2 entries" in body
    # screenshot viewer and thumbnail strip behind the page's own route
    assert '<img src="/anticheat/screenshot/42" alt="Frame 1, mission time 42.0 s">' in body
    thumbs = re.findall(r'<a class="ac-thumb[^>]*><img [^>]*>', body)
    assert len(thumbs) == 2
    assert all('loading="lazy"' in tag for tag in thumbs)
    assert 'href="/anticheat/finding/1042?shot=42"' in body
    assert 'href="/anticheat/finding/1042?shot=43"' in body
    assert '<a class="ac-thumb on" href="/anticheat/finding/1042?shot=42"' in body
    assert "Frame 1 of 2 · mission time 42.0 s" in body
    assert "Screenshots/anticheat/session-9481/takeoff-0042.jpg" in body
    # decision form: csrf, three decisions, optional note, posts to the finding
    assert '<form method="post" action="/anticheat/finding/1042/decision">' in body
    assert 'name="_csrf_token"' in body
    for value in ("dismiss", "watch", "confirm"):
        assert f'name="decision" value="{value}"' in body
    assert 'name="note"' in body
    assert "Review decision" in body
    assert 'href="/anticheat/review.css"' in body
    assert 'href="/fleet/5th%20Guards%20%7C%20Caucasus?tab=configuration"' in body


@pytest.mark.asyncio
async def test_a_chosen_thumbnail_becomes_the_expanded_frame(config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await http.get(anticheat_page.FINDING_PATH.format(flag_id=1042) + "?shot=43")
    body = html.unescape(response.text)
    assert "Frame 2 of 2 · mission time 47.0 s" in body
    assert '<a class="ac-thumb on" href="/anticheat/finding/1042?shot=43"' in body
    assert '<a class="ac-thumb on" href="/anticheat/finding/1042?shot=42"' not in body


@pytest.mark.asyncio
async def test_a_finding_with_no_screenshot_renders_the_alert_only_panel(config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    actions_module._ACTIONS["anticheat_finding"] = _no_shots_finding
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
    body = html.unescape(response.text)
    assert "No takeoff screenshot is stored for this session." in body
    assert "alert-only delivery stores no row" in body
    assert "<figure" not in body


async def _no_shots_finding(ctx, **kwargs):
    return _ok({**FINDING, "screenshots": []})


@pytest.mark.asyncio
async def test_a_missing_finding_is_the_console_404_with_one_body(config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    async with client(app) as http:
        await sign_in(http, "specialk")
        missing = await http.get(anticheat_page.FINDING_PATH.format(flag_id=999999))
        not_an_id = await http.get("/anticheat/finding/not-an-id")
    assert missing.status_code == 404
    assert not_an_id.status_code == 404
    assert missing.text == not_an_id.text


# --------------------------------------------------------------------- the decision POST

@pytest.mark.asyncio
async def test_the_decision_post_calls_the_action_and_redirects_with_a_notice(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
        response = await http.post(
            anticheat_page.DECIDE_PATH.format(flag_id=1042),
            data={"_csrf_token": token_of(page.text), "decision": "watch",
                  "note": "Watching the next sessions."})
        assert response.status_code == 303
        assert response.headers["location"] == "/anticheat/finding/1042"
        landed = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
    calls = [kwargs for name, kwargs in stub.calls if name == "anticheat_decide"]
    assert calls == [{"flag_id": 1042, "decision": "watch",
                      "note": "Watching the next sessions."}]
    body = html.unescape(landed.text)
    assert "Finding 1042 is on watch; the player was added to the watchlist." in body
    assert 'class="notice ok"' in body


@pytest.mark.asyncio
async def test_a_tokenless_decision_post_is_refused(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await http.post(anticheat_page.DECIDE_PATH.format(flag_id=1042),
                                   data={"decision": "dismiss"})
    assert response.status_code == 403
    assert "anticheat_decide" not in dict(stub.calls)


@pytest.mark.asyncio
async def test_the_decision_post_requires_the_decide_capability(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    permissions.CAPABILITIES[anticheat_page.CAPABILITY_DECIDE] = ("Admin",)
    async with client(app) as http:
        await sign_in(http, "mod1")                 # DCS Admin: holds anticheat.view only
        page = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
        assert page.status_code == 200
        refused = await http.post(
            anticheat_page.DECIDE_PATH.format(flag_id=1042),
            data={"_csrf_token": token_of(page.text), "decision": "dismiss"})
    assert refused.status_code == 403
    assert [name for name, _kwargs in stub.calls if name == "anticheat_decide"] == []

    async with client(app) as http:
        await sign_in(http, "specialk")             # Admin: holds anticheat.view and anticheat.decide
        page = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
        allowed = await http.post(
            anticheat_page.DECIDE_PATH.format(flag_id=1042),
            data={"_csrf_token": token_of(page.text), "decision": "dismiss"})
    assert allowed.status_code == 303
    assert [name for name, _kwargs in stub.calls if name == "anticheat_decide"] == ["anticheat_decide"]


@pytest.mark.asyncio
async def test_a_refused_decision_is_shown_as_a_bad_notice(config_dir, clean_registry):
    stub = _Stub()
    stub.decide_refuse = "Finding 1042 is already dismissed."
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        page = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
        await http.post(anticheat_page.DECIDE_PATH.format(flag_id=1042),
                        data={"_csrf_token": token_of(page.text), "decision": "dismiss"})
        landed = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
    assert "Finding 1042 is already dismissed." in html.unescape(landed.text)
    assert 'class="notice bad"' in landed.text


@pytest.mark.asyncio
async def test_a_decided_finding_shows_its_recorded_state_and_no_form(config_dir,
                                                                     clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)

    async def decided_finding(ctx, **kwargs):
        return _ok({**FINDING, "flag": {**FINDING["flag"], "status": "dismiss",
                                        "reviewer": "Special K", "review_note": "Not a cheat."}})

    actions_module._ACTIONS["anticheat_finding"] = decided_finding
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))
    body = html.unescape(response.text)
    assert "This finding is already Dismissed." in body
    assert "Special K" in body and "Not a cheat." in body
    assert 'action="/anticheat/finding/1042/decision"' not in body


# ------------------------------------------------------------------- screenshot bytes

@pytest.mark.asyncio
async def test_the_screenshot_route_serves_the_row_s_bytes_and_404s_for_an_unknown_id(
        config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        served = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=42))
        unknown = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=999))
        not_an_id = await http.get("/anticheat/screenshot/not-an-id")
    assert served.status_code == 200
    assert served.content == SCREENSHOT_BYTES
    assert served.headers["content-type"] == "image/png"
    assert served.headers.get("cache-control") == "no-store"
    assert served.headers.get("x-content-type-options") == "nosniff"
    assert unknown.status_code == 404
    assert not_an_id.status_code == 404
    assert unknown.text == not_an_id.text
    assert "Screenshot not found." in unknown.json()["detail"]
    calls = [kwargs for name, kwargs in stub.calls if name == "anticheat_screenshot"]
    assert calls and all(set(call) == {"screenshot_id"} for call in calls)


@pytest.mark.asyncio
async def test_a_non_image_screenshot_content_type_is_served_as_octet_stream_with_nosniff(
        config_dir, clean_registry):
    stub = _Stub()
    stub.shot_content_type = "text/html"
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        served = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=42))
    assert served.status_code == 200
    assert served.content == SCREENSHOT_BYTES
    assert served.headers["content-type"] == "application/octet-stream"
    assert served.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.asyncio
async def test_a_screenshot_read_failure_is_a_503_not_a_404(config_dir, clean_registry):
    stub = _Stub()
    app = _app(config_dir, stub)
    async with client(app) as http:
        await sign_in(http, "specialk")
        stub.shot_failure = _fail("The database is not available.")
        failed = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=42))
        stub.shot_failure = None
        stub.shot_raises = True
        raised = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=42))
        stub.shot_raises = False
        missing = await http.get(anticheat_page.SCREENSHOT_PATH.format(screenshot_id=999))
    assert failed.status_code == 503
    assert "The database is not available." in failed.json()["detail"]
    assert raised.status_code == 503
    assert missing.status_code == 404
    assert "Screenshot not found." in missing.json()["detail"]


# --------------------------------------------------------------------- incidents view

@pytest.mark.asyncio
async def test_the_incidents_view_renders_candidates_as_a_lead_not_a_finding(
        config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http, anticheat_page.INCIDENTS_PATH)
    assert response.status_code == 200, response.text[:500]
    body = html.unescape(response.text)
    assert "Server incidents" in body
    assert "Open incidents" in body
    assert "2 open" in body
    assert "injected_spawn" in body
    assert "Mission time 30:32 (1832.4 s), recorded during Foothold v3.2." in body
    assert "Mission time 06:52 (412.0 s), recorded during Red Flag 1-1." in body
    assert "Candidates · connected in no aircraft at that moment" in body
    assert "not proof" in body
    assert "Viper" in body and "6b1e9c…" in body
    assert "No connected account was in no aircraft at that moment." in body
    assert "<details>" in body and "Incident payload" in body
    assert "A lead to check against the session list, never an accusation." in body


@pytest.mark.asyncio
async def test_the_empty_incidents_view_renders_the_empty_state_card(config_dir, clean_registry):
    app = _app(config_dir, _Stub())

    async def no_incidents(ctx, **kwargs):
        return _ok({"incidents": []})

    actions_module._ACTIONS["anticheat_incidents"] = no_incidents
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http, anticheat_page.INCIDENTS_PATH)
    assert response.status_code == 200
    body = html.unescape(response.text)
    assert "No incidents" in body
    assert "No objects appeared in a mission outside its own script." in body
    assert 'class="ac-empty"' in body
    assert "Open incidents" not in body


# ------------------------------------------------------- sprite glyph and a11y / notation

@pytest.mark.asyncio
async def test_the_nav_sprite_carries_the_shield_and_the_page_marks_it(config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    async with client(app) as http:
        await sign_in(http, "specialk")
        body = (await _page(http)).text
    assert '<symbol id="i-shield"' in body
    match = re.search(r'<a class="on" href="/anticheat">(.*?)</a>', body, re.S)
    assert match, "the rail does not mark the anti-cheat entry active"
    assert '<use href="#i-shield"' in match.group(1)


@pytest.mark.asyncio
async def test_meaning_is_carried_by_glyph_and_word_not_colour_alone(config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    async with client(app) as http:
        await sign_in(http, "specialk")
        queue = (await _page(http)).text
        detail = (await _page(http, anticheat_page.FINDING_PATH.format(flag_id=1042))).text
        incidents = (await _page(http, anticheat_page.INCIDENTS_PATH)).text
    # severity chips: hue + glyph + word, the glyph aria-hidden
    assert ('<span class="ac-sev crit"><span class="gl" aria-hidden="true">▲</span>'
            'Critical</span>') in queue
    assert ('<span class="ac-sev stat"><span class="gl" aria-hidden="true">◆</span>'
            'Statistical</span>') in queue
    # status chips: hue + glyph + word
    assert ('<span class="ac-st open"><span class="gl" aria-hidden="true">○</span>'
            'Open</span>') in incidents
    # candidate chips: dashed neutral mark, orange question glyph, and the explicit "not proof"
    assert '<span class="q" aria-hidden="true">?</span>' in incidents
    assert "not proof" in incidents
    # every decorative glyph is hidden from the screen reader
    for page in (queue, detail, incidents):
        svgs = re.findall(r"<svg[^>]*>", page)
        assert svgs, "the page rendered no icon sprite"
        assert [tag for tag in svgs if 'aria-hidden="true"' not in tag] == [], (
            "an icon is exposed to a screen reader")
    # the evidence severity bar is decoration beside the chip, never the only channel
    assert '<div class="ac-ev crit">' in detail
    assert "Critical" in detail


@pytest.mark.asyncio
async def test_the_page_renders_in_german_from_the_compiled_catalog(config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    async with client(app) as http:
        await sign_in(http, "specialk")
        http.cookies.set(i18n.COOKIE_NAME, "de")
        body = html.unescape((await _page(http)).text)
    assert "Anti-Cheat-Überprüfung" in body
    assert "Verhaltensbasierte Funde des Anti-Cheat-Plugins" in body
    assert "Höchste Punktzahl zuerst" in body


# ------------------------------------------------------------------------ the stylesheet

@pytest.mark.asyncio
async def test_the_page_sheet_is_served_by_the_plugin_and_scoped_to_ac_rules(
        config_dir, clean_registry):
    app = _app(config_dir, _Stub())
    async with client(app) as http:
        await sign_in(http, "specialk")
        response = await _page(http, anticheat_page.STYLE_PATH)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    assert response.headers.get("cache-control") == "no-store"
    assert ".ac-sev" in response.text and ".ac-doptions" in response.text
    assert "Okabe-Ito" in response.text
