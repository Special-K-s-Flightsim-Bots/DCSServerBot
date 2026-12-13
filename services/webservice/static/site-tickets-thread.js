/* A ticket's thread updates itself: the reporter sitting on their own page sees an answer arrive
 * without reloading, and nothing else on the page is touched.
 *
 * THE MECHANISM IS THE CONSOLE'S, ONE FRAGMENT AT A TIME. The page carries its thread inside ONE
 * element, `#tk-thread`, which names the address it is refreshed from in `data-thread`. That address
 * answers a JSON TARGET MAP — `{"targets": {"<element id>": "<html>"}, "state": "…"}` — the same
 * shape the console's live refresh sends, so this file only writes each target's markup into the
 * element of that id and never builds markup, formats a figure or decides a fallback. A POLL and not
 * an event stream: this is a public page, where one long-lived connection per visitor is a slot the
 * server has to hold open, and a 10 s tick costs one small read. The cadence itself is
 * `static/site-poll.js`'s, shared with the menu's own figure: one timer for the whole site.
 *
 * THE COMPOSER IS NOT PART OF THE REGION. `#tk-thread` holds the messages and `#tk-count` the figure
 * beside the panel's title; the reply form sits outside both, so a refresh cannot touch a draft
 * somebody is typing. Nothing here reads or writes a field value.
 *
 * THE CLOSE LANDS LIVE, AND IT IS THE ONLY THING THAT REPLACES THE COMPOSER. An answer that reports
 * the ticket settled carries two more targets — `#tk-band`, the closure band, and `#tk-compose`, the
 * slot the reply form occupies — rendered by the server from the partials the page itself includes.
 * Painting them is what makes the band appear and the form go; this file names neither, because the
 * painter writes every target the answer carries.
 *
 * A SETTLED TICKET IS NEVER POLLED. `data-state` carries the ticket's own word: a page rendered
 * closed returns at once (the closure band already says so, once), and an answer that says the ticket
 * closed WHILE it was open writes that word onto the region and stops the timer — nothing can change
 * after a close, so asking again would only spend requests.
 *
 * Without JavaScript the page keeps exactly what the server rendered — the thread as it stands. A
 * page with no such region (or a browser with no `fetch`) returns immediately. */
(function () {
  var live = document.querySelector("[data-thread]");
  if (!live || !window.sitePoll) return;
  var url = live.getAttribute("data-thread");
  if (!url) return;
  if (live.getAttribute("data-state") === "closed") return;

  function paintTargets(targets) {
    Object.keys(targets || {}).forEach(function (id) {
      var node = document.getElementById(id);
      if (node) node.innerHTML = targets[id];
    });
  }

  var poll = window.sitePoll({
    url: url,
    paint: function (answer) {
      paintTargets(answer.targets);
      if (answer.state !== "closed") return;
      live.setAttribute("data-state", "closed");
      poll.stop();
    }
  });
})();
