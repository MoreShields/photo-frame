// Confirm dialog in the style of the settings page, for questions before an action.
//   if (await confirmDialog({ title, message, action: "Disconnect" })) { ... }
// It is a modal <dialog>: the page behind it is inert and focus stays inside.
// Escape, the Cancel button and a tap on the backdrop give false. Cancel has the
// first focus, so Enter does not start the action. Focus goes back to the
// element that had it before.
window.confirmDialog = (() => {
  "use strict";
  let dialog, title, text, cancelButton, actionButton, finish = null;

  function build() {
    dialog = document.createElement("dialog");
    dialog.className = "confirm";
    dialog.setAttribute("aria-labelledby", "confirmTitle");
    dialog.setAttribute("aria-describedby", "confirmText");
    dialog.innerHTML =
      '<div class="confirm-card">' +
        '<h2 id="confirmTitle"></h2>' +
        '<p id="confirmText"></p>' +
        '<div class="confirm-actions">' +
          '<button type="button" class="btn" value="cancel"></button>' +
          '<button type="button" class="btn destructive" value="ok"></button>' +
        "</div>" +
      "</div>";
    [title, text, cancelButton, actionButton] = dialog.querySelectorAll("h2, p, button");
    dialog.addEventListener("click", (event) => {
      // The dialog element has no padding, so a click on it is a click on the backdrop.
      if (event.target === dialog) dialog.close("cancel");
      const button = event.target.closest("button");
      if (button) dialog.close(button.value);
    });
    dialog.addEventListener("close", () => {
      if (finish) finish(dialog.returnValue === "ok");
    });
    document.body.append(dialog);
  }

  return ({ title: heading, message = "", action = "OK", cancel = "Cancel" }) => new Promise((resolve) => {
    if (!dialog) build();
    if (dialog.open) { resolve(false); return; }
    const opener = document.activeElement;
    title.textContent = heading;
    text.textContent = message;
    text.hidden = !message;
    cancelButton.textContent = cancel;
    actionButton.textContent = action;
    dialog.returnValue = "";
    finish = (ok) => {
      finish = null;
      if (opener && opener.isConnected && opener !== document.body) opener.focus({ preventScroll: true });
      resolve(ok);
    };
    dialog.showModal();
    cancelButton.focus();
  });
})();
