// Settings page: a single finger that moves down from the top of the page closes it.
// The browser handles scrolling, pinching and horizontal album browsing.
(() => {
  "use strict";
  const close = document.getElementById("closeSettings");
  let start = null;

  document.addEventListener("touchstart", (event) => {
    start = null;
    if (event.touches.length !== 1 || window.visualViewport?.scale > 1 ||
        event.target.closest("input, select, textarea, button, a, summary, dialog, .fields, .account-body")) return;
    if (window.scrollY > 1 && !event.target.closest(".mast")) return;
    const finger = event.touches[0];
    start = { x: finger.clientX, y: finger.clientY, id: finger.identifier };
  }, { passive: true });

  function distance(finger) {
    const dx = Math.abs(finger.clientX - start.x);
    const dy = finger.clientY - start.y;
    if (dy < -12 || (dx > 14 && dx > dy)) start = null;
    return dy > dx * 1.5 ? dy : 0;
  }

  document.addEventListener("touchmove", (event) => {
    if (start) distance(event.touches[0]);
  }, { passive: true });
  document.addEventListener("touchcancel", () => { start = null; }, { passive: true });
  document.addEventListener("touchend", (event) => {
    const finger = event.changedTouches[0];
    if (start && start.id === finger.identifier && distance(finger) >= 64) close.click();
    start = null;
  }, { passive: true });
})();
