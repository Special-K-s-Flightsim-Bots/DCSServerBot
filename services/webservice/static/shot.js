/* THE SCREENSHOT MODAL — the enlarged viewer over the page the capture arrived on.
 *
 * The modal is server-rendered (base.html), so with JavaScript off the image shows at its natural
 * size and the Close link navigates to `screenshot.back`. With this script, Escape and a press on
 * the backdrop close the overlay in place; the Close link stays a real link and is not touched.
 */
(function () {
  "use strict";

  var overlay = document.querySelector(".shot-back");
  if (!overlay) { return; }

  function closeOverlay() {
    if (overlay.parentNode) { overlay.parentNode.removeChild(overlay); }
  }

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" || event.key === "Esc") { closeOverlay(); }
  });

  overlay.addEventListener("click", function (event) {
    if (event.target === overlay) { closeOverlay(); }
  });
})();
