/* The staff-note switch, flipped inside the page instead of by a request.
 *
 * The switch is a `<button type="button" class="st-sw">` inside the composer form. Pressing it:
 *
 *   1. flips `.on` and `aria-pressed` on the button, and `is-note` on the form;
 *   2. ENABLES or DISABLES the form's hidden `hidden` field — a disabled field is not submitted, so
 *      the reply POST reads "note" only while the switch is lit;
 *   3. rewrites the mode sentence and the submit button's own word from the `data-say-*` /
 *      `data-send-*` attributes the page rendered (translated server-side, so this file carries no
 *      user-visible string);
 *   4. records the mode in the address with `history.replaceState`, without a request.
 *
 * It NEVER touches the textarea: that is the whole point, because the request it replaces
 * re-rendered the page and threw the typed draft away. With scripting off the button does nothing
 * and the `<noscript>` link the page rendered is what changes the mode — a reload, as before.
 *
 * The contract, so the markup and this file cannot drift: a form carrying `data-note-form` holds ONE
 * `[data-note-switch]` button and ONE `input[name="hidden"]`.
 */
(function () {
  "use strict";

  function attribute(element, name) {
    return (element && element.getAttribute && element.getAttribute(name)) || "";
  }

  function wire(form) {
    var sw = form.querySelector("[data-note-switch]");
    var flag = form.querySelector('input[name="hidden"]');
    if (!sw || !flag) { return; }
    var say = form.querySelector("[data-note-say]");
    var send = form.querySelector("[data-note-send]");

    sw.addEventListener("click", function () {
      var on = !sw.classList.contains("on");
      sw.classList.toggle("on", on);
      sw.setAttribute("aria-pressed", on ? "true" : "false");
      form.classList.toggle("is-note", on);
      flag.disabled = !on;
      if (say) { say.textContent = on ? attribute(sw, "data-say-on") : attribute(sw, "data-say-off"); }
      if (send) { send.textContent = on ? attribute(sw, "data-send-on") : attribute(sw, "data-send-off"); }
      /* the mode survives a reload without a render; a browser that refuses the history call
         (file://, a sandbox) keeps the mode in the page, which is where the reader is anyway */
      try {
        history.replaceState(null, "", on ? "?note=1" : window.location.pathname);
      } catch (ignored) { /* the address keeps its old value; nothing else changes */ }
    });
  }

  var forms = document.querySelectorAll("form[data-note-form]");
  for (var index = 0; index < forms.length; index += 1) { wire(forms[index]); }
})();
