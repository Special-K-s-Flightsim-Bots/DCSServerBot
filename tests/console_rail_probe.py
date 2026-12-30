"""Measure the console rail's scroll and its pinned foot door in headless Chromium.

Run as a script, not imported (the sync Playwright API leaves an event loop installed in its
process). ``<page-dir>`` holds one or more ``<name>.html`` pages plus a ``static/`` link to the
shipped assets, served over HTTP.

Every page is measured at 1440x700 (the desktop rail with content taller than the viewport), read
again in the 430px drawer, and read once more with scripting off. One JSON object is printed:
``{"rows": [...], "drawer": [...], "noscript": [...]}``; a missing browser answers
``{"unavailable": ...}`` so a caller can skip instead of failing on tooling.
"""
from __future__ import annotations

import functools
import http.server
import json
import sys
import threading
from pathlib import Path

DESKTOP = (1440, 700)
PHONE = (430, 844)

MEASURE = """() => {
  const rect = (e) => { if (!e) return null; const r = e.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
            h: Math.round(r.height), r: Math.round(r.right), b: Math.round(r.bottom)}; };
  const rail = document.querySelector('#rail');
  const nav = document.querySelector('#rail .nav');
  const door = document.querySelector('#rail .door');
  return {
    innerW: window.innerWidth, innerH: window.innerHeight,
    side: rect(rail),
    sideH: rail ? Math.round(rail.getBoundingClientRect().height) : null,
    navClientH: nav ? Math.round(nav.clientHeight) : null,
    navScrollH: nav ? Math.round(nav.scrollHeight) : null,
    navLinks: document.querySelectorAll('#rail .nav a').length,
    allLinks: document.querySelectorAll('#rail a').length,
    doorCount: document.querySelectorAll('#rail .door').length,
    door: rect(door),
  };
}"""

STATE = """() => {
  const rect = (e) => { if (!e) return null; const r = e.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
            h: Math.round(r.height), r: Math.round(r.right), b: Math.round(r.bottom)}; };
  const shown = (e) => !!e && getComputedStyle(e).visibility !== 'hidden' &&
    (!e.checkVisibility || e.checkVisibility({visibilityProperty: true}));
  const rail = document.querySelector('#rail');
  const nav = document.querySelector('#rail .nav');
  const door = document.querySelector('#rail .door');
  return {
    open: document.body.classList.contains('side-open'),
    innerW: window.innerWidth, innerH: window.innerHeight,
    panel: rect(rail),
    navClientH: nav ? Math.round(nav.clientHeight) : null,
    navScrollH: nav ? Math.round(nav.scrollHeight) : null,
    allLinks: document.querySelectorAll('#rail a').length,
    navShown: [...document.querySelectorAll('#rail a')].filter(shown).length,
    doorShown: shown(door),
    door: rect(door),
  };
}"""

NOSCRIPT = """() => {
  const rect = (e) => { if (!e) return null; const r = e.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
            h: Math.round(r.height), r: Math.round(r.right), b: Math.round(r.bottom)}; };
  const shown = (e) => !!e && getComputedStyle(e).visibility !== 'hidden' &&
    (!e.checkVisibility || e.checkVisibility({visibilityProperty: true}));
  const rail = document.querySelector('#rail');
  const nav = document.querySelector('#rail .nav');
  const door = document.querySelector('#rail .door');
  return {
    innerW: window.innerWidth, innerH: window.innerHeight,
    rail: rect(rail),
    position: rail ? getComputedStyle(rail).position : null,
    maxHeight: rail ? getComputedStyle(rail).maxHeight : null,
    navClientH: nav ? Math.round(nav.clientHeight) : null,
    navScrollH: nav ? Math.round(nav.scrollHeight) : null,
    allLinks: document.querySelectorAll('#rail a').length,
    navShown: [...document.querySelectorAll('#rail a')].filter(shown).length,
    doorShown: shown(door),
    door: rect(door),
  };
}"""

PRESS = """(selector) => document.querySelector(selector).click()"""

ESCAPE = """() => document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))"""


def _serve(directory: Path):
    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(directory)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


def main(argv: list[str]) -> int:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as error:
        print(json.dumps({"unavailable": f"playwright: {error}"}))
        return 0

    directory = Path(argv[1])
    pages = sorted(path.stem for path in directory.glob("*.html"))
    server, base = _serve(directory)
    rows: list[dict] = []
    drawer: list[dict] = []
    blind_rows: list[dict] = []
    try:
        with sync_playwright() as play:
            browser = play.chromium.launch()
            for name in pages:
                page = browser.new_page(viewport={"width": DESKTOP[0], "height": DESKTOP[1]},
                                        device_scale_factor=1)
                page.goto(f"{base}/{name}.html", wait_until="load")
                page.wait_for_timeout(200)
                measured = page.evaluate(MEASURE)
                measured["page"] = name
                rows.append(measured)
                page.close()

                phone = browser.new_page(viewport={"width": PHONE[0], "height": PHONE[1]},
                                         device_scale_factor=1)
                phone.goto(f"{base}/{name}.html", wait_until="load")
                phone.wait_for_timeout(200)
                pressed = {"closed": phone.evaluate(STATE)}
                phone.evaluate(PRESS, "[data-rail-toggle]")
                phone.wait_for_timeout(300)
                pressed["opened"] = phone.evaluate(STATE)
                phone.evaluate(ESCAPE)
                phone.wait_for_timeout(300)
                pressed["escaped"] = phone.evaluate(STATE)
                pressed["page"] = name
                drawer.append(pressed)
                phone.close()

                blind = browser.new_context(viewport={"width": PHONE[0], "height": PHONE[1]},
                                            device_scale_factor=1, java_script_enabled=False)
                silent = blind.new_page()
                silent.goto(f"{base}/{name}.html", wait_until="load")
                reading = silent.evaluate(NOSCRIPT)
                reading["page"] = name
                blind_rows.append(reading)
                blind.close()
            browser.close()
    finally:
        server.shutdown()
    print(json.dumps({"rows": rows, "drawer": drawer, "noscript": blind_rows}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))