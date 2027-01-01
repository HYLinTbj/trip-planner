// Ordered, harmonious day sequence (a trip is a sequence) — medium-dark so the white
// numbered markers stay legible. Replaces the old categorical neon palette (HYL-77).
const COLORS = ["#16715B", "#2E7DA0", "#C25A3C", "#5B5FA6", "#9C4F86",
  "#4E8E54", "#B5862A", "#3F8C99", "#8A5A9C", "#A2583E"];

const map = L.map("map").setView([35.0116, 135.7681], 12);
L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19, attribution: "© OpenStreetMap contributors",
}).addTo(map);
const layer = L.layerGroup().addTo(map);
const poolLayer = L.layerGroup().addTo(map);   // known POIs not in the current plan
const draftLayer = L.layerGroup().addTo(map);  // the in-progress "add a POI" pin
const proposalLayer = L.layerGroup().addTo(map); // staged LLM suggestions (not yet in the library)

const $ = (id) => document.getElementById(id);
const val = (id) => $(id).value;
// Escape any user/LLM/Nominatim-supplied string before it goes into innerHTML or a
// popup — names, tags, rationales and geocoder results are untrusted (see models.py).
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
// The status line sits in the rail; the sticky bar under the itinerary repeats it, so a
// solve error is visible next to the button that caused it (HYL-338).
let shownStatus = ["", false];   // the [text, warn] on the status lines now
const setStatus = (t, warn = false) => {
  shownStatus = [t, warn];
  ["status", "reopt-msg"].forEach((id) => {
    $(id).textContent = "";
    $(id).append(warn ? Object.assign(document.createElement("span"), { className: "warn", textContent: t }) : t);
  });
};

// The map is reference, not the star — collapse it so the itinerary gets the width.
// Leaflet must re-measure after the grid column resizes, hence invalidateSize().
$("map-toggle").addEventListener("click", () => {
  const collapsed = $("app").classList.toggle("map-collapsed");
  $("map-toggle").textContent = collapsed ? "Show map" : "Hide map";
  $("map-toggle").setAttribute("aria-expanded", String(!collapsed));
  setTimeout(() => map.invalidateSize(), 280);
});

let locks = {};            // poi_id -> lock object (the user's accumulated decisions)
let lastPlan = null;       // last *solved* plan, so edits can re-render without solving
const touched = new Set(); // poi_ids edited since the last solve (the pending set)
const metaOf = {};         // poi_id -> { name } (to label removed POIs)
let allPois = [];          // the whole POI library (GET /pois)
let draft = null;          // { marker } while the user is adding a POI
let candidates = [];        // staged LLM suggestions awaiting accept/reject
let currentCity = null;    // selected city slug — scopes every POI/plan call
const cityMap = {};        // slug -> { label, base, has_transit, transit_operator }
let currentTrip = null;    // null = unsaved draft; else { id, title, status, start_date, notes }
let routeMode = false;     // HYL-68: per-day start/end anchors instead of one base
let waypoints = [];        // [{name, lat, lon}] ordered; day i = waypoints[i] -> waypoints[i+1]
let poolCities = new Set(); // HYL-79: city slugs whose libraries feed the route candidate pool
const poolCache = {};      // slug -> [pois] cache for non-current pool cities (current city = allPois)
let dayWindows = [];       // HYL-69: [{start,end}] per day, used when "customize each day" is on
let dayModes = [];         // HYL-74: one profile per day, used when "customize each day's travel mode" is on
let showRoutes = false;    // HYL-70: draw actual road geometry instead of straight connectors
let lastGeometry = null;   // per-day decoded [lat,lon] road paths for lastPlan (null = not fetched)
let geometryPending = false; // guard so overlapping /route-geometry fetches don't pile up

// Every POI/plan endpoint is city-scoped; append the picker's city to the query.
const cityQ = () => (currentCity ? "?city=" + encodeURIComponent(currentCity) : "");

// Disable the action buttons while a solve/save is in flight.
// What a failed request says went wrong, in words for the status line.
async function problem(res) {
  const text = await res.text();
  try {
    const { detail } = JSON.parse(text);
    if (typeof detail === "string") return detail;
    return detail.map((d) => d.msg.replace(/^Value error, /, "")).join(" ");
  } catch (e) { return text || `error ${res.status}`; }
}

function setBusy(on) {
  ["go", "reopt", "reopt-bar", "trip-save"].forEach((id) => { const b = $(id); if (b) b.disabled = on; });
}

function numIcon(n, color) {
  return L.divIcon({ className: "", iconSize: [28, 28], iconAnchor: [14, 14],
    html: `<div class="num" style="background:${color}">${n}</div>` });
}
function baseIcon() {
  return L.divIcon({ className: "", iconSize: [32, 32], iconAnchor: [16, 16],
    html: `<div class="base">⌂</div>` });
}
function poolIcon() {
  return L.divIcon({ className: "", iconSize: [16, 16], iconAnchor: [8, 8],
    html: `<div class="pool-dot"></div>` });
}
function draftIcon() {
  return L.divIcon({ className: "", iconSize: [30, 30], iconAnchor: [15, 30],
    html: `<div class="draft">📍</div>` });
}
function proposalIcon(on) {
  return L.divIcon({ className: "", iconSize: [18, 18], iconAnchor: [9, 9],
    html: `<div class="prop-dot ${on ? "on" : ""}"></div>` });
}
function wpIcon(label) {   // a route anchor (overnight / start / end)
  return L.divIcon({ className: "", iconSize: [30, 30], iconAnchor: [15, 15],
    html: `<div class="wp-pin">${label}</div>` });
}

// --- solving (only the initial load, "Plan (fresh)", and "Re-optimize" call this) ---
// Base mode -> POST /replan (one hotel). Route mode (HYL-68) -> POST /plan-route with
// per-day (start,end) anchors from the waypoint chain + this place's POI library as the pool.
function waypointAnchors() {   // the waypoint chain -> per-day (start, end) anchors
  const out = [];
  for (let i = 0; i < waypoints.length - 1; i++) {
    const a = waypoints[i], b = waypoints[i + 1];
    out.push({ start_lat: a.lat, start_lon: a.lon, start_name: a.name,
               end_lat: b.lat, end_lon: b.lon, end_name: b.name });
  }
  return out;
}
// HYL-79: the route candidate pool can span several cities. `poolItems` is the active pool as
// `{p, city}` pairs — in route mode the union of every checked city's library (the current city
// reads live from `allPois`, others from `poolCache`); in base mode just the current city. The
// backend already accepts cross-city `poi_refs` (store.load_pois_by_refs qualifies ids as
// `city:id`), so no backend change is needed.
function poolItems() {
  if (!routeMode) return allPois.map((p) => ({ p, city: currentCity }));
  const out = [];
  poolCities.forEach((slug) => {
    const list = slug === currentCity ? allPois : (poolCache[slug] || []);
    list.forEach((p) => out.push({ p, city: slug }));
  });
  return out;
}
const tripPoiRefs = () => poolItems().map(({ p, city }) => ({ city, id: p.id }));

// Fetch + cache a pool city's library (the current city already lives in `allPois`).
async function loadPoolCity(slug) {
  if (slug === currentCity || poolCache[slug]) return;
  try {
    const res = await fetch("/pois?city=" + encodeURIComponent(slug));
    if (res.ok) poolCache[slug] = (await res.json()).pois || [];
  } catch (e) { /* leave uncached; treated as empty until a retry */ }
}

// The checklist of places that feed the route pool. Rendered only in route mode.
function renderPoolCities() {
  const box = $("pool-cities");
  if (!box) return;
  box.innerHTML = Object.values(cityMap).map((c) =>
    `<label class="pool-city">` +
    `<input type="checkbox" data-slug="${esc(c.slug)}" ${poolCities.has(c.slug) ? "checked" : ""}` +
    `${c.slug === currentCity ? " disabled" : ""}/> ${esc(c.label || c.slug)}` +
    `</label>`).join("");
  box.querySelectorAll("input").forEach((el) =>
    el.addEventListener("change", () => togglePoolCity(el.dataset.slug, el.checked)));
}

async function togglePoolCity(slug, on) {
  if (on) { poolCities.add(slug); await loadPoolCity(slug); }
  else { poolCities.delete(slug); }
  drawPool();   // pool only matters at the next solve; just refresh the map dots now
}

// ===== Per-day hours (HYL-69): one start/end per day, layered over the global default ====
const perDayOn = () => $("perday") && $("perday").checked;
const dayCount = () => routeMode ? Math.max(1, waypoints.length - 1) : Math.max(1, +val("days") || 1);
const HHMM = /^([01]?\d|2[0-3]):[0-5]\d$/;   // real clock value, not just \d:\d\d

// Resize dayWindows to the current day count, seeding any new rows from the global start/end.
function syncDayWindows() {
  const n = dayCount();
  if (dayWindows.length > n) dayWindows.length = n;
  while (dayWindows.length < n) dayWindows.push({ start: val("start"), end: val("end") });
}

function renderDayWindows() {
  const ol = $("day-windows");
  if (!ol) return;
  ol.innerHTML = dayWindows.map((w, i) => `
    <li class="dw">
      <span class="dw-day">Day ${i + 1}</span>
      <input class="dw-start" data-i="${i}" value="${esc(w.start)}" />
      <span class="dw-sep">–</span>
      <input class="dw-end" data-i="${i}" value="${esc(w.end)}" />
    </li>`).join("");
  ol.querySelectorAll(".dw-start").forEach((el) =>
    el.addEventListener("input", () => { dayWindows[+el.dataset.i].start = el.value.trim(); }));
  ol.querySelectorAll(".dw-end").forEach((el) =>
    el.addEventListener("input", () => { dayWindows[+el.dataset.i].end = el.value.trim(); }));
}

// Keep the editor in sync when it's visible and the day count changes.
function refreshDayWindows() {
  if (!perDayOn()) return;
  syncDayWindows();
  renderDayWindows();
}

// The day_windows payload for a solve/save: null when off, false on a bad HH:MM value.
function dayWindowsPayload() {
  if (!perDayOn()) return null;
  syncDayWindows();
  if (dayWindows.some((w) => !HHMM.test(w.start) || !HHMM.test(w.end))) return false;
  return dayWindows.map((w) => ({ start: w.start, end: w.end }));
}

$("perday").addEventListener("change", () => {
  const on = $("perday").checked;
  $("perday-panel").hidden = !on;
  if (on) { syncDayWindows(); renderDayWindows(); }
});
$("days").addEventListener("input", refreshDayWindows);

// ===== Per-day travel modes (HYL-74 tier 2): one profile per day ==========================
const perModeOn = () => $("permode") && $("permode").checked;
const DAY_MODE_OPTIONS = ["foot", "car", "transit", "mixed"];
const DAY_MODE_LABELS = { foot: "walking", car: "driving", transit: "transit", mixed: "walk + transit" };

function syncDayModes() {
  const n = dayCount();
  if (dayModes.length > n) dayModes.length = n;
  while (dayModes.length < n) dayModes.push(val("profile"));
}

function renderDayModes() {
  const ol = $("day-modes");
  if (!ol) return;
  const c = cityMap[currentCity];
  const noTransit = c && !c.has_transit;
  ol.innerHTML = dayModes.map((m, i) => `
    <li class="dw">
      <span class="dw-day">Day ${i + 1}</span>
      <select class="dm" data-i="${i}">${DAY_MODE_OPTIONS.map((o) =>
        `<option value="${o}" ${o === m ? "selected" : ""} ${noTransit && (o === "transit" || o === "mixed") ? "disabled" : ""}>${DAY_MODE_LABELS[o]}</option>`).join("")}
      </select>
    </li>`).join("");
  ol.querySelectorAll(".dm").forEach((el) =>
    el.addEventListener("change", () => { dayModes[+el.dataset.i] = el.value; }));
}

function refreshDayModes() {
  if (!perModeOn()) return;
  syncDayModes();
  renderDayModes();
}

// The day_modes payload for a solve/save: null when off (values are select-constrained).
function dayModesPayload() {
  if (!perModeOn()) return null;
  syncDayModes();
  return [...dayModes];
}

$("permode").addEventListener("change", () => {
  const on = $("permode").checked;
  $("permode-panel").hidden = !on;
  if (on) { syncDayModes(); renderDayModes(); }
});
$("days").addEventListener("input", refreshDayModes);

$("buffers-on").addEventListener("change", () => {
  $("buffers-panel").hidden = !$("buffers-on").checked;
});

// HYL-72 contingency buffers. Always sent (defaulting to 0/no-op) so clearing them on a
// loaded trip persists the clear; the toggle is just UI sugar for revealing the inputs.
function buffersPayload() {
  return {
    travel_buffer_pct: Math.max(0, +val("buf-travel-pct") || 0),
    travel_buffer_min: Math.max(0, +val("buf-travel-min") || 0),
    stop_buffer_min: Math.max(0, +val("buf-stop-min") || 0),
  };
}

function planRequest(useLocks) {
  const dw = dayWindowsPayload();
  const dm = dayModesPayload();
  const common = {
    start: val("start"), end: val("end"), balance: +val("balance"),
    profile: val("profile"), time_limit: 1, locks: useLocks ? Object.values(locks) : [],
    start_date: val("trip-date") || null,   // opening hours follow the trip's real dates
    ...(dw ? { day_windows: dw } : {}),
    ...(dm ? { day_modes: dm } : {}),
    ...buffersPayload(),
  };
  if (routeMode) {
    return { url: "/plan-route", body: { ...common, day_anchors: waypointAnchors(), poi_refs: tripPoiRefs() } };
  }
  return { url: "/replan", body: {
    ...common, city: currentCity, days: +val("days"),
    base_lat: +val("blat"), base_lon: +val("blon"),
  } };
}

async function request(useLocks) {
  if (routeMode && waypoints.length < 2) {
    setStatus("Add at least 2 stops for a road trip (start + one more).", true); return;
  }
  if (dayWindowsPayload() === false) {
    setStatus("Each day's hours must be HH:MM (e.g. 09:00).", true); return;
  }
  const { url, body } = planRequest(useLocks);
  setStatus("Planning…");
  setBusy(true);
  try {
    let res;
    try {
      res = await fetch(url, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
      });
    } catch (e) {
      setStatus("Network error — is the server running?", true);
      return;
    }
    if (!res.ok) { setStatus(`Error ${res.status}: ${await res.text()}`, true); return; }
    const plan = await res.json();
    if (!plan.feasible) { setStatus("⚠ " + plan.reason, true); return; }  // keep last good view + pending edits
    render(plan);
  } finally {
    setBusy(false);
  }
}

// A fresh plan is a new unsaved draft (it discards the loaded trip + its locks). "Plan (fresh)"
// keeps the date in the date box; a new trip or another place starts undated.
const freshPlan = (startDate = "") => {
  locks = {}; touched.clear(); currentTrip = null;
  renderTripHeader(); $("trip-date").value = startDate;
  updateTodayMode(); request(false);
};
const reoptimize = () => request(true);                                    // "Re-optimize"

// --- edits: stage locally, badge, and mark pending — NO solve ---
function onEdit(id) {
  touched.add(id);
  if (lastPlan) renderTimeline(lastPlan);
  updatePending();
}
window.moveStop = (id, day) => { locks[id] = { poi_id: id, type: "day", day }; onEdit(id); };
window.toggleLock = (id, day) => {
  const l = locks[id];
  if (l && l.type === "day" && l.day === day) delete locks[id];
  else locks[id] = { poi_id: id, type: "day", day };
  onEdit(id);
};
window.excludeStop = (id) => {
  if (locks[id] && locks[id].type === "exclude") delete locks[id];
  else locks[id] = { poi_id: id, type: "exclude" };
  onEdit(id);
};
window.includeStop = (id) => {
  if (locks[id] && locks[id].type === "include") delete locks[id];
  else locks[id] = { poi_id: id, type: "include" };
  onEdit(id);
};
window.restore = (id) => { delete locks[id]; onEdit(id); };
window.pinStop = (id, day) => {
  if (locks[id] && locks[id].type === "pin") { delete locks[id]; onEdit(id); return; }  // toggle off
  const t = (prompt("Pin arrival time (HH:MM) — must fit the stop's hours:", "10:00") || "").trim();
  if (!t) return;
  if (!/^\d{1,2}:\d{2}$/.test(t)) { setStatus("Use HH:MM, e.g. 10:30", true); return; }
  locks[id] = { poi_id: id, type: "pin", day, time: t };
  onEdit(id);
};

// True while the plan on screen was worked out for other dates than the date box shows, so
// its stops may be closed on the new ones.
const datesChanged = () => !!lastPlan && lastPlan.solved_start_date !== (val("trip-date") || null);

let pendingStatus = null;   // { shown, before }: the last pending message and the one it replaced

// Both Re-optimize buttons (rail + sticky bar) carry the count; the bar glows while n > 0.
// A changed start date counts as one edit. `note` is added to the message.
function updatePending(note = "") {
  const moved = datesChanged();
  const n = touched.size + (moved ? 1 : 0);
  ["reopt", "reopt-bar"].forEach((id) => {
    $(id).classList.toggle("pending", n > 0);
    $(id).textContent = n > 0 ? `Re-optimize (${n})` : "Re-optimize";
  });
  $("pending-bar").classList.toggle("pending", n > 0);
  $("date-banner").hidden = !lastPlan || !!val("trip-date");   // hours by date need a date
  // Once nothing is pending, the message it replaced comes back. Any other message stays.
  const showsPending = !!pendingStatus && shownStatus === pendingStatus.shown;
  if (n > 0) {
    const before = showsPending ? pendingStatus.before : shownStatus;
    setStatus(`${n} pending edit${n > 1 ? "s" : ""}${moved ? " (new start date)" : ""} — click Re-optimize${note}`, true);
    pendingStatus = { shown: shownStatus, before };
  } else if (showsPending) setStatus(...pendingStatus.before);
}

function render(p) {
  if (p !== lastPlan) lastGeometry = null;   // a freshly solved/loaded plan invalidates cached geometry
  // Trips saved before plans carried their date: assume the date the trip was first shown with.
  if (p.solved_start_date === undefined)
    p.solved_start_date = (p.id && lastPlan && lastPlan.id === p.id ? lastPlan.solved_start_date : p.start_date) || null;
  lastPlan = p;
  layer.clearLayers();
  const bounds = [];
  const routed = !p.base;   // route mode: per-day start/end anchors, no single base

  if (routed) {
    // Anchor markers from each day's own start/end. A connected waypoint chain (day i's end ==
    // day i+1's start) collapses to one marker per node; but /plan-route + the MCP tools allow
    // DISJOINT legs (a day's start ≠ the prior day's end), so emit a fresh start marker whenever
    // it differs from the running anchor (HYL-79 #2) instead of assuming the chain is connected.
    const same = (a, b) => a && b && Math.abs(a.lat - b.lat) < 1e-7 && Math.abs(a.lon - b.lon) < 1e-7;
    const anchors = [];
    p.days.forEach((d) => {
      if (!d.start || !d.end) return;
      if (!same(anchors[anchors.length - 1], d.start)) anchors.push(d.start);
      anchors.push(d.end);
    });
    anchors.forEach((a, i) => {
      const label = i === 0 ? "A" : (i === anchors.length - 1 ? "Z" : String(i));
      const where = i === 0 ? "start" : (i === anchors.length - 1 ? "end" : "stopover");
      const ll = [a.lat, a.lon];
      L.marker(ll, { icon: wpIcon(label) }).addTo(layer)
        .bindPopup(`<b>${esc(a.name || ("Stop " + (i + 1)))}</b><br>${where}`);
      bounds.push(ll);
    });
  } else {
    const base = [p.base.lat, p.base.lon];
    L.marker(base, { icon: baseIcon() }).addTo(layer).bindPopup("Base (hotel)");
    bounds.push(base);
  }

  p.days.forEach((day, di) => {
    const color = COLORS[di % COLORS.length];
    const start = routed ? [day.start.lat, day.start.lon] : [p.base.lat, p.base.lon];
    const end = routed ? [day.end.lat, day.end.lon] : [p.base.lat, p.base.lon];
    const pts = [start];
    day.stops.forEach((s, si) => {
      metaOf[s.poi_id] = { name: s.name };
      const ll = [s.lat, s.lon];
      L.marker(ll, { icon: numIcon(si + 1, color) }).addTo(layer)
        .bindPopup(`<b>${esc(s.name)}</b><br>Day ${di + 1} · ${s.arrival_hhmm}–${s.departure_hhmm}<br>stay ${s.dwell}m`);
      pts.push(ll);
      bounds.push(ll);
    });
    pts.push(end);
    const geo = showRoutes && lastGeometry && lastGeometry[di];
    if (geo && geo.segments)                     // HYL-74 mixed: one polyline per leg, styled by mode
      geo.segments.forEach((seg) => L.polyline(seg.path, {
        color, weight: 4, opacity: 0.85,
        ...(seg.mode === "foot" ? { dashArray: "4,6" } : {}),   // dashed walk, solid transit
      }).addTo(layer));
    else if (geo && geo.length)
      L.polyline(geo, { color, weight: 4, opacity: 0.85 }).addTo(layer);                 // actual road route
    else
      L.polyline(pts, { color, weight: 3, opacity: 0.7, dashArray: "6,6" }).addTo(layer); // straight connector
  });

  p.dropped.forEach((d) => {
    metaOf[d.poi_id] = { name: d.name };
    const ll = [d.lat, d.lon];
    L.circleMarker(ll, { radius: 6, color: "#999", fillColor: "#ccc", fillOpacity: 0.85 })
      .addTo(layer).bindPopup(`${esc(d.name)} — dropped (didn't fit)`);
    bounds.push(ll);
  });

  if (bounds.length) map.fitBounds(bounds, { padding: [40, 40] });
  renderTimeline(p);
  const stops = p.days.reduce((a, d) => a + d.stops.length, 0);
  const buf = p.total_buffer_min > 0 ? ` (+${p.total_buffer_min}m buffer)` : "";   // HYL-92: cushion kept distinct
  const risk = p.retiming && p.retiming.violations > 0
    ? ` · ⚠ ${p.retiming.violations} transit timing risk${p.retiming.violations > 1 ? "s" : ""}` : "";
  const warn = p.warnings && p.warnings.length ? ` · ⚠ ${p.warnings.join(" · ")}` : "";
  setStatus(`${stops} stops · ${p.total_travel_min}m ${modeWords(p.profile).gerund}${buf}${risk}${warn} · ${p.dropped.length} dropped`);
  touched.clear();
  updatePending(warn);
  drawPool();
  // Every plan change flows through here, so this is the one place that keeps the Today
  // panel honest: a local Re-optimize renders an unsaved plan (no id) and the panel must
  // HIDE — its done/skip buttons address saved rows by day/seq and would otherwise write
  // to (and snap the view back to) stale server state.
  updateTodayMode();
  if (showRoutes && !lastGeometry) ensureGeometry();   // HYL-70: fetch real geometry, then re-render
}

// HYL-70: fetch decoded road geometry for the current plan and re-render with real routes.
// A pure derived view (no solve): runs only when the toggle is on, once per plan, no overlap.
async function ensureGeometry() {
  if (!showRoutes || !lastPlan || lastGeometry || geometryPending) return;
  const plan = lastPlan;
  const profile = plan.profile || val("profile");   // the profile the plan was SOLVED with, not the
                                                     // live dropdown (which may have changed since)
  const days = plan.days.map((day) => {
    const start = plan.base ? [plan.base.lat, plan.base.lon] : [day.start.lat, day.start.lon];
    const end = plan.base ? [plan.base.lat, plan.base.lon] : [day.end.lat, day.end.lon];
    return [start, ...day.stops.map((s) => [s.lat, s.lon]), end];
  });
  // HYL-74: ask for per-leg segments, each routed with its leg's real mode — for mixed
  // plans (per-leg foot/transit split) and for per-day-mode plans (uniform modes per
  // day). A day whose leg modes aren't fully known (older snapshot without mode_in /
  // return_mode) sends null and keeps the single-path shape server-side.
  let legModes;
  const perDay = plan.days.some((d) => d.mode);
  if (perDay || plan.profile === "mixed") {
    legModes = plan.days.map((d) => {
      const m = d.mode || plan.profile;
      if (m !== "mixed") return Array(d.stops.length + 1).fill(m);
      return (d.return_mode && d.stops.every((s) => s.mode_in))
        ? [...d.stops.map((s) => s.mode_in), d.return_mode] : null;
    });
    if (legModes.every((lm) => lm === null)) legModes = undefined;
  }
  geometryPending = true;
  try {
    const res = await fetch("/route-geometry", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        city: currentCity, profile,
        mode: plan.base ? "base" : "route", days,
        ...(legModes ? { leg_modes: legModes } : {}),
      }),
    });
    if (res.ok && lastPlan === plan) {           // still the current plan: apply + draw
      lastGeometry = (await res.json()).days || null;
      render(plan);                              // same ref -> no re-invalidation
    }
  } catch (e) {
    /* network error — keep straight lines */
  } finally {
    geometryPending = false;
  }
  // If a re-solve superseded this fetch while it was in flight, that plan's own ensureGeometry()
  // was blocked by the in-flight guard; now that the guard is clear, pick up the newer plan. Gated
  // on the plan having changed so a failure for the *current* plan doesn't spin in a retry loop.
  if (lastPlan !== plan && showRoutes && !lastGeometry) ensureGeometry();
}

function dayOptions(days, cur) {
  let o = "";
  for (let i = 0; i < days; i++) o += `<option value="${i}" ${i === cur ? "selected" : ""}>Day ${i + 1}</option>`;
  return o;
}

// HYL-92: a reserved-buffer suffix, shown only when contingency padding is in play, so the
// reported travel time always means real moving time and the cushion reads as its own line.
const bufTag = (m) => m > 0 ? ` <span class="buf">+${m}m buffer</span>` : "";

// Mode-aware wording so the timeline reflects the chosen travel mode instead of always saying
// "driving": `verb` for a leg ("walk A → B"), `gerund` for a duration ("Xm walking").
const MODE_WORDS = {
  foot: { verb: "walk", gerund: "walking" },
  car: { verb: "drive", gerund: "driving" },
  bicycle: { verb: "cycle", gerund: "cycling" },
  transit: { verb: "transit", gerund: "transit" },
  mixed: { verb: "go", gerund: "walk+transit" },   // HYL-74: per-leg labels carry the real mode
};
const modeWords = (profile) => MODE_WORDS[profile] || { verb: "travel", gerund: "travel" };

// HYL-73: the re-timed arrival chip — shown only when the honest transit time drifts
// from the planned one, with a warning when the drift breaks a window/pin/day end.
const VIOLATION_WORDS = {
  pin: "misses the pinned time",
  closes: "arrives after closing",
  day_end: "won't fit before the day ends",
};
function retimeTag(rs) {
  if (!rs) return "";
  const closes = rs.violation === "closes" && rs.closes_hhmm ? ` closes ${esc(rs.closes_hhmm)}` : "";
  const warn = rs.violation ? ` <span class="warn" title="${VIOLATION_WORDS[rs.violation] || "breaks the schedule"}">⚠${closes}</span>` : "";
  if (rs.delta_min >= 1) return ` <span class="retime" title="with real transit times">→ ${rs.arrival_retimed_hhmm}</span>${warn}`;
  return warn;
}

// ===== The time spine (HYL-338): each day's stops on a vertical time line ==================
const hhmmToMin = (t) => {
  const m = /^(\d+):(\d\d)$/.exec(t || "");
  return m ? +m[1] * 60 + +m[2] : null;
};
const fmtMins = (m) => m < 60 ? `${m}m` : `${Math.floor(m / 60)}h${m % 60 ? ` ${m % 60}m` : ""}`;

// Split the time around a day's stops into road time, reserved travel buffer and slack
// (whatever is left: waiting for a place to open, the per-stop cushion, spare time).
// `legs[i]` leads into stop i; `back` is the leg to the day's end anchor; `spare` is what
// remains after getting back. A saved trip's stops don't carry `buffer_in`, so there the
// travel buffer is part of the slack. An unknown time gives slack 0, never a guess.
function dayGaps(day) {
  const gap = (from, to, travel, buffer) => {
    const free = from === null || to === null ? 0 : to - from - travel - buffer;
    return { travel, buffer, slack: Math.max(0, free) };
  };
  // A mid-day replan re-solves from "now" but doesn't save that time, and it deletes skipped
  // stops. So once a dated day has begun, only the time between two stops that are both still
  // planned is known to be slack; the same goes for the time after any done stop.
  const begun = !!day.date && localDate(day.date) <= new Date();
  let at = begun ? null : hhmmToMin(day.day_start);
  let done = false;
  const legs = day.stops.map((s) => {
    const from = done || (begun && s.status === "done") ? null : at;
    at = s.departure;
    done = s.status === "done";
    return gap(from, s.arrival, s.travel_in || 0, s.buffer_in || 0);
  });
  const sum = (k) => legs.reduce((a, l) => a + l[k], 0);
  const known = day.stops.every((s) => s.buffer_in !== undefined);
  const ret = hhmmToMin(day.return_hhmm), end = hhmmToMin(day.day_end);
  return {
    legs,
    back: gap(done ? null : at, ret, Math.max(0, (day.travel_min || 0) - sum("travel")),
      known ? Math.max(0, (day.buffer_min || 0) - sum("buffer")) : 0),
    spare: ret === null || end === null ? 0 : Math.max(0, end - ret),
  };
}

// One row of the spine: time | node on the line | content. A gap row's height follows its
// minutes (within limits), so a day's rhythm shows at a glance.
const spineRow = (kind, time, node, body, mins) =>
  `<li class="sp-row sp-${kind}"${mins === undefined ? "" : ` style="min-height:${Math.min(96, Math.max(30, Math.round(mins * 0.8)))}px"`}>` +
  `<div class="sp-time">${time}</div><div class="sp-line">${node}</div><div class="sp-body">${body}</div></li>`;
function gapRows(g, verb) {
  return spineRow("travel", "", "", `${verb} ${fmtMins(g.travel)}${bufTag(g.buffer)}`, g.travel + g.buffer) +
    (g.slack > 0 ? spineRow("slack", "", "", `${fmtMins(g.slack)} slack`, g.slack) : "");
}

// ===== Opening hours on the stop card (HYL-347) ============================================
// `s.hours` comes from the server (hours.hours_card) and is what the checker read: open =
// [[from, to], …] in minutes, [] = closed, null = unknown. no_close = the last opening has no
// closing time. Times past midnight go over 1440.
const clock = (m) => m === 1440 ? "24:00" : `${pad2(Math.floor(m / 60) % 24)}:${pad2(m % 60)}`;

function openText(h, usual) {
  const last = h.open.length - 1;
  const parts = h.open.map(([from, to], i) =>
    h.no_close && i === last ? `opens ${clock(from)}, closing time not given`
      : to - from >= 1440 ? "open 24 hours" : `${clock(from)}–${clock(to)}`);
  const text = (usual ? "usually " : "") + parts.join(", ");
  return text[0].toUpperCase() + text.slice(1);
}

// The day's hours on a bar that runs from the start to the end of the traveler's day, so all
// cards of a day share one scale. `usual` = the trip has no dates.
function hoursRow(s, day, usual) {
  const h = s.hours;
  if (!h) return "";
  const row = (body) => `<div class="hours">${body}</div>`;
  if (!h.open) return row(`Hours unknown${h.note ? ` (${esc(h.note)})` : ""}, planned as always open`);
  const settled = s.status === "done" || s.status === "skipped";
  if (!h.open.length) return row(settled ? "Closed this day" : `<span class="warn">⚠ Closed this day</span>`);

  const text = openText(h, usual);
  const fits = h.open.some(([from, to]) => from <= s.arrival && s.departure <= to);
  const visits = day.stops.flatMap((x) => [x.arrival, x.departure]);
  const start = Math.min(...visits, hhmmToMin(day.day_start) ?? Infinity);
  const end = Math.max(...visits, hhmmToMin(day.day_end) ?? 0);
  const at = (m) => 100 * (Math.min(end, Math.max(start, m)) - start) / (end - start || 1);
  const seg = (cls, from, to) =>
    `<span class="${cls}" style="left:${at(from).toFixed(1)}%;width:${(at(to) - at(from)).toFixed(1)}%"></span>`;
  const spans = h.open.map(([from, to], i) =>
    seg(h.no_close && i === h.open.length - 1 ? "hb-open hb-fade" : "hb-open", from, to)).join("");
  return row(`<div class="hbar" role="img" aria-label="${text}. Visit ${clock(s.arrival)}–${clock(s.departure)}.">` +
    `${spans}${seg("hb-visit", s.arrival, s.departure)}</div>` +
    text + (fits || settled ? "" : ` <span class="warn">⚠ the visit is outside these hours</span>`));
}

function stopCard(s, si, di, days, hours) {
  const lk = locks[s.poi_id];
  const pinned = lk && lk.type === "pin";
  const lockedHere = lk && lk.type === "day" && lk.day === di;
  const movePending = lk && lk.type === "day" && lk.day !== di;
  const removePending = lk && lk.type === "exclude";
  const sel = lk && (lk.type === "day" || lk.type === "pin") ? lk.day : di;
  let badge = "";
  if (removePending) badge = `<span class="badge remove">will remove</span>`;
  else if (pinned) badge = `<span class="badge lock">📌 ${esc(lk.time)}</span>`;
  else if (movePending) badge = `<span class="badge move">→ Day ${lk.day + 1}</span>`;
  else if (lockedHere) badge = `<span class="badge lock">🔒 locked</span>`;
  // HYL-93: day-of progress from a loaded saved trip (fresh unsolved plans carry none)
  const st = s.status || "planned";
  if (st === "done") badge += `<span class="badge add">✓ done</span>`;
  else if (st === "skipped") badge += `<span class="badge remove">skipped</span>`;
  const cls = ["stop", st !== "planned" ? st : "", lockedHere || pinned ? "locked" : "",
    movePending || removePending ? "pending" : ""].filter(Boolean).join(" ");
  const data = `data-id="${esc(s.poi_id)}" data-day="${di}"`;
  const name = esc(s.name);
  return `<div class="${cls}">` +
    `<div class="stop-head"><b>${name}</b>${badge}<span class="stay">${fmtMins(s.dwell)} here</span></div>${hours}` +
    `<div class="stop-ctl">` +
    `<select data-act="move" ${data} title="move to another day" aria-label="Day for ${name}">${dayOptions(days, sel)}</select>` +
    `<button type="button" data-act="lock" ${data} title="lock to this day" aria-label="Lock ${name} to this day" aria-pressed="${!!lockedHere}">${lockedHere ? "🔒 Locked" : "🔓 Lock"}</button>` +
    `<button type="button" data-act="pin" ${data} title="pin arrival time" aria-label="Pin arrival time for ${name}" aria-pressed="${!!pinned}">${pinned ? "📌 Pinned" : "⏰ Pin"}</button>` +
    `<button type="button" data-act="remove" ${data} title="remove from trip" aria-label="${removePending ? "Keep" : "Remove"} ${name}">${removePending ? "↺ Keep" : "✕ Remove"}</button>` +
    `</div></div>`;
}

function renderDay(p, day, di) {
  const routed = !p.base;   // route mode: per-day start/end anchors
  const mode = day.mode || p.profile;
  const mw = modeWords(mode);   // HYL-74 tier 2: label by this day's own mode
  const rt = p.retiming && p.retiming.days && p.retiming.days[di];   // HYL-73: live solves only
  const from = routed ? esc(day.start.name || "start") : "base";
  const to = routed ? esc(day.end.name || "end") : "base";
  // Real calendar date next to the ordinal once the trip is dated — from the saved
  // payload (day.date) or, on an unsaved plan, the header's start-date input.
  const iso = day.date || addDaysISO(val("trip-date"), di);
  // The hours on the cards are for the trip's saved dates or, before it is saved, the dates it
  // was solved for. Once the date box says otherwise they are another day's hours.
  const hoursFrom = (p.id ? p.start_date : p.solved_start_date) || null;
  const hoursFor = day.date || addDaysISO(hoursFrom, di);
  const hours = (s) => hoursFor === iso ? hoursRow(s, day, !hoursFrom)
    : `<div class="hours">Re-optimize to see the hours for the new date</div>`;
  const sub = [
    iso ? fmtDate(iso) : "",
    routed ? `${from} → ${to}` : "",
    day.mode ? `by ${DAY_MODE_LABELS[day.mode] || esc(day.mode)}` : "",   // HYL-74 tier 2
  ].filter(Boolean).map((t) => ` · ${t}`).join("");
  let h = `<section class="day" style="--day:${COLORS[di % COLORS.length]}">` +
    `<h3><span class="dot"></span>Day ${di + 1}${sub ? `<span class="day-sub">${sub}</span>` : ""}</h3>`;
  if (!day.stops.length)
    return h + (routed
      ? `<div class="leg">${mw.verb} ${from} → ${to} — no stops · ${day.travel_min}m${bufTag(day.buffer_min)}</div></section>`
      : `<div class="muted">(free day)</div></section>`);

  const gaps = dayGaps(day);
  const verb = (legMode) => modeWords(legMode || mode).verb;   // HYL-74: a mixed leg's real mode
  h += `<ol class="spine">` + spineRow("anchor", day.day_start || "", "", `leave ${from}`);
  day.stops.forEach((s, si) => {
    const time = `<span class="t">${s.arrival_hhmm}</span>` +
      `<span class="until">– ${s.departure_hhmm}</span>${retimeTag(rt && rt.stops && rt.stops[si])}`;
    h += gapRows(gaps.legs[si], verb(s.mode_in)) +
      spineRow("stop", time, `<span class="sp-num">${si + 1}</span>`, stopCard(s, si, di, p.days.length, hours(s)));
  });
  // HYL-73: the honest return time (real transit at the planned hours), when it drifts.
  const drift = rt && rt.return_delta_min >= 1;
  const retChip = drift
    ? ` <span class="retime" title="with real transit times">→ ${rt.return_retimed_hhmm}</span>` : "";
  const retWarn = rt && rt.violation && !(rt.stops || []).some((r) => r.violation)
    ? ` <span class="warn" title="returns after the day ends">⚠</span>` : "";
  const spare = gaps.spare > 0 && !drift ? ` · ${fmtMins(gaps.spare)} spare before ${day.day_end}` : "";
  return h + gapRows(gaps.back, verb(day.return_mode)) +
    spineRow("anchor", `${day.return_hhmm || ""}${retChip}${retWarn}`, "",
      `${routed ? "arrive " + to : "back at base"}${spare}`) +
    `</ol><div class="leg">${day.stops.length} stop${day.stops.length > 1 ? "s" : ""}, ${day.travel_min}m ${mw.gerund}${bufTag(day.buffer_min)}</div></section>`;
}

function renderTimeline(p) {
  const inDays = new Set(p.days.flatMap((d) => d.stops.map((s) => s.poi_id)));
  let h = p.days.map((day, di) => renderDay(p, day, di)).join("");

  // Places outside the schedule: dropped by the solver, or removed by the user.
  const offRow = (id, mark, act, label, badge = "") =>
    `<div class="off-row"><span class="off-name">${mark}</span>${badge}` +
    `<button type="button" class="secondary" data-act="${act}" data-id="${esc(id)}">${label}</button></div>`;
  if (p.dropped.length) {
    h += `<section class="day"><h3>Dropped (didn't fit)</h3>`;
    [...p.dropped].sort((a, b) => b.importance - a.importance).forEach((d) => {
      const willAdd = locks[d.poi_id] && locks[d.poi_id].type === "include";
      h += offRow(d.poi_id, `✗ ${esc(d.name)}`, "include", willAdd ? "↺ undo" : "＋ must-visit",
        willAdd ? `<span class="badge add">will add</span>` : "");
    });
    h += `</section>`;
  }

  const removed = Object.values(locks).filter((l) => l.type === "exclude" && !inDays.has(l.poi_id));
  if (removed.length) {
    h += `<section class="day"><h3>Removed</h3>`;
    removed.forEach((l) => {
      const name = (metaOf[l.poi_id] && metaOf[l.poi_id].name) || l.poi_id;
      h += offRow(l.poi_id, `⃠ ${esc(name)}`, "restore", "restore");
    });
    h += `</section>`;
  }

  $("timeline").innerHTML = h;
}

// One listener for every itinerary control. Ids travel in data attributes, so an id is
// never parsed as code the way it would be inside an inline onclick.
const STOP_ACTIONS = {
  lock: (id, day) => toggleLock(id, day),
  pin: (id, day) => pinStop(id, day),
  remove: (id) => excludeStop(id),
  include: (id) => includeStop(id),
  restore: (id) => restore(id),
};
$("timeline").addEventListener("click", (ev) => {
  const el = ev.target.closest("button[data-act]");
  if (el) STOP_ACTIONS[el.dataset.act](el.dataset.id, +el.dataset.day);
});
$("timeline").addEventListener("change", (ev) => {
  if (ev.target.dataset.act === "move") moveStop(ev.target.dataset.id, +ev.target.value);
});

// ===== POI library: load + draw the "known places not in this plan" pool =====
async function loadPois() {
  try {
    const res = await fetch("/pois" + cityQ());
    if (!res.ok) return;
    allPois = (await res.json()).pois || [];
  } catch (e) { return; }
  drawPool();
}

// After a solve every library POI is either a numbered stop or a grey 'dropped'
// dot, so the pool shows exactly the POIs added since — instant feedback that a
// new place landed, pending the next Re-optimize.
function drawPool() {
  poolLayer.clearLayers();
  const inPlan = new Set();
  if (lastPlan) {
    lastPlan.days.forEach((d) => d.stops.forEach((s) => inPlan.add(s.poi_id)));
    lastPlan.dropped.forEach((d) => inPlan.add(d.poi_id));
  }
  poolItems().forEach(({ p, city }) => {
    // Route plans identify pooled POIs by a city-qualified id (store.pool_poi_id); base
    // plans use the bare library id. Match the plan's namespace so "already routed" POIs
    // aren't redrawn as pending. With a multi-city pool (HYL-79) each POI is namespaced by
    // its OWN city, not whichever city happens to be selected.
    const planId = routeMode ? `${city}:${p.id}` : p.id;
    metaOf[planId] = { name: p.name };
    if (inPlan.has(planId)) return;
    const tags = (p.tags || []).join(", ");
    const fromOther = city !== currentCity;
    const where = fromOther ? `in ${esc((cityMap[city] && cityMap[city].label) || city)}'s library`
                            : "in library";
    // The remove button deletes via the selected city's scope, so only offer it for the
    // current city's own POIs (other cities' POIs are managed when that city is selected).
    const rm = fromOther ? ""
      : `<br><button class="linkbtn" onclick="removePoi('${p.id}')">✕ remove from library</button>`;
    L.marker([p.lat, p.lon], { icon: poolIcon() }).addTo(poolLayer).bindPopup(
      `<b>${esc(p.name)}</b>${tags ? `<br><span class="muted">${esc(tags)}</span>` : ""}` +
      `<br><span class="muted">${p.hours_rule ? `Hours: ${esc(p.hours_rule)}` : "Hours unknown"}</span>` +
      `<br><span class="muted">${where} · Re-optimize to route</span>${rm}`
    );
  });
}

window.removePoi = async (id) => {
  if (!confirm("Remove this POI from your library?")) return;
  const res = await fetch(`/pois/${encodeURIComponent(id)}` + cityQ(), { method: "DELETE" });
  if (res.ok) { setStatus("Removed from library."); loadPois(); }
};

// ===== Add a POI — by searching, or by clicking the map (Google-Maps style) ===
let searchTimer = null;
$("q").addEventListener("input", () => {
  clearTimeout(searchTimer);
  const q = val("q").trim();
  if (q.length < 2) { $("results").innerHTML = ""; return; }
  searchTimer = setTimeout(() => runSearch(q), 400);  // debounce — Nominatim is rate-limited
});

async function runSearch(q) {
  let res;
  try { res = await fetch(`/geocode?q=${encodeURIComponent(q)}`); }
  catch (e) { return; }
  if (!res.ok) { $("results").innerHTML = `<div class="result muted">search failed</div>`; return; }
  const hits = (await res.json()).results || [];
  if (!hits.length) { $("results").innerHTML = `<div class="result muted">no matches</div>`; return; }
  $("results").innerHTML = hits.map((h) =>
    `<div class="result"><b>${esc(h.name)}</b><br><span class="muted">${esc(h.display_name)}</span></div>`
  ).join("");
  [...$("results").children].forEach((el, i) => {
    el.onclick = () => {
      $("results").innerHTML = "";
      $("q").value = hits[i].name;
      map.flyTo([hits[i].lat, hits[i].lon], 15);
      beginAdd(hits[i].lat, hits[i].lon, hits[i].name);
      setOsm(hits[i]);
    };
  });
}

map.on("click", async (e) => {
  const { lat, lng } = e.latlng;
  if (draft) { draft.marker.setLatLng([lat, lng]); return; }  // already adding → just nudge the pin
  beginAdd(lat, lng, "");
  const mine = draft;
  try {                                                       // best-effort name prefill
    const res = await fetch(`/reverse?lat=${lat}&lon=${lng}`);
    const r = res.ok ? await res.json() : {};
    if (r.name && draft === mine && !val("f-name")) {
      $("f-name").value = r.name;
      setOsm(r, true);
    }
  } catch (e) { /* reverse-geocode is optional; the user can just type a name */ }
});

function beginAdd(lat, lon, name) {
  draftLayer.clearLayers();
  const marker = L.marker([lat, lon], { icon: draftIcon(), draggable: true }).addTo(draftLayer);
  draft = { marker, osm: null };
  $("f-name").value = name || "";
  $("f-dwell").value = 60;
  $("f-open").value = ""; $("f-close").value = ""; $("f-rule").value = "";
  setOsm(null);
  $("f-tags").value = ""; $("f-notes").value = "";
  $("addform").hidden = false;
  $("f-name").focus();
}

// Take the hours and OSM id of the OpenStreetMap place being added, or null to forget them.
// `clicked` = it is only the nearest thing to a click on the map. That answer can come after
// the user typed hours, and typed ones stay.
function setOsm(hit, clicked = false) {
  const old = draft.osm;
  if (old && old.hours_rule && val("f-rule") === old.hours_rule) $("f-rule").value = "";
  const typed = ["f-rule", "f-open", "f-close"].some((id) => val(id).trim());
  const rule = hit && !typed ? hit.hours_rule || null : null;
  draft.osm = hit && { name: hit.name, osm_ref: hit.osm_ref || null, hours_rule: rule, clicked };
  if (rule) $("f-rule").value = rule;
  $("f-advanced").open = !!val("f-rule");
  $("f-osm").hidden = !hit || typed;
  $("f-osm").textContent = !hit ? "" : rule
    ? `Hours filled in from OpenStreetMap (${hit.name}). Type your own to replace them.`
    : "OpenStreetMap has no hours for this place. Without any, it is planned as always open.";
}

// The nearest thing to a click may be a café inside the place the user means. Another name
// means another place, so its hours don't count.
$("f-name").addEventListener("input", () => {
  if (draft && draft.osm && draft.osm.clicked && val("f-name").trim() !== draft.osm.name) setOsm(null);
});

// The add form's hours for POST /pois. Typed ones win over OpenStreetMap's.
function hoursPayload() {
  const open = val("f-open").trim(), close = val("f-close").trim(), rule = val("f-rule").trim();
  const osm = draft.osm || {};
  const untouched = !!rule && rule === osm.hours_rule;
  const cleared = !rule && !!osm.hours_rule;       // OSM's hours are wrong: a refresh must not bring them back
  return { open, close, hours_rule: rule || null, osm_ref: osm.osm_ref || null,
           hours_source: untouched ? "osm" : rule || cleared ? "manual" : null };
}

function endAdd() {
  draft = null;
  draftLayer.clearLayers();
  $("addform").hidden = true;
  $("results").innerHTML = "";
  $("q").value = "";
}

$("f-cancel").addEventListener("click", endAdd);

$("addform").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  if (!draft) return;
  const name = val("f-name").trim();
  if (!name) { $("f-name").focus(); return; }
  const { lat, lng } = draft.marker.getLatLng();
  const body = {
    name, lat, lon: lng,
    importance: +val("f-importance"),
    dwell_min: +val("f-dwell") || 60,
    ...hoursPayload(),
    tags: val("f-tags").split(",").map((t) => t.trim()).filter(Boolean),
    notes: val("f-notes").trim() || null,
  };
  const res = await fetch("/pois" + cityQ(), {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  if (!res.ok) { setStatus(`Couldn't add: ${await problem(res)}`, true); return; }
  endAdd();
  await loadPois();
  setStatus(`Added “${name}” — Re-optimize to include it`, true);
});

// ===== Opening hours from OpenStreetMap (HYL-344) ==============================
let hoursReport = null;    // the last refresh: what POST /hours/refresh returned

async function refreshHours() {
  setStatus("Reading opening hours from OpenStreetMap…");
  $("hours-refresh").disabled = true;
  try {
    const res = await fetch("/hours/refresh", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(currentTrip ? { trip_id: currentTrip.id } : { city: currentCity }),
    });
    if (!res.ok) { setStatus(`⚠ ${await problem(res)}`, true); return; }
    hoursReport = await res.json();
    renderHoursReport();
    await loadPois();
    const n = hoursReport.changed.length;
    setStatus(n ? `New hours for ${n} place${n > 1 ? "s" : ""} — Re-optimize to use them` : "No opening hours changed.", n > 0);
  } catch (e) { setStatus("Network error — is the server running?", true); }
  finally { $("hours-refresh").disabled = false; }
}

const hoursText = (rule) => rule ? esc(rule) : "unknown";

function renderHoursReport() {
  const r = hoursReport;
  if (!r) { $("hours-report").innerHTML = ""; return; }
  const part = (title, items) => items.length
    ? `<div class="hr-part"><b>${title}</b><ul>${items.map((i) => `<li>${i}</li>`).join("")}</ul></div>` : "";
  const osmName = (c) => c.osm_name && c.osm_name !== c.name ? ` <span class="muted">(${esc(c.osm_name)} on the map)</span>` : "";
  $("hours-report").innerHTML =
    part("Trips with a stop outside the new hours", r.trips.map((t) => `${esc(t.title)}: ${esc(t.problem)}`)) +
    part("Changed", r.changed.map((c) => `${esc(c.name)}${osmName(c)}: ${hoursText(c.was)} → ${hoursText(c.now)}`)) +
    part("OpenStreetMap differs from your hours", r.differs.map((c, i) =>
      `${esc(c.name)}${osmName(c)}: yours ${hoursText(c.was)}, theirs ${hoursText(c.now)}
       <button class="linkbtn" type="button" data-use="${i}">use theirs</button>`)) +
    part("No longer on OpenStreetMap, last hours kept", r.kept.map((c) => `${esc(c.name)}: ${hoursText(c.was)}`)) +
    part("Edited during the refresh, left alone", r.skipped.map(esc)) +
    part("Hours still unknown", r.no_hours.map(esc)) +
    part("Not found on OpenStreetMap", r.not_found.map(esc)) +
    `<div class="muted">${r.checked} checked${r.not_checked ? `, ${r.not_checked} left — refresh again` : ""}.
     <button class="linkbtn" type="button" data-close="1">close</button></div>`;
}

async function useOsmHours(i) {
  const report = hoursReport, c = report.differs[i];
  let res;
  try {
    res = await fetch("/hours/use-osm", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ city: c.city, poi_id: c.poi_id, was: c.was, hours_rule: c.now }),
    });
  } catch (e) { setStatus("Network error — is the server running?", true); return; }
  if (!res.ok) { setStatus(`⚠ ${await problem(res)}`, true); return; }
  const { trips } = await res.json();
  report.differs = report.differs.filter((d) => d !== c);
  report.changed.push(c);
  report.trips.push(...trips);     // only this place's problems: a trip's earlier ones still hold
  if (hoursReport === report) renderHoursReport();
  await loadPois();
  setStatus(`${c.name} now has OpenStreetMap's hours — Re-optimize to use them`, true);
}

$("hours-refresh").addEventListener("click", refreshHours);
$("hours-report").addEventListener("click", (ev) => {
  const { use, close } = ev.target.dataset;
  if (use !== undefined) useOsmHours(+use);
  if (close) { hoursReport = null; renderHoursReport(); }
});

// ===== AI suggestions (step 5): brief -> grounded candidates -> accept ========
async function runSuggest() {
  const prompt = val("brief").trim();
  if (!prompt) { $("brief").focus(); return; }
  const body = { prompt, area: val("brief-area").trim() || null, count: +val("brief-count") || 8 };
  setStatus("Asking the AI for ideas…");
  $("suggest").disabled = true;
  let res;
  try {
    res = await fetch("/suggest" + cityQ(), {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
    });
  } catch (e) { setStatus("Network error — is the server running?", true); $("suggest").disabled = false; return; }
  $("suggest").disabled = false;
  if (!res.ok) { setStatus(`⚠ ${res.status}: ${await res.text()}`, true); return; }  // e.g. 503 = no LLM key
  candidates = (await res.json()).candidates || [];
  candidates.forEach((c) => { c._accept = c.status === "resolved" && !c.duplicate; });
  renderCandidates();
  drawProposals();
  const located = candidates.filter((c) => c.status === "resolved").length;
  setStatus(`${candidates.length} ideas, ${located} located — pick the ones you want, then Re-optimize`, true);
}

function renderCandidates() {
  const box = $("candidates");
  if (!candidates.length) { box.innerHTML = ""; return; }
  let h = `<div class="cand-head"><span>Suggestions</span><button class="linkbtn" id="cand-clear">clear</button></div>`;
  candidates.forEach((c, i) => {
    const bad = c.status !== "resolved";
    h += `<div class="candidate ${c._accept ? "on" : ""} ${bad ? "bad" : ""}">
      <div class="c-top">
        <input type="checkbox" class="c-check" data-i="${i}" ${c._accept ? "checked" : ""} ${bad ? "disabled" : ""}>
        <b>${esc(c.name)}</b>${c.duplicate ? ' <span class="badge remove">in library</span>' : ""}
      </div>
      <div class="muted c-loc">${bad ? "⚠ couldn’t locate — edit the name and re-suggest" : esc(c.display_name)}</div>
      ${bad ? "" : `<div class="muted c-loc">${c.hours_rule ? `Hours: ${esc(c.hours_rule)}` : "Hours unknown"}</div>`}
      ${c.rationale ? `<div class="c-why">${esc(c.rationale)}</div>` : ""}
      <div class="row">
        <label class="mini">imp <input class="c-imp" data-i="${i}" type="number" step="0.05" min="0" max="1" value="${c.importance}"></label>
        <label class="mini">dwell <input class="c-dwell" data-i="${i}" type="number" min="0" value="${c.dwell_min}"></label>
        ${(c.tags || []).length ? `<span class="muted">${esc(c.tags.join(", "))}</span>` : ""}
      </div>
    </div>`;
  });
  h += `<button id="accept" type="button">Add selected to library</button>`;
  box.innerHTML = h;
  $("cand-clear").onclick = clearCandidates;
  $("accept").onclick = acceptCandidates;
  box.querySelectorAll(".c-check").forEach((el) => el.onchange = () => {
    candidates[+el.dataset.i]._accept = el.checked; renderCandidates(); drawProposals();
  });
  box.querySelectorAll(".c-imp").forEach((el) => el.onchange = () => candidates[+el.dataset.i].importance = +el.value);
  box.querySelectorAll(".c-dwell").forEach((el) => el.onchange = () => candidates[+el.dataset.i].dwell_min = +el.value);
}

function drawProposals() {
  proposalLayer.clearLayers();
  const bounds = [];
  candidates.forEach((c) => {
    if (c.status !== "resolved") return;
    const ll = [c.lat, c.lon];
    L.marker(ll, { icon: proposalIcon(c._accept) }).addTo(proposalLayer)
      .bindPopup(`<b>${esc(c.name)}</b>${c.rationale ? `<br><span class="muted">${esc(c.rationale)}</span>` : ""}`);
    bounds.push(ll);
  });
  if (bounds.length) map.fitBounds(bounds, { padding: [50, 50] });
}

async function acceptCandidates() {
  const picked = candidates.filter((c) => c._accept && c.status === "resolved");
  if (!picked.length) { setStatus("Tick at least one located suggestion first.", true); return; }
  const bodies = picked.map((c) => ({
    name: c.name, lat: c.lat, lon: c.lon,
    importance: +c.importance, dwell_min: +c.dwell_min || 60,
    osm_ref: c.osm_ref, hours_rule: c.hours_rule, hours_source: c.hours_rule ? "osm" : null,
    tags: c.tags || [], notes: c.rationale || null,   // keep the LLM's "why" as the POI note
  }));
  const res = await fetch("/pois/batch" + cityQ(), {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(bodies),
  });
  if (!res.ok) { setStatus(`Couldn't add: ${res.status}`, true); return; }
  clearCandidates();
  await loadPois();
  setStatus(`Added ${bodies.length} place${bodies.length > 1 ? "s" : ""} — Re-optimize to include`, true);
}

function clearCandidates() {
  candidates = [];
  proposalLayer.clearLayers();
  $("candidates").innerHTML = "";
}

$("go").addEventListener("click", () => freshPlan(val("trip-date")));
$("reopt").addEventListener("click", reoptimize);
$("reopt-bar").addEventListener("click", reoptimize);
$("suggest").addEventListener("click", runSuggest);

// Point the sidebar + map at a city: its base, map center, title, and whether the
// transit mode is offered (only where the city has a GTFS feed). Does NOT reload.
function applyCity(slug) {
  const c = cityMap[slug];
  if (!c) return;
  currentCity = slug;
  $("city").value = slug;                       // keep the picker in sync on programmatic selects
  if (c.base) {
    $("blat").value = c.base.lat;
    $("blon").value = c.base.lon;
    map.setView([c.base.lat, c.base.lon], 12);
  }
  document.title = `Trip Planner — ${c.label || slug}`;
  // Transit-backed modes (plain transit + HYL-74 walk+transit) need the city's GTFS feed.
  const gated = { transit: c.has_transit ? `transit (${c.transit_operator || "transit"})` : "transit (n/a here)",
                  mixed: c.has_transit ? "walk + transit" : "walk + transit (n/a here)" };
  Object.entries(gated).forEach(([value, label]) => {
    const opt = $("profile").querySelector(`option[value="${value}"]`);
    if (!opt) return;
    opt.disabled = !c.has_transit;
    opt.textContent = label;
    if (!c.has_transit && val("profile") === value) $("profile").value = "foot";
  });
  // HYL-74 tier 2: the per-day mode editor gates the same picks per city.
  if (!c.has_transit)
    dayModes = dayModes.map((m) => (m === "transit" || m === "mixed") ? "foot" : m);
  if (perModeOn()) renderDayModes();
  const rm = $("city-remove");
  if (rm) rm.hidden = !c.user_created;          // ✕ only for the user's own places
}

// Switching city is just an API re-scope: reset edits, re-point, reload POIs, replan.
function selectCity(slug) {
  if (!slug || slug === currentCity) return;
  applyCity(slug);
  if (routeMode) { $("routemode").checked = false; setRouteMode(false); }  // anchors are place-specific
  poolCities = new Set();                       // HYL-79: the route pool is place-specific too
  Object.keys(poolCache).forEach((k) => delete poolCache[k]);
  locks = {}; touched.clear(); lastPlan = null;
  currentTrip = null; renderTripHeader();
  layer.clearLayers(); poolLayer.clearLayers(); clearCandidates();
  loadPois();
  loadTrips();
  freshPlan();
}

// (Re)build the place picker from GET /cities — the user's own places grouped above the
// curated catalog. Refreshes cityMap. Returns the slugs in server (label) order.
async function loadCities(selectSlug) {
  const sel = $("city");
  let cities = [];
  try { cities = (await (await fetch("/cities")).json()).cities || []; }
  catch (e) { return []; }
  Object.keys(cityMap).forEach((k) => delete cityMap[k]);
  sel.innerHTML = "";
  const group = (label, list) => {
    if (!list.length) return;
    const g = document.createElement("optgroup"); g.label = label;
    list.forEach((c) => {
      cityMap[c.slug] = c;
      const o = document.createElement("option");
      o.value = c.slug; o.textContent = c.label || c.slug;
      g.appendChild(o);
    });
    sel.appendChild(g);
  };
  group("Your places", cities.filter((c) => c.user_created));
  group("Catalog cities", cities.filter((c) => !c.user_created));
  sel.onchange = () => selectCity(sel.value);
  if (selectSlug && cityMap[selectSlug]) sel.value = selectSlug;
  if (routeMode) renderPoolCities();   // HYL-79: refresh the pool checklist against the new city list
  return cities.map((c) => c.slug);
}

// ===== Destination search: set ANY place as the trip base ====================
// Geocode free text, then POST /cities to create (or reuse) a place — the server resolves
// its region from the coordinates. The new place is then scoped like any other city.
let destTimer = null;
$("dest").addEventListener("input", () => {
  clearTimeout(destTimer);
  const q = val("dest").trim();
  if (q.length < 2) { $("dest-results").innerHTML = ""; return; }
  destTimer = setTimeout(() => runDestSearch(q), 400);   // debounce — Nominatim is rate-limited
});

async function runDestSearch(q) {
  let res;
  try { res = await fetch(`/geocode?q=${encodeURIComponent(q)}`); }
  catch (e) { return; }
  if (!res.ok) { $("dest-results").innerHTML = `<div class="result muted">search failed</div>`; return; }
  const hits = (await res.json()).results || [];
  if (!hits.length) { $("dest-results").innerHTML = `<div class="result muted">no matches</div>`; return; }
  $("dest-results").innerHTML = hits.map((h) =>
    `<div class="result"><b>${esc(h.name)}</b><br><span class="muted">${esc(h.display_name)}</span></div>`
  ).join("");
  [...$("dest-results").children].forEach((el, i) => { el.onclick = () => createPlace(hits[i]); });
}

async function createPlace(hit) {
  $("dest-results").innerHTML = ""; $("dest").value = "";
  setStatus(`Setting base to “${hit.name}”…`);
  let res;
  try {
    res = await fetch("/cities", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ name: hit.name, lat: hit.lat, lon: hit.lon }),
    });
  } catch (e) { setStatus("Network error — is the server running?", true); return; }
  if (!res.ok) { setStatus(`⚠ ${await res.text()}`, true); return; }   // e.g. 422 outside coverage
  const city = await res.json();
  const prev = currentCity;
  await loadCities(city.slug);          // refresh the picker + cache, select the new/reused place
  if (city.slug !== prev) { currentCity = null; selectCity(city.slug); }  // re-scope to it
  else { applyCity(city.slug); setStatus(`Already here: ${city.label || city.slug}.`); }
}

async function removePlace() {
  const slug = currentCity, c = cityMap[slug];
  if (!c || !c.user_created) return;
  if (!confirm(`Remove “${c.label || slug}”? Its saved POIs and trips will be deleted.`)) return;
  let res;
  try { res = await fetch(`/cities/${encodeURIComponent(slug)}`, { method: "DELETE" }); }
  catch (e) { setStatus("Network error while removing.", true); return; }
  if (!res.ok) { setStatus(`Couldn't remove: ${await res.text()}`, true); return; }
  const slugs = await loadCities();
  currentCity = null;
  if (slugs[0]) selectCity(slugs[0]);
  setStatus("Place removed.");
}
$("city-remove").addEventListener("click", removePlace);

// ===== Route mode (HYL-68): per-day start/end anchors via a waypoint chain ====
function setRouteMode(on) {
  routeMode = on;
  $("route-panel").hidden = !on;
  document.querySelectorAll(".base-field").forEach((el) => { el.style.display = on ? "none" : ""; });
  if (on && !waypoints.length) {  // seed the first anchor from the current base/place
    const c = cityMap[currentCity];
    const name = (c && c.base && c.base.name) || (c && c.label) || "Start";
    waypoints = [{ name, lat: +val("blat"), lon: +val("blon") }];
  }
  if (on && currentCity) poolCities.add(currentCity);   // HYL-79: the current city always feeds the pool
  renderPoolCities();
  renderWaypoints();
  drawPool();   // reflect the (possibly multi-city) pool on the map right away
}

function renderWaypoints() {
  const ol = $("waypoints");
  if (!ol) return;
  ol.innerHTML = waypoints.map((w, i) => `
    <li class="wp">
      <span class="wp-name">${esc(w.name)}</span>
      <span class="wp-ctl">
        <button title="move up" onclick="wpMove(${i}, -1)" ${i === 0 ? "disabled" : ""}>↑</button>
        <button title="move down" onclick="wpMove(${i}, 1)" ${i === waypoints.length - 1 ? "disabled" : ""}>↓</button>
        <button title="remove" onclick="wpRemove(${i})">✕</button>
      </span>
    </li>`).join("");
  $("days").value = Math.max(1, waypoints.length - 1);   // keep the derived day count in sync
  refreshDayWindows();                                   // HYL-69: re-seed per-day rows to match
  refreshDayModes();                                     // HYL-74: same for per-day modes
}
window.wpMove = (i, d) => {
  const j = i + d;
  if (j < 0 || j >= waypoints.length) return;
  [waypoints[i], waypoints[j]] = [waypoints[j], waypoints[i]];
  renderWaypoints();
};
window.wpRemove = (i) => { waypoints.splice(i, 1); renderWaypoints(); };

let wpTimer = null;
$("wp").addEventListener("input", () => {
  clearTimeout(wpTimer);
  const q = val("wp").trim();
  if (q.length < 2) { $("wp-results").innerHTML = ""; return; }
  wpTimer = setTimeout(() => runWpSearch(q), 400);   // debounce — Nominatim is rate-limited
});
async function runWpSearch(q) {
  let res;
  try { res = await fetch(`/geocode?q=${encodeURIComponent(q)}`); }
  catch (e) { return; }
  if (!res.ok) { $("wp-results").innerHTML = `<div class="result muted">search failed</div>`; return; }
  const hits = (await res.json()).results || [];
  if (!hits.length) { $("wp-results").innerHTML = `<div class="result muted">no matches</div>`; return; }
  $("wp-results").innerHTML = hits.map((h) =>
    `<div class="result"><b>${esc(h.name)}</b><br><span class="muted">${esc(h.display_name)}</span></div>`
  ).join("");
  [...$("wp-results").children].forEach((el, i) => {
    el.onclick = () => {
      waypoints.push({ name: hits[i].name, lat: hits[i].lat, lon: hits[i].lon });
      $("wp").value = ""; $("wp-results").innerHTML = "";
      renderWaypoints();
      map.flyTo([hits[i].lat, hits[i].lon], 11);
    };
  });
}
$("routemode").addEventListener("change", () => setRouteMode($("routemode").checked));

// HYL-70: toggle actual-route geometry. Re-renders the current plan (no solve); render()
// lazily fetches geometry when it's on and not yet cached.
$("show-routes").addEventListener("change", () => {
  showRoutes = $("show-routes").checked;
  if (lastPlan) render(lastPlan);
});

// ===== Trips: save / browse / load / lifecycle =============================
function renderTripHeader() {
  const t = currentTrip;
  $("trip-title").value = t ? t.title : "";
  $("trip-status").value = t ? t.status : "draft";
  $("trip-date").value = (t && t.start_date) ? t.start_date : "";
  $("trip-tag").textContent = t ? `Saved trip · #${t.id}` : "Unsaved draft";
  $("trip-saveas").hidden = !t;
  const ics = $("trip-ics");   // HYL-98: calendar export needs a saved, dated trip
  const dated = !!(t && t.start_date);
  ics.hidden = !dated;
  if (dated) ics.href = `/trips/${t.id}/ics`;
}

async function loadTrips() {
  let trips = [];
  try { trips = (await (await fetch("/trips" + cityQ())).json()).trips || []; }
  catch (e) { return; }
  const box = $("trips");
  if (!trips.length) { box.className = "trips muted"; box.textContent = "No trips yet."; return; }
  box.className = "trips";
  box.innerHTML = trips.map((t) => `
    <div class="trip-row ${currentTrip && currentTrip.id === t.id ? "active" : ""}">
      <div class="trip-row-main"><b>${esc(t.title)}</b>${todayDayIndex(t) !== null ? '<span class="chip today">today</span>' : ""}<span class="chip ${esc(t.status)}">${esc(t.status)}</span></div>
      <div class="trip-row-sub muted">${t.start_date ? esc(t.start_date) + " · " : ""}${t.mode === "route" ? "🚗 " : ""}${t.num_days}d · ${esc(t.profile)} · ${t.stops} stops</div>
      <div class="row">
        <button onclick="loadTrip(${t.id})">Load</button>
        <button class="danger" onclick="deleteTrip(${t.id})">Delete</button>
      </div>
    </div>`).join("");
}

function tripBody(title) {
  const body = {
    city: currentCity, title,
    status: $("trip-status").value || "draft",
    notes: (currentTrip && currentTrip.notes) || null,   // preserve notes across an in-place Save
    start_date: $("trip-date").value || null,
    start: val("start"), end: val("end"),
    balance: +val("balance"), profile: val("profile"),
    locks: Object.values(locks), result: lastPlan,   // persist exactly what's shown
  };
  if (routeMode) {
    body.mode = "route";
    body.day_anchors = waypointAnchors();
    body.poi_refs = tripPoiRefs();
  } else {
    body.mode = "base";
    body.days = +val("days");
    body.base_lat = +val("blat"); body.base_lon = +val("blon");
  }
  const dw = dayWindowsPayload();
  if (dw) body.day_windows = dw;   // HYL-69: persist per-day hours when customizing
  const dm = dayModesPayload();
  if (dm) body.day_modes = dm;     // HYL-74: persist per-day travel modes
  Object.assign(body, buffersPayload());   // HYL-72: persist contingency buffers
  return body;
}

async function saveCurrent(forceNew) {
  if (!lastPlan) { setStatus("Plan something first, then Save.", true); return; }
  if (dayWindowsPayload() === false) { setStatus("Each day's hours must be HH:MM.", true); return; }
  const title = $("trip-title").value.trim() || "Untitled trip";
  const id = (!forceNew && currentTrip) ? currentTrip.id : null;
  setBusy(true); setStatus(id ? "Saving…" : "Saving trip…");
  try {
    const res = await fetch(id ? `/trips/${id}` : "/trips", {
      method: id ? "PUT" : "POST",
      headers: { "Content-Type": "application/json" }, body: JSON.stringify(tripBody(title)),
    });
    if (!res.ok) {   // a 422 says which stop doesn't hold up, and what to do
      let msg = await res.text();
      try { const { detail } = JSON.parse(msg); if (typeof detail === "string") msg = detail; } catch (e) { /* raw text */ }
      setStatus(`⚠ ${msg}`, true);
      return;
    }
    const t = await res.json();
    currentTrip = { id: t.id, title: t.title, status: t.status, start_date: t.start_date, notes: t.notes };
    renderTripHeader();
    render(t);            // re-render from the saved payload: the on-screen plan is the
                          // saved state again, so the Today panel can (re)surface
    await loadTrips();
    const warn = (t.warnings || []).join(" · ");     // such as a pin the plan doesn't follow yet
    setStatus(`Saved “${t.title}”.${warn ? ` ⚠ ${warn}` : ""}`, !!warn);
  } catch (e) { setStatus("Network error while saving.", true); }
  finally { setBusy(false); }
}

window.loadTrip = async (id) => {
  setBusy(true); setStatus("Loading trip…");
  let t;
  try {
    const res = await fetch(`/trips/${id}`);
    if (!res.ok) { setStatus(`Load failed: ${res.status}`, true); setBusy(false); return; }
    t = await res.json();
  } catch (e) { setStatus("Network error while loading.", true); setBusy(false); return; }
  setBusy(false);
  const wins = (t.days || []).map((d) => ({ start: d.day_start, end: d.day_end }));
  const w0 = wins[0] || { start: "09:00", end: "19:00" };
  $("start").value = w0.start; $("end").value = w0.end;
  $("profile").value = t.profile; $("balance").value = t.balance;
  if (t.mode === "route") {     // rebuild the route UI + waypoint chain from the saved anchors
    routeMode = true; $("routemode").checked = true; $("route-panel").hidden = false;
    document.querySelectorAll(".base-field").forEach((el) => { el.style.display = "none"; });
    waypoints = [];
    if (t.days.length && t.days[0].start) {
      waypoints.push({ name: t.days[0].start.name, lat: t.days[0].start.lat, lon: t.days[0].start.lon });
      t.days.forEach((d) => { if (d.end) waypoints.push({ name: d.end.name, lat: d.end.lat, lon: d.end.lon }); });
    }
    // HYL-79: restore the multi-city pool. A route trip's stops/dropped carry city-qualified
    // ids (`city:id`), so their distinct prefixes are exactly the cities that fed the pool.
    poolCities = new Set([currentCity]);
    const cityOf = (pid) =>
      (typeof pid === "string" && pid.includes(":")) ? pid.slice(0, pid.indexOf(":")) : null;
    t.days.forEach((d) => d.stops.forEach((s) => { const c = cityOf(s.poi_id); if (c) poolCities.add(c); }));
    (t.dropped || []).forEach((dp) => { const c = cityOf(dp.poi_id); if (c) poolCities.add(c); });
    await Promise.all([...poolCities].map(loadPoolCity));
    renderPoolCities();
    renderWaypoints();
  } else {
    routeMode = false; $("routemode").checked = false; $("route-panel").hidden = true;
    document.querySelectorAll(".base-field").forEach((el) => { el.style.display = ""; });
    poolCities = new Set();   // HYL-79: base trips have no cross-city pool
    $("days").value = t.num_days;
    $("blat").value = t.base.lat; $("blon").value = t.base.lon;
  }
  // HYL-69: restore per-day hours; reveal the editor only when days actually differ.
  dayWindows = wins.map((w) => ({ start: w.start, end: w.end }));
  const customized = wins.length > 0 && !wins.every((w) => w.start === w0.start && w.end === w0.end);
  $("perday").checked = customized;
  $("perday-panel").hidden = !customized;
  if (customized) renderDayWindows();
  // HYL-74: restore per-day modes; reveal only when any day differs from the trip profile.
  const modes = (t.days || []).map((d) => d.mode);
  const modesOn = modes.length > 0 && modes.every(Boolean) && modes.some((m) => m !== t.profile);
  dayModes = modesOn ? [...modes] : [];
  $("permode").checked = modesOn;
  $("permode-panel").hidden = !modesOn;
  if (modesOn) renderDayModes();
  // HYL-72: restore contingency buffers; reveal the editor only when any are set.
  $("buf-travel-pct").value = t.travel_buffer_pct || 0;
  $("buf-travel-min").value = t.travel_buffer_min || 0;
  $("buf-stop-min").value = t.stop_buffer_min || 0;
  const hasBuffers = (t.travel_buffer_pct || t.travel_buffer_min || t.stop_buffer_min) > 0;
  $("buffers-on").checked = hasBuffers;
  $("buffers-panel").hidden = !hasBuffers;
  locks = {}; (t.locks || []).forEach((l) => { locks[l.poi_id] = l; });
  touched.clear();
  currentTrip = { id: t.id, title: t.title, status: t.status, start_date: t.start_date, notes: t.notes };
  renderTripHeader();
  render(t);            // the GET /trips/{id} payload matches render()'s plan shape —
                        // and render() surfaces the Today panel when the trip is underway
  loadTrips();          // refresh the active highlight
};

window.deleteTrip = async (id) => {
  if (!confirm("Delete this saved trip?")) return;
  const res = await fetch(`/trips/${id}`, { method: "DELETE" });
  if (res.ok) {
    if (currentTrip && currentTrip.id === id) { currentTrip = null; renderTripHeader(); updatePending(); }
    loadTrips(); setStatus("Trip deleted.");
  }
};

// ===== Trip companion (HYL-93/94/95): follow the plan while ON the trip ========
// All clock/date reads are DEVICE-LOCAL by construction — the same naive local-time
// convention every stored HH:MM uses. The panel only appears for a loaded saved trip
// whose dates include today; it drives the saved rows (done/skip) and the mid-day
// replan endpoint, so it hides whenever the view isn't the saved state (e.g. after
// a local Re-optimize, until the trip is saved again).
const pad2 = (n) => String(n).padStart(2, "0");
const nowHHMM = () => { const d = new Date(); return `${pad2(d.getHours())}:${pad2(d.getMinutes())}`; };
// Parse "YYYY-MM-DD" at LOCAL midnight — new Date("YYYY-MM-DD") is UTC and lands on
// the previous day everywhere west of Greenwich.
function localDate(iso) {
  if (!iso) return null;
  const [y, m, d] = String(iso).split("-").map(Number);
  return (y && m && d) ? new Date(y, m - 1, d) : null;
}
function addDaysISO(iso, i) {
  const d = localDate(iso);
  if (!d) return null;
  d.setDate(d.getDate() + i);
  return `${d.getFullYear()}-${pad2(d.getMonth() + 1)}-${pad2(d.getDate())}`;
}
const WD = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const MO = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
const fmtDate = (iso) => { const d = localDate(iso); return d ? `${WD[d.getDay()]} ${MO[d.getMonth()]} ${d.getDate()}` : ""; };

// Which 0-based day of a dated trip is "today" — null when undated, completed, or out of range.
function todayDayIndex(t) {
  if (!t || !t.start_date || t.status === "completed") return null;
  const start = localDate(t.start_date);
  if (!start) return null;
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const i = Math.round((today - start) / 86400000);
  return (i >= 0 && i < (t.num_days || 0)) ? i : null;
}

// The Today panel's subject: the loaded trip's active day, but only while the plan on
// screen IS the saved trip (day/seq must address the saved rows).
function todayInfo() {
  if (!currentTrip || !lastPlan || lastPlan.id !== currentTrip.id) return null;
  const di = todayDayIndex({ ...currentTrip, num_days: lastPlan.days.length });
  return di === null ? null : { di, day: lastPlan.days[di] };
}

let todayTimer = null;   // one minute-tick keeps the now-line honest while the panel is up
function updateTodayMode() {
  const sec = $("sec-today");
  if (!sec) return;
  const info = todayInfo();
  if (!info) {
    sec.hidden = true; $("today").innerHTML = "";
    if (todayTimer) { clearInterval(todayTimer); todayTimer = null; }
    return;
  }
  sec.hidden = false;
  renderToday(info);
  if (!todayTimer) todayTimer = setInterval(() => {
    const i = todayInfo();
    if (i && !$("sec-today").hidden) renderToday(i);
  }, 60000);
}

// Hand a stop to a real navigator — universal Google Maps URL, no API key needed.
const GMAPS_MODE = { foot: "walking", car: "driving", bicycle: "bicycling", transit: "transit" };
const gmapsUrl = (lat, lon, profile) =>
  `https://www.google.com/maps/dir/?api=1&destination=${lat},${lon}` +
  `&travelmode=${GMAPS_MODE[profile] || "driving"}`;

function renderToday({ di, day }) {
  const now = nowHHMM();
  const date = day.date ? ` · ${fmtDate(day.date)}` : "";
  let h = `<div class="today-head muted">Day ${di + 1}${date} · now ${now}</div>`;
  let nowline = false;
  day.stops.forEach((s, si) => {
    const st = s.status || "planned";
    if (!nowline && st === "planned" && s.arrival_hhmm >= now) {
      h += `<div class="nowline">now · ${now}</div>`; nowline = true;
    }
    h += `<div class="today-stop ${st}">` +
      `<span class="t">${s.arrival_hhmm}</span><b>${esc(s.name)}</b>` +
      (st === "skipped" ? ` <span class="badge remove">skipped</span>` : "") +
      `<div class="row">` +
      `<button onclick="setStopStatus(${di}, ${si}, '${st === "done" ? "planned" : "done"}')">` +
      `${st === "done" ? "↺ undo" : "✓ done"}</button>` +
      `<button onclick="setStopStatus(${di}, ${si}, '${st === "skipped" ? "planned" : "skipped"}')">` +
      `${st === "skipped" ? "↺ keep" : "skip"}</button>` +
      `<a class="nav" target="_blank" rel="noopener" href="${gmapsUrl(s.lat, s.lon, lastPlan.profile)}">🧭 Navigate</a>` +
      `<span class="muted">${s.dwell}m</span>` +
      `</div></div>`;
  });
  if (!day.stops.length) h += `<div class="muted">(no stops today)</div>`;
  h += `<div class="btns today-btns">` +
    `<button type="button" class="secondary" onclick="locateMe()">📍 Locate me</button>` +
    `<button type="button" onclick="replanFromHere()">🚨 Replan from here</button></div>` +
    `<p class="hint muted">Running late or lingering? Mark stops ✓ done / skip as you go, then
     replan the rest of today from where you are. Other days stay untouched.</p>`;
  $("today").innerHTML = h;
}

// Mark a saved stop done / skipped / planned; the server answers with the whole trip.
window.setStopStatus = async (di, seq, status) => {
  if (!currentTrip) return;
  let res;
  try {
    res = await fetch(`/trips/${currentTrip.id}/stops/${di}/${seq}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ status }),
    });
  } catch (e) { setStatus("Network error while updating the stop.", true); return; }
  if (!res.ok) { setStatus(`Couldn't update stop: ${res.status}`, true); return; }
  const t = await res.json();
  const pending = new Set(touched);          // keep staged edits' badge across the re-render
  render(t);                                 // render() refreshes the Today panel itself
  pending.forEach((x) => touched.add(x));
  updatePending();
};

let meLayer = null;   // the "you are here" dot
function locateMe() { map.locate({ setView: true, maxZoom: 16 }); }
window.locateMe = locateMe;
map.on("locationfound", (e) => {
  if (!meLayer) meLayer = L.layerGroup().addTo(map);
  meLayer.clearLayers();
  L.circleMarker(e.latlng, { radius: 8, color: "#fff", weight: 2, fillColor: "#1a73e8",
    fillOpacity: 1 }).addTo(meLayer).bindPopup("You are here");
});
map.on("locationerror", () =>
  setStatus("Couldn't get your location — allow location access (needs HTTPS or localhost).", true));

// HYL-94: mark-as-you-go, then re-solve the REST of today from the device's position.
// No position (denied/unavailable) still works: the server falls back to the last done
// stop, then the day's start anchor.
window.replanFromHere = async () => {
  const info = todayInfo();
  if (!info) return;
  setStatus("Getting your location…");
  // Race a hard timer: an unanswered permission prompt fires NEITHER callback (the
  // geolocation `timeout` only starts once permission is granted), and the replan
  // must degrade to the no-coords fallback rather than hang.
  const pos = await Promise.race([
    new Promise((resolve) => {
      if (!navigator.geolocation) return resolve(null);
      navigator.geolocation.getCurrentPosition(
        (p) => resolve({ lat: p.coords.latitude, lon: p.coords.longitude }),
        () => resolve(null), { timeout: 8000, maximumAge: 60000 });
    }),
    new Promise((resolve) => setTimeout(() => resolve(null), 10000)),
  ]);
  setStatus(pos ? "Replanning the rest of today from your location…"
                : "No location — replanning from your last done stop…", true);
  setBusy(true);
  try {
    let res;
    try {
      res = await fetch(`/trips/${currentTrip.id}/replan-day`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ day_index: info.di, now: nowHHMM(), ...(pos || {}) }),
      });
    } catch (e) { setStatus("Network error while replanning.", true); return; }
    if (!res.ok) {   // 422 details are written to be user-actionable (e.g. a passed pin)
      let msg = await res.text();
      try { msg = JSON.parse(msg).detail || msg; } catch (e) { /* raw text */ }
      setStatus(`⚠ ${msg}`, true);
      return;
    }
    const t = await res.json();
    locks = {}; (t.locks || []).forEach((l) => { locks[l.poi_id] = l; });   // skips became excludes
    touched.clear();
    render(t);                               // render() refreshes the Today panel itself
    const dropped = (t.dropped || []).length;
    setStatus(`Rest of day ${info.di + 1} replanned` +
      (dropped ? ` — ${dropped} didn't fit (see Dropped)` : "") + ".");
  } finally { setBusy(false); }
};

// PATCH a metadata field on the loaded saved trip (status / start_date / title).
// For an unsaved draft the header inputs just seed the next Save.
async function patchTrip(fields) {
  if (!currentTrip) return;
  const id = currentTrip.id;
  try {
    const res = await fetch(`/trips/${id}`, {
      method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify(fields),
    });
    if (!res.ok) return;
    const t = await res.json();
    // Plan (fresh) or another trip may have replaced this one meanwhile. Bringing it back
    // would make the next Save overwrite it with the plan now on screen.
    if (!currentTrip || currentTrip.id !== id) { loadTrips(); return; }
    currentTrip = { id: t.id, title: t.title, status: t.status, start_date: t.start_date, notes: t.notes };
    renderTripHeader();     // keep the .ics link in step with the date
    loadTrips();
    updateTodayMode();      // a date/status change can start or end "today"
    updatePending();        // the header now shows the stored date
  } catch (e) { /* non-fatal */ }
}

$("trip-save").addEventListener("click", () => saveCurrent(false));
$("trip-saveas").addEventListener("click", () => saveCurrent(true));
$("trip-new").addEventListener("click", () => freshPlan());     // fresh plan == new draft
$("trip-status").addEventListener("change", () => patchTrip({ status: $("trip-status").value }));
$("trip-date").addEventListener("change", () => {
  if (lastPlan) renderTimeline(lastPlan);   // the day headers and hours follow the date
  updatePending();          // the plan on screen is for the old dates
  patchTrip({ start_date: $("trip-date").value || null });
});
$("trip-title").addEventListener("change", () => { if (currentTrip) patchTrip({ title: $("trip-title").value.trim() || currentTrip.title }); });

// Bootstrap: load the places into the picker, default to the served city, THEN plan.
async function init() {
  let defaultCity = null;
  try { defaultCity = (await (await fetch("/config")).json()).default_city || null; } catch (e) {}
  const slugs = await loadCities();
  const start = (defaultCity && cityMap[defaultCity]) ? defaultCity : slugs[0];
  if (start) applyCity(start);
  else currentCity = defaultCity;        // no /cities → single-city fallback
  renderTripHeader();
  loadPois();
  loadTrips();
  freshPlan();
}
init();
