/* THE SECTION SCRIPT'S HARNESS — the shipped `/static/settings-sections.js` driven against a minimal DOM.
 *
 * The open-state key, the deep link, the index click and the aria-current clearing all live in the
 * browser, so they are asserted over the REAL shipped file — no copy, no re-implementation — loaded
 * into a DOM stub and driven with the events the browser would fire. The stub implements only what
 * the script uses: `details.st-group` elements inside `.st-sec` divs, `.st-index a` links carrying
 * `.hash`, `document.querySelectorAll` / `getElementById` / `addEventListener`,
 * `window.location` / `sessionStorage` / `addEventListener`, the attribute accessors, `open`,
 * `toggle` events and `closest`.
 *
 * Usage: node settings_sections_harness.js <path to settings-sections.js> -> one JSON object
 */
"use strict";

const fs = require("fs");

const SCRIPT_PATH = process.argv[2];
const SOURCE = fs.readFileSync(SCRIPT_PATH, "utf8");

/* ---- a very small DOM ---------------------------------------------------------------- */

function matchesSimple(elem, token) {
  if (token === "*") { return true; }
  let rest = token, attr = null, val = null, cls = null;
  const attrM = rest.match(/\[([^\]=]+)(?:=(["']?)([^"']*)\2)?\]/);
  if (attrM) {
    attr = attrM[1];
    if (attrM[3] !== undefined) { val = attrM[3]; }
    rest = rest.replace(attrM[0], "");
  }
  const clsM = rest.match(/\.([\w-]+)/);
  if (clsM) { cls = clsM[1]; rest = rest.replace(clsM[0], ""); }
  const tag = rest.trim();
  if (tag && tag !== "*" && elem.tagName.toLowerCase() !== tag.toLowerCase()) { return false; }
  if (cls && (elem.getAttribute("class") || "").split(/\s+/).indexOf(cls) === -1) { return false; }
  if (attr) {
    if (!elem.hasAttribute(attr)) { return false; }
    if (val !== null && String(elem.getAttribute(attr)) !== val) { return false; }
  }
  return true;
}

function matchesSelector(elem, selector) {
  return String(selector).split(",").map((s) => s.trim()).filter(Boolean).some(function (token) {
    const parts = token.split(/\s+/);
    if (!matchesSimple(elem, parts[parts.length - 1])) { return false; }
    let ancestor = elem.parentNode;
    for (let i = parts.length - 2; i >= 0; i -= 1) {
      while (ancestor && !matchesSimple(ancestor, parts[i])) { ancestor = ancestor.parentNode; }
      if (!ancestor) { return false; }
      ancestor = ancestor.parentNode;
    }
    return true;
  });
}

function el(tag, attrs) {
  const a = Object.assign({}, attrs || {});
  const node = {
    tagName: String(tag).toUpperCase(),
    _attrs: a,
    _listeners: {},
    children: [],
    parentNode: null,
    open: false,
    textContent: "",
    hasAttribute(k) { return Object.prototype.hasOwnProperty.call(this._attrs, k); },
    getAttribute(k) { return this.hasAttribute(k) ? String(this._attrs[k]) : null; },
    setAttribute(k, v) { this._attrs[k] = String(v); },
    removeAttribute(k) { delete this._attrs[k]; },
    toggleAttribute(k, on) {
      if (on) { this._attrs[k] = ""; } else { delete this._attrs[k]; }
      return this.hasAttribute(k);
    },
    addEventListener(kind, fn) { (this._listeners[kind] = this._listeners[kind] || []).push(fn); },
    dispatchEvent(kind, event) { (this._listeners[kind] || []).forEach((fn) => fn(event || {})); },
    matches(sel) { return matchesSelector(this, sel); },
    closest(sel) { let n = this; while (n) { if (n.matches && n.matches(sel)) { return n; } n = n.parentNode; } return null; },
    querySelectorAll(sel) {
      const out = [];
      (function walk(n) { n.children.forEach(function (c) { if (matchesSelector(c, sel)) { out.push(c); } walk(c); }); })(this);
      return out;
    },
    querySelector(sel) { const found = this.querySelectorAll(sel); return found.length ? found[0] : null; },
    appendChild(c) { c.parentNode = this; this.children.push(c); return c; },
  };
  if (a.id !== undefined) { node.id = String(a.id); }
  return node;
}

/* ---- boot the SHIPPED script over the page's structure ------------------------------- */

/* Three sections whose `.gt` TITLES differ from their DOM ids, so a stored open-state reveals
 * whether the script keyed on the id or on the title. Each section holds a `details.st-group`;
 * the index carries one link per section. */
function boot(options) {
  const settings = options || {};
  const root = el("div", {});
  const titles = settings.titles || ["Server", "Pilots", "Podium"];
  const groups = [];
  const links = [];
  const sections = [];
  titles.forEach(function (title, index) {
    const id = "st-sec-" + (index + 1);
    const section = el("div", { class: "st-sec", id: id });
    const summary = el("summary", {});
    const gt = el("span", { class: "gt" });
    gt.textContent = title;
    summary.appendChild(gt);
    const details = el("details", { class: "st-block st-group" });
 /* `<details>.open` is reflected and changing it fires `toggle` in a browser; modelled the same way
  * so a programmatic open (index click, hash, invalid) updates the link's dot and the stored state. */
    let opened = false;
    Object.defineProperty(details, "open", {
      get() { return opened; },
      set(value) {
        const next = Boolean(value);
        if (next === opened) { return; }
        opened = next;
        details.dispatchEvent("toggle", {});
      },
      configurable: true,
    });
    details.appendChild(summary);
    const control = el("input", { name: "f.field" + (index + 1) });
    details.appendChild(control);
    section.appendChild(details);
    root.appendChild(section);
    sections.push(section);
    groups.push(details);
  });
  const nav = el("nav", { class: "cfg-nav st-index" });
  titles.forEach(function (_title, index) {
    const link = el("a", { href: "#st-sec-" + (index + 1) });
    link.hash = "#st-sec-" + (index + 1);
    nav.appendChild(link);
    links.push(link);
  });
  root.appendChild(nav);

  const handlers = { "document": {}, "window": {} };
  const document = {
    addEventListener(kind, fn) { (handlers.document[kind] = handlers.document[kind] || []).push(fn); },
    querySelectorAll(sel) { return root.querySelectorAll(sel); },
    getElementById(id) { return root.querySelectorAll("*").filter(function (n) { return n.id === id; })[0] || null; },
  };
  const store = Object.assign({}, settings.storage || {});
  const window = {
    location: { pathname: "/settings/plugin/foothold", hash: settings.hash || "" },
    sessionStorage: {
      getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },
      setItem(k, v) { store[k] = String(v); },
    },
    addEventListener(kind, fn) { (handlers.window[kind] = handlers.window[kind] || []).push(fn); },
  };

  /* the SHIPPED file, evaluated once with its two globals in place */
  const run = new Function("document", "window", SOURCE);
  run(document, window);

  return {
    root, groups, links, sections, store, window,
    key: "cfg-sections:/settings/plugin/foothold",
    controls: groups.map(function (g) { return g.querySelector("input"); }),
    toggle(index, open) {
      groups[index].open = open;
    },
    click(index) {
      links[index].dispatchEvent("click", {});
    },
    fireDocument(kind, event) {
      (handlers.document[kind] || []).forEach(function (fn) { fn(event); });
    },
    setHash(hash) {
      window.location.hash = hash;
      (handlers.window.hashchange || []).forEach(function (fn) { fn({}); });
    },
    state() {
      return {
        open: groups.map(function (g) { return g.open; }),
        dataOpen: links.map(function (a) { return a.hasAttribute("data-open"); }),
        ariaCurrent: links.map(function (a) { return a.getAttribute("aria-current"); }),
      };
    },
  };
}

/* ---- scenarios ----------------------------------------------------------------------- */

const result = {};

/* 1. an index click opens the target section, sets aria-current on its link and clears the others. */
{
  const page = boot({});
  page.click(1);
  const first = page.state();
  page.click(2);
  result.indexClick = { first: first, second: page.state() };
}

/* 2. storage holds the section's DOM id (`st-sec-N`), never its title. */
{
  const page = boot({ titles: ["Server", "Pilots", "Podium"] });
  page.toggle(0, true);
  page.click(2);
  result.storageKey = { stored: JSON.parse(page.store[page.key]), titles: ["Server", "Pilots", "Podium"] };
}

/* 3. a stored id is restored on boot, and its data-open dot follows. */
{
  const page = boot({ storage: { "cfg-sections:/settings/plugin/foothold": JSON.stringify(["st-sec-2"]) } });
  result.restored = page.state();
}

/* 4. a stored id that is not on the page is ignored. */
{
  const page = boot({ storage: { "cfg-sections:/settings/plugin/foothold": JSON.stringify(["st-sec-9"]) } });
  result.missingStored = page.state();
}

/* 5. a pre-set hash reveals its section on load. */
{
  const page = boot({ hash: "#st-sec-2" });
  result.hashPreset = page.state();
}

/* 6. a hashchange reveals its section; an unknown target is a no-op, never an error. */
{
  const page = boot({});
  page.setHash("#st-sec-3");
  const revealed = page.state();
  page.setHash("#nope");
  result.hashChange = { revealed: revealed, afterMissing: page.state() };
}

/* 7. an invalid control inside a closed section opens that section. */
{
  const page = boot({});
  page.fireDocument("invalid", { target: page.controls[1] });
  result.invalid = page.state();
}

/* 8. closing a section clears its link's aria-current (and its data-open dot). */
{
  const page = boot({});
  page.click(0);
  const clicked = page.state();
  page.toggle(0, false);
  result.closeClears = { clicked: clicked, closed: page.state() };
}

process.stdout.write(JSON.stringify(result));
