/*
  THE COMBO BOX — a text field carrying a `<datalist>`, with OUR list drawn over the browser's.

  The markup alone is the control: an `<input list="...">` narrows the browser's own suggestion popup
  as the operator types, and with JavaScript off that popup is exactly what they get. What no
  stylesheet reaches is that popup — the browser draws it in the OS's colours, which on the console's
  dark surface is a light native panel. This script therefore REPLACES it: the same options, drawn in
  the `lk-` classes the UCID suggestions already wear (static/player-lookup.js), so a mission box and
  a lookup box cannot look like two different controls.

  It adds nothing the markup cannot do on its own. Every option still comes from the field's own
  `<datalist>`, the value posted is still what the operator sees in the box, and a partial name left
  un-picked travels as typed — the ACTION resolves it against a fresh list and refuses what names
  nothing, which is where that judgement belongs.

  Progressive enhancement is the rule: this file only ever ADDS a panel. The `<input>` keeps its
  `list` attribute (a browser without this script falls back to its own popup), and nothing here
  touches the form.
*/
(function () {
  "use strict";

  var MAX_ITEMS = 60;

  function optionsOf(input) {
    var id = input.getAttribute("list");
    var list = id ? document.getElementById(id) : null;
    var out = [];
    if (!list) { return out; }
    var opts = list.querySelectorAll("option");
    for (var i = 0; i < opts.length; i++) {
      var value = opts[i].getAttribute("value") || opts[i].textContent || "";
      if (value) { out.push(value); }
    }
    return out;
  }

  function enhance(input) {
    var values = optionsOf(input);
    if (!values.length) { return; }

    var wrap = input.parentNode;
    var list = document.createElement("ul");
    list.className = "lk-list";
    list.hidden = true;
    wrap.appendChild(list);

    var shown = [];
    var active = -1;

    function close() {
      list.hidden = true;
      active = -1;
    }

    function pick(index) {
      if (index < 0 || index >= shown.length) { return; }
      input.value = shown[index];
      close();
      input.focus();
      /* A PICK IS A CHANGE, even though it was the script that wrote the value: everything that
         follows the mission (the launch dialog's weather read) listens for `change`, and a value set
         from script fires nothing on its own. Typing raises `input`, so both roads end in the same
         event the page already understands. */
      input.dispatchEvent(new Event("change", {bubbles: true}));
    }

    function mark(index) {
      var items = list.querySelectorAll(".lk-opt");
      for (var i = 0; i < items.length; i++) {
        items[i].className = (i === index) ? "lk-opt sel" : "lk-opt";
      }
      active = index;
      if (index >= 0 && items[index] && items[index].scrollIntoView) {
        items[index].scrollIntoView({block: "nearest"});
      }
    }

    function render(query) {
      var needle = (query || "").toLowerCase();
      shown = [];
      for (var i = 0; i < values.length; i++) {
        if (!needle || values[i].toLowerCase().indexOf(needle) !== -1) {
          shown.push(values[i]);
        }
        if (shown.length >= MAX_ITEMS) { break; }
      }
      list.textContent = "";
      if (!shown.length) { close(); return; }
      for (var j = 0; j < shown.length; j++) {
        var item = document.createElement("li");
        item.className = "lk-opt";
        var name = document.createElement("span");
        name.className = "lk-name";
        name.textContent = shown[j];
        item.appendChild(name);
        item.setAttribute("data-index", String(j));
        list.appendChild(item);
      }
      list.hidden = false;
      /* THE FIRST MATCH IS MARKED, never selected: Enter picks it, but a box the operator is only
         typing into keeps what they typed until they say so. */
      mark(0);
    }

    list.addEventListener("mousedown", function (event) {
      var item = event.target.closest ? event.target.closest(".lk-opt") : null;
      if (item) {
        event.preventDefault();
        pick(parseInt(item.getAttribute("data-index"), 10));
      }
    });

    input.addEventListener("input", function () { render(input.value); });
    /* A FOCUS SHOWS THE WHOLE ROTATION, with the name it already holds marked — never that name as
       a filter. The box arrives holding the start mission, so filtering by its own value would open
       a one-item list and the control would not behave like the dropdown it replaces. Typing narrows
       from there; clearing the box (the chip beside it) puts the whole list back. */
    input.addEventListener("focus", function () {
      render("");
      for (var i = 0; i < shown.length; i++) {
        if (shown[i] === input.value) { mark(i); return; }
      }
    });
    input.addEventListener("keydown", function (event) {
      if (event.key === "ArrowDown") {
        event.preventDefault();
        if (list.hidden) { render(input.value); } else { mark(Math.min(active + 1, shown.length - 1)); }
      } else if (event.key === "ArrowUp") {
        event.preventDefault();
        if (!list.hidden) { mark(Math.max(active - 1, 0)); }
      } else if (event.key === "Enter") {
        if (!list.hidden && active >= 0) {
          /* The pick is what Enter means INSIDE the open list; outside it Enter stays the dialog's
             own submit, which is why this branch is gated on the list being drawn. */
          event.preventDefault();
          pick(active);
        }
      } else if (event.key === "Escape" && !list.hidden) {
        /* Escape closes the list and NOT the dialog: the page's own keyboard handler exits on Escape,
           so the two must not fire from the same key press. */
        event.preventDefault();
        event.stopPropagation();
        close();
      } else if (event.key === "Tab") {
        close();
      }
    });
    input.addEventListener("blur", function () { window.setTimeout(close, 120); });

    /* THE CLEAR CHIP. It ships `hidden` and only a running script can make it do what it says, so it
       is unhidden here and nowhere else — a button that clears a box nobody can see it beside is
       exactly the dead knob the console forbids. Emptying the box is a CHANGE: the launch then keeps
       the server's own start mission, which is the same statement an untouched box makes. */
    var clear = document.querySelector('[data-clear="' + input.id + '"]');
    if (clear) {
      clear.hidden = false;
      clear.addEventListener("click", function (event) {
        event.preventDefault();
        input.value = "";
        render("");
        input.dispatchEvent(new Event("change", {bubbles: true}));
        input.focus();
      });
    }
  }

  function boot() {
    var fields = document.querySelectorAll("input[data-combo]");
    for (var i = 0; i < fields.length; i++) { enhance(fields[i]); }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
