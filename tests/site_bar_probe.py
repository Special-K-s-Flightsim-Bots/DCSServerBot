"""Measure the public site's top bar in headless Chromium.

Run as a script, not imported: the sync Playwright API leaves an event loop installed in its own
process, which would break the ``asyncio.run`` calls the rest of the suite makes in the main one.

    python tests/site_bar_probe.py <page-dir> <shot-dir>

``<page-dir>`` holds ``bar-*.html`` documents and a ``static/`` link to the shipped assets. Every
document is measured at a desktop and a phone width; the rows are printed as one JSON array. A
missing browser answers ``{"unavailable": "<reason>"}`` so the test can skip instead of failing on
tooling.

The bar's own failure is invisible in a screenshot of a page that fits: what matters is whether any
element of the header leaves the viewport, and whether the menu sits on the first row or its own.
"""
from __future__ import annotations

import functools
import http.server
import json
import sys
import threading
from pathlib import Path

#: The two widths the bar is stated at: the widest column the page ever draws, and a phone.
SIZES = ((1440, 900), (430, 844))

#: Values read off one header: the menu's row, the row's height, and anything that escapes the page.
PROBE = """() => {
  const rect = (node) => node.getBoundingClientRect();
  const one = (selector) => document.querySelector(selector);
  const nav = one('.nav'), inner = one('.top .in'), brand = one('.brand'), cluster = one('.cluster');
  const escaped = [...document.querySelectorAll('header *')]
      .filter((node) => rect(node).right > innerWidth + 1 || rect(node).left < -1)
      .map((node) => node.tagName.toLowerCase() + (node.className ? '.' + node.className : ''));
  return {
    splitMenu: document.documentElement.classList.contains('split-menu'),
    entries: nav ? nav.querySelectorAll('a').length : 0,
    headerHeight: inner ? Math.round(rect(inner).height * 100) / 100 : null,
    navOwnRow: nav && brand ? rect(nav).top > rect(brand).top + 20 : null,
    navOverflow: nav ? nav.scrollWidth - nav.clientWidth : null,
    navBackground: nav ? getComputedStyle(nav).backgroundColor : null,
    navWidth: nav ? Math.round(rect(nav).width * 100) / 100 : null,
    clusterRight: cluster ? Math.round(rect(cluster).right * 100) / 100 : null,
    columnRight: inner ? Math.round(rect(inner).right * 100) / 100 : null,
    escaped: escaped,
    scrollWidth: document.documentElement.scrollWidth,
    clientWidth: document.documentElement.clientWidth,
  };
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
    server, base = _serve(directory)
    report: list[dict] = []
    try:
        with sync_playwright() as play:
            browser = play.chromium.launch()
            for path in sorted(directory.glob("bar-*.html")):
                for width, height in SIZES:
                    page = browser.new_page(viewport={"width": width, "height": height},
                                            device_scale_factor=2)
                    page.goto(f"{base}/{path.name}", wait_until="load")
                    page.wait_for_timeout(200)
                    measured = page.evaluate(PROBE)
                    measured["page"] = path.stem
                    measured["width"], measured["height"] = width, height
                    page.screenshot(path=str(shots / f"{path.stem}-{width}x{height}.png"))
                    report.append(measured)
                    page.close()
            browser.close()
    finally:
        server.shutdown()
    print(json.dumps(report))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
