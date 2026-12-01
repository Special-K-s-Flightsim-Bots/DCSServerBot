/* A SEARCH-FIRST PICKER AND A ROSTER FILTER — the roster card's two inputs.
 *
 * WHAT IT DOES. The search box asks the console's own player search for what the operator typed
 * and draws the answer in a bounded panel of tick boxes; the operator ticks the players to add and
 * the form posts them. The second box filters the roster ALREADY ON THE PAGE, and asks nothing.
 *
 * A PROGRESSIVE ENHANCEMENT, AND ONLY THAT. With JavaScript off the search box is a text box that
 * posts nothing the add route acts on (a submission with no tick adds no member), and the roster is
 * listed in full — the filter is a convenience, never a condition of the page.
 *
 * THE CONTRACT, so the markup, the route and this file cannot drift:
 *  - the form carries `data-picker-form`, `data-picker-lookup="<url>"` (the declaration's own
 *    string, `pages/actions.BAN_ADD_UCID_LOOKUP` — the console's ONE player search) and
 *    `data-picker-roster="<ucids>"`, the UCIDs already on the roster, space-separated (a UCID is
 *    hex, so it never contains a space). A hit whose UCID is in that set is NOT offered.
 *  - the answer is `{"players": [{"name", "ucid"}, …]}`, at most 25 rows.
 *  - the search box carries `data-picker-query`, the results container `data-picker-results`, and
 *    the container holds the ONE user-visible sentence this file shows
 *    (`[data-picker-empty]`, kept hidden until a search has nothing to offer). The sentence is read
 *    off the markup: this file carries no wording of its own.
 *  - the submit button carries `data-picker-add`. A tick is a checked `input[data-picker-ucid]`
 *    whose `data-picker-name` carries the player's name; the submit appends one hidden `ucid` and
 *    one hidden `member_name` per tick, in tick order. With nothing ticked the form does not post.
 *  - the roster filter carries `data-roster-filter` and each of the rows it hides carries
 *    `data-roster-row`; it matches the row's own text, case-folded.
 *
 * THE PANEL IS BOUNDED IN THE SHEET, not here: `.pick-list` owns the height and the scrollbar, so
 * the rows this file draws never turn into a page-length list.
 */
(function () {
  "use strict";

  /* typing is a burst: one request goes out when the burst stops. */
  var DEBOUNCE_MS = 180;
  /* one character is enough to ask: the query is a name FRAGMENT or a UCID fragment. */
  var MIN_CHARS = 1;

  function start() {
    var panels = document.querySelectorAll("[data-player-picker]");
    for (var index = 0; index < panels.length; index += 1) {
      boot(panels[index]);
    }
  }

  /* every panel reads its OWN nodes: a page with two rosters must not bind the first one twice. */
  function boot(panel) {
    var form = panel.querySelector("[data-picker-form]");
    var query = panel.querySelector("[data-picker-query]");
    var results = panel.querySelector("[data-picker-results]");
    if (!form || !query || !results) { return; }
    picker(panel, form, query, results);
    var filter = panel.querySelector("[data-roster-filter]");
    if (filter) { rosterFilter(panel, filter); }
  }

  /* the roster's UCIDs as the set "already a member" is decided by. */
  function rosterSet(text) {
    var found = [];
    var parts = String(text || "").split(/\s+/);
    for (var index = 0; index < parts.length; index += 1) {
      if (parts[index]) { found.push(parts[index].toLowerCase()); }
    }
    return found;
  }

  function picker(panel, form, query, results) {
    var url = form.getAttribute("data-picker-lookup") || "";
    var onRoster = rosterSet(form.getAttribute("data-picker-roster"));
    var empty = results.querySelector("[data-picker-empty]");
    var asked = "";       /* the query the in-flight request belongs to */
    var timer = null;     /* the debounce timer */
    var pending = null;   /* the in-flight request's controller, so a stale answer is dropped */

    function blank() {
      results.textContent = "";
      if (empty) { empty.hidden = true; }
    }

    function showEmpty() {
      results.textContent = "";
      if (!empty) { return; }
      empty.hidden = false;
      results.appendChild(empty);
    }

    function offered(players) {
      var found = [];
      var list = players && players.length ? players : [];
      for (var index = 0; index < list.length; index += 1) {
        var row = list[index];
        if (!row || !row.ucid) { continue; }
        /* A HIT ALREADY ON THE ROSTER IS NOT OFFERED: the operator cannot add a duplicate. */
        if (onRoster.indexOf(String(row.ucid).toLowerCase()) >= 0) { continue; }
        found.push({name: row.name || "", ucid: String(row.ucid)});
      }
      return found;
    }

    function paint(found) {
      if (!found.length) { showEmpty(); return; }
      results.textContent = "";
      if (empty) { empty.hidden = true; }
      for (var index = 0; index < found.length; index += 1) {
        var row = found[index];
        var label = document.createElement("label");
        label.className = "cfg-row";
        var tick = document.createElement("input");
        tick.type = "checkbox";
        tick.setAttribute("data-picker-ucid", row.ucid);
        tick.setAttribute("data-picker-name", row.name);
        label.appendChild(tick);
        var name = document.createElement("span");
        name.textContent = row.name || row.ucid;
        label.appendChild(name);
        var ucid = document.createElement("span");
        ucid.className = "mono";
        ucid.textContent = "(" + row.ucid + ")";
        label.appendChild(ucid);
        results.appendChild(label);
      }
    }

    function look(term) {
      asked = term;
      if (pending) { pending.abort(); }
      pending = window.AbortController ? new window.AbortController() : null;
      var request = {headers: {accept: "application/json"}, credentials: "same-origin"};
      if (pending) { request.signal = pending.signal; }
      window.fetch(url + "?q=" + encodeURIComponent(term), request)
        .then(function (response) { return response.ok ? response.json() : null; })
        .then(function (payload) {
          /* THE STALE ANSWER: the operator typed on while this was in flight. */
          if (term !== asked || String(query.value).trim() !== term) { return; }
          paint(offered(payload && payload.players));
        })
        .catch(function () { paint([]); });   /* refused, offline or aborted: the panel says so */
    }

    function onInput() {
      var term = String(query.value || "").trim();
      if (timer) { window.clearTimeout(timer); timer = null; }
      if (term.length < MIN_CHARS) {
        asked = "";
        if (pending) { pending.abort(); pending = null; }
        blank();
        return;
      }
      timer = window.setTimeout(function () { timer = null; look(term); }, DEBOUNCE_MS);
    }

    /* THE SUBMIT: the ticks become the form's own fields, and NOTHING TICKED POSTS NOTHING. */
    function onSubmit(event) {
      var ticks = results.querySelectorAll("[data-picker-ucid]");
      var chosen = [];
      for (var index = 0; index < ticks.length; index += 1) {
        if (ticks[index].checked) { chosen.push(ticks[index]); }
      }
      if (!chosen.length) {
        if (event && event.preventDefault) { event.preventDefault(); }
        return;
      }
      for (var at = 0; at < chosen.length; at += 1) {
        var ucid = chosen[at].getAttribute("data-picker-ucid");
        var name = chosen[at].getAttribute("data-picker-name") || "";
        var ucidField = document.createElement("input");
        ucidField.type = "hidden";
        ucidField.name = "ucid";
        ucidField.value = ucid;
        form.appendChild(ucidField);
        var nameField = document.createElement("input");
        nameField.type = "hidden";
        nameField.name = "member_name";
        nameField.value = name;
        form.appendChild(nameField);
      }
    }

    query.addEventListener("input", onInput);
    form.addEventListener("submit", onSubmit);
  }

  /* THE ROSTER FILTER: it shows and hides the rows already rendered — it asks nothing. */
  function rosterFilter(panel, filter) {
    function apply() {
      var needle = String(filter.value || "").trim().toLowerCase();
      var rows = panel.querySelectorAll("[data-roster-row]");
      for (var index = 0; index < rows.length; index += 1) {
        var text = String(rows[index].textContent || "").toLowerCase();
        rows[index].hidden = needle !== "" && text.indexOf(needle) < 0;
      }
    }
    filter.addEventListener("input", apply);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
