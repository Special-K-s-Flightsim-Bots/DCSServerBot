/* A ticket's thread updates itself, and so does its state: the person sitting on the ticket sees a
 * reporter's answer arrive and sees the ticket CLOSE, without a reload.
 *
 * THE MECHANISM IS THE CONSOLE'S, NOT A SECOND ONE. The page carries `#ticket-thread`, which names
 * the fragment it is refreshed from (`data-thread`), the stream it is pushed from (`data-stream`) and
 * the record's state at load (`data-state`). The fragment answers a JSON TARGET MAP —
 * `{"targets": {"<element id>": "<html>"}, "state": "…"}` — and the stream sends the same
 * `{"targets": …}` map as Server-Sent Events, which is exactly what `/static/shell.js` swaps for the
 * rest of the console, from the same server-side partials the page rendered. This file therefore
 * writes each target's markup into the element of that id and never builds markup, formats a figure
 * or decides a fallback.
 *
 * WHY NOT `shell.js` ITSELF: it swaps a fixed list of ids and its loop has no end. Both are wrong
 * here. The ids this page swaps are its own four, and its loop must END — see the settle rule below.
 * The transport, the frame shape and the polling interval are the ones `shell.js` uses, so there is
 * one protocol, not two.
 *
 * THE COMPOSER IS NOT PART OF THE REGION, AND AN OPEN TICK NEVER TOUCHES IT. Only `#ticket-thread`
 * and `#ticket-state` come on every tick, so the textarea, the note switch and the attachments
 * picker are never replaced and a draft cannot be eaten. Nothing here reads or writes a field value.
 *
 * A SETTLED TICKET STOPS, BOTH WAYS. A page rendered closed carries no address at all and does not
 * load this file (the server decides that). A close that lands while the page is OPEN arrives as a
 * tick that carries `#ticket-compose`, `#ticket-tools` and `data-settled` — the closure band, the
 * closer, the time and the resolution sentence, with the composer and the close panel gone — and
 * after painting it this file stops: the stream is closed and no poll is ever armed. Nothing can
 * change after a close, so asking again would only cost requests.
 *
 * THE STREAM BELONGS TO A PAGE THAT IS SHOWN. A hidden tab closes the connection instead of holding
 * one of the browser's per-origin slots for a page nobody is reading, and opening it again
 * reconnects. Without JavaScript the page keeps exactly what the server rendered.
 */
(function () {
  "use strict";

  var region = document.getElementById("ticket-thread");
  if (!region || !window.fetch) { return; }
  var fragmentUrl = region.getAttribute("data-thread") || "";
  var streamUrl = region.getAttribute("data-stream") || "";
  if (!fragmentUrl && !streamUrl) { return; }
  /* A page rendered settled asks nothing: the server left the state on the region. */
  if (region.getAttribute("data-state") === "closed") { return; }

  /* The ids a frame may carry, and the whole boundary: the thread and the state on an open tick,
   * plus the composer's slot and the panel column on the tick that settles the record. */
  var TARGETS = ["ticket-thread", "ticket-state", "ticket-compose", "ticket-tools"];
  var EVERY = 10000;
  var source = null;
  var timer = null;
  var settled = false;

  function stop() {
    settled = true;
    if (source) { source.close(); source = null; }
    if (timer) { window.clearInterval(timer); timer = null; }
  }

  function paint(targets) {
    if (!targets) { return; }
    for (var i = 0; i < TARGETS.length; i++) {
      var id = TARGETS[i];
      if (!Object.prototype.hasOwnProperty.call(targets, id)) { continue; }
      var node = document.getElementById(id);
      if (node) { node.innerHTML = targets[id]; }
    }
    if (document.querySelector("[data-settled]")) { stop(); }
  }

  function handle(event) {
    var payload = null;
    try { payload = JSON.parse(event.data); } catch (err) { return; }
    paint(payload && payload.targets);
    if (payload && payload.state === "closed") { stop(); }
  }

  function pollOnce() {
    if (settled) { return; }
    fetch(fragmentUrl, {headers: {"Accept": "application/json"}, credentials: "same-origin",
                        cache: "no-store"})
      .then(function (reply) {
        /* an expired session refuses every poll: stop honestly rather than hammer the server */
        if (reply.status === 401 || reply.status === 403) { stop(); return null; }
        return reply.ok ? reply.json() : null;
      })
      .then(function (payload) {
        if (!payload) { return; }
        paint(payload.targets);
        if (payload.state === "closed") { stop(); }
      })
      .catch(function () { /* a failed poll leaves the rendered thread in place */ });
  }

  function startPolling() {
    if (settled || timer || !fragmentUrl) { return; }
    pollOnce();
    timer = window.setInterval(pollOnce, EVERY);
  }

  function connect() {
    if (settled) { return; }
    if (!streamUrl || !window.EventSource) { startPolling(); return; }
    source = new window.EventSource(streamUrl);
    source.addEventListener("snapshot", handle);
    source.addEventListener("state", handle);
    source.addEventListener("log", handle);
    source.onerror = function () {
      /* a proxy that strips the stream: fall back to the poll, which carries the same target map */
      if (source) { source.close(); source = null; }
      startPolling();
    };
  }

  function teardown() {
    if (source) { source.close(); source = null; }
    if (timer) { window.clearInterval(timer); timer = null; }
  }

  document.addEventListener("visibilitychange", function () {
    if (settled) { return; }
    if (document.hidden || document.visibilityState === "hidden") { teardown(); return; }
    if (source || timer) { return; }
    connect();
  });

  connect();
})();
