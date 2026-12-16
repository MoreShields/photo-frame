/* Photo frame dashboard: slideshow, clock, weather and calendar panels.
 * Contract:
 *   #boot             → {settings, events, weather} inlined by the server for the first paint
 *   GET /api/slide    → {photos:[{url,place,date}], intervalSeconds, showCaptions}
 *   GET /api/settings → {timeZone, location:{name}|null, ...}
 *   GET /api/weather  → {place, current, days:[{date,cond,label,hi,lo,pop}], windUnit} | null
 * The frame refreshes calendar subscriptions and the forecast in the background. */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text !== undefined && text !== null) e.textContent = text;
    return e;
  };

  const DEFAULT_INTERVAL = 30;      // seconds, per display.md
  const EMPTY_RECHECK = 3;         // seconds between checks while the rotation is empty
  const OFFLINE_RETRY = [5, 10, 20, 30, 60];
  const DECODE_TIMEOUT = 20000;     // ms before an image counts as unreadable
  const FETCH_TIMEOUT = 8000;
  const SETTINGS_POLL = 60000;
  const WEATHER_POLL = 300000;
  const AWAKE_MS = 4000;
  const REEL_MAX = 60;              // slide records kept for the step back
  const DOUBLE_TAP_MS = 400;        // maximum time between the two taps of a double tap

  const state = {
    timeZone: browserZone(),
    location: "",       // resolved place name, "" when not set
    weather: null,
    events: [],
    hasSelectedAlbums: null,
    active: -1,          // index of the visible layer, -1 before the first slide
    timer: 0,
    reel: [],            // photo lists of the slides shown, oldest first
    at: -1,              // index in the reel of the visible slide
    interval: DEFAULT_INTERVAL,   // seconds, from the last slide of the server
    busy: false,
    failures: 0,         // consecutive slides with no readable image
    offline: 0,          // consecutive failed slide requests
    lastDayKey: "",
    lastHour: -1,
    lastMinute: -1,
    cal: null,           // { today, week0, events }: merged events for the calendar panels
    agendaTotal: 0       // events in the agenda, shown or not
  };

  /* ---------------- Time helpers (household time zone) ---------------- */

  function browserZone() {
    try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch (e) { return "UTC"; }
  }

  function validZone(tz) {
    if (!tz || typeof tz !== "string") return false;
    try { new Intl.DateTimeFormat("en-US", { timeZone: tz }); return true; } catch (e) { return false; }
  }

  const partsCache = new Map();
  function zoned(date, tz) {
    let fmt = partsCache.get(tz);
    if (!fmt) {
      fmt = new Intl.DateTimeFormat("en-US", {
        timeZone: tz, hourCycle: "h23", year: "numeric", month: "numeric", day: "numeric",
        hour: "numeric", minute: "numeric", weekday: "short"
      });
      partsCache.set(tz, fmt);
    }
    const p = {};
    fmt.formatToParts(date).forEach((x) => { p[x.type] = x.value; });
    const WD = { Sun: 0, Mon: 1, Tue: 2, Wed: 3, Thu: 4, Fri: 5, Sat: 6 };
    return { y: +p.year, m: +p.month, d: +p.day, hour: +p.hour % 24, minute: +p.minute, weekday: WD[p.weekday] };
  }

  // Civil dates as integer day numbers; formatting them in UTC avoids any zone shift.
  const dayNum = (z) => Math.floor(Date.UTC(z.y, z.m - 1, z.d) / 864e5);
  const civil = (n) => new Date(n * 864e5);
  const fmtUTC = (opts) => new Intl.DateTimeFormat("en-US", Object.assign({ timeZone: "UTC" }, opts));
  const F_MON = fmtUTC({ month: "short" });
  const F_MONL = fmtUTC({ month: "long" });
  const F_DOW = fmtUTC({ weekday: "short" });
  const F_DOWL = fmtUTC({ weekday: "long" });

  /* ---------------- Clock ---------------- */

  function renderClock(now) {
    const tz = state.timeZone;
    const parts = new Intl.DateTimeFormat("en-US", { timeZone: tz, hour: "numeric", minute: "2-digit" }).formatToParts(now);
    let hm = "", ampm = "";
    parts.forEach((p) => {
      if (p.type === "dayPeriod") ampm = p.value;
      else if (p.type !== "literal" || p.value.trim()) hm += p.value;
    });
    const t = $("clockTime");
    t.querySelector(".hm").textContent = hm.trim();
    t.querySelector(".ampm").textContent = ampm;
    $("clockDate").textContent = new Intl.DateTimeFormat("en-US", {
      timeZone: tz, weekday: "long", month: "long", day: "numeric"
    }).format(now);
  }

  /* ---------------- Weather ---------------- */

  const ICON = {
    clear: '<svg viewBox="0 0 48 48" fill="none" stroke-linecap="round"><circle cx="24" cy="24" r="9" fill="#f6c453"/><g stroke="#f6c453" stroke-width="3"><path d="M24 4v5M24 39v5M4 24h5M39 24h5M9.9 9.9l3.5 3.5M34.6 34.6l3.5 3.5M9.9 38.1l3.5-3.5M34.6 13.4l3.5-3.5"/></g></svg>',
    night: '<svg viewBox="0 0 48 48"><path d="M30 8a16 16 0 1 0 10 26A14 14 0 0 1 30 8z" fill="#c9d4ea"/></svg>',
    partly: '<svg viewBox="0 0 48 48" fill="none" stroke-linecap="round"><circle cx="18" cy="17" r="7" fill="#f6c453"/><g stroke="#f6c453" stroke-width="2.5"><path d="M18 3v4M4 17h4M8.1 7.1l2.8 2.8M27.9 7.1l-2.8 2.8"/></g><path d="M15 40h20a8 8 0 0 0 0-16 11 11 0 0 0-21 3 6.5 6.5 0 0 0 1 13z" fill="#dfe5ee"/></svg>',
    cloudy: '<svg viewBox="0 0 48 48"><path d="M13 38h22a9 9 0 0 0 0-18 12 12 0 0 0-23 3.5A7.3 7.3 0 0 0 13 38z" fill="#b9c2cf"/></svg>',
    fog: '<svg viewBox="0 0 48 48" fill="none" stroke-linecap="round"><path d="M13 28h22a9 9 0 0 0 0-18 12 12 0 0 0-23 3.5A7.3 7.3 0 0 0 13 28z" fill="#b9c2cf"/><g stroke="#8d97a5" stroke-width="3"><path d="M8 34h32M12 40h24"/></g></svg>',
    snow: '<svg viewBox="0 0 48 48" fill="none" stroke-linecap="round"><path d="M13 30h22a9 9 0 0 0 0-18 12 12 0 0 0-23 3.5A7.3 7.3 0 0 0 13 30z" fill="#b9c2cf"/><g fill="#eef3fb"><circle cx="16" cy="37" r="2.4"/><circle cx="25" cy="41" r="2.4"/><circle cx="34" cy="37" r="2.4"/></g></svg>',
    storm: '<svg viewBox="0 0 48 48" fill="none" stroke-linecap="round"><path d="M13 30h22a9 9 0 0 0 0-18 12 12 0 0 0-23 3.5A7.3 7.3 0 0 0 13 30z" fill="#9aa4b2"/><path d="M26 30l-6 8h6l-4 8" stroke="#f6c453" stroke-width="3" stroke-linejoin="round"/></svg>',
    rain: '<svg viewBox="0 0 48 48" fill="none" stroke-linecap="round"><path d="M13 30h22a9 9 0 0 0 0-18 12 12 0 0 0-23 3.5A7.3 7.3 0 0 0 13 30z" fill="#b9c2cf"/><g stroke="#7fb0ff" stroke-width="3"><path d="M16 35l-2 6M25 35l-2 6M34 35l-2 6"/></g></svg>'
  };

  // Civil date "YYYY-MM-DD" as a day number.
  const isoDay = (iso) => { const [y, m, d] = iso.split("-").map(Number); return dayNum({ y, m, d }); };

  function renderWeather(now) {
    const wx = state.weather;
    const today = dayNum(zoned(now, state.timeZone));
    const days = wx ? wx.days.filter((d) => isoDay(d.date) >= today).slice(0, 5) : [];
    const list = $("wxDays");
    list.textContent = "";
    $("wxPlace").textContent = state.location;
    $("weather").classList.toggle("none", !wx || !days.length);

    if (!wx || !days.length) {
      $("wxIcon").innerHTML = "";
      $("wxTemp").textContent = "--°";
      $("wxDesc").textContent = state.location ? "Weather unavailable" : "Set a location in Settings";
      $("wxMeta").innerHTML = "&nbsp;";
      fitAgenda();
      return;
    }

    const c = wx.current;
    $("wxIcon").innerHTML = ICON[c.cond] || ICON.cloudy;
    $("wxTemp").textContent = `${c.temp}°`;
    $("wxDesc").textContent = c.label;
    $("wxMeta").textContent = `H ${days[0].hi}°  L ${days[0].lo}°`;
    // The wind has its own element: the small weather blocks do not show it.
    if (c.wind !== null) $("wxMeta").appendChild(el("span", "wx-wind", `  ·  Wind ${c.wind} ${wx.windUnit}`));

    days.forEach((d) => {
      const n = isoDay(d.date);
      const li = el("li", "wx-day");
      li.appendChild(el("span", "d", n === today ? "Today" : F_DOW.format(civil(n))));
      const ic = el("span", "i");
      ic.innerHTML = ICON[d.cond] || ICON.cloudy;
      ic.title = d.label;
      li.appendChild(ic);
      li.appendChild(el("span", "pop", d.pop ? `${d.pop}%` : ""));
      const hl = el("span", "hl", `${d.hi}°`);
      hl.appendChild(el("span", "lo", `${d.lo}°`));
      li.appendChild(hl);
      list.appendChild(li);
    });
    // The weather block is above the agenda in Rail, and its height can be different now.
    fitAgenda();
  }

  /* ---------------- Calendar: four-week strip ---------------- */

  const MAX_ROWS = 4;
  const STRIP_WEEKS = 4;
  const WEEKS = 5;                 // Sunday-start weeks in the month grid and the week sheet
  const SUBS = ["This week", "Next week", "In 2 weeks", "In 3 weeks", "In 4 weeks"];

  // One dot for each calendar that has the event.
  function dotsEl(colors) {
    const dots = el("span", "dots");
    colors.forEach((c) => { const d = el("span", "dot"); d.style.background = c; dots.appendChild(d); });
    return dots;
  }

  const dayLabel = (n) => `${F_DOW.format(civil(n))} ${civil(n).getUTCDate()}`;

  function timeLabel(hhmm) {
    const [h, m] = hhmm.split(":").map(Number);
    const ap = h < 12 ? "am" : "pm";
    const h12 = h % 12 || 12;
    return m ? `${h12}:${String(m).padStart(2, "0")}${ap}` : `${h12}${ap}`;
  }

  function rangeLabel(a, b) {
    const A = civil(a), B = civil(b);
    const ma = F_MON.format(A), mb = F_MON.format(B);
    return ma === mb ? `${ma} ${A.getUTCDate()} – ${B.getUTCDate()}` : `${ma} ${A.getUTCDate()} – ${mb} ${B.getUTCDate()}`;
  }

  function renderWeeks(now) {
    const z = zoned(now, state.timeZone);
    const today = dayNum(z);
    const week0 = today - z.weekday; // Sunday start

    // Merge events with the same title and start into one row with a dot per calendar.
    const merged = new Map();
    state.events.forEach((ev) => {
      const start = Math.floor(Date.parse(ev.date + "T00:00:00Z") / 864e5);
      const key = `${ev.title.trim().toLowerCase()}|${start}|${ev.time || ""}`;
      const hit = merged.get(key);
      if (hit) { if (!hit.colors.includes(ev.color)) hit.colors.push(ev.color); return; }
      merged.set(key, { title: ev.title, start, end: start + ev.span - 1, time: ev.time, colors: [ev.color] });
    });
    const events = [...merged.values()].sort((a, b) =>
      a.start - b.start || (a.time ? 1 : 0) - (b.time ? 1 : 0) || String(a.time).localeCompare(String(b.time)));

    state.cal = { today, week0, events };
    state.weeks = [];
    const wrap = $("weeks");
    wrap.textContent = "";
    for (let w = 0; w < WEEKS; w++) {
      const s = week0 + 7 * w, e = s + 6;
      // The full-week sheet lists everything that touches the week, past days included.
      state.weeks.push({ s, e, today, events: events.filter((ev) => ev.start <= e && ev.end >= s) });
      if (w >= STRIP_WEEKS) continue;
      const cell = el("article", "wk" + (w === 0 ? " current" : ""));
      cell.dataset.week = String(w);
      cell.tabIndex = 0;
      cell.setAttribute("role", "button");
      cell.setAttribute("aria-label", `${rangeLabel(s, e)}, ${SUBS[w].toLowerCase()}. Show the full week.`);
      const head = el("header", "wk-head");
      head.appendChild(el("span", "wk-range", rangeLabel(s, e)));
      head.appendChild(el("span", "wk-sub", SUBS[w]));
      cell.appendChild(head);

      // This week keeps anything still running today; later weeks list what starts in them.
      const inWeek = events.filter((ev) => w === 0 ? ev.start <= e && ev.end >= today : ev.start >= s && ev.start <= e);
      const list = el("ul", "wk-list");
      inWeek.slice(0, MAX_ROWS).forEach((ev) => {
        const li = el("li", "ev");
        if (ev.start <= today && ev.end >= today) li.classList.add("today");
        li.appendChild(dotsEl(ev.colors));

        let when;
        if (ev.start < today) when = `→ ${dayLabel(ev.end)}`;
        else if (ev.start === today) when = "Today";
        else if (ev.start === today + 1) when = "Tmrw";
        else when = dayLabel(ev.start);
        li.appendChild(el("span", "when", when));

        let title = ev.title;
        if (ev.end > ev.start && ev.start >= today) title += `  (→ ${dayLabel(ev.end)})`;
        const t = el("span", "title", title);
        t.title = title;
        li.appendChild(t);
        if (ev.time && ev.end === ev.start) li.appendChild(el("span", "time", timeLabel(ev.time)));
        list.appendChild(li);
      });
      if (inWeek.length > MAX_ROWS) list.appendChild(el("li", "wk-more", `+${inWeek.length - MAX_ROWS} more`));
      cell.appendChild(list);
      wrap.appendChild(cell);
    }
    renderAgenda(now);
    renderMonth();
    renderSheet();
  }

  /* ---------------- Calendar: agenda (Glance, Bar, Rail) ---------------- */

  const AGENDA_MAX = 20;           // rows built; Rail shows the ones that fit
  const root = document.documentElement;

  function dayName(n, today, long) {
    if (n === today) return "Today";
    if (n === today + 1) return "Tomorrow";
    if (n < today + 7) return (long ? F_DOWL : F_DOW).format(civil(n));
    return long ? F_DATE.format(civil(n)) : dayLabel(n);
  }

  // Time to a start that is `mins` minutes from now.
  function untilLabel(mins) {
    if (mins <= 0) return "now";
    const h = Math.floor(mins / 60), m = mins % 60;
    return "in " + [h ? `${h} h` : "", m || !h ? `${m} min` : ""].filter(Boolean).join(" ");
  }

  function renderAgenda(now) {
    if (!state.cal) return;
    const { today, events } = state.cal;
    const z = zoned(now, state.timeZone);
    const nowMin = z.hour * 60 + z.minute;
    const startMin = (ev) => { const [h, m] = ev.time.split(":").map(Number); return h * 60 + m; };

    // Timed events come first in a day. A timed event of today leaves the list after its start.
    const up = events
      .filter((ev) => ev.end >= today)
      .map((ev) => ({ ev, day: Math.max(ev.start, today), timed: Boolean(ev.time) && ev.end === ev.start }))
      .filter((u) => !(u.timed && u.day === today && startMin(u.ev) < nowMin))
      .sort((a, b) => a.day - b.day || (a.timed ? 0 : 1) - (b.timed ? 0 : 1) || String(a.ev.time).localeCompare(String(b.ev.time)));

    const list = $("agendaList");
    list.textContent = "";
    let day = null;
    up.slice(0, AGENDA_MAX).forEach((u, i) => {
      if (u.day !== day) {
        day = u.day;
        list.appendChild(el("li", "ag-day" + (day === today ? " today" : ""), dayName(day, today, true)));
      }
      // n1, n2, n4: the first one, two and four events. Glance and Bar show only these.
      const li = el("li", "ev ag-ev" + (u.day === today ? " today" : "") + (i < 1 ? " n1" : "") + (i < 2 ? " n2" : "") + (i < 4 ? " n4" : ""));
      li.appendChild(dotsEl(u.ev.colors));
      const title = el("span", "title", u.ev.title);
      title.title = u.ev.title;
      li.appendChild(title);
      const when = el("span", "ag-when");
      when.appendChild(el("span", "ag-d", dayName(u.day, today, false)));
      if (u.timed) when.appendChild(el("span", "ag-t", timeLabel(u.ev.time)));
      else if (u.ev.end > u.day) when.appendChild(el("span", "ag-t", `→ ${dayLabel(u.ev.end)}`));
      else when.appendChild(el("span", "ag-t allday", "All day"));
      li.appendChild(when);
      list.appendChild(li);
    });

    const first = up[0];
    $("agendaNext").textContent = first && first.timed && first.day === today
      ? `Next  ·  ${untilLabel(startMin(first.ev) - nowMin)}` : "Next";
    $("agenda").classList.toggle("none", !up.length);
    state.agendaTotal = up.length;
    fitAgenda();
  }

  // Rail: show the agenda rows that fit and count the others.
  function fitAgenda() {
    const list = $("agendaList"), more = $("agendaMore");
    const rows = [...list.children];
    const count = (items) => items.filter((r) => r.classList.contains("ag-ev")).length;
    rows.forEach((r) => r.classList.remove("cut"));
    more.textContent = "";
    if (root.dataset.view !== "rail") return;
    let keep = rows.length;
    if (state.agendaTotal > count(rows) || list.scrollHeight > list.clientHeight + 1) {
      more.textContent = "0 more";   // the count line takes its space before the rows are measured
      const cut = rows.findIndex((r) => r.offsetTop + r.offsetHeight > list.clientHeight + 1);
      if (cut >= 0) keep = cut;
      // A day heading does not stay without a row below it.
      if (keep > 0 && rows[keep - 1].classList.contains("ag-day")) keep--;
      rows.slice(keep).forEach((r) => r.classList.add("cut"));
    }
    const hidden = state.agendaTotal - count(rows.slice(0, keep));
    more.textContent = hidden > 0 ? `${hidden} more` : "";
  }

  // The radial menu sets the view, and the rows that fit are different in each view.
  new MutationObserver(fitAgenda).observe(root, { attributes: true, attributeFilter: ["data-view"] });
  window.addEventListener("resize", fitAgenda);

  /* ---------------- Calendar: month grid ---------------- */

  const MONTH_LINES = 5;           // event lines that fit in a day cell

  function renderMonth() {
    const { today, week0, events } = state.cal;
    const first = F_MONL.format(civil(week0)), last = F_MONL.format(civil(week0 + 7 * WEEKS - 1));
    $("monthHead").textContent = first === last ? first : `${first} – ${last}`;

    const dow = $("monthDow");
    dow.textContent = "";
    for (let i = 0; i < 7; i++) dow.appendChild(el("span", week0 + i === today ? "now" : "", F_DOW.format(civil(week0 + i))));

    const grid = $("monthGrid");
    grid.textContent = "";
    for (let i = 0; i < 7 * WEEKS; i++) {
      const n = week0 + i, date = civil(n).getUTCDate();
      const cell = el("div", "md" + (n === today ? " today" : n < today ? " past" : ""));
      cell.dataset.week = String(Math.floor(i / 7));
      cell.tabIndex = 0;
      cell.setAttribute("role", "button");
      cell.setAttribute("aria-label", `${F_DATE.format(civil(n))}. Show the full week.`);
      const num = el("div", "md-num", String(date));
      // The month name shows where a month starts in the grid.
      if (i === 0 || date === 1) num.prepend(el("span", "mo", F_MON.format(civil(n))));
      cell.appendChild(num);

      // Events of more than one day come first, so that they stay near the same line across a week.
      const inDay = events.filter((ev) => ev.start <= n && ev.end >= n);
      const items = [...inDay.filter((ev) => ev.end > ev.start), ...inDay.filter((ev) => ev.end === ev.start)];
      const lines = items.length > MONTH_LINES ? MONTH_LINES - 1 : items.length;
      items.slice(0, lines).forEach((ev) => {
        if (ev.end > ev.start) {
          // The title shows on the first day and at the start of each row.
          const bar = el("div", "md-bar", n === ev.start || i % 7 === 0 ? ev.title : " ");
          bar.style.setProperty("--c", ev.colors[0]);
          cell.appendChild(bar);
          return;
        }
        const row = el("div", "ev md-ev");
        row.appendChild(dotsEl(ev.colors));
        row.appendChild(el("span", "title", ev.title));
        cell.appendChild(row);
      });
      if (items.length > lines) cell.appendChild(el("div", "md-more", `+${items.length - lines}`));
      grid.appendChild(cell);
    }
  }

  /* ---------------- Full-week sheet ---------------- */

  const SHEET_IDLE_MS = 60000; // return to the ambient dashboard if nobody touches the sheet
  const F_DATE = fmtUTC({ weekday: "long", month: "short", day: "numeric" });
  const sheet = $("weekSheet");
  let sheetWeek = -1, sheetTimer = 0;
  let sheetOpener = null;   // returns the control that gets the focus when the sheet closes

  function renderSheet() {
    const week = state.weeks && state.weeks[sheetWeek];
    if (!week) return;
    const short = (n) => `${F_DOW.format(civil(n))} ${civil(n).getUTCDate()}`;
    $("weekSheetTitle").textContent = rangeLabel(week.s, week.e);
    $("weekSheetSub").textContent = SUBS[sheetWeek];

    const days = $("weekSheetDays");
    days.textContent = "";
    for (let d = week.s; d <= week.e; d++) {
      // Each event appears once, on its first day within this week.
      const items = week.events.filter((ev) => Math.max(ev.start, week.s) === d);
      const day = el("li", "sd" + (d < week.today ? " past" : d === week.today ? " today" : ""));
      const head = el("div", "sd-head", F_DATE.format(civil(d)));
      if (d === week.today) head.appendChild(el("span", "sd-tag", "Today"));
      day.appendChild(head);
      const list = el("ul", "sd-list");
      items.forEach((ev) => {
        const li = el("li", "sev");
        li.appendChild(dotsEl(ev.colors));
        const multi = ev.end > ev.start;
        li.appendChild(el("span", "sev-time", ev.time && !multi ? timeLabel(ev.time) : "All day"));
        const body = el("span", "sev-title", ev.title);
        if (multi) body.appendChild(el("span", "sev-span", `${short(ev.start)} → ${short(ev.end)}`));
        li.appendChild(body);
        list.appendChild(li);
      });
      if (!items.length) list.appendChild(el("li", "sd-empty", "Nothing scheduled"));
      day.appendChild(list);
      days.appendChild(day);
    }
  }

  function armSheetTimer() {
    clearTimeout(sheetTimer);
    sheetTimer = setTimeout(closeSheet, SHEET_IDLE_MS);
  }

  function openSheet(w, opener) {
    if (!state.weeks || !state.weeks[w]) return;
    sheetWeek = w;
    sheetOpener = opener;
    renderSheet();
    $("weekSheetDays").scrollTop = 0;
    sheet.hidden = false;
    $("weekSheetClose").focus({ preventScroll: true });
    armSheetTimer();
  }

  function closeSheet() {
    if (sheet.hidden) return;
    sheet.hidden = true;
    sheetWeek = -1;
    clearTimeout(sheetTimer);
    const from = sheetOpener && sheetOpener();
    if (from) from.focus({ preventScroll: true });
  }

  // A panel can be drawn again while the sheet is open, so the control is found again by its week.
  const weekControl = (panel, w) => () => $(panel).querySelector(`[data-week="${w}"]`);
  const openFrom = (panel, e, sel) => {
    const cell = e.target.closest(sel);
    if (cell) openSheet(Number(cell.dataset.week), weekControl(panel, cell.dataset.week));
    return Boolean(cell);
  };
  const isPress = (e) => e.key === "Enter" || e.key === " ";

  // A week in the strip and a day in the month grid open their week. The agenda opens this week.
  [["weeks", ".wk"], ["monthGrid", ".md"]].forEach(([panel, sel]) => {
    $(panel).addEventListener("click", (e) => { openFrom(panel, e, sel); });
    $(panel).addEventListener("keydown", (e) => {
      if (isPress(e) && openFrom(panel, e, sel)) { e.preventDefault(); e.stopPropagation(); }
    });
  });
  $("agenda").addEventListener("click", () => openSheet(0, () => $("agenda")));
  $("agenda").addEventListener("keydown", (e) => {
    if (isPress(e)) { e.preventDefault(); e.stopPropagation(); openSheet(0, () => $("agenda")); }
  });
  $("weekSheetClose").addEventListener("click", closeSheet);
  sheet.addEventListener("click", (e) => { if (e.target === sheet) closeSheet(); });
  ["pointerdown", "wheel"].forEach((t) => sheet.addEventListener(t, armSheetTimer, { passive: true }));
  $("weekSheetDays").addEventListener("scroll", armSheetTimer, { passive: true });

  /* ---------------- Ticking ---------------- */

  function tick(force) {
    const now = new Date();
    renderClock(now);
    const z = zoned(now, state.timeZone);
    const dayKey = `${state.timeZone}|${state.location}|${z.y}-${z.m}-${z.d}`;
    if (force || dayKey !== state.lastDayKey) { renderWeeks(now); state.lastDayKey = dayKey; }
    else if (z.minute !== state.lastMinute) renderAgenda(now);
    state.lastMinute = z.minute;
    if (force || dayKey !== state.lastDayKey || z.hour !== state.lastHour) { renderWeather(now); state.lastHour = z.hour; }
  }

  function startClock() {
    tick(true);
    const loop = () => { tick(false); setTimeout(loop, 1000 - (Date.now() % 1000) + 20); };
    setTimeout(loop, 1000 - (Date.now() % 1000) + 20);
  }

  /* ---------------- Network ---------------- */

  async function getJSON(url) {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), FETCH_TIMEOUT);
    try {
      const r = await fetch(url, { cache: "no-store", signal: ctl.signal, headers: { Accept: "application/json" } });
      if (!r.ok) throw new Error(`${url} → HTTP ${r.status}`);
      return await r.json();
    } finally {
      clearTimeout(t);
    }
  }

  // Returns true when the time zone or the location is different.
  function applySettings(s) {
    state.hasSelectedAlbums = Array.isArray(s.selectedAlbums) && s.selectedAlbums.length > 0;
    window.RadialMenu.setHoldMs(s.menuHoldMs);
    const tz = validZone(s.timeZone) ? s.timeZone : browserZone();
    const loc = s.location && typeof s.location.name === "string" ? s.location.name : "";
    const changed = tz !== state.timeZone || loc !== state.location;
    if (loc !== state.location) state.weather = null;
    state.timeZone = tz;
    state.location = loc;
    return changed;
  }

  async function loadSettings() {
    try {
      if (applySettings(await getJSON("/api/settings"))) { tick(true); loadWeather(); }
    } catch (e) {
      console.warn("[frame] settings unavailable:", e.message);
    }
  }

  // Keeps the last forecast during a network outage.
  async function loadWeather() {
    try {
      const wx = await getJSON("/api/weather");
      state.weather = wx && Array.isArray(wx.days) ? wx : null;
      renderWeather(new Date());
    } catch (e) { /* keep the last forecast */ }
  }

  async function loadEvents() {
    try {
      state.events = await getJSON("/api/calendar-events");
      renderWeeks(new Date());
    } catch { /* Keep the most recent calendar strip during a network outage. */ }
  }

  function setStatus(text) {
    const s = $("status");
    s.textContent = text || "";
    s.hidden = !text;
  }

  /* ---------------- Slideshow ---------------- */

  const photos = $("photos");
  const layers = [...photos.querySelectorAll(".layer")];
  const note = $("photoNote");

  const GLYPH = '<svg class="frame-glyph" viewBox="0 0 48 48" fill="none" stroke="currentColor" stroke-width="2"><rect x="5" y="9" width="38" height="30" rx="4"/><path d="M10 33l9-10 7 7 5-5 7 8" stroke-linejoin="round"/><circle cx="33" cy="18" r="3"/></svg>';

  function showNote(kind) {
    const copy = {
      loading: ["", "Loading photos…"],
      waiting: ["", "Waiting for photos from your selected albums…"],
      empty: ["No photos to show", "Choose albums in the frame’s settings."],
      unreadable: ["Photos are unavailable", "Trying again shortly."]
    }[kind];
    if (!copy) { note.hidden = true; return; }
    note.className = "photo-note " + kind;
    note.innerHTML = GLYPH;
    if (copy[0]) note.appendChild(el("strong", null, copy[0]));
    note.appendChild(el("span", null, copy[1]));
    note.hidden = false;
  }

  function hideSlide() {
    // fade the current slide out (used when the rotation becomes empty)
    layers.forEach((l) => l.classList.remove("show"));
    state.active = -1;
    state.reel.length = 0;
    state.at = -1;
  }

  function decode(url) {
    return new Promise((resolve) => {
      const img = new Image();
      let done = false;
      const finish = (ok) => { if (!done) { done = true; clearTimeout(t); resolve(ok ? img : null); } };
      const t = setTimeout(() => finish(false), DECODE_TIMEOUT);
      img.decoding = "async";
      img.alt = "";
      img.src = url;
      const p = img.decode ? img.decode() : new Promise((res, rej) => { img.onload = res; img.onerror = rej; });
      p.then(() => finish(img.naturalWidth > 0), () => finish(false));
    });
  }

  function formatDate(raw) {
    if (!raw) return "";
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(raw));
    if (!m) return String(raw);
    const d = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
    return new Intl.DateTimeFormat("en-US", { timeZone: "UTC", month: "long", day: "numeric", year: "numeric" }).format(d);
  }

  function buildSlide(items) {
    const frag = document.createDocumentFragment();
    const bg = el("div", "backdrop");
    bg.style.backgroundImage = `url("${items[0].img.src.replace(/"/g, "%22")}")`;
    frag.appendChild(bg);

    const row = el("div", `row n${items.length}`);
    const samePlace = items.length === 2 && items[0].p.place && items[0].p.place === items[1].p.place;
    items.forEach(({ img, p }, i) => {
      const fig = el("figure", "fig");
      fig.style.setProperty("--r", String(img.naturalWidth / img.naturalHeight));
      img.alt = [p.place, formatDate(p.date)].filter(Boolean).join(", ") || "Photo";
      fig.appendChild(img);
      const place = samePlace && i === 1 ? "" : p.place;
      const date = formatDate(p.date);
      if (place || date) {
        const cap = el("figcaption", "cap");
        if (place) cap.appendChild(el("span", "place", place));
        if (date) cap.appendChild(el("span", "date", date));
        fig.appendChild(cap);
      }
      row.appendChild(fig);
    });
    frag.appendChild(row);
    return frag;
  }

  function schedule(seconds) {
    clearTimeout(state.timer);
    state.timer = setTimeout(advance, Math.max(1, seconds) * 1000);
  }

  // Shows the next slide (dir 1) or the slide before (dir -1). A step by hand has a short fade.
  // A step forward from the newest record draws a slide from the server.
  async function advance(dir = 1, byHand = false) {
    const at = state.at + dir;
    if (state.busy || at < 0) return;
    state.busy = true;
    clearTimeout(state.timer);
    let next = DEFAULT_INTERVAL;
    try {
      let list = state.reel[at];
      const replay = Boolean(list);
      if (!replay) {
        let slide;
        try {
          slide = await getJSON("/api/slide");
          if (state.offline) setStatus("");
          state.offline = 0;
        } catch (e) {
          // keep the current slide; back off and try again
          next = OFFLINE_RETRY[Math.min(state.offline, OFFLINE_RETRY.length - 1)];
          state.offline++;
          setStatus("Offline");
          console.warn("[frame] slide request failed:", e.message);
          if (state.active < 0) showNote("loading");
          return;
        }

        state.interval = Number(slide && slide.intervalSeconds) > 0 ? Number(slide.intervalSeconds) : DEFAULT_INTERVAL;
        photos.classList.toggle("no-captions", slide && slide.showCaptions === false);
        list = (slide && Array.isArray(slide.photos) ? slide.photos : []).filter((p) => p && p.url).slice(0, 2);

        if (!list.length) {
          hideSlide();
          showNote(state.hasSelectedAlbums === null ? "loading" : state.hasSelectedAlbums ? "waiting" : "empty");
          state.failures = 0;
          next = Math.min(state.interval, EMPTY_RECHECK);
          return;
        }
      }

      const decoded = await Promise.all(list.map(async (p) => ({ p, img: await decode(p.url) })));
      // Skip unreadable images; a portrait whose partner failed is shown alone.
      const ok = decoded.filter((x) => x.img);
      decoded.filter((x) => !x.img).forEach((x) => console.warn("[frame] skipped unreadable image:", x.p.url));

      if (!ok.length && replay) {
        // No photo of this record is readable. The record goes and the visible slide stays.
        state.reel.splice(at, 1);
        if (dir < 0) state.at--;   // the visible record moves down one index
        next = state.interval;
        return;
      }
      if (!ok.length) {
        state.failures++;
        // keep the current slide visible until a successor is ready; retry soon
        next = Math.min(2 * state.failures, 15);
        if (state.active < 0 && state.failures >= 3) showNote("unreadable");
        return;
      }

      state.failures = 0;
      photos.classList.toggle("quick", byHand);
      const target = layers[state.active === 0 ? 1 : 0];
      target.textContent = "";
      target.appendChild(buildSlide(ok));
      // force style flush so the opacity transition runs from 0
      void target.offsetWidth;
      target.classList.add("show");
      if (state.active >= 0) layers[state.active].classList.remove("show");
      state.active = layers.indexOf(target);
      if (!replay && state.reel.push(list) > REEL_MAX) state.reel.shift();
      state.at = replay ? at : state.reel.length - 1;
      showNote(null);
      next = state.interval;
    } catch (e) {
      console.error("[frame] slideshow error:", e);
      next = 10;
    } finally {
      state.busy = false;
      schedule(next);
    }
  }

  /* ---------------- Double tap ---------------- */

  // Two taps on the same half of the photo area: the right half steps forward, the left half steps back.
  let tapTime = 0, tapDir = 0;
  photos.addEventListener("click", (e) => {
    const box = photos.getBoundingClientRect();
    const dir = e.clientX < box.left + box.width / 2 ? -1 : 1;
    const double = dir === tapDir && e.timeStamp - tapTime < DOUBLE_TAP_MS;
    tapTime = e.timeStamp;
    tapDir = double ? 0 : dir;
    if (double) advance(dir, true);
  });

  /* ---------------- Idle cursor ---------------- */

  // The cursor shows while the pointer or the keyboard is in use.
  let awakeTimer = 0;
  function wake() {
    document.body.classList.remove("idle");
    clearTimeout(awakeTimer);
    awakeTimer = setTimeout(() => document.body.classList.add("idle"), AWAKE_MS);
  }
  ["pointermove", "pointerdown", "keydown"].forEach((t) => window.addEventListener(t, wake, { passive: true }));
  window.addEventListener("keydown", (e) => {
    if (!sheet.hidden) {
      if (e.key === "Escape") { e.preventDefault(); closeSheet(); }
      else if (e.key === "Tab") { e.preventDefault(); $("weekSheetClose").focus(); } // only one control in the sheet
      return;
    }
    if (e.key === "ArrowRight" || e.key === " ") { e.preventDefault(); advance(1, true); }
    else if (e.key === "ArrowLeft") { e.preventDefault(); advance(-1, true); }
  });

  /* ---------------- Boot ---------------- */

  document.body.classList.add("idle");
  showNote("loading");
  // Draw from the inlined data at once. The requests below correct a page restored from history.
  const boot = JSON.parse($("boot").textContent);
  applySettings(boot.settings);
  state.events = boot.events;
  state.weather = boot.weather && Array.isArray(boot.weather.days) ? boot.weather : null;
  startClock();
  advance();
  loadSettings();
  loadEvents();
  loadWeather();
  setInterval(loadEvents, SETTINGS_POLL);
  setInterval(loadWeather, WEATHER_POLL);
  setInterval(loadSettings, SETTINGS_POLL);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) loadSettings(); });
})();
