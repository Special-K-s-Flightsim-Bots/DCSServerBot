/* THE SCREENSHOT VIEWER'S HARNESS — the shipped `/static/shot.js` driven against a minimal DOM.
 *
 * The script's own event wiring is what settles it: Escape and a backdrop press close the overlay,
 * a press on the Close link leaves the link to navigate. This loads the REAL shipped file into a DOM
 * stub that implements only what shot.js uses: `document.querySelector`,
 * `document.addEventListener`, and an overlay element with `addEventListener` and `parentNode`.
 *
 * Usage:  node shot_harness.js <path to shot.js>     -> prints one JSON object on stdout
 */
"use strict";

const fs = require("fs");

const SOURCE = fs.readFileSync(process.argv[2], "utf8");

function scenario(name, drive, present) {
  const docListeners = {};
  const overlay = {
    removed: false,
    handlers: {},
    parentNode: null,
    addEventListener(type, fn) { this.handlers[type] = fn; },
  };
  overlay.parentNode = {
    removeChild(node) {
      if (node === overlay) { node.removed = true; node.parentNode = null; }
    },
  };
  const document = {
    querySelector(sel) { return (present !== false && sel === ".shot-back") ? overlay : null; },
    addEventListener(type, fn) { docListeners[type] = fn; },
  };
  new Function("document", SOURCE)(document);
  const state = { docListeners: Object.keys(docListeners), overlayHandlers: Object.keys(overlay.handlers) };
  if (drive) { drive(document, docListeners, overlay); }
  return { name: name, state: state, removed: overlay.removed };
}

const results = {};

results["escape"] = scenario("escape", (document, docListeners) => {
  docListeners.keydown({ key: "Escape" });
});

results["esc"] = scenario("esc", (document, docListeners) => {
  docListeners.keydown({ key: "Esc" });
});

results["other_key"] = scenario("other_key", (document, docListeners) => {
  docListeners.keydown({ key: "a" });
});

results["backdrop"] = scenario("backdrop", (document, docListeners, overlay) => {
  overlay.handlers.click({ target: overlay });
});

results["close_link"] = scenario("close_link", (document, docListeners, overlay) => {
  const closeLink = { tagName: "A", href: "/players" };
  overlay.handlers.click({ target: closeLink });
});

results["absent"] = scenario("absent", null, false);

process.stdout.write(JSON.stringify(results));
