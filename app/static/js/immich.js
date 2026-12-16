(() => {
  const $ = id => document.getElementById(id);
  const labels = {
    connected: "Connected", offline: "Offline · using cached photos",
    reauth_required: "Reconnect required", disconnected: "Disconnected", unavailable: "Unavailable"
  };
  let pending = false;
  let generation = 0;
  let serverUrl;

  function render(status) {
    $("imState").textContent = labels[status.state] || "Unavailable";
    if (serverUrl !== status.serverUrl) {
      serverUrl = status.serverUrl;
      if (document.activeElement !== $("imUrl")) $("imUrl").value = serverUrl || "";
    }
    $("imSave").textContent = status.state === "reauth_required" ? "Reconnect Immich" :
      serverUrl ? "Update connection" : "Connect Immich";
    $("imDisconnect").hidden = !serverUrl;
  }

  async function poll() {
    if (document.hidden || pending) return;
    const seq = generation;
    try {
      const response = await fetch("/api/immich/status", { cache: "no-store" });
      if (!response.ok) throw new Error();
      const status = await response.json();
      if (seq === generation) {
        render(status);
        if (status.serverUrl) window.frameSettings.reload();
      }
    } catch {
      if (seq === generation) $("imState").textContent = "Frame unavailable";
    }
  }

  async function change(action, body) {
    if (pending) return;
    pending = true;
    generation++;
    $("imSave").disabled = $("imDisconnect").disabled = true;
    $("imMessage").textContent = action === "connect" ? "Checking connection…" : "Disconnecting…";
    try {
      const response = await fetch("/api/immich/" + action, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      });
      const result = await response.json();
      if (response.ok) {
        render(result);
        $("imMessage").textContent = action === "connect" ? "Choose albums in the gallery above." : "";
        await window.frameSettings.reload();
      } else {
        $("imMessage").textContent = result.error || "Couldn’t update the connection.";
      }
    } catch {
      $("imMessage").textContent = "Couldn’t reach the frame.";
    } finally {
      pending = false;
      $("imSave").disabled = $("imDisconnect").disabled = false;
    }
  }

  $("imConnect").addEventListener("submit", event => {
    event.preventDefault();
    const key = $("imKey").value;
    $("imKey").value = "";
    change("connect", { serverUrl: $("imUrl").value.trim(), apiKey: key });
  });
  $("imDisconnect").addEventListener("click", async () => {
    if (await window.confirmDialog({
      title: "Disconnect Immich?",
      message: "The frame removes its saved key, album choices and cached photos.",
      action: "Disconnect",
    })) {
      $("imKey").value = "";
      change("disconnect", {});
    }
  });
  window.addEventListener("pagehide", () => { $("imKey").value = ""; });
  document.addEventListener("visibilitychange", poll);
  setInterval(poll, 30000);
  poll();
})();
