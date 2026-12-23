/* settings-sections.js — the sections of a scoped config page (`details.st-group`) and their index.
 *
 * Both work without JavaScript. This adds:
 * - the sections left open are open again after a save or on another tab (per file, for the browser session);
 * - an index entry opens its section, and shows which ones are open;
 * - a value the browser refuses opens its section. In a closed one the browser cannot show the message,
 *   and Save would seem to do nothing.
 */
(function () {
  "use strict";
  var KEY = "cfg-sections:" + window.location.pathname;
  var groups = Array.prototype.slice.call(document.querySelectorAll("details.st-group"));
  var links = Array.prototype.slice.call(document.querySelectorAll(".st-index a"));

  function title(group) { return group.querySelector(".gt").textContent; }
  function linkOf(group) {
    return links.filter(function (a) { return a.hash === "#" + group.parentNode.id; })[0];
  }
  function mark(group) {
    var link = linkOf(group);
    if (link) { link.toggleAttribute("data-open", group.open); }
  }

  try {
    var open = JSON.parse(window.sessionStorage.getItem(KEY) || "[]");
    groups.forEach(function (group) { if (open.indexOf(title(group)) >= 0) { group.open = true; } });
  } catch (err) { /* no storage: the sections start closed */ }

  groups.forEach(function (group) {
    mark(group);
    group.addEventListener("toggle", function () {
      mark(group);
      try {
        window.sessionStorage.setItem(KEY, JSON.stringify(
          groups.filter(function (g) { return g.open; }).map(title)));
      } catch (err) { /* no storage */ }
    });
  });

  links.forEach(function (link) {
    link.addEventListener("click", function () {
      links.forEach(function (other) { other.removeAttribute("aria-current"); });
      link.setAttribute("aria-current", "true");
      document.getElementById(link.hash.slice(1)).querySelector("details").open = true;
    });
  });

  document.addEventListener("invalid", function (event) {
    var group = event.target.closest("details.st-group");
    if (group) { group.open = true; }
  }, true);
}());
