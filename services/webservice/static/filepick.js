/* THE FILE CONTROL: a surface's own button, and the chosen file's name (or how many).
 *
 * A raw `<input type="file">` is drawn by the BROWSER: its button wears the browser's own chrome and
 * the browser's own LANGUAGE, on pages whose every other control is the surface's. The markup
 * therefore keeps the REAL input in the DOM — focusable and announced — but CLIPPED out of sight
 * (never `display:none`, never `aria-hidden`: either would take it away from a keyboard and a screen
 * reader), and puts a `<label for=...>` in front of the reader wearing the surface's own button.
 * This script is what the label cannot do on its own: it writes the CHOSEN FILE'S NAME, or — for a
 * picker that took several — the count sentence the PAGE hands it, into the span beside the control,
 * and it changes (or clears) if the reader picks again.
 *
 * IT IS AN ENHANCEMENT, AND ONLY THAT. With JavaScript off the input is still a real, operable file
 * field in the tab order — the reader can still choose files and submit them; only the friendly
 * readout is missing. Nothing about the form's correctness depends on this file.
 *
 * THE SPACE WARNING IS A COURTESY, NOT THE GATE. When the control carries the destination drive's
 * free bytes (`data-disk-free`) and a warning sentence to state (`data-file-warn`), a chosen file
 * larger than that free space gets the sentence beside its name. The server refuses such an upload
 * before it writes a byte whether or not this ran — this only tells the reader sooner. The warning
 * speaks about ONE file, so a control that took several shows the count instead.
 *
 * THE CONTRACT, so the markup and this file cannot drift: a control that opts in carries
 * `data-file-pick` and holds ONE `input[type="file"]` and ONE `[data-file-name]` span; this wires the
 * input's `change` to that span. `data-files-chosen` is optional and carries the surface's own
 * sentence for several chosen files, with a `{n}` hole for the count — the words belong to the page,
 * never to this file. `data-disk-free` / `data-file-warn` are optional and carry the warning above.
 */
(function () {
  "use strict";

  /* A control's attribute as text; a control that carries none — or none of them at all — is "". */
  function attribute(control, name) {
    if (!control || typeof control.getAttribute !== "function") { return ""; }
    return control.getAttribute(name) || "";
  }

  function wire(control) {
    var input = control.querySelector('input[type="file"]');
    var name = control.querySelector("[data-file-name]");
    if (!input || !name) { return; }

    var free = parseInt(attribute(control, "data-disk-free"), 10);
    var warning = attribute(control, "data-file-warn");
    var counted = attribute(control, "data-files-chosen");

    function paint() {
      /* A chosen file's name in the surface's own words, the count sentence when several were
         chosen and the page states one, and nothing at all when nothing is chosen (the browser's own
         "No file chosen" is chrome, and chrome is what this control removes). */
      var files = input.files && input.files.length ? input.files : [];
      var file = files.length ? files[0] : null;
      var tooBig = !!file && warning !== "" && !isNaN(free) && file.size > free;
      if (name.classList && name.classList.toggle) { name.classList.toggle("st-warn", tooBig); }
      if (!file) {
        name.textContent = "";
        return;
      }
      if (files.length > 1 && counted !== "") {
        name.textContent = counted.split("{n}").join(String(files.length));
        return;
      }
      name.textContent = tooBig ? file.name + " — " + warning : file.name;
    }

    input.addEventListener("change", paint);
    paint();
  }

  function start() {
    var controls = document.querySelectorAll("[data-file-pick]");
    for (var index = 0; index < controls.length; index += 1) { wire(controls[index]); }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", start);
  } else {
    start();
  }
})();
