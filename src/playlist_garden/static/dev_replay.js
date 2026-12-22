"use strict";
const csrf = document.querySelector('meta[name="csrf"]').content;
const $ = (s) => document.querySelector(s);
let token = null;

const text = (el, t) => { el.textContent = t; };
function rows(tbody, list) {
  tbody.replaceChildren();
  for (const cells of list) {
    const tr = document.createElement("tr");
    for (const c of cells) { const td = document.createElement("td"); td.textContent = c === null || c === undefined ? "" : String(c); tr.append(td); }
    tbody.append(tr);
  }
}
async function call(path, opts = {}) {
  const r = await fetch(path, { ...opts, headers: { "X-CSRF-Token": csrf, ...(opts.headers || {}) } });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
  return data;
}
function showCompare(c) {
  const t = $("#diff");
  t.hidden = false;
  const pct = (x) => (x === null || x === undefined ? "n/a" : `${Math.round(x * 100)}%`);
  rows(t.querySelector("tbody"), [
    [`overlap@${c.n}`, pct(c.overlap_at_n)],
    ["artist overlap", pct(c.artist_overlap)],
    ["Kendall tau (shared rows)", c.kendall_tau === null ? "n/a" : c.kendall_tau.toFixed(2)],
    ["removed", c.removed.map((r) => `${r.artist} - ${r.title} [${r.source}]`).join("; ") || "none"],
    ["added", c.added.map((r) => `${r.artist} - ${r.title} [${r.source}]`).join("; ") || "none"],
    ["support changed", c.support_changes.map((s) => `${s.title}: ${s.was} → ${s.now}`).join("; ") || "none"],
  ]);
}
function link(id) {
  const a = $("#link");
  a.hidden = false;
  a.href = `/#generation=${encodeURIComponent(id)}`;
}

$("#file").addEventListener("change", async (e) => {
  const file = e.target.files[0];
  if (!file) return;
  text($("#status"), "Checking…");
  try {
    const q = $("#mismatch").checked ? "?allow_checksum_mismatch=1" : "";
    const r = await call("/api/dev/replay/upload" + q, { method: "POST", headers: { "Content-Type": "application/json" }, body: file });
    token = r.token;
    text($("#status"), `Schema OK. Checksums ${r.checksums_ok ? "match" : "DO NOT match: " + r.warnings.join(" ")}`);
    const s = r.summary;
    $("#summary").hidden = false;
    rows($("#summary tbody"), [["Title", s.title], ["Mode", s.mode], ["Seeds", s.seeds.join(", ")], ["Rows", s.rows], ["Made", s.created_at], ["App", `${s.app_version} (${s.git_commit})`]]);
    $("#offline").disabled = $("#fresh").disabled = false;
  } catch (err) { token = null; text($("#status"), err.message); $("#offline").disabled = $("#fresh").disabled = true; }
});

$("#offline").addEventListener("click", async () => {
  text($("#result"), "Re-scoring from the saved snapshot…");
  try {
    const r = await call(`/api/dev/replay/${token}/offline`, { method: "POST" });
    text($("#result"), r.identical ? "Identical to the saved result." : `${r.differences.length} rows differ.` + (r.same_code ? "" : " The code differs from the recipe's, so that can be expected."));
    rows($("#diff tbody"), r.differences.slice(0, 40).map((d) => [`row ${d.position}`, `saved: ${d.saved && d.saved.title} → now: ${d.now && d.now.title}`]));
    $("#diff").hidden = !r.differences.length;
    link(r.generation_id);
  } catch (err) { text($("#result"), err.message); }
});

$("#fresh").addEventListener("click", async () => {
  text($("#result"), "Running fresh against live MusicBrainz and ListenBrainz…");
  try {
    const { job_id } = await call(`/api/dev/replay/${token}/fresh`, { method: "POST" });
    for (;;) {
      await new Promise((r) => setTimeout(r, 2000));
      const job = await call(`/api/jobs/${job_id}`);
      text($("#result"), job.message || job.status);
      if (job.status === "complete") {
        showCompare(await call(`/api/dev/replay/${token}/compare/${job.generation_id}`));
        link(job.generation_id);
        text($("#result"), "Done. Compared with the saved result:");
        return;
      }
      if (job.status !== "running") return;
    }
  } catch (err) { text($("#result"), err.message); }
});

(async () => {
  try {
    const list = await call("/api/dev/generations");
    const tbody = $("#saved tbody");
    tbody.replaceChildren();
    for (const g of list) {
      const tr = document.createElement("tr");
      for (const v of [g.created_at, g.request && g.request.title, g.request && g.request.mode]) { const td = document.createElement("td"); td.textContent = v || ""; tr.append(td); }
      const td = document.createElement("td");
      const a = document.createElement("a");
      a.textContent = "Download recipe";
      a.href = `/api/generations/${encodeURIComponent(g.id)}/download/json`;
      td.append(a);
      tr.append(td);
      tbody.append(tr);
    }
  } catch (err) { text($("#status"), err.message); }
})();
