/* settings-sections.js — the sections of a scoped config page (`details.st-group`) and their index.
 *
 * Both work without JavaScript. This adds:
 * - the sections left open are open again after a save or on another tab (per file, for the browser
 *   session); the open-state is keyed by the section's DOM id (`st-sec-N`);
 * - an index entry, a `#st-sec-N` fragment (on load and on hashchange) or an invalid control opens its
 *   section, and the index marks the open ones;
 * - a value the browser refuses opens its section. In a closed one the browser cannot show the message,
 *   and Save would seem to do nothing.
 */
(function () {
  "use strict";
  var KEY = "cfg-sections:" + window.location.pathname;
  var groups = Array.prototype.slice.call(document.querySelectorAll("details.st-group"));
  var links = Array.prototype.slice.call(document.querySelectorAll(".st-index a"));

  function sectionId(group) { return group.parentNode.id; }
  function linkOf(id) {
    return links.filter(function (a) { return a.hash === "#" + id; })[0];
  }
  function mark(group) {
    var link = linkOf(sectionId(group));
    if (link) { link.toggleAttribute("data-open", group.open); }
  }
  /* Open the `details.st-group` inside the `.st-sec` named by a fragment or id; a missing target is a no-op. */
  function reveal(target) {
    var id = String(target || "").replace(/^#/, "");
    if (!id) { return; }
    var section = document.getElementById(id);
    var group = section && section.querySelector("details.st-group");
    if (group) { group.open = true; }
  }

  try {
    var open = JSON.parse(window.sessionStorage.getItem(KEY) || "[]");
    open.forEach(reveal);
  } catch (err) { /* no storage: the sections start closed */ }

  reveal(window.location.hash);
  window.addEventListener("hashchange", function () { reveal(window.location.hash); });

  groups.forEach(function (group) {
    mark(group);
    group.addEventListener("toggle", function () {
      mark(group);
      if (!group.open) {
        var link = linkOf(sectionId(group));
        if (link) { link.removeAttribute("aria-current"); }
      }
      try {
        window.sessionStorage.setItem(KEY, JSON.stringify(
          groups.filter(function (g) { return g.open; }).map(sectionId)));
      } catch (err) { /* no storage */ }
    });
  });

  links.forEach(function (link) {
    link.addEventListener("click", function () {
      links.forEach(function (other) { other.removeAttribute("aria-current"); });
      link.setAttribute("aria-current", "true");
      reveal(link.hash);
    });
  });

  document.addEventListener("invalid", function (event) {
    var group = event.target.closest("details.st-group");
    if (group) { group.open = true; }
  }, true);
}());
