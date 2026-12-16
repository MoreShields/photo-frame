(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const panel = $("updates"), check = $("updateCheck"), install = $("updateInstall");
  const labels = {
    idle: "Not checked yet", checking: "Checking…", available: "Update available",
    current: "Up to date", installing: "Updating…", check_failed: "Couldn’t check",
    install_failed: "Update failed", unavailable: "Reconnecting…"
  };
  const hints = {
    available: "Keep your frame plugged in. It may restart during the update.",
    installing: "Keep your frame plugged in while it updates. This can take a few minutes.",
    check_failed: "Check your internet connection and try again.",
    install_failed: "Check for updates to try again.",
    unavailable: "Waiting for the frame to respond."
  };
  let timer, pending = false, confirming = false;
  async function request(action = "status") {
    if (pending || confirming) return;
    pending = true;
    clearTimeout(timer);
    check.disabled = install.disabled = true;
    let state = "unavailable";
    try {
      const response = await fetch("/api/update/" + action, {
        cache: "no-store", signal: AbortSignal.timeout(8000),
        ...(action === "status" ? {} : {
          method: "POST", headers: {"Content-Type": "application/json"}, body: "{}"
        })
      });
      if (response.ok) state = (await response.json()).state;
    } catch { /* A restart can interrupt the connection. */ }
    if (state !== "unavailable") panel.hidden = false;
    $("updateState").textContent = labels[state];
    $("updateHint").textContent = hints[state] || "Your frame checks automatically. Tap refresh to check now.";
    install.hidden = state !== "available";
    const busy = ["checking", "installing", "unavailable"].includes(state);
    check.disabled = install.disabled = busy;
    pending = false;
    timer = setTimeout(() => request(), busy && !panel.hidden ? 3000 : 60000);
  }
  panel.addEventListener("toggle", () => { if (panel.open) request(); });
  check.onclick = () => request("check");
  install.onclick = async () => {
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
