(() => {
  "use strict";
  const button = document.getElementById("updates");
  const version = document.getElementById("updateVersion");
  const labels = {
    idle: "Check for updates", checking: "Checking for updates", available: "Install update",
    current: "Up to date. Check again", installing: "Installing update",
    check_failed: "Check failed. Try again", install_failed: "Update failed. Check again",
    unavailable: "Reconnecting"
  };
  let timer, pending = false, confirming = false;
  async function request(action = "status") {
    if (pending || confirming) return;
    pending = true;
    clearTimeout(timer);
    button.disabled = true;
    let state = "unavailable";
    try {
      const response = await fetch("/api/update/" + action, {
        cache: "no-store", signal: AbortSignal.timeout(8000),
        ...(action === "status" ? {} : {
          method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"
        })
      });
      if (response.ok) {
        const data = await response.json();
        state = data.state;
        if (data.version) version.textContent = "v" + data.version;
      }
    } catch { /* A restart can interrupt the connection. */ }
    if (state !== "unavailable") button.hidden = false;
    const busy = ["checking", "installing", "unavailable"].includes(state);
    button.dataset.state = state;
    button.classList.toggle("primary", state === "available");
    button.setAttribute("aria-label", labels[state]);
    button.setAttribute("aria-busy", String(busy));
    button.disabled = busy;
    pending = false;
    timer = setTimeout(() => request(), busy && !button.hidden ? 3000 : 60000);
  }
  button.onclick = async () => {
    if (button.dataset.state !== "available") return request("check");
    confirming = true;
    const ok = await confirmDialog({
      title: "Update your frame?", action: "Update",
      message: "The display may go dark or restart. Keep the frame plugged in until your photos return."
    });
    confirming = false;
    request(ok ? "install" : "status");
  };
  request();
})();
