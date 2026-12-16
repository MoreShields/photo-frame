/* Wi-Fi row on the owner settings page.
 *   GET  /api/wifi/status  → {state, ssid, scanning, networks: [{ssid, security, signal, known, connected}]}
 *   POST /api/wifi/scan    ← {}
 *   POST /api/wifi/connect ← {ssid, security, password?}  (password: only for a psk network that is not saved)
 *   POST /api/wifi/forget  ← {ssid, security}
 * state: unavailable | disconnected | connecting | connected. security: open | psk. signal: 1 to 4.
 * Each POST gives the new status, or {error}.
 *
 * A tap on a network connects to it. A network that needs a password opens the password form
 * below it first. The password stays in its field only until the frame connects or the form closes. */
(() => {
  "use strict";
  const $ = id => document.getElementById(id);
  const row = $("wifi"), list = $("wfList"), form = $("wfForm"), pass = $("wfPass");
  const BADGE = { disconnected: "Not connected", connecting: "Connecting…" };
  const OPEN_POLL = 3000, CLOSED_POLL = 30000;
  const ICON = '<svg viewBox="0 0 24 24" aria-hidden="true" ';
  const LOCK = ICON + 'fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" ' +
    'stroke-linejoin="round"><path d="M8 11V8a4 4 0 0 1 8 0v3M6 11h12v9H6z"/></svg>';
  const BARS = [[3, 15], [8, 11], [13, 7], [18, 3]];  // x and top of each signal bar

  let available = false;
  let pending = false;   // a scan, connect or forget request is in progress
  let generation = 0;    // changes with each request, so an older status poll cannot replace its result
  let chosen = null;     // network that the password form is open for
  let shown = "";        // the rendered network list, as JSON
  let lastPoll = 0;

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  const signalIcon = level => ICON + 'fill="currentColor">' + BARS.map(([x, top], i) =>
    `<rect x="${x}" y="${top}" width="3" height="${21 - top}" rx="1"${i < level ? "" : ' opacity=".25"'}/>`).join("") + "</svg>";

  function note(text, error) {
    const n = $("wfNote");
    n.hidden = !text;
    n.classList.toggle("error", !!error);
    n.textContent = text || "";
  }

  function passwordError(text) {
    $("wfPassHelp").hidden = !text;
    $("wfPassHelp").textContent = text || "";
    pass.setAttribute("aria-invalid", String(!!text));
  }

  function closeForm() {
    chosen = null;
    pass.value = "";
    pass.type = "password";
    $("wfShowPass").textContent = "Show";
    $("wfShowPass").setAttribute("aria-pressed", "false");
    passwordError("");
    form.hidden = true;
    list.after(form);
  }

  function item(network) {
    const li = el("li");
    const line = el("div", "wf-line");
    const name = el(network.connected ? "div" : "button", "wf-net");
    name.append(el("span", "wf-name", network.ssid));
    if (network.connected || network.known) name.append(el("small", "", network.connected ? "Connected" : "Saved"));
    name.insertAdjacentHTML("beforeend", (network.security === "psk" ? LOCK : "") + signalIcon(network.signal));
    if (!network.connected) {
      name.type = "button";
      name.setAttribute("aria-label", `${network.ssid}, ${network.security === "psk" ? "secured" : "open"}, ` +
        `signal ${network.signal} of 4`);
      name.onclick = () => choose(network, li);
    }
    line.append(name);
    if (network.known) {
      const forget = el("button", "btn ghost small", "Forget");
      forget.type = "button";
      forget.setAttribute("aria-label", "Forget " + network.ssid);
      forget.onclick = () => forgetNetwork(network);
      line.append(forget);
    }
    li.append(line);
    return li;
  }

  function render(status) {
    const networks = Array.isArray(status.networks) ? status.networks : [];
    available = status.state in BADGE || status.state === "connected";
    $("wfState").textContent = status.state === "connected" ? status.ssid || "Connected" :
      BADGE[status.state] || "Unavailable";
    $("wfActions").hidden = !available;
    $("wfScan").disabled = pending || status.scanning === true;
    $("wfScan").textContent = status.scanning ? "Scanning…" : "Scan again";
    $("wfEmpty").hidden = available && networks.length > 0;
    $("wfEmpty").textContent = !available ? "This frame has no Wi-Fi that it can use." :
      status.scanning ? "Looking for networks…" : "No networks found.";
    // The list does not change while the password form is open, so the field keeps the focus.
    const key = JSON.stringify(networks);
    if (chosen || key === shown) return;
    shown = key;
    list.replaceChildren(...networks.map(item));
  }

  async function poll() {
    if (document.hidden || pending) return;
    const seq = generation;
    lastPoll = Date.now();
    try {
      const response = await fetch("/api/wifi/status", { cache: "no-store" });
      if (!response.ok) throw new Error();
      const status = await response.json();
      if (seq === generation) render(status);
    } catch {
      if (seq === generation) $("wfState").textContent = "Frame unavailable";
    }
  }

  // Sends one action. Gives the error text, or "" after the new status is on the page.
  async function send(action, body) {
    pending = true;
    generation++;
    $("wfScan").disabled = true;
    row.setAttribute("aria-busy", "true");
    let status = null, error = "";
    try {
      const response = await fetch("/api/wifi/" + action, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      });
      const result = await response.json();
      if (response.ok) status = result;
      else error = result.error || "Couldn’t change the Wi-Fi connection.";
    } catch {
      error = "Couldn’t reach the frame.";
    }
    pending = false;
    row.setAttribute("aria-busy", "false");
    if (status) {
      if (action === "connect") closeForm();
      render(status);
    } else {
      $("wfScan").disabled = false;
    }
    return error;
  }

  function choose(network, li) {
    if (pending) return;
    note("");
    closeForm();
    if (network.security === "psk" && !network.known) {
      chosen = network;
      li.append(form);
      form.hidden = false;
      pass.focus();
    } else {
      connect(network);
    }
  }

  async function connect(network) {
    note(`Connecting to ${network.ssid}…`);
    note(await send("connect", { ssid: network.ssid, security: network.security }), true);
  }

  async function forgetNetwork(network) {
    if (pending || !(await window.confirmDialog({
      title: `Forget ${network.ssid}?`,
      message: "The frame removes the saved password" +
        (network.connected ? " and disconnects from this network." : " of this network."),
      action: "Forget",
    })) || pending) return;
    closeForm();
    note(await send("forget", { ssid: network.ssid, security: network.security }), true);
  }

  async function scan() {
    if (pending || !available) return poll();
    note(await send("scan", {}), true);
  }

  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (pending || !chosen) return;
    if (pass.value.length < 8) {
      passwordError("A Wi-Fi password has 8 or more characters.");
      return pass.focus();
    }
    passwordError("");
    $("wfConnect").disabled = true;
    $("wfConnect").textContent = "Connecting…";
    const error = await send("connect", { ssid: chosen.ssid, security: chosen.security, password: pass.value });
    $("wfConnect").disabled = false;
    $("wfConnect").textContent = "Connect";
    if (error) {
      passwordError(error);
      pass.focus();
    }
  });
  $("wfCancel").addEventListener("click", () => { if (!pending) closeForm(); });
  $("wfShowPass").addEventListener("click", () => {
    const show = pass.type === "password";
    pass.type = show ? "text" : "password";
    $("wfShowPass").textContent = show ? "Hide" : "Show";
    $("wfShowPass").setAttribute("aria-pressed", String(show));
    pass.focus();
  });
  $("wfScan").addEventListener("click", scan);
  row.addEventListener("toggle", () => {
    if (row.open) scan();
    else if (!pending) closeForm();
  });
  window.addEventListener("pagehide", () => { pass.value = ""; });
  document.addEventListener("visibilitychange", poll);
  setInterval(() => {
    if (Date.now() - lastPoll >= (row.open ? OPEN_POLL : CLOSED_POLL)) poll();
  }, 1000);
  poll();
})();
