/* THE FINDING PAGE'S SCREENSHOT MODAL — show the viewer frame at full size.
 *
 * The viewer image is an ordinary anchor to the screenshot, so with JavaScript off it opens the
 * image file directly. With this script the anchor opens the native dialog instead, filled from
 * the clicked frame's data attributes; the dialog closes on its Close button, on Escape and on a
 * press of the backdrop. Thumbnails are plain links that select the frame on the page and are not
 * touched here.
 */
(function () {
  "use strict";

  var dialog = document.getElementById("ac-shot-modal");
  if (!dialog) { return; }
  var image = dialog.querySelector(".ac-modal-img");
  var caption = dialog.querySelector(".ac-modal-caption");
  var closeButton = dialog.querySelector(".ac-modal-close");
  if (!image || !closeButton) { return; }

  function closeDialog() {
    if (dialog.open) { dialog.close(); }
  }

  document.addEventListener("click", function (event) {
    var trigger = event.target.closest ? event.target.closest("[data-shot-open]") : null;
    if (!trigger) { return; }
    var url = trigger.getAttribute("data-shot-url") || trigger.getAttribute("href") || "";
    if (!url) { return; }
    event.preventDefault();
    image.src = url;
    image.alt = trigger.getAttribute("data-shot-alt") || "";
    if (caption) { caption.textContent = trigger.getAttribute("data-shot-caption") || ""; }
    if (typeof dialog.showModal === "function") {
      dialog.showModal();
    } else {
      window.location.href = url;
    }
  });

  closeButton.addEventListener("click", closeDialog);

  dialog.addEventListener("cancel", function (event) {
    event.preventDefault();
    closeDialog();
  });

  dialog.addEventListener("click", function (event) {
    if (event.target === dialog) { closeDialog(); }
  });
})();
