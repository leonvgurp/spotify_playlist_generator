"use strict";
const NS = "http://www.w3.org/2000/svg";
const csrf = document.querySelector('meta[name="csrf"]').content;
const $ = (s) => document.querySelector(s);
let state = null;
let mode = "units";
let forecastData = [];
let plannedFit = null;

const el = (tag, attrs = {}, text = "") => {
  const n = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  if (text) n.textContent = text;
  return n;
};
const num = (v) => (Math.round(v * 10) / 10).toLocaleString();
const local = (ts) => (ts ? new Date(ts * 1000).toLocaleString() : "never");
const utc = (ts) => (ts ? new Date(ts * 1000).toISOString().replace("T", " ").slice(0, 16) + " UTC" : "");
const hhmm = (ts) => new Date(ts * 1000).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" });

async function api(path, body) {
  const opts = body === undefined ? {} : { method: "POST", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: JSON.stringify(body) };
  const r = await fetch(path, opts);
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
  return data;
}

function setTextRow(tbody, rows) {
  tbody.replaceChildren();
  for (const cells of rows) {
    const tr = document.createElement("tr");
    for (const c of cells) {
      const td = document.createElement("td");
      if (c && typeof c === "object") {
        td.textContent = c.text;
        td.title = c.title || "";
      } else td.textContent = c === null || c === undefined ? "" : String(c);
      tr.append(td);
    }
    tbody.append(tr);
  }
}

// ---- charts ----------------------------------------------------------------------------
function frame(svg, w, h, pad) {
  svg.querySelectorAll(":scope > :not(title)").forEach((n) => n.remove());
  const defs = el("defs");
  const pattern = el("pattern", { id: "hatch", width: 6, height: 6, patternUnits: "userSpaceOnUse", patternTransform: "rotate(45)" });
  pattern.append(el("rect", { width: 6, height: 6, fill: "none" }), el("line", { x1: 0, y1: 0, x2: 0, y2: 6, stroke: "#a73426", "stroke-width": 2 }));
  defs.append(pattern);
  svg.append(defs);
  return { w, h, pad };
}

function scales(f, t0, t1, ymax) {
  const x = (t) => f.pad.l + ((t - t0) / (t1 - t0)) * (f.w - f.pad.l - f.pad.r);
  const y = (v) => f.h - f.pad.b - (v / ymax) * (f.h - f.pad.t - f.pad.b);
  return { x, y };
}

function axes(svg, f, s, t0, t1, ymax, ticksT) {
  svg.append(el("line", { class: "axis", x1: f.pad.l, y1: f.h - f.pad.b, x2: f.w - f.pad.r, y2: f.h - f.pad.b }));
  svg.append(el("line", { class: "axis", x1: f.pad.l, y1: f.pad.t, x2: f.pad.l, y2: f.h - f.pad.b }));
  for (let i = 0; i <= 4; i++) {
    const v = (ymax * i) / 4;
    svg.append(el("text", { x: f.pad.l - 6, y: s.y(v) + 4, "text-anchor": "end" }, num(v)));
    svg.append(el("line", { class: "axis", x1: f.pad.l, y1: s.y(v), x2: f.w - f.pad.r, y2: s.y(v) }));
  }
  for (let i = 0; i <= ticksT; i++) {
    const t = t0 + ((t1 - t0) * i) / ticksT;
    svg.append(el("text", { x: s.x(t), y: f.h - f.pad.b + 14, "text-anchor": "middle" }, hhmm(t)));
  }
}

function drawHistory() {
  const svg = $("#history");
  const f = frame(svg, 900, 320, { l: 54, r: 150, t: 14, b: 28 });
  const calls = mode === "calls";
  const data = calls ? state.history_calls : state.history;
  const t1 = state.now;
  const t0 = t1 - 48 * 3600;
  const c = state.ceiling;
  const marks = calls ? [] : [state.high_water.value, state.working_limit, c ? c.upper : 0];
  const ymax = Math.max(1, ...data.map((d) => d[1]), ...marks) * 1.1;
  const s = scales(f, t0, t1, ymax);
  svg.append(el("rect", { class: "winbox", x: s.x(Math.max(t0, t1 - state.window_hours * 3600)), y: f.pad.t, width: s.x(t1) - s.x(Math.max(t0, t1 - state.window_hours * 3600)), height: f.h - f.pad.t - f.pad.b }));
  axes(svg, f, s, t0, t1, ymax, 6);
  const pts = data.map((d) => `${s.x(d[0]).toFixed(1)},${s.y(d[1]).toFixed(1)}`);
  svg.append(el("polygon", { class: "area", points: `${s.x(t0)},${s.y(0)} ${pts.join(" ")} ${s.x(t1)},${s.y(0)}` }));
  svg.append(el("polyline", { class: "line", points: pts.join(" ") }));
  svg.append(el("line", { class: "now", x1: s.x(t1), y1: f.pad.t, x2: s.x(t1), y2: f.h - f.pad.b }));
  if (!calls) {
    for (const tr of state.trips) {
      const approx = tr.confidence === "approximate";
      const band = el("rect", { class: "band" + (approx ? " approx" : ""), x: f.pad.l, y: s.y(tr.upper), width: f.w - f.pad.l - f.pad.r, height: Math.max(2, s.y(tr.lower) - s.y(tr.upper)) });
      band.append(el("title", {}, `Quota error ${local(tr.ts)}: the quota lies between ${num(tr.lower)} and ${num(tr.upper)} units (${tr.confidence})`));
      svg.append(band);
    }
    if (c) svg.append(el("text", { class: "label", x: f.w - f.pad.r + 6, y: s.y(c.lower) + 4 }, `ceiling ${num(c.lower)}–${num(c.upper)} (${c.confidence})`));
    svg.append(el("line", { class: "hw", x1: f.pad.l, y1: s.y(state.high_water.value), x2: f.w - f.pad.r, y2: s.y(state.high_water.value) }));
    svg.append(el("text", { class: "label", x: f.w - f.pad.r + 6, y: s.y(state.high_water.value) - 4 }, `reached ${num(state.high_water.value)}${state.high_water.approximate ? " (approx.)" : " (proven)"}`));
    svg.append(el("line", { class: "work", x1: f.pad.l, y1: s.y(state.working_limit), x2: f.w - f.pad.r, y2: s.y(state.working_limit) }));
    svg.append(el("text", { class: "label", x: f.w - f.pad.r + 6, y: s.y(state.working_limit) + 14 }, `working limit ${num(state.working_limit)}`));
  }
  for (const e of state.events) {
    if (e.ts < t0) continue;
    const kind = e.kind === "quota" ? "quota" : "rate";
    const g = el("line", { class: kind + (e.approx ? " approx" : ""), x1: s.x(e.ts), y1: f.pad.t, x2: s.x(e.ts), y2: f.h - f.pad.b });
    const tip = el("title", {}, `${e.kind === "quota" ? "Quota error" : "Rate limit"} ${local(e.ts)}${e.retry_after ? ", Retry-After " + Math.round(e.retry_after) + " s" : ""}${e.approx ? " (approximate)" : ""}`);
    g.append(tip);
    svg.append(g);
  }
  const unit = calls ? "calls" : "units";
  $("#history-legend").textContent = `Line: ${unit} in the trailing ${state.window_hours} h window (shaded: the current window). Red ticks: quota errors (dashed: approximate imports). Amber: plain rate limits. Markers are in units and hidden in calls mode.`;
  const tbody = $("#history-table tbody");
  setTextRow(tbody, data.filter((_, i) => i % 12 === 0).map((d) => [local(d[0]), num(d[1])]));
}

function drawGauge() {
  const svg = $("#gauge");
  const f = frame(svg, 900, 90, { l: 20, r: 20, t: 22, b: 22 });
  const c = state.ceiling;
  const top = Math.max(1, state.units_in_window, state.high_water.value, c ? c.upper : 0, state.working_limit) * 1.1;
  const s = scales(f, 0, top, 1);
  const X = (v) => f.pad.l + (v / top) * (f.w - f.pad.l - f.pad.r);
  svg.append(el("rect", { x: f.pad.l, y: 34, width: f.w - f.pad.l - f.pad.r, height: 22, fill: "#eef0e6", stroke: "#dce0d5" }));
  svg.append(el("rect", { x: f.pad.l, y: 34, width: Math.max(1, X(state.units_in_window) - f.pad.l), height: 22, fill: "#275e43" }));
  const tick = (v, label, cls) => {
    svg.append(el("line", { class: cls, x1: X(v), y1: 26, x2: X(v), y2: 64 }));
    svg.append(el("text", { x: X(v), y: 78, "text-anchor": "middle" }, label));
  };
  tick(state.high_water.value, `reached ${num(state.high_water.value)}`, "hw");
  tick(state.working_limit, `working ${num(state.working_limit)}`, "work");
  if (c) tick(c.lower, `ceiling ≥ ${num(c.lower)}`, "quota");
  svg.append(el("text", { class: "label", x: f.pad.l, y: 18 }, `now: ${num(state.units_in_window)} units in the window`));
  void s;
}

function drawForecast() {
  const svg = $("#forecast");
  const f = frame(svg, 900, 260, { l: 54, r: 20, t: 14, b: 28 });
  const data = forecastData;
  if (!data.length) return;
  const t0 = data[0][0];
  const t1 = data[data.length - 1][0];
  const ymax = Math.max(1, ...data.map((d) => d[1]), state.working_limit) * 1.1;
  const s = scales(f, t0, t1, ymax);
  axes(svg, f, s, t0, t1, ymax, 6);
  const pts = data.map((d) => `${s.x(d[0]).toFixed(1)},${s.y(d[1]).toFixed(1)}`);
  svg.append(el("polyline", { class: "line", points: pts.join(" ") }));
  svg.append(el("line", { class: "work", x1: f.pad.l, y1: s.y(state.working_limit), x2: f.w - f.pad.r, y2: s.y(state.working_limit) }));
  svg.append(el("line", { class: "hw", x1: f.pad.l, y1: s.y(state.high_water.value), x2: f.w - f.pad.r, y2: s.y(state.high_water.value) }));
  if (plannedFit && plannedFit >= t0 && plannedFit <= t1) {
    svg.append(el("line", { class: "now", x1: s.x(plannedFit), y1: f.pad.t, x2: s.x(plannedFit), y2: f.h - f.pad.b }));
    svg.append(el("text", { class: "label", x: s.x(plannedFit) + 4, y: f.pad.t + 12 }, "earliest fit"));
  }
}

// ---- tables, banner, forms ----------------------------------------------------------------
function render() {
  const b = state.block;
  const banner = $("#banner");
  banner.className = "banner" + (b ? " blocked" : "");
  if (b) {
    banner.title = utc(b.until);
    const tick = () => {
      const left = Math.max(0, Math.round(state.block.until - Date.now() / 1000));
      const h = Math.floor(left / 3600), m = Math.floor((left % 3600) / 60), sec = left % 60;
      banner.textContent = `Blocked (${b.kind}${b.reason ? ", " + b.reason : ""}) until ${local(b.until)} · ${h}h ${m}m ${sec}s left`;
    };
    tick();
    clearInterval(render.timer);
    render.timer = setInterval(tick, 1000);
  } else {
    clearInterval(render.timer);
    banner.textContent = "OK: Spotify is not blocked. No quota error is active.";
    banner.title = "";
  }
  $("#summary").textContent = state.summary;
  drawHistory();
  drawGauge();
  setTextRow($("#groups tbody"), state.groups.map((g) => [g.group, num(g.units), g.calls, g.last_status ?? "–", g.peak_rate || "–"]));
  setTextRow(
    $("#trips tbody"),
    state.trips.map((t) => [
      { text: local(t.ts), title: utc(t.ts) },
      t.grp,
      t.label,
      t.retry_after ? Math.round(t.retry_after) + " s" : "–",
      { text: local(t.unblock_ts), title: utc(t.unblock_ts) },
      `${num(t.lower)} to ${num(t.upper)}`,
      t.confidence,
    ]),
  );
  const r = state.rates;
  $("#rates").textContent = `Peak observed request rate: ${r.peak_per_s} per second. Pacing: ${r.pacing_assumption}. ` + (r.before_plain_429.length ? "Before plain rate limits: " + r.before_plain_429.map((x) => `${x.last_10s} in 10 s / ${x.last_60s} in 60 s`).join("; ") : "No plain rate limit recorded.");
  const h = state.hypothesis;
  const box = $("#hypothesis");
  box.replaceChildren();
  const p = document.createElement("p");
  p.textContent = `Window hypothesis check (informational): ${h.verdict}.`;
  box.append(p);
  for (const c of h.trips) {
    const q = document.createElement("p");
    q.className = "note";
    q.textContent = `Trip ${local(c.trip_ts)}, unblocked ${local(c.unblock_ts)}: rolling window would clear ${c.rolling_ts ? local(c.rolling_ts) : "never"} (${c.rolling_consistent ? "consistent" : "no"}); next 00:00 UTC ${local(c.utc_midnight_ts)} (${c.utc_consistent ? "consistent" : "no"}); next local midnight ${local(c.local_midnight_ts)} (${c.local_consistent ? "consistent" : "no"}).`;
    box.append(q);
  }
  const form = $("#settings");
  for (const k of ["window_hours", "margin", "export_reserve", "rate_per_s", "in_flight", "search_units", "playlist_items"]) form.elements[k].value = state.settings[k];
}

async function load() {
  state = await api("/api/quota/state");
  state.history_calls = state.history_calls || [];
  forecastData = (await api("/api/quota/forecast")).forecast;
  render();
  drawForecast();
}

document.querySelectorAll('input[name="unit"]').forEach((i) => i.addEventListener("change", () => { mode = i.value; drawHistory(); }));

$("#plan").addEventListener("submit", async (e) => {
  e.preventDefault();
  const planned = {};
  for (const i of e.target.querySelectorAll("input")) planned[i.name] = Number(i.value || 0);
  const out = $("#plan-result");
  try {
    const r = await api("/api/quota/project", { planned });
    plannedFit = r.earliest_fit;
    out.replaceChildren();
    const v = document.createElement("span");
    v.className = "verdict";
    v.textContent = r.verdict + (r.approximate ? " (rests on approximate imported data)" : "");
    out.append(v, ` · now ${num(r.now_units)} + planned ${num(r.planned_units)} + export reserve held ${num(r.reserve_held)} = ${num(r.projected)} (highest reached ${num(r.high_water)}, working limit ${num(r.working_limit)}). ` + (r.verdict === "blocked" ? `Blocked until ${local(r.blocked_until)}.` : r.earliest_fit ? `Earliest it fits: ${local(r.earliest_fit)}.` : "It does not fit even after everything ages out."));
    drawForecast();
  } catch (err) { out.textContent = err.message; }
});

$("#settings").addEventListener("submit", async (e) => {
  e.preventDefault();
  const body = {};
  for (const el_ of e.target.elements) if (el_.name) body[el_.name] = el_.tagName === "SELECT" ? el_.value : Number(el_.value);
  try { state = await api("/api/quota/settings", body); $("#settings-msg").textContent = "Saved."; await load(); }
  catch (err) { $("#settings-msg").textContent = err.message; }
});

$("#manual").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target.elements;
  try {
    await api("/api/quota/manual", { ts: new Date(f.when.value).getTime() / 1000, group: f.group.value, units: Number(f.units.value), note: f.note.value });
    $("#manual-msg").textContent = "Added.";
    await load();
  } catch (err) { $("#manual-msg").textContent = err.message; }
});

for (const g of ["search", "tracks", "artists", "albums", "playlists-read", "playlists-write", "me", "other"]) {
  const o = document.createElement("option");
  o.value = o.textContent = g;
  $("#manual select").append(o);
}
load().catch((err) => { $("#banner").textContent = "Could not load: " + err.message; });
setInterval(() => load().catch(() => {}), 60000);
