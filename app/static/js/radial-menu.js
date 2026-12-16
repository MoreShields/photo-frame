// Radial menu: hold a finger on the dashboard and a ring of choices opens.
// Drag toward a slice and the screen shows that view. Lift the finger to keep it.
// Lift in the middle to cancel.
(() => {
  "use strict";

  const SLOP = 10;       // px of travel that makes the press a swipe
  const DEAD = 40;       // px of drag before a slice is selected
  const R_IN = 64;       // ring radii, px
  const R_OUT = 184;
  const GAP = 6;         // px between slices
  const KNOB_R = 20;     // finger marker radius, px
  const EDGE = 14;       // px kept between the ring and the screen edge
  const VIEW_KEY = "frame.view";
  const DEFAULT_VIEW = "dashboard";
  let holdMs = 160;      // press time before the ring opens, until the frame setting arrives

  const SCREEN = '<rect x="3" y="5" width="18" height="14" rx="2"/>';
  const ICON = {
    settings: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
    photo: SCREEN + '<path d="m6 16 4.5-5 3.5 3.5 2.5-2.5 2.5 4"/><circle cx="16.5" cy="9" r="1.2"/>',
    glance: SCREEN + '<path d="M6 12.5h4M6 15.5h6M15.5 15.5H18"/>',
    bar: SCREEN + '<path d="M3 15h18"/>',
    rail: SCREEN + '<path d="M15 5v14"/>',
    dashboard: SCREEN + '<path d="M9 5v9M3 14h18"/>',
    month: SCREEN + '<path d="M3 9.5h18M3 14.2h18M9 9.5V19M15 9.5V19"/>'
  };

  // Slice 0 is at the bottom. The views follow clockwise, from the simplest to the most complex.
  const ITEMS = [
    { id: "settings", label: "Settings", run: () => location.assign("/settings") },
    { id: "photo", label: "Photo", view: true },
    { id: "glance", label: "Glance", view: true },
    { id: "bar", label: "Bar", view: true },
    { id: "rail", label: "Rail", view: true },
    { id: "dashboard", label: "Dashboard", view: true },
    { id: "month", label: "Month", view: true }
  ];
  const SPAN = (2 * Math.PI) / ITEMS.length;
  const centerAngle = (i) => Math.PI / 2 + i * SPAN;

  /* ---------------- Views ---------------- */

  const root = document.documentElement;
  const frame = document.getElementById("frame");
  const still = window.matchMedia("(prefers-reduced-motion: reduce)");
  let kept = DEFAULT_VIEW;   // the view that stays when the ring closes with no choice
  let shown = "";            // the view that the screen has, or moves to
  let moving = false;        // the panels are on their way to new places

  // Puts the screen in the view `shown`. The photo area, the clock panel and the agenda glide
  // to their new places and change size. The style sheet has the timing.
  function move() {
    if (!frame.startViewTransition || still.matches) {
      root.dataset.view = shown;
      return;
    }
    moving = true;
    // The browser calls this when it has the picture of the old layout. It shows the last
    // view asked for, which is possibly not the view that started the move.
    const change = frame.startViewTransition(() => { root.dataset.view = shown; });
    // If the browser cannot animate, it shows the new view immediately. That is not an error.
    change.ready.catch(() => {});
    change.finished.finally(() => {
      moving = false;
      // One move ends before the next starts, so the panels do not jump.
      if (root.dataset.view !== shown) move();
    });
  }

  // Shows a view and does not keep it.
  function showView(view, animate) {
    if (view === shown) return;
    shown = view;
    if (moving) return;
    if (animate) move();
    else root.dataset.view = view;
  }

  function keepView(view) {
    kept = view;
    showView(view, true);
    try { localStorage.setItem(VIEW_KEY, view); } catch { /* The view then lasts until the page reloads. */ }
  }

  let stored = "";
  try { stored = localStorage.getItem(VIEW_KEY); } catch { /* Storage is not available. */ }
  if (ITEMS.some((item) => item.view && item.id === stored)) kept = stored;
  showView(kept, false);

  /* ---------------- Ring ---------------- */

  const point = (r, a) => `${(r * Math.cos(a)).toFixed(1)} ${(r * Math.sin(a)).toFixed(1)}`;

  function slicePath(i) {
    const a0 = centerAngle(i) - SPAN / 2, a1 = a0 + SPAN;
    // The gap has the same width at the inner and outer edge.
    const padOut = Math.asin(GAP / 2 / R_OUT), padIn = Math.asin(GAP / 2 / R_IN);
    const large = SPAN > Math.PI ? 1 : 0;
    return `M${point(R_OUT, a0 + padOut)} A${R_OUT} ${R_OUT} 0 ${large} 1 ${point(R_OUT, a1 - padOut)}` +
      ` L${point(R_IN, a1 - padIn)} A${R_IN} ${R_IN} 0 ${large} 0 ${point(R_IN, a0 + padIn)}Z`;
  }

  const size = 2 * R_OUT + 8;
  const mid = (R_IN + R_OUT) / 2;
  const menu = document.createElement("div");
  menu.className = "radial";
  menu.hidden = true;
  menu.setAttribute("aria-hidden", "true");
  menu.style.setProperty("--radial-size", `${size}px`);
  menu.style.setProperty("--radial-hole", `${R_IN - GAP}px`);
  menu.innerHTML =
    '<div class="radial-ring"><div class="radial-glass"></div>' +
    `<svg width="${size}" height="${size}" viewBox="${-size / 2} ${-size / 2} ${size} ${size}">` +
    ITEMS.map((item, i) => {
      const x = mid * Math.cos(centerAngle(i)), y = mid * Math.sin(centerAngle(i));
      return `<g class="slice" data-id="${item.id}"><path d="${slicePath(i)}"/>` +
        `<g class="slice-icon" transform="translate(${(x - 17).toFixed(1)} ${(y - 30).toFixed(1)}) scale(1.42)">${ICON[item.id]}</g>` +
        `<text x="${x.toFixed(1)}" y="${(y + 28).toFixed(1)}">${item.label}</text></g>`;
    }).join("") +
    `<circle class="knob" r="${KNOB_R}"/></svg></div>`;
  document.body.appendChild(menu);

  const ring = menu.querySelector(".radial-ring");
  const knob = menu.querySelector(".knob");
  const slices = [...menu.querySelectorAll(".slice")];

  /* ---------------- Gesture ---------------- */

  let press = null;        // finger down, ring not open: { id, x, y, timer }
  let active = null;       // ring open: { id, x, y, pick }
  let ownsTouch = false;   // the open ring keeps this touch from the page scroll
  let eatClick = false;    // the release of a hold must not also tap the element below

  function show() {
    const { id, x, y } = press;
    press = null;
    active = { id, x, y, pick: -1 };
    ownsTouch = eatClick = true;
    // Keep the full ring on the screen when the press is near an edge.
    const half = size / 2 + EDGE;
    const cx = Math.min(Math.max(x, half), Math.max(half, window.innerWidth - half));
    const cy = Math.min(Math.max(y, half), Math.max(half, window.innerHeight - half));
    ring.style.left = `${cx}px`;
    ring.style.top = `${cy}px`;
    slices.forEach((s, i) => s.classList.toggle("current", ITEMS[i].id === kept));
    track(x, y);
    menu.hidden = false;
  }

  // The drag direction from the press point selects the slice.
  function track(x, y) {
    const dx = x - active.x, dy = y - active.y;
    const dist = Math.hypot(dx, dy);
    let pick = -1;
    if (dist >= DEAD) {
      const turn = Math.atan2(dy, dx) - (centerAngle(0) - SPAN / 2);
      pick = Math.floor((((turn % (2 * Math.PI)) + 2 * Math.PI) % (2 * Math.PI)) / SPAN) % ITEMS.length;
    }
    if (pick !== active.pick) {
      active.pick = pick;
      // Preview: a view slice shows its view. The middle and Settings show the kept view.
      const item = ITEMS[pick];
      showView(item && item.view ? item.id : kept, true);
    }
    slices.forEach((s, i) => s.classList.toggle("pick", i === pick));
    // The marker stays in the hole of the ring, so it does not cover a label.
    const reach = Math.min(1, (R_IN - GAP - KNOB_R - 4) / (dist || 1));
    knob.setAttribute("cx", (dx * reach).toFixed(1));
    knob.setAttribute("cy", (dy * reach).toFixed(1));
    knob.classList.toggle("out", pick >= 0);
  }

  // Closes the ring. A preview that was not kept goes away.
  function hide() {
    active = null;
    menu.hidden = true;
    showView(kept, true);
  }

  function drop() {
    if (press) clearTimeout(press.timer);
    press = null;
  }

  window.addEventListener("pointerdown", (e) => {
    eatClick = false;
    if (!e.isPrimary || e.button !== 0 || active || e.target.closest("a, button, input, .week-sheet")) return;
    drop();
    press = { id: e.pointerId, x: e.clientX, y: e.clientY, timer: setTimeout(show, holdMs) };
  });

  // The dashboard gives the hold time from the frame settings.
  window.RadialMenu = {
    setHoldMs(ms) { if (Number.isFinite(ms) && ms > 0) holdMs = ms; }
  };

  window.addEventListener("pointermove", (e) => {
    if (active && e.pointerId === active.id) track(e.clientX, e.clientY);
    else if (press && e.pointerId === press.id && Math.hypot(e.clientX - press.x, e.clientY - press.y) > SLOP) drop();
  });

  window.addEventListener("pointerup", (e) => {
    drop();
    if (!active || e.pointerId !== active.id) return;
    const item = ITEMS[active.pick];
    if (item && item.view) keepView(item.id);
    hide();
    if (item && item.run) item.run();
  });

  window.addEventListener("pointercancel", () => { drop(); hide(); });
  window.addEventListener("blur", () => { drop(); hide(); });
  window.addEventListener("keydown", (e) => { if (active && e.key === "Escape") hide(); });

  // While the ring has the finger: no page scroll and no long-press menu.
  window.addEventListener("touchstart", () => { ownsTouch = false; }, { passive: true });
  window.addEventListener("touchmove", (e) => { if (ownsTouch) e.preventDefault(); }, { passive: false });
  window.addEventListener("contextmenu", (e) => { if (press || active) e.preventDefault(); });
  window.addEventListener("click", (e) => {
    if (!eatClick) return;
    eatClick = false;
    e.preventDefault();
    e.stopPropagation();
  }, true);
})();
