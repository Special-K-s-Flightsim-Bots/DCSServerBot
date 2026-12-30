"""The public site's live map: the radar page, its stream and its baked tiles (Slice E, §7).

WHAT THIS SUITE PINS

* the page route is registered and served through the REAL application and templates, and a site
  gains its Radar menu entry and page only where the site names ``radar`` in ``nav``;
* the stream answers ``text/event-stream`` with the anti-buffer headers the dashboard's own live
  stream uses;
* the first frame of every connection is a keyframe, whatever ``Last-Event-ID`` carried, and an
  epoch change is sent as a keyframe (the reader reset under a delta must not leave the client
  trusting a delta);
* past the cap a client still receives its keyframe and the stream then closes after ``retry:``;
* the page prints the fog rule in force and the frame the stream sends is already cut to it — an
  anonymous viewer under ``optview_allies`` receives no track at all;
* a tile the manifest does not list, or an index outside its grid, answers ``404`` before any path
  is built from the request, and a valid index with no file behind it answers ``404`` too.

The frame generator is driven directly: the ASGI test transport buffers a response body until the
generator ends, so an open-ended ``text/event-stream`` never yields through ``client.stream``.
"""
from __future__ import annotations

import asyncio
import json
import re
import subprocess
import sys
import tempfile
import types
from pathlib import Path

import zipfile

import pytest

from conftest import asgi_client, create_app, ensure_playwright_browser, install_shell
from core.services.registry import ServiceRegistry
from core.utils.helper import ThreadSafeDict
from services.radar import fog
from radar_fixtures import caucasus_manifest, PROBE_MANIFEST

from services.radar.grid import tile_path, write_manifest
from services.radar.service import RadarService, LIVE
from services.webservice import permissions
from services.webservice.pages import site_radar

SITE_KEY = "root"
RADAR_URL = site_radar.RADAR_PATH  # "/radar"


# ------------------------------------------------------------------------------------ the doubles

def _status(word: str = "Running") -> types.SimpleNamespace:
    return types.SimpleNamespace(name=word)


def _mission(name="OPERATION COASTAL SHIELD", theatre="Caucasus", options_view="optview_all"):
    return types.SimpleNamespace(
        name=name, map=theatre, mission_time=8076, options_view=options_view,
        options_view_extended=None)


def _server(name="Root-1", *, mission=None, players=None):
    return types.SimpleNamespace(
        name=name, locals={}, status=_status(), current_mission=mission or _mission(),
        players=players if players is not None else {})


class StubBus:
    def __init__(self, servers=None):
        self.apool = None
        self.servers = ThreadSafeDict(servers or {"Root-1": _server()})


class FakeFrame:
    def __init__(self, payload: dict):
        self.payload = payload


class FakeService:
    """A radar service that answers one scripted frame per pull, so the wire is pinned.

    Like the real :class:`RadarService`, it honours ``keyframe=True``: the page asks for a keyframe
    and the service answers one, so the first-frame and epoch-change pins exercise the page's own
    request, not a double that ignores it.
    """

    def __init__(self, frames):
        self._frames = list(frames)
        self.pulls: list[bool] = []

    async def frame_for(self, server, *, keyframe=False):
        self.pulls.append(keyframe)
        frame = dict(self._frames[min(len(self.pulls) - 1, len(self._frames) - 1)])
        if keyframe:
            frame["k"] = True
        return FakeFrame(frame)


class FakeRegistry:
    """The page's own slot registry: ``try_acquire`` answers per the scripted truth."""

    def __init__(self, *, acquire: bool = True, limit: int = 32):
        self._acquire = acquire
        self.limit = limit
        self.released = 0

    def try_acquire(self) -> bool:
        return self._acquire

    def release(self) -> None:
        self.released += 1


def _track(**fields) -> dict:
    base = {"id": 1, "x": -191814, "z": 628703, "alt": 24500, "hdg": 90, "c": "#58a6ff",
            "k": "air", "s": "blue", "n": "VIPER 11", "g": "grp", "p": "Ghostrider"}
    base.update(fields)
    return base


def _keyframe(**overrides) -> dict:
    payload = {"e": 5, "st": LIVE, "age": 0.4, "k": True,
               "u": [dict(_track(), t=[[-191000, 628690], [-191700, 628700]])],
               "g": [], "w": []}
    payload.update(overrides)
    return payload


def _delta(**overrides) -> dict:
    payload = {"e": 5, "st": LIVE, "age": 0.4, "k": False,
               "u": [dict(_track(), x=-191500)], "g": [], "w": []}
    payload.update(overrides)
    return payload


# ------------------------------------------------------------------------------------- harness

@pytest.fixture(autouse=True)
def _isolate_registry():
    """Restore the process's service singletons and permission resolvers after every pin."""
    from services.servicebus import ServiceBus

    saved = dict(ServiceRegistry._singletons)
    try:
        yield
    finally:
        ServiceRegistry._singletons.clear()
        ServiceRegistry._singletons.update(saved)
        permissions.set_role_resolver(None)
        permissions.set_scope_resolver(None)


def site_config(*, nav=("overview", "radar")) -> dict:
    return {"sites": {SITE_KEY: {"slug": "", "branding": {"title": "Root Site"},
                                 "nav": list(nav)}}}


_PROBE_ROOT: Path | None = None


def probe_root() -> Path:
    """A tile root holding a Caucasus manifest — the bake writes one beside its tiles."""
    global _PROBE_ROOT
    if _PROBE_ROOT is None:
        _PROBE_ROOT = Path(tempfile.mkdtemp(prefix="radar-test-root-"))
        write_manifest(_PROBE_ROOT, PROBE_MANIFEST)
    return _PROBE_ROOT


def build(config, *, servers=None, radar=None):
    from services.servicebus import ServiceBus

    ServiceRegistry._singletons[ServiceBus] = StubBus(servers)
    if radar is not None:
        ServiceRegistry._singletons[RadarService] = radar
    app = create_app()
    install_shell(app, node=types.SimpleNamespace(master=True, config_dir="/tmp"), config=config)
    app.state.webui_radar_tiles = probe_root()
    return app


def get(app, path, *, headers=None):
    async def run():
        async with asgi_client(app) as client:
            return await client.get(path, headers=headers or {})

    return asyncio.run(run())


def _resolved(**fields):
    base = {"servers": ["Root-1"], "prefix": "", "page_enabled": lambda _id: True}
    base.update(fields)
    return types.SimpleNamespace(**base)


def _drive(app, server, rule, *, keyframe_frames, registry, refresh=0.0, want=1):
    """Pull *want* frames from :func:`site_radar.event_stream`, then stop without waiting."""
    service = ServiceRegistry._singletons.get(RadarService)
    if service is not None:
        service._frames = list(keyframe_frames)

    async def run():
        frames: list[str] = []
        gen = site_radar.event_stream(app, _resolved(), server, rule,
                                      refresh=refresh, registry=registry)
        async for frame in _bounded(gen, want):
            frames.append(frame)
        return frames

    return asyncio.run(run())


async def _bounded(gen, want):
    """Iterate *gen* yielding at most *want* frames, then close it — never sleep the wall clock."""
    got = 0
    try:
        async for frame in gen:
            yield frame
            got += 1
            if got >= want:
                return
    finally:
        await gen.aclose()


def _data(event: str) -> dict:
    """The JSON ``data:`` line of one SSE event."""
    for line in event.splitlines():
        if line.startswith("data:"):
            return json.loads(line[len("data:"):].strip())
    raise AssertionError(f"the event carries no data line: {event!r}")


def _rule(server) -> fog.Filter:
    return fog.filter_for(fog.Viewer(kind=fog.ANONYMOUS), site_radar.mission_view_of(server))


# ------------------------------------------------------------------------------------- the page

def test_the_radar_page_is_a_registered_public_route():
    app = build(site_config(), radar=FakeService([_keyframe()]))
    response = get(app, RADAR_URL)
    assert response.status_code == 200, "the radar page is not served"
    assert "/static/site-radar.js" in response.text
    assert "/static/radar.css" in response.text


def test_a_site_that_does_not_name_radar_gains_no_entry_and_no_page():
    app = build(site_config(nav=("overview",)), radar=FakeService([_keyframe()]))
    home = get(app, "/")
    assert f'href="{RADAR_URL}"' not in home.text, "the menu offers a page the site does not name"
    assert get(app, RADAR_URL).status_code == 404, \
        "a site that does not name radar still answers its page"


def test_a_site_that_names_radar_links_to_it():
    app = build(site_config(nav=("overview", "radar")), radar=FakeService([_keyframe()]))
    home = get(app, "/").text
    assert f'href="{RADAR_URL}"' in home, "the menu carries no Radar entry"


def test_the_page_prints_the_fog_rule_in_force():
    """The strip states the EFFECTIVE rule, not the mission's ceiling.

    An anonymous visitor under ``optview_allies`` gets the map-only picture, so the strip must say
    so — a page that named the ceiling would say "allies" while showing nothing.
    """
    server = _server(mission=_mission(options_view="optview_allies"))
    app = build(site_config(), servers={"Root-1": server}, radar=FakeService([_keyframe()]))
    markup = get(app, RADAR_URL).text
    assert fog.LABELS[fog.MAP] in markup, "the strip does not state the rule in force"
    assert fog.LABELS[fog.ALLIES] not in markup, "the strip names the ceiling, not the rule in force"


def test_the_page_reports_the_selected_server_and_mission():
    app = build(site_config(), radar=FakeService([_keyframe()]))
    markup = get(app, RADAR_URL).text
    assert "OPERATION COASTAL SHIELD" in markup
    assert "Root-1" in markup


def test_an_unknown_server_in_the_query_answers_404():
    app = build(site_config(), radar=FakeService([_keyframe()]))
    assert get(app, f"{RADAR_URL}?server=Ghost").status_code == 404


def _paused(name: str, mission: str = "PAUSED MAP") -> types.SimpleNamespace:
    server = _server(name, mission=_mission(name=mission))
    server.status = _status("Paused")
    return server


def _running(name: str, mission: str) -> types.SimpleNamespace:
    return _server(name, mission=_mission(name=mission))


def test_the_default_server_is_the_first_running_one_in_picker_order():
    """Two running servers: the page opens on the first row of its own picker (sorted by name),
    not on whichever name the membership set happened to yield first."""
    servers = {"Bravo": _running("Bravo", "BRAVO MAP"), "Alpha": _running("Alpha", "ALPHA MAP")}
    app = build(site_config(), servers=servers, radar=FakeService([_keyframe()]))

    markup = get(app, RADAR_URL).text

    assert "ALPHA MAP" in markup
    assert "BRAVO MAP" not in markup


def test_the_default_server_skips_a_paused_one_when_one_is_running():
    servers = {"Alpha": _paused("Alpha"), "Bravo": _running("Bravo", "BRAVO MAP")}
    app = build(site_config(), servers=servers, radar=FakeService([_keyframe()]))

    markup = get(app, RADAR_URL).text

    assert "BRAVO MAP" in markup
    assert "PAUSED MAP" not in markup


def test_the_default_server_is_the_first_one_when_none_is_running():
    servers = {"Bravo": _paused("Bravo", "BRAVO MAP"), "Alpha": _paused("Alpha", "ALPHA MAP")}
    app = build(site_config(), servers=servers, radar=FakeService([_keyframe()]))

    markup = get(app, RADAR_URL).text

    assert "ALPHA MAP" in markup
    assert "BRAVO MAP" not in markup


def test_an_explicit_server_in_the_query_still_wins_and_the_membership_set_orders_nothing():
    subjects = {"Bravo": _running("Bravo", "BRAVO MAP"), "Alpha": _paused("Alpha")}
    app = build(site_config(), servers=subjects, radar=FakeService([_keyframe()]))

    assert "PAUSED MAP" in get(app, f"{RADAR_URL}?server=Alpha").text
    resolved = _resolved(servers=frozenset({"Bravo", "Alpha"}))
    assert site_radar._select_server(resolved, None).name == "Bravo"


# ------------------------------------------------------------------------------------ the stream

def test_the_stream_is_text_event_stream_with_the_anti_buffer_headers():
    app = build(site_config(), radar=FakeService([_keyframe()]))

    async def run():
        async with asgi_client(app) as client:
            # an over-cap registry closes the stream after one keyframe, so the body is finite
            app_dict = {"webui_radar_registry": FakeRegistry(acquire=False)}
            response = await client.get(site_radar.STREAM_PATH)
            return response

    # install a fake, always-full registry on the app so the stream is finite
    app.state.webui_radar_registry = FakeRegistry(acquire=False)
    response = asyncio.run(run())
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.text.startswith("event: frame\n"), response.text[:80]
    assert response.text.rstrip().endswith("retry: 30000")


def test_the_first_frame_of_every_connection_is_a_keyframe():
    """``Last-Event-ID`` carried a delta; the stream still answers a keyframe first."""
    app = build(site_config(), radar=FakeService([_delta()]))  # the service says delta
    server = _server()
    frames = _drive(app, server, _rule(server), keyframe_frames=[_delta()],
                    registry=FakeRegistry(), want=1)
    first = _data(frames[0])
    assert first["k"] is True, "the first frame was a delta, not a keyframe"


def test_an_epoch_change_is_sent_as_a_keyframe():
    """The reader reset under a delta: the stream answers the new epoch with a full picture."""
    app = build(site_config(), radar=FakeService([_delta(e=1), _delta(e=2)]))
    server = _server()
    frames = _drive(app, server, fog.filter_for(fog.Viewer(kind=fog.ANONYMOUS),
                                                fog.mission_view("optview_all")),
                    keyframe_frames=[_delta(e=1), _delta(e=2)], registry=FakeRegistry(), want=2)
    second = _data(frames[1])
    assert second["e"] == 2
    assert second["k"] is True, "the epoch moved but the frame stayed a delta"


def test_past_the_cap_the_stream_sends_a_keyframe_then_retry():
    """A connection that cannot take a slot gets one keyframe and a retry, then the stream ends."""
    app = build(site_config(), radar=FakeService([_keyframe()]))
    server = _server()
    frames = _drive(app, server, _rule(server), keyframe_frames=[_keyframe()],
                    registry=None, want=2)
    assert _data(frames[0])["k"] is True, "past the cap the client did not get its keyframe"
    assert any(str(frame).strip().startswith("retry:") for frame in frames), \
        "past the cap the stream did not close with a retry line"


def test_an_anonymous_viewer_under_allies_receives_no_track():
    """optview_allies + an anonymous visitor: the frame carries the map and no track at all."""
    server = _server(mission=_mission(options_view="optview_allies"))
    app = build(site_config(), servers={"Root-1": server}, radar=FakeService([_keyframe()]))
    frames = _drive(app, server, _rule(server), keyframe_frames=[_keyframe()],
                    registry=FakeRegistry(), want=1)
    payload = _data(frames[0])
    assert payload["k"] is True
    assert payload["u"] == [], "a track leaked to an anonymous viewer under optview_allies"
    assert payload["fog"] == fog.LABELS[fog.MAP]


def test_a_signed_in_viewer_sees_the_same_allies_defence():
    """A signed-in viewer with no slot under optview_allies is still the map-only picture."""
    server = _server(mission=_mission(options_view="optview_allies"))
    app = build(site_config(), servers={"Root-1": server}, radar=FakeService([_keyframe()]))
    signed_in = fog.Viewer(kind=fog.SIGNED_IN, name="Ghostrider")
    rule = fog.filter_for(signed_in, site_radar.mission_view_of(server))
    frames = _drive(app, server, rule, keyframe_frames=[_keyframe()],
                    registry=FakeRegistry(), want=1)
    payload = _data(frames[0])
    assert payload["fog"] == fog.LABELS[fog.MAP]
    assert payload["u"] == []


# ------------------------------------------------------------------------------------- the tiles

def _tile_url(level: int, tx: int, ty: int) -> str:
    return f"{RADAR_URL}/tiles/{level}/{tx}/{ty}"


def test_a_tile_index_outside_the_grid_answers_404():
    app = build(site_config(), radar=FakeService([_keyframe()]))
    manifest = caucasus_manifest()
    top = max(manifest["levels"])
    side = 2 ** top
    assert get(app, _tile_url(top, side, 0)).status_code == 404, "an out-of-range tx was served"


def test_a_level_the_manifest_does_not_list_answers_404():
    app = build(site_config(), radar=FakeService([_keyframe()]))
    manifest = caucasus_manifest()
    bad = max(manifest["levels"]) + 5
    assert get(app, _tile_url(bad, 0, 0)).status_code == 404, "an unlisted level was served"


def test_a_theatre_with_no_baked_manifest_draws_no_base():
    """A Syria mission on an install with only Caucasus baked gets NO base: the Caucasus grid is a
    different theatre, so drawing the Syria tracks on it would place them by the wrong metres."""
    server = _server(mission=_mission(theatre="Syria"))
    assert site_radar.manifest_for(server, probe_root()) == {}
    assert site_radar.map_extent({}) == {}


def test_a_mission_that_names_no_theatre_falls_back_to_caucasus():
    server = _server(mission=_mission(theatre=""))
    assert site_radar.manifest_for(server, probe_root())["theatre_id"] == "Caucasus"


def test_a_valid_index_with_no_file_answers_404(tmp_path):
    """A valid index with no baked file behind it is the "assets not built" state, not a listing."""
    app = build(site_config(), radar=FakeService([_keyframe()]))
    app.state.webui_radar_tiles = tmp_path / "radar-empty"
    assert get(app, _tile_url(0, 0, 0)).status_code == 404


def test_a_baked_tile_is_served_immutable(tmp_path):
    """One baked file at the manifest's own address is served as image/png, cached immutable."""
    app = build(site_config(), radar=FakeService([_keyframe()]))
    manifest = caucasus_manifest()
    root = tmp_path / "radar"
    write_manifest(root, manifest)
    where = tile_path(root, manifest, 0, 0, 0)
    where.parent.mkdir(parents=True, exist_ok=True)
    where.write_bytes(b"\x89PNG\r\n\x1a\n")
    app.state.webui_radar_tiles = root
    response = get(app, _tile_url(0, 0, 0))
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == site_radar.TILE_CACHE


# ----------------------------------------------------------------------------------- the frame cut

def test_the_frame_cut_carries_the_fog_sentence_and_no_forbidden_id():
    """filter_frame is the ONE cut: an enemy track and its weapon never ride an allies frame."""
    viewer = fog.Viewer(kind=fog.SLOTTED, side="blue", unit_ids=frozenset(), name="")
    rule = fog.filter_for(viewer, fog.mission_view("optview_allies"))
    frame = _keyframe(u=[_track(s="blue"), _track(id=2, s="red")],
                      w=[{"id": 9, "x": 0, "z": 0, "alt": 0, "c": "#f85149", "k": "weapon",
                          "s": "red"}])
    cut = fog.filter_frame(frame, rule, known=set())
    assert [track["id"] for track in cut["u"]] == [1]
    assert cut["w"] == []
    assert cut["fog"] == fog.LABELS[fog.ALLIES]


# ------------------------------------------------------------------------------- the drawn page
#
# The overlay is drawn by ``static/site-radar.js`` in the browser, so the pins below drive the real
# page in headless Chromium over the harness at ``services/radar/cli/render_page.py`` — served over HTTP,
# so the page, its stream, ``/static`` and the baked tiles all answer — and read the markup the page
# produced. A screenshot cannot be read by a test; the SVG it drew can.

HARNESS = Path(__file__).resolve().parents[1] / "services" / "radar" / "cli" / "render_page.py"
ABSENT = "\u2014"


def _drawn(tmp_path, cases):
    """Feed *cases* to the served page; returns (one result per case, the tile readout)."""
    ensure_playwright_browser()
    feed = tmp_path / "frames.json"
    feed.write_text(json.dumps(cases), encoding="utf-8")
    finished = subprocess.run([sys.executable, str(HARNESS), "--probe", str(feed)],
                              capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert finished.returncode == 0, finished.stderr[-4000:]
    lines = [line for line in finished.stdout.splitlines() if line.startswith("[")]
    assert lines, finished.stdout[-4000:]
    drawn = json.loads(lines[-1])
    assert len(drawn) == len(cases) + 1, drawn
    return drawn[:-1], drawn[-1]


def _wire_track(**fields) -> dict:
    """One track in the form ``RadarService.track_payload`` sends it."""
    row = {"id": 1, "x": -120000, "z": 520000, "hdg": 48, "c": "#58a6ff",
           "k": "air", "cat": "air", "s": "blue", "n": "VIPER 11", "g": "Viper", "p": "Ghostrider"}
    row.update(fields)
    return row


def _drawn_frame(*rows) -> dict:
    return {"e": 5, "st": LIVE, "age": 0.4, "k": True, "u": list(rows), "g": [], "w": []}


def _dots(svg: str) -> list[str]:
    """The trail dots of one overlay: the only circles that carry no class of their own.

    A click target, an airfield mark and a bullseye ring are all circles too, and each names itself
    so this counts the trail alone.
    """
    return [tag for tag in re.findall(r"<circle[^>]*>", svg) if "class=" not in tag]


def test_the_strip_says_connected_only_when_tacview_is_feeding(tmp_path):
    """The socket opens for a server that is not even running: a strip that calls that "connected"
    tells the reader their telemetry is arriving while they look at a still picture."""
    live = _drawn_frame()
    idle = dict(_drawn_frame(), st="tacview off", u=[])
    (a, b), _tiles = _drawn(tmp_path, [{"frame": live}, {"frame": idle}])
    assert a["status"]["word"] == "CONNECTED"
    assert a["status"]["sub"] == "tacview live"
    assert b["status"]["word"] == "NO TACVIEW"
    assert b["status"]["sub"] == "tacview export off in the mission"


def test_the_strip_names_the_switch_that_is_off(tmp_path):
    """"tacview off" beside a server whose Tacview is on is an answer nobody can act on: the strip
    has to say whether it is the radar service, the mission's export, or the server being down."""
    cases = [dict(_drawn_frame(), st="radar off", u=[]),
             dict(_drawn_frame(), st="offline", u=[])]
    (a, b), _tiles = _drawn(tmp_path, [{"frame": c} for c in cases])
    assert a["status"]["sub"] == "radar service off in radar.yaml"
    assert b["status"]["word"] == "OFFLINE"
    assert b["status"]["sub"] == "server not running"


def test_a_track_without_speed_or_altitude_draws_no_zero(tmp_path):
    """An absent field is a dash: a fighter with no speed must never read as a stopped aircraft."""
    absent = _drawn_frame(_wire_track(id=1, n="SHADOW 99", alt=None, spd=None))
    present = _drawn_frame(_wire_track(id=2, alt=24500, spd=420))
    (missing, complete), tiles = _drawn(tmp_path, [{"frame": absent, "open": 1},
                                                   {"frame": present, "open": 2}])

    assert tiles["tiles"]["loaded"] > 0, "the probe rendered no tile at all"
    assert "0 kt" not in missing["svg"], missing["svg"]
    assert "0 ft" not in missing["svg"], missing["svg"]
    assert "0 kt" not in missing["card"], missing["card"]
    assert "Mach 0.00" not in missing["card"], missing["card"]
    assert ABSENT in missing["card"], "the hover card does not say the value is absent"
    assert "000" not in missing["card"], "an absent heading reads as 000 degrees"

    # the positive control: the same renderer does print a number when the wire carries one
    assert "420 kt" in complete["svg"], complete["svg"]
    assert "FL245" in complete["svg"], "the icon prints a flight level, not the exact feet"
    assert "0.70" in complete["card"], complete["card"]


def test_the_map_is_north_up_and_east_right(tmp_path):
    """DCS x is northing and z is easting. Swapped, the page still draws a coastline — the wrong one,
    rotated a quarter turn, which is exactly what a human notices first."""
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame()}])
    axes = drawn["axes"]
    assert axes["east"]["x"] > axes["origin"]["x"] + 1, "east is not to the right"
    assert abs(axes["east"]["y"] - axes["origin"]["y"]) < 1, "east moved up or down"
    assert axes["north"]["y"] < axes["origin"]["y"] - 1, "north is not up"
    assert abs(axes["north"]["x"] - axes["origin"]["x"]) < 1, "north moved left or right"


def test_a_wire_trail_draws_dots_and_a_moving_track_draws_a_velocity_line(tmp_path):
    trail = [[-122007, 517771], [-124683, 514799], [-127359, 511827]]
    moving = _drawn_frame(_wire_track(id=1, spd=420, t=trail))
    parked = _drawn_frame(_wire_track(id=2, n="SHADOW 99", spd=None, t=[]))
    (drawn, still), _tiles = _drawn(tmp_path, [{"frame": moving}, {"frame": parked}])

    assert len(_dots(drawn["svg"])) == len(trail), drawn["svg"]
    assert 'class="vv"' in drawn["svg"], "a moving track drew no velocity vector"
    assert _dots(still["svg"]) == [], "a track with no trail drew dots"
    assert 'class="vv"' not in still["svg"], "a track with no speed drew a velocity vector"


# ------------------------------------------------------------------ the running mission's bullseye

@pytest.mark.asyncio
async def test_the_bullseye_comes_from_the_running_mission_not_the_next_one(tmp_path):
    """``get_current_mission_file()`` falls back to the next entry in the server's mission list when
    the running mission has no path of its own. That is a guess about the future: it answers with a
    mission nobody has loaded, whose bullseye belongs to another map."""
    from types import SimpleNamespace

    from services.webservice.pages import site_radar as page

    queued = tmp_path / "HoundElint_demo.miz"
    with zipfile.ZipFile(queued, "w") as archive:
        archive.writestr("mission", 'mission = { coalition = { blue = { bullseye = '
                                   '{ y = 617414, x = -291014 } } } }')

    running = SimpleNamespace(filename="")            # DCS named no file for what is running
    server = SimpleNamespace(name="s1", current_mission=running,
                             get_current_mission_file=lambda: queued)
    assert await page._bullseyes_of(server) == {}


@pytest.mark.asyncio
async def test_the_bullseye_is_read_from_the_file_dcs_named(tmp_path):
    from types import SimpleNamespace

    from services.webservice.pages import site_radar as page

    miz = tmp_path / "takeoff-test.miz"
    with zipfile.ZipFile(miz, "w") as archive:
        archive.writestr("mission", 'mission = { coalition = { blue = { bullseye = '
                                   '{ y = 617414, x = -291014 } } } }')
    server = SimpleNamespace(name="s1", current_mission=SimpleNamespace(filename=str(miz)))
    assert await page._bullseyes_of(server) == {"blue": {"x": -291014.0, "z": 617414.0}}


def test_the_tile_and_stream_addresses_name_their_server():
    """A site can carry several servers, and tiles and frames are per server. Without the name both
    fall back to the site's FIRST server: a Persian Gulf mission drawn over a Caucasus base map,
    with its own airfields on top."""
    from types import SimpleNamespace

    from services.webservice.pages import site_radar as page

    href = page._for_server("/radar/tiles", SimpleNamespace(name="Special K - Development"))
    assert href == "/radar/tiles?server=Special%20K%20-%20Development"
    assert page._for_server("/radar/tiles", None) == "/radar/tiles"
    assert page._for_server("/radar/tiles", SimpleNamespace(name="")) == "/radar/tiles"


def test_a_tile_address_carries_its_theatre_and_recipe():
    """Tiles are served as cacheable, and one server can load another map without its address
    changing — so the address itself has to name the map, or the browser keeps the old coast under
    the new airfields."""
    web = Path(__file__).resolve().parents[1] / "services" / "webservice"
    js = (web / "static" / "site-radar.js").read_text(encoding="utf-8")
    assert "theatreKey(BOOT.extent && BOOT.extent.theatre)" in js
    assert "encodeURIComponent((BOOT.extent && BOOT.extent.recipe) || 0)" in js
    # a year-long cache outlives the map it describes
    assert "max-age=31536000" not in (web / "pages" / "site_radar.py").read_text(encoding="utf-8")


def test_a_symbol_can_be_pointed_at(tmp_path):
    """``.sc-ov`` ignores the pointer so a pan can start on the map underneath. The hit area is the
    one part that takes it back, and without that nothing on the map is hoverable or clickable."""
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(_wire_track(id=1, cs="COBRA 11"))}])
    assert drawn["hit"] == "all"


def test_each_class_draws_its_own_symbol(tmp_path):
    """A tank, a ship and a fighter were drawn with one symbol because the page read the model name
    where the class belongs. Three classes, three shapes — in the real renderer, not in a mock."""
    rows = [_wire_track(id=1, cat="air"), _wire_track(id=2, cat="ship"),
            _wire_track(id=3, cat="ground"), _wire_track(id=4, cat="rotary")]
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(*rows)}])
    svg = drawn["svg"]
    assert 'class="sym" d="M0,-8.4' in svg                     # aircraft: a chevron
    assert '<circle class="sym"' in svg                        # rotary: a rotor disc
    assert '<rect class="sym"' in svg                          # ground: a box
    assert 'L8.8,0' in svg                                     # ship: its own hull shape


def test_a_failed_stream_is_reopened_instead_of_left_reconnecting():
    """An EventSource retries a broken CONNECTION itself, but a non-200 response — a restarting bot,
    a proxy's 502 — kills the stream permanently, and the page then sat on RECONNECTING forever."""
    js = (Path(__file__).resolve().parents[1] / "services" / "webservice" / "static"
          / "site-radar.js").read_text(encoding="utf-8")
    assert "function scheduleRetry()" in js
    assert "source.close()" in js, "a failing stream must be closed before it is replaced"
    assert "retryMs = Math.min(Math.round(retryMs * 2), 15000)" in js, "no backoff, no recovery"
    assert "retryMs = 1500;" in js, "a recovered stream keeps its deadline, not its backoff"


def test_a_symbol_answers_the_pointer_with_its_card(tmp_path):
    """The overlay ignores the pointer so a pan can start on the map; the hit area takes it back.
    Checked by asking the real browser what sits under the symbol and whether the card opened."""
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(_wire_track(id=7, n="COBRA 11"))}])
    pointer = drawn["pointer"]
    assert pointer["hit"], "no symbol was drawn to point at"
    assert pointer["under"] == "hit", f"the pointer lands on {pointer['under']}, not the hit area"
    assert pointer["hovered"], "the card did not open on the symbol"
    assert "COBRA 11" in pointer["text"], pointer["text"]


def test_the_icon_prints_a_flight_level_and_the_card_the_exact_altitude(tmp_path):
    """A controller reads FL250, not 24,500 ft: the icon prints the level, the card keeps the feet."""
    row = _wire_track(id=1, alt=24500, spd=420)
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(row), "open": 1}])
    assert "FL245" in drawn["svg"]
    assert "24,500 ft" in drawn["card"]


def test_an_ai_unit_does_not_claim_a_pilot(tmp_path):
    """An AI aircraft carries its own unit name in the export's ``Pilot`` field."""
    row = _wire_track(id=2, n="CHEVY 21", p="CHEVY 21", alt=20000, spd=300)
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(row), "open": 2}])
    assert "Pilot" not in drawn["card"]
    assert "CHEVY 21" in drawn["card"]


def test_the_side_is_named_by_its_colour_not_by_a_claimed_coalition(tmp_path):
    """A controller signed in with no coalition cannot be told FRIENDLY from HOSTILE."""
    row = _wire_track(id=3, s="red", n="BANDIT 01", alt=18000, spd=310)
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(row), "open": 3}])
    assert "RED" in drawn["card"]
    assert "HOSTILE" not in drawn["card"]




def test_the_card_names_a_side_only_when_a_controller_grant_tells_it(tmp_path):
    """With a blue or red controller grant the card says FRIENDLY or HOSTILE; without one the only
    thing known about a track is its colour."""
    row = _wire_track(id=4, cs="VIPER 21", ty="F-16C", alt=24000, spd=420)
    row["fo"] = "friendly"
    (granted,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(row), "open": 4}])
    assert "FRIENDLY" in granted["card"]


def test_the_card_lists_ground_speed_and_vertical_speed(tmp_path):
    row = _wire_track(id=5, cs="VIPER 21", ty="F-16C", alt=24000, spd=420)
    row["vs"] = 500
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(row), "open": 5}])
    assert "GS" in drawn["card"] and "420 kt" in drawn["card"]
    assert "+500 fpm" in drawn["card"]
    assert "FL240" in drawn["card"]


def test_the_label_never_prints_a_class_word(tmp_path):
    """``FixedWing`` under a fighter repeats what the symbol already says."""
    row = _wire_track(id=6, cat="air", ty="", alt=8500, spd=250)
    (drawn,), _tiles = _drawn(tmp_path, [{"frame": _drawn_frame(row)}])
    assert "FixedWing" not in drawn["svg"]
    assert "FL85" in drawn["svg"]


# ------------------------------------------------------------------------------- the measurement line
#
# The overlay's measurement line is driven with REAL mouse events in headless Chromium: the page,
# its sheet and its stream are served by the harness at ``services/radar/cli/render_page.py`` (the
# module is imported, never modified). Each pin reads the computed styles and ``window.__scope``
# state off the live page after the genuine gesture, not a synthesised call.

INTERACTION_PROBE = r'''import importlib.util, json, sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("radar_render_harness", sys.argv[1])
harness = importlib.util.module_from_spec(spec)
spec.loader.exec_module(harness)

from playwright.sync_api import sync_playwright

steps = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))

EMPTY_JS = """() => {
  const s = document.getElementById('scope').getBoundingClientRect();
  for (let j = 0.15; j <= 0.85; j += 0.05) {
    for (let i = 0.15; i <= 0.85; i += 0.05) {
      const x = s.left + s.width * i, y = s.top + s.height * j;
      const el = document.elementFromPoint(x, y);
      if (el && el.id === 'scope') return {x: x, y: y};
    }
  }
  return null;
}"""
HIT_JS = """(id) => {
  const h = document.querySelector('#overlay .hit[data-id="' + String(id) + '"]');
  if (!h) return null;
  const r = h.getBoundingClientRect();
  return {x: r.left + r.width / 2, y: r.top + r.height / 2};
}"""
STYLE_JS = """(sel) => {
  const el = document.querySelector(sel);
  if (!el) return null;
  const cs = getComputedStyle(el);
  return { stroke: cs.stroke, strokeWidth: cs.strokeWidth, fill: cs.fill,
           strokeDasharray: cs.strokeDasharray, opacity: cs.opacity,
           fontFamily: cs.fontFamily, fontSize: cs.fontSize };
}"""
STATE_JS = r"""() => {
  const card = document.getElementById('card');
  return {
    link: window.__scope.link(),
    card_visible: !!(card && !card.hidden),
    card_text: card ? card.textContent.replace(/\s+/g, ' ').trim() : ''
  };
}"""
LAB_JS = """() => {
  const n = document.querySelector('.lnklab');
  return n ? n.textContent : null;
}"""

def hit_center(page, tid):
    pt = page.evaluate(HIT_JS, tid)
    if not pt:
        raise RuntimeError("no hit area for track %s" % tid)
    return pt

def empty_point(page):
    pt = page.evaluate(EMPTY_JS)
    if not pt:
        raise RuntimeError("no empty map point found")
    return pt

def state(page):
    return page.evaluate(STATE_JS)

server, base = harness.serve(harness.build_app("optview_all"))
results = []
try:
    with sync_playwright() as play:
        browser = play.chromium.launch()
        page = browser.new_page(viewport={"width": 1920, "height": 1400})
        page.goto(base + "/radar", wait_until="load")
        page.wait_for_function("window.__scope !== undefined", timeout=15000)
        page.wait_for_timeout(400)
        page.evaluate("(f) => window.__scope.feed(f)", harness.KEYFRAME)
        page.wait_for_timeout(300)
        for step in steps:
            act = step["action"]
            if act in ("link", "mid_drag"):
                a = hit_center(page, step["from"])
                target = step.get("to")
                b = hit_center(page, target) if target is not None else {
                    "x": a["x"] + 120, "y": a["y"] + 60}
                page.mouse.move(a["x"], a["y"])
                page.mouse.down()
                mx = (a["x"] + b["x"]) / 2
                my = (a["y"] + b["y"]) / 2
                page.mouse.move(mx, my, steps=4)
                page.wait_for_timeout(30)
                rubber = page.evaluate(STYLE_JS, ".lnkrubber")
                if act == "mid_drag":
                    page.mouse.up()
                    page.wait_for_timeout(60)
                    page.keyboard.press("Escape")
                    results.append({"action": act, "rubber": rubber, "state": state(page)})
                    continue
                page.mouse.move(b["x"], b["y"], steps=4)
                page.mouse.up()
                page.wait_for_timeout(60)
                results.append({
                    "action": act,
                    "mid_rubber": rubber,
                    "state": state(page),
                    "lnkline": page.evaluate(STYLE_JS, ".lnkline"),
                    "lnkend": page.evaluate(STYLE_JS, ".lnkend"),
                    "lnklab": page.evaluate(STYLE_JS, ".lnklab"),
                    "lab_text": page.evaluate(LAB_JS),
                })
            elif act == "pan":
                p = empty_point(page)
                page.mouse.move(p["x"], p["y"])
                page.mouse.down()
                page.mouse.move(p["x"] + step.get("dx", 80), p["y"] + step.get("dy", 0), steps=6)
                page.mouse.up()
                page.wait_for_timeout(60)
                results.append({"action": act, "state": state(page)})
            elif act == "click_map":
                p = empty_point(page)
                page.mouse.click(p["x"], p["y"])
                page.wait_for_timeout(60)
                results.append({"action": act, "state": state(page)})
            elif act == "click_hit":
                c = hit_center(page, step["id"])
                page.mouse.click(c["x"], c["y"])
                page.wait_for_timeout(60)
                results.append({"action": act, "state": state(page)})
            elif act == "escape":
                page.keyboard.press("Escape")
                page.wait_for_timeout(30)
                results.append({"action": act, "state": state(page)})
            elif act == "boxzoom":
                p = empty_point(page)
                page.keyboard.down("Shift")
                page.mouse.move(p["x"], p["y"])
                page.mouse.down()
                page.mouse.move(p["x"] + step.get("dx", 140), p["y"] + step.get("dy", 110), steps=6)
                page.mouse.up()
                page.keyboard.up("Shift")
                page.wait_for_timeout(60)
                results.append({"action": act, "state": state(page)})
            else:
                raise RuntimeError("unknown action %s" % act)
        browser.close()
finally:
    server.should_exit = True
print(json.dumps(results))
'''


def _interact(tmp_path, steps):
    """Run *steps* against the real served page with real mouse events; one result per step."""
    ensure_playwright_browser()
    steps_file = tmp_path / "steps.json"
    steps_file.write_text(json.dumps(steps), encoding="utf-8")
    script = tmp_path / "interaction_probe.py"
    script.write_text(INTERACTION_PROBE, encoding="utf-8")
    finished = subprocess.run([sys.executable, str(script), str(HARNESS), str(steps_file)],
                              capture_output=True, text=True, encoding="utf-8", timeout=300)
    assert finished.returncode == 0, finished.stderr[-4000:]
    lines = [line for line in finished.stdout.splitlines() if line.startswith("[")]
    assert lines, finished.stdout[-4000:]
    return json.loads(lines[-1])


def test_the_measurement_line_paints_and_its_label_is_not_black(tmp_path):
    """A link made by press-drag-release between two hit areas draws with the scope's ink."""
    (made,) = _interact(tmp_path, [{"action": "link", "from": 1, "to": 2}])
    assert made["state"]["link"] == {"a": "1", "b": "2"}, made["state"]
    assert made["lnkline"] is not None, "the measurement line did not draw"
    assert made["lnkline"]["stroke"] != "none", made["lnkline"]
    assert made["lnkline"]["fill"] == "none", made["lnkline"]
    assert made["lnkline"]["strokeDasharray"] != "none", "the line is not dashed"
    assert made["lnkend"] is not None and made["lnkend"]["stroke"] != "none", made["lnkend"]
    assert made["lnkend"]["fill"] == "none", made["lnkend"]
    assert made["lnklab"] is not None, "the measurement label did not draw"
    assert made["lnklab"]["fill"] != "rgb(0, 0, 0)", made["lnklab"]
    assert made["lnklab"]["fontSize"] == "10.5px", made["lnklab"]
    assert made["lab_text"], "the label carries no bearing or distance"


def test_the_rubber_band_paints_while_drawing_a_link(tmp_path):
    """Mid-drag the rubber band exists and carries a stroke."""
    (mid,) = _interact(tmp_path, [{"action": "mid_drag", "from": 1, "to": 2}])
    assert mid["rubber"] is not None, "no rubber band while dragging a link"
    assert mid["rubber"]["stroke"] != "none", mid["rubber"]
    assert mid["rubber"]["fill"] == "none", mid["rubber"]


def test_a_pan_drag_on_empty_map_leaves_the_link_intact(tmp_path):
    """A press-move-release pan on open map is not a click on open map."""
    made, panned = _interact(tmp_path, [
        {"action": "link", "from": 1, "to": 2},
        {"action": "pan", "dx": 80, "dy": 0},
    ])
    assert made["state"]["link"] == {"a": "1", "b": "2"}, made["state"]
    assert panned["state"]["link"] == {"a": "1", "b": "2"}, "a pan drag cleared the measurement line"


def test_a_plain_click_on_open_map_still_clears_the_link(tmp_path):
    made, clicked = _interact(tmp_path, [
        {"action": "link", "from": 1, "to": 2},
        {"action": "click_map"},
    ])
    assert made["state"]["link"] == {"a": "1", "b": "2"}, made["state"]
    assert clicked["state"]["link"] is None, "a plain click on open map did not clear the link"


def test_escape_still_clears_the_measurement_line(tmp_path):
    made, escaped = _interact(tmp_path, [
        {"action": "link", "from": 1, "to": 2},
        {"action": "escape"},
    ])
    assert made["state"]["link"] == {"a": "1", "b": "2"}, made["state"]
    assert escaped["state"]["link"] is None, "Escape did not clear the measurement line"


def test_a_plain_click_pins_a_card_and_a_pan_keeps_it_pinned(tmp_path):
    clicked, panned = _interact(tmp_path, [
        {"action": "click_hit", "id": 1},
        {"action": "pan", "dx": 80, "dy": 0},
    ])
    assert clicked["state"]["card_visible"], "a plain click on a contact did not pin its card"
    assert "VIPER 11" in clicked["state"]["card_text"], clicked["state"]
    assert panned["state"]["card_visible"], "a pan drag unpinned the card"


def test_a_shift_box_zoom_release_leaves_the_link_intact(tmp_path):
    made, zoomed = _interact(tmp_path, [
        {"action": "link", "from": 1, "to": 2},
        {"action": "boxzoom", "dx": 140, "dy": 110},
    ])
    assert made["state"]["link"] == {"a": "1", "b": "2"}, made["state"]
    assert zoomed["state"]["link"] == {"a": "1", "b": "2"}, "a box-zoom release cleared the link"
