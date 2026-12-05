/* THE FILE-CONTROL HARNESS — the shipped `/static/filepick.js` driven against a minimal DOM.
 *
 * WHY A BROWSER-LESS HARNESS EXISTS AT ALL. The card asks for a chosen file's NAME to appear beside
 * the console's own control, and the markup alone cannot show that — the readout is written by the
 * script on the input's `change`. So this loads the REAL shipped file — no copy, no re-implementation
 * — into a minimal DOM stub and fires the events a browser would. The stub implements only what
 * filepick.js uses: `document.querySelectorAll`, `readyState`, the control's two `querySelector`
 * lookups, the control's `getAttribute` for its two figures, the input's `files` + `addEventListener`,
 * and the span's `textContent` + `classList.toggle`.
 *
 * THE SPACE WARNING IS DRIVEN THE SAME WAY. A control that carries `data-disk-free` and
 * `data-file-warn` marks a file too big for the drive beside its name AND wears the warn class;
 * a file that fits, and a control carrying no figures at all, keep the plain readout. Those three
 * states are pinned in both directions — the warning is a COURTESY (the server refuses the upload
 * whether or not this ran), so a script that always warned would pass a present-only pin.
 *
 * Usage: node filepick_harness.js <path to filepick.js> -> prints one JSON object on stdout
 */
"use strict";

const fs = require("fs");

const SOURCE = fs.readFileSync(process.argv[2], "utf8");

const GIB = 1024 ** 3;

/* *figures* is what the control's own attributes carry: `{free, warn}` or nothing at all. */
function boot(figures) {
  const handlers = {};
  const attributes = {};
  if (figures) {
    attributes["data-disk-free"] = String(figures.free);
    attributes["data-file-warn"] = String(figures.warn);
  }
  const input = {
    files: [],
    addEventListener(kind, fn) { (handlers[kind] = handlers[kind] || []).push(fn); },
    fire(kind) { (handlers[kind] || []).forEach((fn) => fn({})); },
  };
  const name = {
    textContent: "",
    warn: false,
    classList: { toggle(cls, on) { if (cls === "st-warn") { name.warn = !!on; } } },
  };
  const control = {
    getAttribute(key) { return Object.prototype.hasOwnProperty.call(attributes, key)
                               ? attributes[key] : null; },
    querySelector(selector) {
      if (selector === 'input[type="file"]') { return input; }
      if (selector === "[data-file-name]") { return name; }
      return null;
    },
  };
  const document = {
    readyState: "complete",
    addEventListener() {},
    querySelectorAll(selector) { return selector === "[data-file-pick]" ? [control] : []; },
  };
 /* the SHIPPED file, evaluated once with a DOM in place — the same call the browser makes */
  const run = new Function("document", "window", SOURCE);
  run(document, {});
  return { input, name };
}

const result = {};

/* 1. Nothing chosen on arrival: the console shows nothing (never the browser's "no file chosen"). */
{
  const { input, name } = boot();
  result.initial = name.textContent;

 /* 2. A file is picked: its NAME appears, in the console's own words. */
  input.files = [{ name: "Training.miz" }];
  input.fire("change");
  result.firstPick = name.textContent;

 /* 3. Picking again changes it. */
  input.files = [{ name: "Rotated.miz" }];
  input.fire("change");
  result.secondPick = name.textContent;

 /* 4. The pick is cleared: the name clears with it. */
  input.files = [];
  input.fire("change");
  result.cleared = name.textContent;
}

/* 5. A file larger than the drive's free space: the sentence beside the name AND the warn class. */
{
  const { input, name } = boot({ free: 10 * GIB, warn: "Not enough room on D:" });
  input.files = [{ name: "Huge.miz", size: 20 * GIB }];
  input.fire("change");
  result.tooBig = name.textContent;
  result.tooBigWarn = name.warn;
}

/* 6. The negative control: the SAME figures and a file that fits keep the plain readout. */
{
  const { input, name } = boot({ free: 10 * GIB, warn: "Not enough room on D:" });
  input.files = [{ name: "Small.miz", size: 1 * GIB }];
  input.fire("change");
  result.fits = name.textContent;
  result.fitsWarn = name.warn;
}

/* 7. A control that was given no figures promises nothing: the plain readout, no warn class. */
{
  const { input, name } = boot();
  input.files = [{ name: "Whatever.miz", size: 20 * GIB }];
  input.fire("change");
  result.noFigure = name.textContent;
  result.noFigureWarn = name.warn;
}

process.stdout.write(JSON.stringify(result));
