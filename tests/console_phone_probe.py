"""Measure the console's shell at three widths in headless Chromium, and press its menu control.

Run as a script, not imported: the sync Playwright API leaves an event loop installed in its own
process, which would break the ``asyncio.run`` calls the suites make in theirs.

    python tests/console_phone_probe.py <page-dir> <shot-dir>

``<page-dir>`` holds one ``<name>.html`` per console page plus a ``static/`` link to the shipped
assets; the directory is served over HTTP so the pages' absolute ``/static/...`` references resolve.

Every page is measured at :data:`WIDTHS`; the two geometry tokens, the bar's height, the menu
control's box, the identity/language cluster's on-screen state and every ``.tbl``'s own geometry
(``client``/``scroll`` of its card, the table's width, its computed ``min-width`` and the tallest
row's height) are reported per row. At
:data:`PHONE` the drawer is also PRESSED: the script reads the panel while closed, clicks the
control, reads it open, and presses Escape to close it again. One JSON object is printed —
``{"rows": [...], "drawer": [...]}`` — and a missing browser answers ``{"unavailable": ...}`` so a
caller can skip instead of failing on tooling.
"""
from __future__ import annotations

import functools
import http.server
import json
import sys
import threading
from pathlib import Path

#: The widths the shell is measured at: the desktop control, one width still above the breakpoint,
#: and the phone the drawer exists for.
WIDTHS = ((1440, 900), (900, 900), (430, 844))

#: The phone width, where the drawer is pressed.
PHONE = 430

MEASURE = """() => {
  const el = (s) => document.querySelector(s);
  const rect = (e) => { if (!e) return null; const r = e.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
            h: Math.round(r.height), r: Math.round(r.right), b: Math.round(r.bottom)}; };
  const drawn = (e) => !!e && getComputedStyle(e).display !== 'none' && e.getClientRects().length > 0;
  const shown = (e) => !!e && drawn(e) &&
    (!e.checkVisibility || e.checkVisibility({visibilityProperty: true}));
  const onScreen = (e) => { if (!shown(e)) return false; const r = e.getBoundingClientRect();
    return r.left >= -0.5 && r.right <= window.innerWidth + 0.5 &&
           r.top >= -0.5 && r.bottom <= window.innerHeight + 0.5; };

  const bar = el('.shell-bar');
  const toggle = el('[data-rail-toggle]');
  const panel = el('#rail');
  return {
    doc: {scrollW: document.documentElement.scrollWidth,
          clientW: document.documentElement.clientWidth, innerW: window.innerWidth},
    topH: getComputedStyle(document.body).getPropertyValue('--top-h').trim(),
    railH: getComputedStyle(document.body).getPropertyValue('--rail-h').trim(),
    barH: bar ? Math.round(bar.getBoundingClientRect().height) : null,
    toggle: {drawn: drawn(toggle), box: rect(toggle),
             name: toggle ? toggle.getAttribute('aria-label') : null,
             expanded: toggle ? toggle.getAttribute('aria-expanded') : null},
    clusters: {who: onScreen(el('.who')), lang: onScreen(el('.langchip')), theme: onScreen(el('.theme')),
               pills: onScreen(el('#status-pills'))},
    panel: {box: rect(panel), visibility: panel ? getComputedStyle(panel).visibility : null},
    navEntries: document.querySelectorAll('#rail a').length,
    navShown: [...document.querySelectorAll('#rail a')].filter(shown).length,
    door: rect(document.querySelector('#rail .door')),
    // EVERY TABLE ON THE PAGE, as its card's scroll box and the table inside it: whether the table
    // kept its own width (`minWidth`) and whether a row still fits on ONE line (`maxRowH`).
    tables: [...document.querySelectorAll('.tbl')].map((box) => {
      const table = box.querySelector('table');
      if (!table) return null;
      const rows = [...table.querySelectorAll('tbody tr')];
      const heights = rows.map(r => Math.round(r.getBoundingClientRect().height));
      return {client: box.clientWidth, scroll: box.scrollWidth,
              tableW: Math.round(table.getBoundingClientRect().width),
              minWidth: getComputedStyle(table).minWidth,
              rows: rows.length,
              maxRowH: heights.length ? Math.max(...heights) : 0};
    }).filter(Boolean),
    // THE OFFSETS AS THE BROWSER RESOLVES THEM — each declaration's computed value, measured on a
    computed: (() => {
      const build = (html) => { const host = document.createElement('div');
        host.innerHTML = html; const node = host.firstElementChild; node.style.position = 'absolute';
        document.body.appendChild(node);
        const value = getComputedStyle(node.matches('.log') ? node : node.querySelector('.log, .tbl') || node).maxHeight;
        node.remove(); return value; };
      return {
        tbl: build('<div class="tbl"></div>'),
        logRight: build('<div class="console log-right"><div class="log-col"><div class="log"></div></div></div>'),
        logExpanded: build('<div class="log-card expanded"><div class="log"></div></div>'),
        logsPage: build('<div class="logs-page"><div class="log-card"><div class="log"></div></div></div>'),
      };
    })(),
  };
}"""

STATE = """() => {
  const shell = document.body;
  const btn = document.querySelector('[data-rail-toggle]');
  const panel = document.getElementById('rail');
  const scrim = document.querySelector('.rail-scrim');
  const rect = (e) => { if (!e) return null; const r = e.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
            h: Math.round(r.height), r: Math.round(r.right), b: Math.round(r.bottom)}; };
  const shown = (e) => !!e && getComputedStyle(e).visibility !== 'hidden' &&
    (!e.checkVisibility || e.checkVisibility({visibilityProperty: true}));
  return {
    open: shell.classList.contains('side-open'),
    expanded: btn.getAttribute('aria-expanded'),
    panel: rect(panel),
    visibility: getComputedStyle(panel).visibility,
    transform: getComputedStyle(panel).transform,
    scrimOpacity: Number(getComputedStyle(scrim).opacity),
    scrimEvents: getComputedStyle(scrim).pointerEvents,
    navShown: [...panel.querySelectorAll('a')].filter(shown).length,
    activeElement: document.activeElement ? document.activeElement.tagName : null,
    toggle: rect(btn),
    name: btn.getAttribute('aria-label'),
  };
}"""

PRESS = """(selector) => document.querySelector(selector).click()"""

ESCAPE = """() => document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}))"""

LIST = """() => {
  const list = document.querySelector('#rail .nav');
  return list ? {clientH: Math.round(list.clientHeight), scrollH: Math.round(list.scrollHeight),
                 clientW: Math.round(list.clientWidth)} : null;
}"""

#: Read on a page loaded with scripting OFF: the drawer cannot be opened, so the sheet must put the
#: rail back into the flow.
NOSCRIPT = """() => {
  const el = (s) => document.querySelector(s);
  const rect = (e) => { if (!e) return null; const r = e.getBoundingClientRect();
    return {x: Math.round(r.x), y: Math.round(r.y), w: Math.round(r.width),
            h: Math.round(r.height), r: Math.round(r.right), b: Math.round(r.bottom)}; };
  const shown = (e) => !!e && getComputedStyle(e).visibility !== 'hidden' &&
    (!e.checkVisibility || e.checkVisibility({visibilityProperty: true}));
  const rail = el('#rail');
  const btn = el('[data-rail-toggle]');
  return {
    rail: rect(rail),
    position: rail ? getComputedStyle(rail).position : null,
    maxHeight: rail ? getComputedStyle(rail).maxHeight : null,
    toggleDrawn: !!btn && getComputedStyle(btn).display !== 'none',
    navShown: [...rail.querySelectorAll('a')].filter(shown).length,
    topH: getComputedStyle(document.body).getPropertyValue('--top-h').trim(),
    railH: getComputedStyle(document.body).getPropertyValue('--rail-h').trim(),
    doc: {scrollW: document.documentElement.scrollWidth,
          clientW: document.documentElement.clientWidth},
  };
}"""


#: The banner's own ink, measured on a banner built for the probe: an advisory item carrying a link,
#: beside a plain link outside the box. The two colours must differ, and the item's must be the one
#: the link wears.
BANNER = """() => {
  const host = document.createElement('div');
  host.style.position = 'absolute';
  host.style.width = '402px';
  host.innerHTML = '<div class="banner advisory" id="probe-banner">' +
    '<ul class="banner-list"><li class="banner-item"><span class="dot pause"></span>' +
    '<a href="#" id="probe-link">3 unread ticket(s) &#8212; open the inbox</a></li></ul></div>' +
    '<p><a href="#" id="probe-plain">a plain link</a></p>';
  document.body.appendChild(host);
  const style = (selector) => getComputedStyle(document.querySelector(selector));
  const link = document.querySelector('#probe-link');
  const item = document.querySelector('#probe-banner .banner-item');
  const result = {
    linkColor: style('#probe-link').color,
    itemColor: style('#probe-banner .banner-item').color,
    bannerColor: style('#probe-banner').color,
    plainColor: style('#probe-plain').color,
    underline: style('#probe-link').textDecorationLine,
    itemHeight: Math.round(item.getBoundingClientRect().height),
    linkBox: Math.round(link.getBoundingClientRect().width),
    overflow: host.scrollWidth - host.clientWidth,
  };
  host.remove();
  return result;
}"""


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
    shots = Path(argv[2])
    shots.mkdir(parents=True, exist_ok=True)
    pages = sorted(path.stem for path in directory.glob("*.html"))
    server, base = _serve(directory)
    rows: list[dict] = []
    drawer: list[dict] = []
    try:
        with sync_playwright() as play:
            browser = play.chromium.launch()
            for name in pages:
                for width, height in WIDTHS:
                    page = browser.new_page(viewport={"width": width, "height": height},
                                            device_scale_factor=2)
                    page.goto(f"{base}/{name}.html", wait_until="load")
                    page.wait_for_timeout(200)
                    measured = page.evaluate(MEASURE)
                    measured["page"], measured["width"] = name, width
                    measured["banner"] = page.evaluate(BANNER)
                    if width == PHONE:
                        page.screenshot(path=str(shots / f"{name}-{width}x{height}.png"))
                        pressed = {"closed": page.evaluate(STATE),
                                   "list": page.evaluate(LIST)}
                        page.evaluate(PRESS, "[data-rail-toggle]")
                        page.wait_for_timeout(300)
                        pressed["opened"] = page.evaluate(STATE)
                        page.evaluate(ESCAPE)
                        page.wait_for_timeout(300)
                        pressed["escaped"] = page.evaluate(STATE)
                        page.evaluate(PRESS, ".rail-scrim")
                        page.wait_for_timeout(300)
                        pressed["rescrimmed"] = page.evaluate(STATE)
                        # the fallback: a page where scripting never ran cannot open a drawer, so the
                        # rail must be back in the flow with all of its entries drawn
                        blind = browser.new_context(viewport={"width": PHONE, "height": 844},
                                                    device_scale_factor=2, java_script_enabled=False)
                        silent = blind.new_page()
                        silent.goto(f"{base}/{name}.html", wait_until="load")
                        pressed["noscript"] = silent.evaluate(NOSCRIPT)
                        blind.close()
                        pressed["page"], pressed["width"] = name, width
                        drawer.append(pressed)
                    rows.append(measured)
                    page.close()
            browser.close()
    finally:
        server.shutdown()
    print(json.dumps({"rows": rows, "drawer": drawer}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
