(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const panel = $("updates"), check = $("updateCheck"), install = $("updateInstall");
  const labels = {
    idle: "Not checked yet", checking: "Checking…", available: "Needs update",
    current: "Up to date", installing: "Updating…", check_failed: "Couldn’t check",
    install_failed: "Update failed", unavailable: "Reconnecting…"
  };
  const marks = {
    current: "m8 12 3 3 5-6",
    available: "M12 16V8m-4 4 4-4 4 4",
    error: "M12 7v6m0 3v.1",
    waiting: "M12 7v5l3 2"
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
      if (response.ok) {
        const data = await response.json();
        state = data.state;
        if (data.version) $("updateVersion").textContent = "v" + data.version;
      }
    } catch { /* A restart can interrupt the connection. */ }
    if (state !== "unavailable") panel.hidden = false;
    $("updateState").textContent = labels[state];
    panel.dataset.state = state;
    $("updateMark").setAttribute("d", marks[state] || (state.endsWith("_failed") ? marks.error : marks.waiting));
    install.hidden = state !== "available";
    const busy = ["checking", "installing", "unavailable"].includes(state);
    check.disabled = install.disabled = busy;
    pending = false;
    timer = setTimeout(() => request(), busy && !panel.hidden ? 3000 : 60000);
  }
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
