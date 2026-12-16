/* iCloud connection panel on the owner settings page.
 *   GET  /api/icloud/status     → {state, message, …}
 *   POST /api/icloud/login      ← {username, password, rememberPassword?}  (rememberPassword: optional
 *                                 boolean, sent when encrypted storage is available)
 *   POST /api/icloud/verify     ← {code}
 *   POST /api/icloud/disconnect ← {}
 * state: disconnected | connecting | needs_code | connected | error | reauth_required.
 * passwordStorageAvailable (bool): true when the frame can encrypt the password.
 * POST responses may carry a status object; otherwise the status is re-read.
 * Optional status fields: username (account label) and syncing (bool).
 *
 * Secrets: the password and code are read from their fields, the fields are emptied before the
 * request is sent, and neither value is kept, logged or written to storage. The inputs have no
 * name attribute and live outside the settings form, so they can never be part of a settings save. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const card = $("icloud");
  if (!card) return;

  const STATES = ["disconnected", "connecting", "needs_code", "connected", "error", "reauth_required"];
  const BADGE = {
    loading: "Checking…",
    unavailable: "Unavailable",
    disconnected: "Not connected",
    connecting: "Signing in",
    needs_code: "Code needed",
    connected: "Connected",
    error: "Not connected",
    reauth_required: "Sign in again"
  };
  const PANEL_FOR = {
    unavailable: "icUnavailable",
    disconnected: "icLogin",
    error: "icLogin",
    reauth_required: "icLogin",
    connecting: "icWorking",
    needs_code: "icCode",
    connected: "icConnected"
  };
  const PANELS = ["icUnavailable", "icLogin", "icWorking", "icCode", "icConnected"];

  let status = null;       // last normalized status from the frame
  let shownState = "loading";
  let busy = false;        // a login/verify/disconnect request is in flight
  let seq = 0;             // bumps on every action so in-flight polls can't overwrite its result
  let pollTimer = 0;
  let pollFailures = 0;
  let settingsInfo = window.frameSettings?.snapshot(); // latest "frame:settings" detail from settings.js
  let lastReload = 0;
  let listing = false;     // connected, and the first album list is not here
  /* ---------------- Helpers ---------------- */

  async function call(path, body) {
    let r;
    try {
      r = await fetch(path, {
        method: body ? "POST" : "GET",
        cache: "no-store",
        credentials: "same-origin",
        headers: body ? { "Content-Type": "application/json", Accept: "application/json" } : { Accept: "application/json" },
        body: body ? JSON.stringify(body) : undefined
      });
    } catch (e) {
      throw new Error("The frame didn’t respond. Make sure this device is on the same Wi-Fi.");
    }
    let data = null;
    try { data = await r.json(); } catch (e) { /* empty or non-JSON body */ }
    if (!r.ok) {
      const msg = data && (data.message || data.error || data.detail);
      const err = new Error(typeof msg === "string" && msg ? msg : `The frame answered ${r.status}.`);
      const state = data && (data.status || data);
      if (state && STATES.includes(state.state)) err.status = state;
      throw err;
    }
    return data;
  }

  const str = (v) => (typeof v === "string" ? v.trim() : "");

  function normalize(d) {
    d = d && typeof d === "object" ? d : {};
    return {
      state: STATES.includes(d.state) ? d.state : "error",
      message: str(d.message),
      username: str(d.username) || str(d.account) || str(d.appleId),
      syncing: d.syncing === true || (d.state === "connected" && d.busy === true),
      listing: d.state === "connected" && !str(d.lastRefresh), // the first album list is not here
      canRemember: d.passwordStorageAvailable === true
    };
  }

  // A note from the owner's own action (bad code, failed sign-in, validation) stays put until the
  // state changes, so a background poll can't replace "That code didn't work" a second later.
  let sticky = false;
  function flash(kind, text) {
    sticky = !!text;
    note(kind, text);
  }
  function note(kind, text) {
    const n = $("icNote");
    n.hidden = !text;
    n.className = "ic-note" + (kind ? " " + kind : "");
    n.textContent = text || "";
  }

  function clearSecrets() {
    $("icPass").value = "";
    $("icPass").type = "password";
    $("icShowPass").textContent = "Show";
    $("icShowPass").setAttribute("aria-pressed", "false");
    $("icCodeInput").value = "";
    $("icVerify").disabled = true;
  }

  function accountAtStake() {
    return hasAlbums() || !!settingsInfo?.hasICloudSelection;
  }

  function renderCancel() {
    const keep = accountAtStake();
    $("icCancelWorking").hidden = keep;
    $("icCancelCode").hidden = keep;
    $("icWorkingKeep").hidden = !keep;
    $("icCodeKeep").hidden = !keep;
  }

  function setBusy(on, button) {
    busy = on;
    card.setAttribute("aria-busy", String(on));
    card.querySelectorAll(".ic-panel button, .ic-panel input").forEach((n) => {
      if (n.id === "icVerify" && !on) {
        n.disabled = digits($("icCodeInput").value).length !== 6;
      } else {
        n.disabled = on;
      }
    });
    if (button) button.classList.toggle("busy", on);
  }

  const digits = (v) => String(v || "").replace(/\D+/g, "");

  /* ---------------- Rendering ---------------- */

  function showPanel(state) {
    const target = PANEL_FOR[state];
    PANELS.forEach((id) => { $(id).hidden = id !== target; });
  }

  function apply(next, opts) {
    opts = opts || {};
    const prev = status ? status.state : shownState;
    status = next;
    const state = next.state;
    const changed = state !== shownState;
    shownState = state;
    card.dataset.state = state;
    $("icBadge").textContent = BADGE[state] || state;

    if (changed) {
      // Anything typed for a step we've left is no longer useful; don't let it linger.
      if (state !== "needs_code") $("icCodeInput").value = "";
      if (PANEL_FOR[state] !== "icLogin") clearSecrets();
      showPanel(state);
      card.open = state !== "connected";
      if (state === "needs_code" && !busy) setTimeout(() => $("icCodeInput").focus(), 0);
    }

    // Login panel: wording differs between first connect, retry and reconnect.
    const reconnect = state === "reauth_required";
    $("icConnect").textContent = reconnect ? "Reconnect iCloud" : state === "error" ? "Try again" : "Connect iCloud";
    $("icForget").hidden = !(reconnect || (state === "error" && next.username));
    $("icUserHelp").hidden = !reconnect;
    $("icUserHelp").textContent = reconnect ? "Sign in with the same Apple Account to resume your saved albums." : "";

    $("icPassHelp").textContent = next.canRemember
      ? "This frame encrypts and saves your password to reconnect automatically. Apple may still ask for a verification code."
      : "This frame uses your password to sign in without saving it.";
    renderCancel();

    $("icWorkingText").textContent = state === "connecting" && next.message ? next.message : "Signing in to iCloud…";
    $("icAccount").textContent = next.username ? `Connected as ${next.username}` : "Connected to iCloud";

    // Feedback line. An explicit note from the last action (opts.note) wins over the default.
    if (changed) sticky = false;
    if (opts.note) flash(opts.note[0], opts.note[1]);
    else if (sticky) { /* keep the action's note */ }
    else if (state === "error") note("error", next.message || "Sign-in didn’t work. Check the email and password and try again.");
    else if (state === "reauth_required") note("warn", next.message || "iCloud needs you to sign in again. Until then it can’t fetch new photos. Your album choices are kept.");
    else if (state === "needs_code") note("info", next.message || "Apple sent a verification code to your trusted devices.");
    else note("", "");

    // Album list follows the connection: new iCloud albums on connect, hidden ones on sign-out.
    if (changed && prev !== "loading" && (state === "connected" || prev === "connected")) reloadAlbums(true);
    showListing(next.listing);
  }

  // The album rail says "Loading albums…" until the first album list arrives.
  function showListing(on) {
    const settings = window.frameSettings;
    if (on === listing || !settings) return;
    listing = on;
    if (on) settings.setAlbumsLoading(true);
    // Read the albums before the notice goes, so "No albums available." does not flash.
    else settings.reload().finally(() => { if (!listing) settings.setAlbumsLoading(false); });
  }

  function hasAlbums() {
    return !!settingsInfo?.hasICloudAlbums;
  }

  document.addEventListener("frame:settings", (e) => {
    settingsInfo = e.detail;
    renderCancel();
  });

  /* ---------------- Status polling ---------------- */

  function nextDelay() {
    if (!status) return Math.min(30000, 5000 * Math.max(1, pollFailures));
    if (pollFailures) return Math.min(30000, 3000 * pollFailures);
    switch (status.state) {
      case "connecting": return 1500;
      case "needs_code": return 3000; // also how trusted-device approval is noticed
      case "connected": {
        const fetching = status.syncing || !hasAlbums();
        return fetching ? 4000 : 30000;
      }
      default: return 30000;
    }
  }

  function schedule(ms) {
    clearTimeout(pollTimer);
    if (document.hidden) return;
    pollTimer = setTimeout(poll, ms === undefined ? nextDelay() : ms);
  }

  async function poll() {
    clearTimeout(pollTimer);
    if (busy) return schedule(1000);
    const mySeq = seq;
    try {
      const d = await call("/api/icloud/status");
      if (mySeq !== seq || busy) return schedule(1000);
      const hadTrouble = pollFailures > 0;
      pollFailures = 0;
      if (hadTrouble && !sticky) note("", "");
      apply(normalize(d));
      if (status.state === "connected") reloadAlbums(false);
    } catch (err) {
      if (mySeq !== seq) return schedule(1000);
      pollFailures++;
      if (!status) {
        shownState = "unavailable";
        card.dataset.state = "unavailable";
        $("icBadge").textContent = BADGE.unavailable;
        showPanel("unavailable");
        card.open = true;
        note("error", err.message);
      } else if (pollFailures >= 2) {
        // Keep the current panel (and anything typed in it); just say we've lost touch.
        note("warn", "Lost contact with the frame. Retrying…");
      }
    }
    schedule();
  }

  // Ask settings.js to re-read albums. It merges without discarding unsaved edits.
  function reloadAlbums(force) {
    if (!window.frameSettings) return;
    const now = Date.now();
    const fetching = !hasAlbums() || status?.syncing;
    if (!force && !fetching && now - lastReload < 60000) return;
    lastReload = now;
    window.frameSettings.reload();
  }

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) clearTimeout(pollTimer);
    else poll();
  });
  // Coming back from the back/forward cache must not resurrect a typed password or code.
  window.addEventListener("pagehide", clearSecrets);
  window.addEventListener("pageshow", (e) => { if (e.persisted) { clearSecrets(); poll(); } });

  /* ---------------- Actions ---------------- */

  async function act(path, body, button, onError) {
    seq++;
    setBusy(true, button);
    let result = null, error = null;
    try {
      result = await call(path, body);
    } catch (err) {
      error = err;
    } finally {
      seq++;
      setBusy(false, button);
    }
    if (error) {
      if (error.status) apply(normalize(error.status), onError ? { note: ["error", error.status.message || error.message] } : undefined);
      else flash("error", error.message);
      schedule(1500);
      return null;
    }
    if (result && STATES.includes(result.state)) {
      return normalize(result);
    }
    try { return normalize(await call("/api/icloud/status")); } catch (e) { schedule(1000); return status; }
  }

  $("icLogin").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (busy) return;
    const userEl = $("icUser"), passEl = $("icPass");
    const username = userEl.value.trim();
    if (!username) { flash("error", "Enter the email or phone number for your Apple Account."); userEl.focus(); return; }
    if (!passEl.value) { flash("error", "Enter your Apple Account password."); passEl.focus(); return; }
    const body = { username, password: passEl.value };
    if (status?.canRemember) body.rememberPassword = true;
    clearSecrets(); // field is empty before the request leaves the page
    flash("", "");
    const req = act("/api/icloud/login", body, $("icConnect"), true);
    body.password = ""; // drop our only reference once the request body has been built
    const next = await req;
    if (next) {
      const failed = next.state === "error" || next.state === "disconnected" || next.state === "reauth_required";
      apply(next, failed ? { note: ["error", next.message || "Sign-in didn’t work. Check the email and password and try again."] } : undefined);
      if (failed) passEl.focus();
    } else {
      passEl.focus();
    }
    schedule(next && next.state === "connecting" ? 1000 : undefined);
  });

  $("icShowPass").addEventListener("click", () => {
    const p = $("icPass");
    const show = p.type === "password";
    p.type = show ? "text" : "password";
    $("icShowPass").textContent = show ? "Hide" : "Show";
    $("icShowPass").setAttribute("aria-pressed", String(show));
    p.focus();
  });

  $("icCodeInput").addEventListener("input", () => {
    $("icVerify").disabled = busy || digits($("icCodeInput").value).length !== 6;
  });

  $("icCode").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (busy) return;
    const code = digits($("icCodeInput").value);
    if (code.length !== 6) { flash("error", "The code is 6 digits."); $("icCodeInput").focus(); return; }
    $("icCodeInput").value = "";
    $("icVerify").disabled = true;
    const next = await act("/api/icloud/verify", { code }, $("icVerify"), true);
    if (next) {
      const stuck = next.state === "needs_code";
      apply(next, stuck ? { note: ["error", next.message || "That code didn’t work. Check it and try again, or wait for a new one."] } : undefined);
      if (stuck) $("icCodeInput").focus();
    }
    schedule(next && next.state === "connected" ? 500 : undefined);
  });

  // question: {title, message} for the confirm dialog, or nothing to disconnect at once.
  async function disconnect(button, question) {
    if (busy) return;
    if (question && !(await window.confirmDialog({ ...question, action: "Disconnect" }))) return;
    const next = await act("/api/icloud/disconnect", {}, button, false);
    if (next) apply(next, { note: next.state === "disconnected" ? ["info", next.message || "iCloud is disconnected."] : undefined });
    schedule();
  }

  // What a disconnect really does (server + provider): sign out, delete any stored password, drop the
  // iCloud album choices and delete the cached iCloud photos. Sample-album choices are kept.
  const DISCONNECT_EFFECTS = "The frame signs out of iCloud and removes the stored password (if any), " +
    "your iCloud album choices and the iCloud photos cached on the frame. To use iCloud again you’ll " +
    "sign in and pick your albums again.";
  // Only reachable when nothing is at stake (see renderCancel), e.g. a first sign-in.
  const cancelSignIn = (e) => {
    if (accountAtStake()) return; // never disconnect from a hidden or stale Cancel button
    disconnect(e.currentTarget);
  };
  $("icCancelWorking").addEventListener("click", cancelSignIn);
  $("icCancelCode").addEventListener("click", cancelSignIn);
  $("icForget").addEventListener("click", (e) => disconnect(e.currentTarget,
    { title: "Disconnect this Apple Account from the frame?", message: DISCONNECT_EFFECTS }));
  $("icDisconnect").addEventListener("click", (e) => disconnect(e.currentTarget,
    { title: "Disconnect iCloud?", message: DISCONNECT_EFFECTS }));

  $("icRetry").addEventListener("click", () => { pollFailures = 0; poll(); });

  /* ---------------- Boot ---------------- */

  clearSecrets();
  poll();
})();
