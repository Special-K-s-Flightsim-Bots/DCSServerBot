/* The Support figure updates itself: a staff answer that arrives while the reporter is on ANOTHER
 * page of the site appears in the menu without a reload — and goes away when the last one is read.
 *
 * THE MENU DRAWS THE FIRST FIGURE, THIS FILE ONLY KEEPS IT CURRENT. The entry that carries a live
 * figure names its own address in `data-count-url` and the figure in force in `data-count`; the
 * answer is `{"count": n}` from the page's own unread read. The cadence is `sitePoll`'s — the same
 * ten seconds, the same pause while the tab is hidden — so the site carries one timer, not two.
 *
 * ZERO IS NO BADGE. A figure of zero removes the `span.cnt` and the `data-count` attribute: the entry
 * is never printed with a 0, and a figure that has been read does not linger on screen. The address
 * attribute stays, because the answer that arrives next is the one that has to create the badge.
 *
 * The hook is the ATTRIBUTE, not an id: a site whose menu does not tick the desk draws no such entry
 * (and the file returns at once), and a document with two menus keeps working. Without JavaScript the
 * page keeps the figure the server rendered. */
(function () {
  var entry = document.querySelector("[data-count-url]");
  if (!entry || !window.sitePoll) return;
  var url = entry.getAttribute("data-count-url");
  if (!url) return;

  function badge() {
    return entry.querySelector("span.cnt");
  }

  function paint(answer) {
    var count = Number(answer && answer.count) || 0;
    if (count > 0) {
      var node = badge();
      if (!node) {
        node = document.createElement("span");
        node.className = "cnt";
        entry.appendChild(node);
      }
      node.textContent = String(count);
      entry.setAttribute("data-count", String(count));
      return;
    }
    var stale = badge();
    if (stale) stale.parentNode.removeChild(stale);
    entry.removeAttribute("data-count");
  }

  window.sitePoll({url: url, paint: paint});
})();
