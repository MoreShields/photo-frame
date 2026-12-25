/* Owner settings page.
 *   GET   /api/settings → {albums:[{id,name}], selectedAlbums:[ids], intervalSeconds, showCaptions, timeZone,
 *                          location:{name, zip, timeZone, ...}|null}
 *   PATCH /api/settings ← any subset of {selectedAlbums, intervalSeconds, showCaptions, location}
 *                          location is a 5-digit US ZIP code; the frame resolves it to a place.
 * Album ids carry their source as a prefix ("fixture:…", "icloud:…"); names can repeat across sources.
 * Each edit is saved automatically a moment after the owner makes it.
 * The iCloud connection panel can reload settings without discarding unsaved edits. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const form = $("form");
  const durationStops = [10, 12, 15, 20, 30, 45, 60, 90, 120, 180, 300];
  const slider = $("durationSlider");
  slider.max = durationStops.length - 1;
  slider.addEventListener("input", () => {
    $("interval").value = durationStops[Number(slider.value)];
  });
  const MIN_INTERVAL = durationStops[0], MAX_INTERVAL = durationStops[durationStops.length - 1];

  let saved = null;   // last settings confirmed by the server
  let albums = [];
  let albumsLoading = false; // a connected account has not sent its first album list
  const failedCovers = new Map();
  const SAVE_DELAY = 600, RETRY_DELAY = 5000;
  let saveTimer = 0;
  let saving = null;    // promise of the save in progress
  let zipError = null;  // {zip, message} of a ZIP code the frame could not find
  let generation = 0; // bumps whenever `saved` is replaced by a save/load, so stale reloads are dropped

  /* ---------------- Helpers ---------------- */

  async function api(method, body) {
    let r;
    try {
      r = await fetch("/api/settings", {
        method,
        cache: "no-store",
        headers: body ? { "Content-Type": "application/json", Accept: "application/json" } : { Accept: "application/json" },
        body: body ? JSON.stringify(body) : undefined,
        keepalive: !!body // a save continues when the page closes
      });
    } catch (e) {
      throw new Error("The frame didn’t respond. Make sure this device is on the same Wi-Fi.");
    }
    let data = null;
    try { data = await r.json(); } catch (e) { /* empty or non-JSON body */ }
    if (!r.ok) {
      const msg = r.status >= 500 ? "Something went wrong." : data && (data.error || data.message || data.detail);
      const err = new Error(typeof msg === "string" ? msg : `The frame answered ${r.status}.`);
      err.status = r.status;
      throw err;
    }
    return data;
  }

  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined) e.textContent = text;
    return e;
  }

  const sameSet = (a, b) => a.length === b.length && a.every((x) => b.includes(x));

  /* ---------------- Location ---------------- */

  function zoneLabel(tz) {
    try {
      const p = new Intl.DateTimeFormat("en-US", { timeZone: tz, timeZoneName: "long" }).formatToParts(new Date());
      return (p.find((x) => x.type === "timeZoneName") || {}).value || tz;
    } catch (e) { return tz; }
  }

  function showLocation(loc) {
    $("locationSummary").textContent = loc ? loc.name : "Not set";
    $("location").value = loc ? loc.zip : "";
  }

  const rail = $("albums");
  const sourceOf = (id) => id.split(":")[0];

  // The viewBox crops each symbol to its edges, so both sit at the same distance from the corner.
  const sourceIcon = (name, viewBox, path) =>
    `<svg class="source" viewBox="${viewBox}" preserveAspectRatio="xMinYMin" role="img" aria-label="${name}"><path d="${path}"/></svg>`;
  const SOURCE_ICONS = {
    icloud: sourceIcon("iCloud", "0 4.29 24 15.42", "M13.762 4.29a6.51 6.51 0 0 0-5.669 3.332 3.571 3.571 0 0 0-1.558-.36 3.571 3.571 0 0 0-3.516 3A4.918 4.918 0 0 0 0 14.796a4.918 4.918 0 0 0 4.92 4.914 4.93 4.93 0 0 0 .617-.045h14.42c2.305-.272 4.041-2.258 4.043-4.589v-.009a4.594 4.594 0 0 0-3.727-4.508 6.51 6.51 0 0 0-6.511-6.27z"),
    immich: sourceIcon("Immich", "0 .27 24 23.46", "M11.9863.2695c-2.409 0-5.207 1.091-5.207 3.8946v.1523c1.3428.597 2.9347 1.6629 4.4121 2.9707 1.5713 1.3912 2.8374 2.8821 3.6524 4.2871 1.3997-2.5034 2.3358-5.4784 2.3476-7.373V4.164c0-2.8035-2.796-3.8946-5.205-3.8946m7.5117 4.4903c-.3778-.0081-.7747.0502-1.1914.1855-.0366.0118-.086.0278-.1445.0469-.1525 1.4611-.6756 3.304-1.4629 5.1133-.8373 1.9243-1.8627 3.5898-2.9472 4.7988 2.8132.558 5.9307.5273 7.7363-.0469.0126-.004.0246-.0065.0351-.0097 2.6665-.8666 2.84-3.8636 2.0957-6.1543-.6279-1.9332-2.081-3.89-4.121-3.9336m-14.996.039C2.4618 4.8424 1.0088 6.7973.3809 8.7305c-.7442 2.291-.5708 5.288 2.0957 6.1543l.1445.0468c.982-1.0926 2.4873-2.2761 4.1875-3.2773 1.8088-1.0646 3.619-1.808 5.207-2.1484-1.9483-2.1049-4.4884-3.9132-6.287-4.5098l-.0352-.0117c-.4167-.1354-.8136-.1936-1.1914-.1856m4.6718 6.7578c-2.6038 1.2025-5.1088 3.0598-6.2324 4.586l-.0215.0293c-1.6478 2.2683-.0272 4.7953 1.9219 6.211 1.9487 1.4159 4.8518 2.1765 6.5-.0919.0228-.0309.0536-.071.0898-.121-.7356-1.2717-1.396-3.0718-1.8222-4.9981-.4534-2.0492-.6023-4-.4356-5.6153m1.0723 3.338c.3387 2.8478 1.3315 5.8037 2.4355 7.3437l.0215.0293c1.6478 2.2683 4.551 1.5078 6.5.0918 1.9487-1.416 3.5697-3.943 1.9219-6.211-.0228-.0309-.0517-.073-.0879-.123-1.4367.3066-3.3522.3794-5.3164.1894-2.089-.2017-3.9895-.6623-5.4746-1.3203")
  };

  rail.addEventListener("keydown", (event) => {
    if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    const card = event.target.closest(".album");
    if (!card) return;
    event.preventDefault();
    const next = event.key === "ArrowRight" ? card.nextElementSibling : card.previousElementSibling;
    if (next) next.querySelector("input").focus();
  });

  const emptyText = () => (albumsLoading ? "Loading albums…" : "No albums available.");

  // A connection panel calls this while its account prepares the first album list.
  function setAlbumsLoading(on) {
    albumsLoading = on;
    const empty = rail.querySelector(".empty");
    if (empty) empty.textContent = emptyText();
  }

  function renderAlbums(selected) {
    const focused = document.activeElement?.name === "album" ? document.activeElement.value : null;
    const scroll = rail.scrollLeft;
    const items = document.createDocumentFragment();
    failedCovers.clear();
    for (const album of albums) {
      const card = el("label", "album");
      const input = document.createElement("input");
      input.type = "checkbox";
      input.name = "album";
      input.value = album.id;
      input.checked = selected.includes(album.id);
      const cover = el("span", "cover");
      const img = new Image();
      img.alt = "";
      img.loading = "lazy";
      img.decoding = "async";
      img.addEventListener("load", () => {
        img.classList.add("ready");
        failedCovers.delete(img);
      });
      img.addEventListener("error", () => {
        if (!img.isConnected) return;
        const delay = Math.min(60000, (failedCovers.get(img)?.delay || 1500) * 2);
        failedCovers.set(img, { delay, retryAt: Date.now() + delay });
      });
      img.src = "/api/albums/" + encodeURIComponent(album.id) + "/cover";
      const check = el("span", "tick");
      check.setAttribute("aria-hidden", "true");
      cover.append(img, check);
      cover.insertAdjacentHTML("beforeend", SOURCE_ICONS[sourceOf(album.id)] || "");
      card.append(input, cover, el("span", "name", album.name || "Untitled album"));
      items.append(card);
    }
    if (!albums.length) items.append(el("p", "empty", emptyText()));
    rail.replaceChildren(items);
    rail.scrollLeft = scroll;
    for (const input of rail.querySelectorAll("input")) {
      if (input.value === focused) input.focus({ preventScroll: true });
    }
  }

  // A cover may still be syncing when its album first appears. Only retry
  // visible missing artwork; keep loaded tiles, focus and scroll position.
  function retryMissingCovers() {
    if (document.hidden || !failedCovers.size) return;
    const bounds = rail.getBoundingClientRect();
    for (const [img, failure] of failedCovers) {
      if (Date.now() < failure.retryAt) continue;
      const rect = img.getBoundingClientRect();
      if (img.complete && rect.right > bounds.left && rect.left < bounds.right) img.src = img.src;
    }
  }

  window.setInterval(retryMissingCovers, 4000);

  function fill(s) {
    renderAlbums(s.selectedAlbums);
    $("interval").value = s.intervalSeconds;
    $("captions").checked = !!s.showCaptions;
    showLocation(s.location);
    refresh();
  }

  function normalize(s) {
    const ids = (Array.isArray(s.albums) ? s.albums : []).map((a) => String(a && a.id));
    const sel = (Array.isArray(s.selectedAlbums) ? s.selectedAlbums : []).map(String);
    const loc = s.location && typeof s.location.zip === "string" ? s.location : null;
    return {
      albums: (Array.isArray(s.albums) ? s.albums : []).filter((a) => a && a.id != null).map((a) => ({ id: String(a.id), name: String(a.name || "") })),
      selectedAlbums: sel.filter((id) => ids.includes(id)),
      // Saved choices the server isn't listing right now (e.g. iCloud albums while signed out).
      // They stay selected and are sent back on save so reconnecting resumes them.
      hiddenSelected: sel.filter((id) => !ids.includes(id)),
      intervalSeconds: Number(s.intervalSeconds) > 0 ? Math.round(Number(s.intervalSeconds)) : 30,
      showCaptions: s.showCaptions !== false,
      location: loc
    };
  }

  /* ---------------- Form state ---------------- */

  function current() {
    return {
      selectedAlbums: [...form.querySelectorAll('input[name="album"]:checked')].map((i) => i.value)
        .concat(saved ? saved.hiddenSelected : []),
      intervalSeconds: Number($("interval").value),
      showCaptions: $("captions").checked,
      location: $("location").value.trim()
    };
  }

  // Fields that differ from the saved settings, or from the ones in `sent`.
  function changes(sent) {
    if (!saved) return {};
    const c = current(), d = {};
    const was = {
      selectedAlbums: saved.selectedAlbums.concat(saved.hiddenSelected),
      intervalSeconds: saved.intervalSeconds,
      showCaptions: saved.showCaptions,
      location: saved.location ? saved.location.zip : "",
      ...sent
    };
    if (!sameSet(c.selectedAlbums, was.selectedAlbums)) d.selectedAlbums = c.selectedAlbums;
    for (const key of ["intervalSeconds", "showCaptions", "location"]) {
      if (c[key] !== was[key]) d[key] = c[key];
    }
    return d;
  }

  function validate() {
    const errs = [];
    const iv = $("interval");
    const n = Number(iv.value);
    const badInterval = iv.value === "" || !Number.isInteger(n) || n < MIN_INTERVAL || n > MAX_INTERVAL;
    iv.setAttribute("aria-invalid", String(badInterval));
    $("intervalHelp").hidden = !badInterval;
    if (badInterval) errs.push("intervalSeconds");
    const zip = $("location").value.trim();
    if (zipError && zipError.zip !== zip) zipError = null;
    const badZip = !!zipError || (zip !== "" && !/^[0-9]{5}$/.test(zip));
    $("location").setAttribute("aria-invalid", String(badZip));
    if (badZip) errs.push("location");
    return errs;
  }

  function refresh() {
    const errs = validate();
    const seconds = Number($("interval").value);
    if (!errs.includes("intervalSeconds")) {
      const nearest = durationStops.reduce((best, stop) =>
        Math.abs(stop - seconds) < Math.abs(best - seconds) ? stop : best);
      slider.value = durationStops.indexOf(nearest);
      slider.style.setProperty("--fill", (100 * slider.value / slider.max) + "%");
      slider.setAttribute("aria-valuetext", seconds + " seconds");
    }
    const boxes = [...rail.querySelectorAll("input")];
    $("albumActions").hidden = !boxes.length;
    $("selectAll").disabled = boxes.every((box) => box.checked);
    $("clearAll").disabled = !boxes.some((box) => box.checked);
    const loc = saved && saved.location;
    $("locationHelp").classList.toggle("error", !!zipError);
    $("locationHelp").textContent = zipError ? zipError.message
      : loc ? `${loc.name} · ${zoneLabel(loc.timeZone)}` : "Sets the clock, calendar and weather.";
    announce();
  }

  // The connection panel uses this to protect existing albums during sign-in.
  let lastAnnounced = "";
  function announce() {
    if (!saved) return;
    const detail = {
      hasICloudAlbums: albums.some((a) => sourceOf(a.id) === "icloud"),
      hasICloudSelection: saved.selectedAlbums.concat(saved.hiddenSelected).some((id) => sourceOf(id) === "icloud")
    };
    const key = JSON.stringify(detail);
    if (key === lastAnnounced) return;
    lastAnnounced = key;
    document.dispatchEvent(new CustomEvent("frame:settings", { detail }));
  }

  function edited() {
    refresh();
    clearTimeout(saveTimer);
    saveTimer = setTimeout(save, SAVE_DELAY);
  }

  form.addEventListener("change", edited);
  // The ZIP code field keeps only digits.
  $("location").addEventListener("input", (e) => {
    const digits = e.target.value.replace(/[^0-9]/g, "").slice(0, 5);
    if (digits !== e.target.value) e.target.value = digits;
  });
  form.addEventListener("input", edited);

  function setAllAlbums(checked) {
    for (const input of rail.querySelectorAll("input")) input.checked = checked;
    edited();
  }
  $("selectAll").addEventListener("click", () => setAllAlbums(true));
  $("clearAll").addEventListener("click", () => setAllAlbums(false));

  /* ---------------- Automatic save ---------------- */

  function unsaved() {
    const d = changes();
    for (const key of validate()) delete d[key];
    return d;
  }

  function save() {
    clearTimeout(saveTimer);
    if (!saved) return Promise.resolve();
    if (!saving) saving = saveAll().finally(() => { saving = null; });
    return saving;
  }

  async function saveAll() {
    for (;;) {
      const { location, ...rest } = unsaved();
      // The frame looks up the ZIP code, which can fail, so it goes in its own request.
      const sent = Object.keys(rest).length ? rest : location === undefined ? null : { location };
      if (!sent) break;
      generation++;
      try {
        adopt(normalize(await api("PATCH", sent)), sent);
      } catch (err) {
        if ("location" in sent && err.status === 400) {
          zipError = { zip: location, message: err.message };
          refresh();
          continue;
        }
        $("saveError").textContent = `Not saved yet. ${err.message}`;
        saveTimer = setTimeout(save, RETRY_DELAY);
        return;
      }
    }
    $("saveError").textContent = "";
  }

  form.addEventListener("submit", (e) => { e.preventDefault(); save(); });
  document.addEventListener("visibilitychange", () => { if (document.hidden) save(); });

  let closing = false;
  $("closeSettings").addEventListener("click", async (event) => {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    if (closing) return;
    closing = true;
    await save();
    if (Object.keys(unsaved()).length && !(await window.confirmDialog({
      title: "Close without saving?",
      message: "The frame didn’t save your last change.",
      action: "Close",
      cancel: "Stay here",
    }))) {
      closing = false;
      return;
    }
    window.location.replace("/");
  });
  window.addEventListener("pageshow", () => { closing = false; });

  /* ---------------- Background refresh ---------------- */

  const sameAlbums = (a, b) => a.length === b.length && a.every((x, i) => x.id === b[i].id && x.name === b[i].name);

  // Show new settings from the server and keep the edits that are not in them.
  // `sent` holds the edits that this answer saved.
  function adopt(next, sent) {
    const pending = changes(sent);
    const c = current();
    const focused = document.activeElement;
    const albumsChanged = !sameAlbums(albums, next.albums);

    saved = next;
    albums = next.albums;

    const ids = albums.map((a) => a.id);
    const shown = [...form.querySelectorAll('input[name="album"]')].map((i) => i.value);
    const checked = [...form.querySelectorAll('input[name="album"]:checked')].map((i) => i.value);
    let sel;
    if ("selectedAlbums" in pending) {
      // Keep the owner's ticks; an album that just appeared takes its saved state.
      sel = c.selectedAlbums.filter((id) => ids.includes(id))
        .concat(next.selectedAlbums.filter((id) => !shown.includes(id) && !c.selectedAlbums.includes(id)));
    } else {
      sel = next.selectedAlbums;
    }
    if (albumsChanged || !sameSet(sel, checked)) renderAlbums(sel);

    if (!("intervalSeconds" in pending) && focused !== $("interval") && Number($("interval").value) !== next.intervalSeconds) {
      $("interval").value = next.intervalSeconds;
    }
    if (!("showCaptions" in pending)) $("captions").checked = next.showCaptions;
    if (!("location" in pending) && (focused !== $("location") || (sent && "location" in sent))) showLocation(next.location);
    refresh();
    return albumsChanged;
  }

  // Re-read settings (e.g. after iCloud lists new albums) and apply only the fields the owner
  // hasn't touched, so polling never throws away an unsaved edit or yanks a field being typed in.
  let reloading = null;
  function reload() {
    if (!saved) return Promise.resolve(false);
    if (saving) return saving.then(reload);
    if (reloading) return reloading;
    reloading = (async () => {
      const gen = generation;
      let next;
      try { next = normalize(await api("GET")); } catch (e) { return false; }
      if (saving || !saved || gen !== generation) return false;
      return adopt(next);
    })().finally(() => { reloading = null; });
    return reloading;
  }

  window.frameSettings = {
    reload,
    setAlbumsLoading,
    snapshot: () => (saved ? JSON.parse(lastAnnounced || "null") : null)
  };

  /* ---------------- Boot ---------------- */

  async function load() {
    $("loadError").hidden = true;
    form.setAttribute("aria-busy", "true");
    try {
      generation++;
      saved = normalize(await api("GET"));
      generation++;
      albums = saved.albums;
      fill(saved);
      form.setAttribute("aria-busy", "false");
    } catch (err) {
      $("loadErrorText").textContent = err.message || "The frame didn’t respond.";
      $("loadError").hidden = false;
    }
  }
  $("retryLoad").addEventListener("click", load);

  // An on-screen keyboard makes the window shorter. Keep the focused text field
  // and its label in view.
  let viewHeight = window.innerHeight;
  window.addEventListener("resize", () => {
    const field = document.activeElement;
    if (window.innerHeight < viewHeight && field?.matches("input:not([type=checkbox], [type=range]), textarea")) {
      (field.closest(".field") || field).scrollIntoView({ block: "center" });
    }
    viewHeight = window.innerHeight;
  });

  load();
})();
