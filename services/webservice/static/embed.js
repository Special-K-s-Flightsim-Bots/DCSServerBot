/* THE EMBED WIDGET — the one file a third-party page loads to place a DCSServerBot site in a box.
 *
 * A host element names the site in `data-dcssb`; this file replaces its content with an iframe on
 * `<url>?embed=1[&theme=<data-theme>]`. The framed page states its own height; a height message is
 * applied only when its `source` is an iframe THIS file built, its `origin` is that iframe's own
 * origin, its `type` is `dcssb-embed-height`, and its `height` is a number — then only that iframe
 * is resized, clamped to 120..4000 px.
 *
 * The page this runs on is not ours: no dependency, one IIFE, no window global, and the listeners
 * bind once even when the tag is served twice. A document with no `[data-dcssb]` host costs one
 * querySelectorAll and nothing else.
 */
(function () {
  "use strict";

  var FRAME = "data-dcssb-frame";
  var BOUND = "__dcssbEmbedBound";
  var MIN_HEIGHT = 120;
  var MAX_HEIGHT = 4000;
  var DEFAULT_HEIGHT = 420;
  var DEFAULT_STYLE = "width:100%;border:0;display:block";
  var RESIZE_DELAY = 150;

  function frames() {
    return document.querySelectorAll("[" + FRAME + "]");
  }

  function sourceOf(frame) {
    try {
      return new URL(frame.getAttribute("src"), document.baseURI);
    } catch (error) {
      return null;
    }
  }

  function clampHeight(value) {
    var height = Number(value);
    if (!isFinite(height)) { return null; }
    return Math.min(MAX_HEIGHT, Math.max(MIN_HEIGHT, Math.round(height)));
  }

  function build(host) {
    var raw = host.getAttribute("data-dcssb");
    if (!raw) { return false; }
    var theme = (host.getAttribute("data-theme") || "").trim();

    var url;
    try {
      url = new URL(raw, document.baseURI);
    } catch (error) {
      return false;
    }
    url.searchParams.set("embed", "1");
    if (theme) { url.searchParams.set("theme", theme); }

    var wanted = parseInt(host.getAttribute("data-height"), 10);
    var height = isFinite(wanted) && wanted > 0 ? wanted : DEFAULT_HEIGHT;
    var title = (host.getAttribute("data-title") || "").trim() || url.host;

    var frame = document.createElement("iframe");
    frame.setAttribute("src", url.href);
    frame.setAttribute("title", title);
    frame.setAttribute("loading", "lazy");
    frame.setAttribute("style", DEFAULT_STYLE);
    frame.setAttribute(FRAME, "");
    frame.style.height = height + "px";
    host.appendChild(frame);
    return true;
  }

  /* A height message is taken from a frame this file built, on that frame's own origin, and applied
     to that frame alone. Every other message is ignored without a lookup. */
  function onMessage(event) {
    var data = event.data;
    if (!data || typeof data !== "object" || data.type !== "dcssb-embed-height") { return; }
    var height = clampHeight(data.height);
    if (height === null) { return; }
    var built = frames();
    for (var i = 0; i < built.length; i += 1) {
      var frame = built[i];
      if (frame.contentWindow !== event.source) { continue; }
      var source = sourceOf(frame);
      if (!source || event.origin !== source.origin) { return; }
      frame.style.height = height + "px";
      return;
    }
  }

  /* A width change is the host's business: ask every framed page to re-state its height. A page
     that does not listen to the request simply does not answer. */
  var pending = 0;

  function remeasure() {
    var built = frames();
    for (var i = 0; i < built.length; i += 1) {
      var frame = built[i];
      var source = sourceOf(frame);
      if (!frame.contentWindow || !source) { continue; }
      frame.contentWindow.postMessage({type: "dcssb-embed-resize"}, source.origin);
    }
  }

  function onResize() {
    if (pending) { window.clearTimeout(pending); }
    pending = window.setTimeout(function () {
      pending = 0;
      remeasure();
    }, RESIZE_DELAY);
  }

  function run() {
    var hosts = document.querySelectorAll("[data-dcssb]");
    var built = 0;
    for (var i = 0; i < hosts.length; i += 1) {
      var host = hosts[i];
      if (host.querySelector("[" + FRAME + "]")) { continue; }
      if (build(host)) { built += 1; }
    }
    if (!built) { return; }

    var root = document.documentElement;
    if (root && !root[BOUND]) {
      root[BOUND] = true;
      window.addEventListener("message", onMessage);
      window.addEventListener("resize", onResize);
    }
  }

  /* The tag may be deferred (the document is already parsed) or async (it is not). */
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", run);
  } else {
    run();
  }
})();
