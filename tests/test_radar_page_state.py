"""What the live map's strip may promise, and the ink it promises it in.

Three defects this pins, all of them invisible to a test that only asks "did the page render":

* a manifest is not a map — the shipped manifest made ``has_tiles`` true with zero pictures drawn,
  so the page drew broken images and said nothing about the bake;
* ``mission_time`` is seconds SINCE the start, not the clock — the strip showed 00:00:00 on every
  refresh of a running mission;
* the stylesheet used chrome tokens the site never defines (``--text``, ``--accent``, ``--run``…),
  so a ticked layer switch and an empty one were drawn identically.
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from radar_fixtures import caucasus_manifest

from services.radar.grid import tile_path
from services.webservice import site_reads
from services.webservice.pages import site_radar

WEB = Path(__file__).resolve().parents[1] / "services" / "webservice"


# ------------------------------------------------------------------ the base map state

def test_a_shipped_manifest_with_no_tiles_is_not_a_map(tmp_path):
    """The exact shape of the bug: caucasus.json ships, nothing is baked, has_tiles must be false."""
    manifest = caucasus_manifest()
    assert site_radar.tile_state(tmp_path, manifest) == "building"


def test_one_cut_tile_makes_the_theatre_ready(tmp_path):
    manifest = caucasus_manifest()
    where = tile_path(tmp_path, manifest, 0, 0, 0)
    where.parent.mkdir(parents=True)
    where.write_bytes(b"x")
    assert site_radar.tile_state(tmp_path, manifest) == "ready"


def test_a_theatre_without_a_manifest_has_no_state_but_missing(tmp_path):
    assert site_radar.tile_state(tmp_path, {}) == "none"


def test_the_state_is_read_through_the_path_the_tile_route_serves(tmp_path):
    """The route lowercases the theatre directory; a state check on the raw id would never agree."""
    manifest = caucasus_manifest()
    assert "caucasus" in tile_path(tmp_path, manifest, 0, 0, 0).parts
    where = tile_path(tmp_path, manifest, 0, 0, 0)
    where.parent.mkdir(parents=True)
    where.write_bytes(b"x")
    assert site_radar.tile_state(tmp_path, manifest) == "ready"


# ------------------------------------------------------------------ the mission clock

def test_the_clock_is_the_missions_own_time_not_its_elapsed_time():
    """date + start_time + mission_time. Elapsed-only read 00:00:00 at every refresh."""
    mission = SimpleNamespace(name="OP", map="Caucasus", mission_time=3600, start_time=8 * 3600,
                              date=datetime(2026, 12, 4, 0, 0, 0))
    cell = site_radar.mission_cell(SimpleNamespace(current_mission=mission, players={"a": 1}))
    assert cell["clock"] == "09:00:00", cell


def test_the_clock_falls_back_to_the_elapsed_clock_with_a_string_date():
    mission = SimpleNamespace(name="OP", map="Caucasus", mission_time=90, start_time=0,
                              date="2026-12-04")
    cell = site_radar.mission_cell(SimpleNamespace(current_mission=mission, players={}))
    assert cell["clock"] == "00:01:30", cell


def test_no_mission_prints_no_clock_rather_than_a_zero():
    """An absent mission has no clock; a zero clock would read as a real time."""
    assert site_radar.mission_cell(None)["clock"] == site_radar.ABSENT


# ------------------------------------------------------------------ every frame re-syncs the clock

@pytest.mark.asyncio
async def test_every_frame_carries_the_mission_clock(monkeypatch):
    mission = SimpleNamespace(mission_time=60, start_time=0, date=datetime(2026, 12, 4))
    server = SimpleNamespace(name="s1", current_mission=mission)
    monkeypatch.setattr(site_radar, "_radar_service", lambda: None)
    payload = await site_radar.frame_payload(
        None, SimpleNamespace(), server, site_radar.fog.filter_for(
            site_radar.fog.Viewer(kind=site_radar.fog.ANONYMOUS),
            site_radar.fog.mission_view(None)),
        keyframe=True, known=set())
    assert payload["clock"] == "00:01:00"


@pytest.mark.asyncio
async def test_every_frame_names_its_theatre(monkeypatch):
    """The tiles under the tracks belong to the first paint's manifest. A mission loaded on another
    map is a different picture, so the frame has to say which map it is for the page to notice."""
    mission = SimpleNamespace(mission_time=10, start_time=100, date=None, map="PersianGulf")
    server = SimpleNamespace(name="s1", current_mission=mission)
    monkeypatch.setattr(site_radar, "_radar_service", lambda: None)
    payload = await site_radar.frame_payload(
        None, SimpleNamespace(), server, site_radar.fog.filter_for(
            site_radar.fog.Viewer(kind=site_radar.fog.ANONYMOUS),
            site_radar.fog.mission_view(None)),
        keyframe=True, known=set())
    assert payload["theatre"] == "PersianGulf"


def test_a_mission_that_never_reported_its_start_time_reads_it_from_its_file(tmp_path):
    """A mission the bot did not start itself can reach the page with ``start_time`` unset, and a
    clock counting from midnight is then wrong by the mission's whole start offset."""
    import zipfile

    path = tmp_path / "m.miz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mission", 'mission =\n{\n    ["start_time"] = 24600,\n}\n')
    mission = SimpleNamespace(mission_time=300, start_time=0, date=datetime(2026, 12, 4),
                              filename=str(path))
    assert site_reads.mission_clock(mission)["time"] == "06:55:00"


# ------------------------------------------------------------------ the stylesheet's own tokens

def _defined(path: Path) -> set[str]:
    return set(re.findall(r"(--[a-z0-9-]+)\s*:", path.read_text(encoding="utf-8")))


def test_every_token_the_map_stylesheet_uses_is_defined():
    """An undefined custom property drops the whole declaration — a ticked switch drew as empty.

    ``radar.css`` borrows the site's chrome tokens, so the site sheet counts as a definition; a
    token in neither sheet is a silent hole in the page's look.
    """
    used = set(re.findall(r"var\((--[a-z0-9-]+)", (WEB / "static" / "radar.css").read_text(encoding="utf-8")))
    known = _defined(WEB / "static" / "radar.css") | _defined(WEB / "static" / "site.css")
    missing = sorted(used - known)
    assert not missing, f"radar.css uses undefined tokens: {missing}"


def test_the_live_map_has_no_refresh_counter():
    """The strip says what is happening (live / snapshot / reconnecting); a second-age counter is
    noise on a page whose silence already says 'nothing is moving'."""
    assert "st-refresh" not in (WEB / "templates" / "site_radar.html").read_text(encoding="utf-8")
    assert "st-refresh" not in (WEB / "static" / "site-radar.js").read_text(encoding="utf-8")


def test_the_clock_is_public_so_both_pages_spell_it_once():
    assert site_reads.mission_clock is site_reads._mission_clock


def test_the_stream_address_is_never_given_a_second_server_parameter():
    """The boot address already names its server. Appending another ``?server=`` makes the value
    "…?server=…", no server matches it, and the stream does nothing but error — the page then sits
    on "reconnecting" forever, and because no frame ever arrives the map never notices a change."""
    js = (WEB / "static" / "site-radar.js").read_text(encoding="utf-8")
    assert "url.indexOf('?') < 0" in js
    assert js.count("BOOT.server_param") >= 1


@pytest.mark.asyncio
async def test_a_role_named_in_the_grant_gets_the_controller_view(monkeypatch):
    """The page used to resolve anonymous / signed-in / slotted and stop there, so ``viewers.gci``
    was parsed by nobody: a controller signed in with the right role kept the mission's ceiling."""
    from types import SimpleNamespace

    from services.webservice.auth import Identity
    from services.webservice.pages import site_radar as page

    who = Identity(subject="sk", backend="local", roles=frozenset({"Tester"}), display_name="SK")
    monkeypatch.setattr(page, "identity", lambda request: who)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        webui_radar_settings={"viewers": {"gci": {"roles": ["Tester"], "view": "all"}}})))

    viewer = await page.viewer_of(request, None, None, SimpleNamespace(players={}))
    assert viewer.kind == "gci"
    assert site_radar_grant_label(viewer, request) == "All tracks (controller grant)"


@pytest.mark.asyncio
async def test_a_role_outside_the_grant_stays_a_spectator(monkeypatch):
    from types import SimpleNamespace

    from services.webservice.auth import Identity
    from services.webservice.pages import site_radar as page

    who = Identity(subject="sk", backend="local", roles=frozenset({"Admin"}), display_name="SK")
    monkeypatch.setattr(page, "identity", lambda request: who)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        webui_radar_settings={"viewers": {"gci": {"roles": ["Tester"], "view": "all"}}})))

    viewer = await page.viewer_of(request, None, None, SimpleNamespace(players={}))
    assert viewer.kind == "signed_in"
    assert site_radar_grant_label(viewer, request) != "All tracks (controller grant)"


def site_radar_grant_label(viewer, request) -> str:
    """The label the page prints, through the same table the page uses."""
    from services.radar import fog
    from services.webservice.pages import site_radar as page

    return fog.filter_for(viewer, fog.MAP, page.policy_of(request.app)).label


@pytest.mark.asyncio
async def test_the_page_reads_its_policy_from_the_radar_service(monkeypatch):
    """The web service loads ``webservice.yaml``, never ``radar.yaml``: a page that read its policy
    from the application alone read empty defaults, which is how a ``viewers.gci`` block sat in a
    working config while the page kept the mission's ceiling."""
    from types import SimpleNamespace

    from services.webservice.pages import site_radar as page

    class Service:
        def page_settings(self, server=None):
            return {"viewers": {"gci": {"roles": ["Tester"], "view": "all"}}}

    monkeypatch.setattr(page, "_radar_service", lambda: Service())
    app = SimpleNamespace(state=SimpleNamespace())

    assert page.policy_of(app).gci_roles == frozenset({"tester"})
    assert page._settings(app)["viewers"]["gci"]["view"] == "all"


@pytest.mark.asyncio
async def test_a_broken_settings_read_is_an_empty_policy_not_a_page_fault(monkeypatch):
    from types import SimpleNamespace

    from services.webservice.pages import site_radar as page

    class Service:
        def page_settings(self, server=None):
            raise RuntimeError("radar.yaml is unreadable")

    monkeypatch.setattr(page, "_radar_service", lambda: Service())
    app = SimpleNamespace(state=SimpleNamespace())

    assert page._settings(app) == {}
    assert page.policy_of(app).gci_roles == frozenset()


def test_the_stream_polls_at_the_reader_s_own_rate():
    """The page used to poll on ``dashboard.refresh_seconds`` — a different document — so a reader
    publishing at 1 Hz was drawn at 0.5 Hz and its clock skipped a second at a time."""
    from types import SimpleNamespace

    from services.webservice.pages import site_radar as page

    app = lambda hz: SimpleNamespace(state=SimpleNamespace(webui_radar_settings={"publish_hz": hz}))
    assert page._frame_interval(app(1)) == 1.0
    assert page._frame_interval(app(2)) == 0.5
    assert page._frame_interval(app(0)) == 1.0        # nonsense is one frame a second, not a stall
    assert page._frame_interval(app(0.1)) == 5.0      # clamped: a frenzied pull is worse than slow
