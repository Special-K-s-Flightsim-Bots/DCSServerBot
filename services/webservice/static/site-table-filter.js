/* THE FLIGHTS TABLE'S OWN FILTER — the recording page's pilot box.
 *
 * WHAT IT DOES. As the visitor types, it hides the rows of the table it names whose text does not
 * contain what was typed, and shows a line saying nothing matched when every row is hidden. A
 * click on a pilot's own name in the table puts that exact name in the box and filters — the
 * drilldown — so a name seen in one row finds every other row of the same pilot.
 *
 * A PROGRESSIVE ENHANCEMENT, AND ONLY THAT. The table is complete in the markup and the box is a
 * plain `type="search"` input: with JavaScript off it is a box that does nothing, and nothing here
 * hides a row that the page did not already draw.
 *
 * THE CONTRACT: the box carries `data-table-filter="<css selector of the table>"`; a pilot name in
 * a row is a `button[data-filter-pilot="<name>"]`; the "nothing matched" line is
 * `[data-table-empty]`, hidden until every row is. The suggestions come from a `<datalist>` the
 * template writes beside the box — this file writes no option and no user-visible string of its own.
 */
(function () {
  "use strict";

  function start() {
    var boxes = document.querySelectorAll("input[data-table-filter]");
    for (var index = 0; index < boxes.length; index += 1) {
      enhance(boxes[index]);
    }
  }

  function enhance(field) {
    var table = document.querySelector(field.getAttribute("data-table-filter") || "");
    if (!table || !table.tBodies || !table.tBodies.length) { return; }

    var body = table.tBodies[0];
    var rows = body.rows;
    var empty = document.querySelector(field.getAttribute("data-table-filter") + "-empty");

    /* THE ROW'S OWN TEXT, read once: the filter runs on every keystroke and a cell's textContent is
       a layout read. A row's words do not change while the page is open. */
    var words = [];
    for (var index = 0; index < rows.length; index += 1) {
      words.push((rows[index].textContent || "").toLowerCase());
    }

    function apply() {
      var term = (field.value || "").trim().toLowerCase();
      var shown = 0;
      for (var index = 0; index < rows.length; index += 1) {
        var hit = !term || words[index].indexOf(term) !== -1;
        rows[index].hidden = !hit;
        if (hit) { shown += 1; }
      }
      if (empty) { empty.hidden = shown !== 0 || !term; }
    }

    field.addEventListener("input", apply);
    /* Escape clears the box and puts every row back, so a filtered table is never a dead end. */
    field.addEventListener("keydown", function (event) {
      if (event.key === "Escape" && field.value) {
        event.preventDefault();
        field.value = "";
        apply();
      }
    });

    /* THE DRILLDOWN: a name in the table names the box's value. */
    var pickers = table.querySelectorAll("[data-filter-pilot]");
    for (var at = 0; at < pickers.length; at += 1) {
      pickers[at].addEventListener("click", function (event) {
        event.preventDefault();
        field.value = this.getAttribute("data-filter-pilot") || "";
        apply();
        field.focus();
      });
    }

    /* a value the browser restored on reload (back/forward) must not disagree with the rows. */
    if (field.value) { apply(); }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
