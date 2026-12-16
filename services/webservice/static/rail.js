/* The phone-width rail's drawer: the one script that moves the panel.
 *
 * Above the 760px breakpoint the rail is a column and this script does nothing observable — the panel
 * is in the grid, `side-open` changes no rule, and the toggle is `display: none`.
 *
 * Below it the stylesheet puts the rail off-canvas, so something has to move it. That is all this
 * does:
 *   - the bar's `[data-rail-toggle]` flips `side-open` on the shell and `aria-expanded` on itself;
 *   - Escape closes the panel (the one key a panel opened from a button is expected to answer);
 *   - a press on the scrim — the dimmed page — closes it;
 *   - a press on any entry inside the panel closes it, because the link is about to move the page and
 *     a panel left open over a reloading page is a panel the operator has to close twice;
 *   - focus follows: into the panel on open, back to the button on close.
 *
 * NO STATE IS STORED: the class lives for the page's lifetime, so a reload starts closed.
 *
 * With this file absent the panel could not be opened, so the shell also carries a `<noscript>` link
 * to `rail-noscript.css`, which puts the rail back into the flow.
 */
(() => {
  "use strict";

  const shell = document.body;
  const toggle = shell.querySelector("[data-rail-toggle]");
  const panel = document.getElementById("rail");
  if (!toggle || !panel) return;

  const scrim = shell.querySelector(".rail-scrim");
  const isOpen = () => shell.classList.contains("side-open");

  function set(open) {
    shell.classList.toggle("side-open", open);
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) {
      const first = panel.querySelector("a");
      if (first) first.focus({ preventScroll: true });
    } else {
      toggle.focus({ preventScroll: true });
    }
  }

  toggle.addEventListener("click", () => set(!isOpen()));
  if (scrim) scrim.addEventListener("click", () => set(false));
  panel.addEventListener("click", (event) => {
    if (event.target.closest("a") && isOpen()) set(false);
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && isOpen()) set(false);
  });
})();
