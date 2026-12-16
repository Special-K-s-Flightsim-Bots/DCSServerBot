/* The site's own cadence: ask an address again every ten seconds and hand the answer to the caller's
 * painter. ONE timer and ONE visibility rule for every figure the site keeps current, so no page
 * carries a second copy of this loop.
 *
 * `{url, paint}` in, a handle out. `paint(answer)` runs ONLY when an answer arrived: a refusal (500,
 * offline, a body that is not JSON) paints nothing, writes nothing to the console, and the next tick
 * asks again. A painter that returns truthy, or `handle.stop()`, ends the loop — that is how a thread
 * that settled stops being polled.
 *
 * A HIDDEN TAB IS NOT POLLED: a tick returns at once while `document.hidden`, and the tab becoming
 * visible again asks immediately instead of waiting out the interval.
 *
 * `cache: "no-store"` matches the answer's own `Cache-Control: no-store`: the figure is the caller's,
 * and a cached body would be somebody else's. */
(function () {
  if (window.sitePoll) return;
  var EVERY = 10000;

  window.sitePoll = function (options) {
    if (!options || !options.url || !window.fetch) return {stop: function () {}, now: function () {}};
    var timer = null;
    var stopped = false;

    function stop() {
      stopped = true;
      if (timer) window.clearInterval(timer);
      timer = null;
    }

    function tick() {
      if (stopped || document.hidden) return;
      fetch(options.url, {headers: {"Accept": "application/json"}, cache: "no-store"})
        .then(function (reply) { return reply.ok ? reply.json() : null; })
        .then(function (answer) {
          if (!answer) return;
          if (options.paint(answer)) stop();
        })
        .catch(function () { /* one failed attempt is silent; the next tick asks again */ });
    }

    timer = window.setInterval(tick, EVERY);
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden) tick();
    });
    return {stop: stop, now: tick};
  };
})();
