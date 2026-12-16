"""Render the radar page over HTTP against the real application and the baked tile set.

The page is only provable through its own routes: the base is fetched per tile from
``/radar/tiles/<level>/<tx>/<ty>``, the picture arrives on ``/radar/stream`` as Server-Sent Events,
and the sheet and script come from ``/static``. So this harness boots the real app
(``create_app`` + ``install_shell``) with the radar service stubbed, points its tile root at the
bake in ``<install>/radar``, serves it on a loopback port and drives Chromium against that
URL. Nothing is inlined and no markup is invented.

    ./venv/bin/python services/radar/cli/render_page.py
    ./venv/bin/python services/radar/cli/render_page.py --probe frames.json

``--probe`` feeds the page one or more synthetic frames through its own ``window.__scope`` hook and
prints the markup the page produced (overlay SVG, hover card, tile readout) as one JSON document —
the fixture the pins in ``tests/test_radar_page.py`` read instead of a screenshot.
"""
from __future__ import annotations

import argparse
import base64
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import types
import zipfile
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
sys.path.insert(0, str(REPO / "tests"))

from conftest import create_app, install_shell  # noqa: E402
from core.services.registry import ServiceRegistry  # noqa: E402
from core.utils.helper import ThreadSafeDict  # noqa: E402
from services.radar.grid import tile_path, write_manifest  # noqa: E402
from services.radar.service import RadarService, LIVE  # noqa: E402

#: The bake the tile route serves: ``<root>/<theatre>/<level>/<tx>/<ty>.png``.
TILES = REPO / "radar"

#: 1x1 transparent PNG. A probe asserts that the base layer LOADED, never what it depicts, so a
#: synthesized tile pins the mechanism on a machine that has no bake (a fresh clone, CI).
_ONE_PIXEL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


def probe_tiles() -> Path:
    """The tile root a probe serves: the real bake when it is there, else stand-in tiles.

    Stand-ins are written for every address of every level the Caucasus manifest lists, into a
    temporary root, so a machine without a bake (a fresh clone, CI) still exercises the base layer.
    """
    if (TILES / "caucasus").is_dir():
        # a real bake is the best probe; it carries the tiles every address needs
        from radar_fixtures import PROBE_MANIFEST as _probe

        if not (TILES / "caucasus" / "manifest.json").is_file():
            write_manifest(TILES, _probe)
        return TILES
    root = Path(tempfile.mkdtemp(prefix="radar-probe-"))
    # a probe needs a valid manifest and a tile at every level, never a real map; the manifest is
    # the Caucasus one built from its own airfields, so the frames' coordinates land on the grid
    from radar_fixtures import PROBE_MANIFEST

    manifest = PROBE_MANIFEST
    write_manifest(root, manifest)
    for level in manifest["levels"]:
        for tx in range(2 ** level):
            for ty in range(2 ** level):
                where = tile_path(root, manifest, level, tx, ty)
                where.parent.mkdir(parents=True, exist_ok=True)
                where.write_bytes(_ONE_PIXEL_PNG)
    return root

#: Where the shots land.
OUT = Path.home() / ".hermes" / "cache" / "scratch" / "radar-page-verify" / "renders"

#: The site this harness serves: the public site with the radar page in its menu.
SITE = {
    "sites": {
        "root": {
            "slug": "",
            "branding": {"title": "DCSServerBot"},
            "nav": ["overview", "leaderboard", "squadrons", "players", "radar"],
        }
    }
}

#: One keyframe over the Krasnodar/Maykop area of Caucasus, in DCS metres, chosen so the page's
#: opening fit (the whole 1048 km square) has every track on screen. ``spd`` is the optional wire
#: field the page draws a velocity vector from; track 9 carries neither speed nor altitude on purpose.
KEYFRAME = {
    "e": 5, "st": LIVE, "age": 0.4, "k": True, "g": [], "w": [],
    "u": [
        {"id": 1, "x": -120000, "z": 420000, "alt": 24500, "spd": 420, "hdg": 48,
         "c": "#58a6ff", "k": "air", "s": "blue", "n": "VIPER 11", "g": "Viper", "p": "Ghostrider",
         "t": [[-122007, 417771], [-124683, 414799], [-127359, 411827], [-130035, 408855]]},
        {"id": 2, "x": -180000, "z": 380000, "alt": 31000, "spd": 505, "hdg": 75,
         "c": "#58a6ff", "k": "air", "s": "blue", "n": "HORNET 21", "g": "Hornet", "p": "Hellfire",
         "t": [[-181295, 375170], [-182331, 371306], [-183367, 367442]]},
        {"id": 3, "x": -240000, "z": 400000, "alt": 800, "spd": 120, "hdg": 265,
         "c": "#58a6ff", "k": "rotary", "s": "blue", "n": "APACHE 51", "g": "Apache", "p": "Bones",
         "t": [[-239826, 401992], [-239564, 404980]]},
        {"id": 4, "x": -30000, "z": 350000, "alt": 0, "hdg": 95,
         "c": "#58a6ff", "k": "ground", "s": "blue", "n": "ARMOR 61", "g": "Armor", "p": "Steel",
         "t": []},
        {"id": 5, "x": 20000, "z": 450000, "alt": 28000, "spd": 470, "hdg": 215,
         "c": "#f85149", "k": "air", "s": "red", "n": "FLANKER 01", "g": "Flanker", "p": "Kite",
         "t": [[23276, 452296], [26552, 454592]]},
        {"id": 6, "x": -90000, "z": 330000, "alt": 22000, "spd": 380, "hdg": 240,
         "c": "#f85149", "k": "air", "s": "red", "n": "FULCRUM 05", "g": "Fulcrum", "p": "Rook",
         "t": [[-88500, 332598], [-86500, 336062]]},
        {"id": 7, "x": -60000, "z": 280000, "alt": 0, "hdg": 300,
         "c": "#f85149", "k": "ground", "s": "red", "n": "SA-11", "g": "SAM", "p": "Track",
         "t": []},
        {"id": 8, "x": 60000, "z": 400000, "alt": 12000, "spd": 300, "hdg": 250,
         "c": "#8b98a8", "k": "air", "s": "neutral", "n": "CARGO 91", "g": "Cargo", "p": "Charter",
         "t": [[61368, 403760], [63078, 408460]]},
        {"id": 9, "x": -150000, "z": 460000, "hdg": 10,
         "c": "#58a6ff", "k": "air", "s": "blue", "n": "SHADOW 99", "g": "Shadow", "p": "Void",
         "t": []},
    ],
}


# ------------------------------------------------------------------------------------ the doubles

def _mission(options_view: str = "optview_all") -> types.SimpleNamespace:
    return types.SimpleNamespace(name="OPERATION COASTAL SHIELD", map="Caucasus",
                                mission_time=8076, options_view=options_view,
                                options_view_extended=None)


def _bullseye_miz() -> Path:
    """A mission carrying both coalitions' bullseyes, near the Caucasus coast the probe draws.

    The page reads the bullseye out of the running mission's ``.miz``, so the harness hands it a
    real one: a stand-in in the model would prove the template and nothing past it.
    """
    path = Path(tempfile.gettempdir()) / "radar-probe-bullseye.miz"
    mission = """mission =
{
    ["coalition"] =
    {
        ["blue"] = { ["bullseye"] = { ["y"] = 415000, ["x"] = -150000 }, ["name"] = "blue" },
        ["red"] = { ["bullseye"] = { ["y"] = 520000, ["x"] = 60000 }, ["name"] = "red" },
    },
}
"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mission", mission)
    return path


def _server(options_view: str = "optview_all") -> types.SimpleNamespace:
    async def mission_file() -> str:
        return str(_bullseye_miz())

    return types.SimpleNamespace(name="Caucasus Training", locals={}, status=None,
                                 current_mission=_mission(options_view),
                                 get_current_mission_file=mission_file,
                                 players={"a": 1, "b": 2, "c": 3})


class _Bus:
    def __init__(self, options_view: str = "optview_all"):
        self.apool = None
        self.servers = ThreadSafeDict({"Caucasus Training": _server(options_view)})


class _Frame:
    def __init__(self, payload: dict):
        self.payload = payload


class _Service:
    """Answers the harness keyframe on every pull: a keyframe is what the page paints first."""

    async def frame_for(self, server, *, keyframe=False):
        return _Frame(dict(KEYFRAME))


def build_app(options_view: str = "optview_all", anonymous: str = "allies"):
    """The real application, stubbed at its two seams and pointed at the bake.

    ``anonymous`` is the site's ``viewers.anonymous`` floor: ``allies`` is what a community sets to
    let a visitor see the picture on a mission that shows everything (``map`` is the default and
    draws no track at all).
    """
    from services.servicebus import ServiceBus

    ServiceRegistry._singletons.clear()
    ServiceRegistry._singletons[ServiceBus] = _Bus(options_view)
    ServiceRegistry._singletons[RadarService] = _Service()
    app = create_app()
    install_shell(app, node=types.SimpleNamespace(master=True, config_dir=str(Path.home())),
                  config=SITE)
    app.state.webui_radar_tiles = probe_tiles()
    app.state.webui_radar_settings = {"viewers": {"anonymous": anonymous}}
    return app


def serve(app) -> tuple[Any, str]:
    """Serve *app* on a free loopback port; returns the server handle and its base URL."""
    import uvicorn

    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning", access_log=False))
    threading.Thread(target=server.run, daemon=True).start()
    deadline = time.monotonic() + 30
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    if not server.started:
        raise RuntimeError("the application did not start")
    return server, f"http://127.0.0.1:{port}"


# ------------------------------------------------------------------------------------ the browser

def _report(page) -> dict:
    """What one shot shows, read off the page rather than off the file name."""
    return page.evaluate("""() => {
      
      return {
        url: location.href,
        viewport: [window.innerWidth, window.innerHeight],
        boot: document.getElementById('scope').dataset.boot,
        mission: document.getElementById('mission-name').textContent.trim(),
        overlay: document.getElementById('overlay').getAttribute('viewBox'),
        tiles: window.__scope ? window.__scope.tiles() : null,
        tracks: document.querySelectorAll('#overlay .trk').length,
        trails: document.querySelectorAll('#overlay .trk circle').length,
        velocity: document.querySelectorAll('#overlay .vv').length,
        chevrons: document.querySelectorAll('#overlay path.sym').length,
        labels: [...document.querySelectorAll('#overlay .lb2')].slice(0, 4).map((n) => n.textContent),
        card: document.getElementById('card').hidden ? '' :
              document.getElementById('card').textContent.replace(/\\s+/g, ' ').trim(),
        state: document.getElementById('st-state').textContent.replace(/\\s+/g, ' ').trim(),
        fog: document.getElementById('st-fog').textContent.trim(),
        strip: document.getElementById('st-tracks').textContent.trim(),
      };
    }""")


#: The two variants: the live picture (a mission that shows everything, a public-visitor floor)
#: and the fog picture (a mission capped at allies, so a visitor receives no track at all). Each is
#: served by its OWN process: the service registry is process-wide, so two apps in one interpreter
#: would share one server registry and the second stub would answer the first app's stream.
VARIANTS = {
    "live": {"options_view": "optview_all", "anonymous": "allies",
             "sizes": ((1920, 1080), (1280, 800))},
    "fog": {"options_view": "optview_allies", "anonymous": "map",
            "sizes": ((1920, 1080),)},
}


def shots(play, variant: str) -> list[dict]:
    """Take this variant's shots: default, hover card and the zoom, plus the fog string."""
    OUT.mkdir(parents=True, exist_ok=True)
    plan = VARIANTS[variant]
    taken: list[dict] = []
    server, base = serve(build_app(plan["options_view"], anonymous=plan["anonymous"]))
    try:
        browser = play.chromium.launch()
        for width, height in plan["sizes"]:
            page = browser.new_page(viewport={"width": width, "height": height})
            page.goto(f"{base}/radar", wait_until="load")
            page.wait_for_function("window.__scope !== undefined", timeout=15000)
            page.wait_for_timeout(600)
            cases = [("default", None)]
            if variant == "live":
                cases = [("default", None), ("hover", "hover"), ("zoom", "zoom")]
                if width == 1280:
                    cases = [("default", None), ("hover", "hover")]
            for name, action in cases:
                if action == "hover":
                    page.evaluate("() => window.__scope.hover(1)")
                elif action == "zoom":
                    page.evaluate("() => window.__scope.camera(-120000, 420000, 0.3)")
                page.wait_for_timeout(500)
                shot = OUT / f"radar-{width}x{height}-{variant}-{name}.png"
                page.screenshot(path=str(shot))
                taken.append({"shot": str(shot), "case": f"{variant}/{name}", **_report(page)})
            page.close()
        browser.close()
    finally:
        server.should_exit = True
    return taken


PROBE_JS = """(cases) => {
  const out = [];
  for (const c of cases) {
    window.__scope.feed(c.frame);
    let card = '';
    if (c.open != null) {
      window.__scope.hover(c.open);
      card = document.getElementById('card').innerHTML;
      window.__scope.hover(null);
    }
    out.push({
      svg: document.getElementById('overlay').innerHTML,
      card: card,
      tracks: document.getElementById('st-tracks').textContent.trim(),
      // does a symbol actually answer the pointer? the overlay ignores it by design, and a hover
      // that never reaches the card is the one bug a screenshot cannot show
      pointer: (function () {
        var hit = document.querySelector('#overlay .hit');
        if (!hit) return { hit: false };
        var r = hit.getBoundingClientRect();
        var cx = r.left + r.width / 2, cy = r.top + r.height / 2;
        var at = document.elementFromPoint(cx, cy);
        hit.dispatchEvent(new MouseEvent('mousemove', { bubbles: true, clientX: cx, clientY: cy }));
        var card = document.getElementById('card');
        hit.dispatchEvent(new MouseEvent('click', { bubbles: true, clientX: cx, clientY: cy }));
        return { hit: true,
                 under: at ? (at.getAttribute('class') || at.tagName) : null,
                 hovered: !!(card && !card.hidden),
                 text: card ? card.textContent.replace(/\s+/g, ' ').slice(0, 60) : '' };
      })(),
      // whether a symbol can actually be pointed at: the overlay itself ignores the pointer
      hit: (function () {
        var h = document.querySelector('#overlay .hit');
        return h ? getComputedStyle(h).pointerEvents : null;
      })(),
      // the strip's own words: CONNECTED must mean the Tacview feed, not the page's socket
      status: (function () {
        var st = document.getElementById('st-state');
        return { word: st.querySelector('.word').textContent,
                 sub: st.querySelector('.sub').textContent };
      })(),
      // the axes, as pixels: a transposed map still draws a picture, it just draws it wrong
      axes: (function () {
        var m = window.__scope.math();
        return { origin: m.here(0, 0), east: m.here(0, 100000), north: m.here(100000, 0) };
      })(),
    });
  }
  out.push({tiles: window.__scope.tiles()});
  return out;
}"""


def probe(play, cases: list[dict]) -> list[dict]:
    """Feed *cases* to the page's own hook over HTTP and return the markup it drew."""
    server, base = serve(build_app("optview_all"))
    try:
        browser = play.chromium.launch()
        # tall enough that the whole Caucasus band the fixtures sit in is on screen: a probe that
        # frames the page out of its own fixtures proves nothing about drawing them
        page = browser.new_page(viewport={"width": 1920, "height": 1400})
        page.goto(f"{base}/radar", wait_until="load")
        page.wait_for_function("window.__scope !== undefined", timeout=15000)
        page.wait_for_timeout(400)
        drawn = page.evaluate(PROBE_JS, cases)
        browser.close()
    finally:
        server.should_exit = True
    return drawn


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--probe", metavar="FRAMES", help="a JSON file of {frame, open} cases")
    parser.add_argument("--variant", choices=tuple(VARIANTS), help="one variant, in its own process")
    args = parser.parse_args(argv[1:])

    if args.probe:
        from playwright.sync_api import sync_playwright

        cases = json.loads(Path(args.probe).read_text(encoding="utf-8"))
        with sync_playwright() as play:
            print(json.dumps(probe(play, cases)))
        return 0

    if args.variant:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as play:
            print(json.dumps(shots(play, args.variant)))
        return 0

    # one process per variant: the service registry that answers the stream is process-wide
    taken: list[dict] = []
    for variant in VARIANTS:
        finished = subprocess.run([sys.executable, str(Path(__file__).resolve()),
                                   "--variant", variant],
                                  capture_output=True, text=True, encoding="utf-8")
        if finished.returncode != 0:
            sys.stderr.write(finished.stderr or finished.stdout)
            return finished.returncode
        payload = [line for line in finished.stdout.splitlines() if line.startswith("[")]
        if not payload:
            sys.stderr.write(finished.stdout)
            return 1
        taken.extend(json.loads(payload[-1]))
    print(json.dumps(taken, indent=1))
    for shot in taken:
        print(shot["shot"])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
