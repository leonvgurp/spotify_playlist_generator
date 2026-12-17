"use strict";
const $ = (id) => document.getElementById(id);
const csrf = document.querySelector('meta[name="csrf-token"]').content;
let seeds = [], // {name, mbid, spotify_id, songs: [{title, mbid, spotify_id, found}]}
  current = null,
  busy = false;
const node = (tag, text, cls) => {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
};
function error(message) {
  $("error").textContent = message;
  $("error").hidden = !message;
}
async function api(path, body, method) {
  const response = await fetch(path, {
    method: method || (body === undefined ? "GET" : "POST"),
    headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const data = await response.json();
  if (!response.ok)
    throw new Error(
      typeof data.detail === "string"
        ? data.detail
        : JSON.stringify(data.detail),
    );
  return data;
}
function run(fn) {
  return async (...args) => {
    error("");
    try {
      await fn(...args);
    } catch (e) {
      error(e.message);
    }
  };
}

const PRESETS = {
  within: { gamma: 1.0, lam: 0.0, help: "Seeds plus their closest neighbours. Familiar, with several songs per artist." },
  combined: { gamma: 0.6, lam: 0.3, help: "One to two hops out. A mix of familiar and new, repeats discouraged." },
  outside: { gamma: 0.0, lam: 0.6, help: "Skips your artists and their direct neighbours. One song per artist, varied." },
};
function controls() {
  const preset = PRESETS[$("mode").value];
  $("own-songs-row").hidden = $("mode").value === "outside"; // out of network skips your artists
  $("mode-help").textContent = preset.help;
  $("mix-controls").hidden = !$("custom-mix").checked;
  $("mix-help").textContent = $("custom-mix").checked
    ? "Your own values are used instead of the mode's preset."
    : `Using the mode's preset (repeat ×${preset.gamma.toFixed(2)}, variety ${preset.lam.toFixed(2)}).`;
  if (!$("custom-mix").checked) {
    $("gamma").value = Math.round(preset.gamma * 100);
    $("lam").value = Math.round(preset.lam * 100);
  }
  $("gamma-label").textContent = `×${($("gamma").value / 100).toFixed(2)}`;
  $("lam-label").textContent = ($("lam").value / 100).toFixed(2);
  $("song-weight-label").textContent = `${$("song-weight").value}%`;
  $("length-help").textContent =
    $("length-mode").value === "total"
      ? "Your locked input songs count toward this total."
      : "This many new songs are added after your locked inputs.";
  $("include-help").textContent = $("include").checked
    ? "Your selected songs stay locked in the list."
    : "Input songs guide the search but get no guaranteed place.";
}
for (const id of ["mode", "own-songs", "custom-mix", "gamma", "lam", "song-weight", "length-mode", "include"])
  $(id).addEventListener("input", controls);

function settings() {
  if (!$("settings-form").reportValidity())
    throw new Error("Check your playlist settings.");
  return {
    title: $("title").value.trim(),
    mode: $("mode").value,
    count: Number($("count").value),
    length_mode: $("length-mode").value,
    song_weight: Number($("song-weight").value) / 100,
    gamma: $("custom-mix").checked ? Number($("gamma").value) / 100 : null,
    lam: $("custom-mix").checked ? Number($("lam").value) / 100 : null,
    reserve_percent: Number($("reserve").value),
    include_inputs: $("include").checked,
    own_songs: $("own-songs").value,
    ordering: $("ordering").value,
    seed: Number($("seed").value),
  };
}
function requestSpec() {
  if (!seeds.length) throw new Error("Add at least one artist.");
  return {
    ...settings(),
    seeds: seeds.map((s) => ({
      name: s.name,
      mbid: s.mbid || null,
      spotify_id: s.spotify_id || null,
      songs: s.songs.map((t) => ({ title: t.title, mbid: t.mbid || null, spotify_id: t.spotify_id || null })),
    })),
  };
}

async function updateStatus() {
  const s = await api("/api/status");
  $("connect").textContent = s.connected ? "Disconnect Spotify" : "Connect Spotify";
  $("connect").onclick = run(async () => {
    if (s.connected) {
      await api("/api/disconnect", {});
      await updateStatus();
    } else {
      const r = await api("/api/connect", {});
      location.assign(r.url);
    }
  });
  const notes = [];
  if (s.spotify_block)
    notes.push(
      `Spotify is unavailable until ${new Date(s.spotify_block.until * 1000).toLocaleString()}. Generating playlists does not need it; converting to Spotify will.`,
    );
  $("setup").hidden = !notes.length;
  $("setup").textContent = notes.join(" ");
}

// ---- seeds: lookup with an ambiguity picker --------------------------------------------------
function addSeed(choice) {
  if (seeds.length >= 10) throw new Error("You can add up to 10 artists.");
  if (seeds.some((s) => s.mbid === choice.mbid)) throw new Error("This artist is already included.");
  seeds.push({ name: choice.name, mbid: choice.mbid, spotify_id: choice.spotify_id || null, songs: [] });
  $("artist-search").value = "";
  $("artist-results").replaceChildren();
  renderSeeds();
}
async function lookup() {
  const q = $("artist-search").value.trim();
  if (q.length < 2) return;
  $("artist-results").textContent = "Searching MusicBrainz…";
  const r = await api("/api/open/resolve", { query: q });
  $("artist-results").replaceChildren();
  if (!r.choices.length) {
    $("artist-results").textContent = r.note || "No match. Try another spelling or a link.";
    return;
  }
  if (!r.ambiguous) return addSeed(r.choices[0]);
  $("artist-results").append(node("p", "Several artists match. Choose the one you mean:", "hint"));
  for (const c of r.choices) {
    const button = node("button", c.name, "result");
    button.type = "button";
    button.append(
      node("small", [c.disambiguation, c.type, c.country].filter(Boolean).join(" · ") || "no description"),
    );
    button.onclick = run(async () => addSeed(c));
    $("artist-results").append(button);
  }
}
$("artist-go").onclick = run(lookup);
$("artist-search").addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    run(lookup)();
  }
});
function renderSeeds() {
  $("bands").replaceChildren();
  $("seed-empty").hidden = seeds.length > 0;
  $("band-count").textContent = `${seeds.length} / 10 artists`;
  seeds.forEach((seed, i) => {
    const block = node("div", undefined, "band"),
      head = node("div", undefined, "band-header");
    head.append(node("span", String(i + 1).padStart(2, "0"), "band-index"), node("h3", seed.name));
    const remove = node("button", "Remove", "quiet");
    remove.onclick = () => {
      seeds.splice(i, 1);
      renderSeeds();
    };
    head.append(remove);
    block.append(head);
    for (const song of seed.songs) {
      const line = node("div", undefined, "seed-song");
      line.append(node("span", `♫  ${song.title}${song.found ? "" : "  (not found in MusicBrainz: kept, but ignored for similarity)"}`));
      const del = node("button", "×", "quiet");
      del.setAttribute("aria-label", `Remove ${song.title}`);
      del.onclick = () => {
        seed.songs = seed.songs.filter((t) => t !== song);
        renderSeeds();
      };
      line.append(del);
      block.append(line);
    }
    if (seed.songs.length < 10) {
      const id = `song-${i}`,
        label = node("label", `Add a song · ${seed.songs.length}/10`);
      label.htmlFor = id;
      const input = node("input");
      input.id = id;
      input.type = "search";
      input.placeholder = "Song name or Spotify track link, then Enter";
      input.autocomplete = "off";
      input.addEventListener("keydown", (e) => {
        if (e.key !== "Enter") return;
        e.preventDefault();
        run(async () => {
          const q = input.value.trim();
          if (!q) return;
          const r = await api("/api/open/resolve-song", {
            query: q,
            artist_name: seed.name,
            artist_mbid: seed.mbid,
          });
          if (seed.songs.some((t) => t.title.toLowerCase() === r.title.toLowerCase()))
            throw new Error("This song is already included.");
          seed.songs.push(r);
          renderSeeds();
        })();
      });
      block.append(label, input);
    }
    $("bands").append(block);
  });
}
function fillSettings(spec) {
  seeds = spec.seeds.map((s) => ({
    name: s.name,
    mbid: s.mbid,
    spotify_id: s.spotify_id,
    songs: s.songs.map((t) => ({ ...t, found: true })),
  }));
  renderSeeds();
  $("title").value = spec.title;
  $("mode").value = spec.mode;
  $("count").value = spec.count;
  $("length-mode").value = spec.length_mode;
  $("song-weight").value = Math.round(spec.song_weight * 100);
  $("custom-mix").checked = spec.gamma !== null || spec.lam !== null;
  if (spec.gamma !== null) $("gamma").value = Math.round(spec.gamma * 100);
  if (spec.lam !== null) $("lam").value = Math.round(spec.lam * 100);
  $("reserve").value = spec.reserve_percent;
  $("include").checked = spec.include_inputs;
  $("own-songs").value = spec.own_songs || "limited";
  $("ordering").value = spec.ordering;
  $("seed").value = spec.seed;
  controls();
}

// ---- preview ------------------------------------------------------------------------------------
function rowFor(row, doc, frozen) {
  const tr = node("tr", undefined, row.reserve ? "reserve" : ""),
    title = node("td"),
    name = node("span", row.title, "track-name");
  title.append(name);
  if (row.locked) title.append(node("span", "INPUT · LOCKED", "input-badge"));
  if (row.reserve) title.append(node("span", "RESERVE", "input-badge"));
  title.append(node("div", row.artist, "track-artist"));
  const source = node("td", undefined, "explanation");
  source.append(node("div", row.source));
  if (row.proxy) source.append(node("small", row.proxy));
  for (const flag of row.flags) source.append(node("div", `⚠ ${flag}`, "hint"));
  const spotify = node("td", row.spotify_id ? "✓ " + row.spotify_id : "–", "explanation");
  const actions = node("td", undefined, "actions");
  if (!row.locked && !row.reserve && !frozen)
    for (const action of ["replace", "remove"]) {
      const button = node("button", action === "replace" ? "Use a reserve" : "Remove", "quiet");
      button.onclick = run(async () => {
        button.disabled = true;
        try {
          renderPreview(await api(`/api/open/generations/${current.id}/edit`, { rank: row.rank, action }));
          await history();
        } finally {
          button.disabled = false;
        }
      });
      actions.append(button);
    }
  tr.append(node("td", String(row.rank)), title, source, spotify, actions);
  return tr;
}
function renderPreview(doc) {
  if (doc.algorithm_version !== "open-data-v1")
    throw new Error(
      "This generation was made with the earlier Last.fm/Spotify algorithm and can't be opened here. Create a new one.",
    );
  current = doc;
  $("preview").hidden = false;
  const snap = doc.snapshot,
    selected = doc.tracks.filter((r) => !r.reserve),
    reserves = doc.tracks.filter((r) => r.reserve);
  $("preview-title").textContent = doc.request.title || "Untitled playlist";
  $("preview-meta").textContent =
    `Seed ${doc.request.seed} · ${doc.request.mode} · data from ${new Date(snap.walk.captured_at).toLocaleString()}${doc.edited ? " · manually edited" : ""}`;
  $("preview-count").textContent = `${selected.length} songs + ${reserves.length} reserves`;
  $("warnings").textContent = `Recording popularity is a proxy (${snap.proxy}). ${snap.warnings.join(" ")}`;
  $("shortage").hidden = !doc.shortage;
  $("shortage").textContent = doc.shortage?.message || "";
  $("csv").href = `/api/generations/${doc.id}/download/csv`;
  $("json").href = `/api/generations/${doc.id}/download/json`;
  const notes = [];
  for (const s of Object.values(snap.walk.seeds)) {
    if (!s.mbid) notes.push(`${s.name}: not found in MusicBrainz, so it adds no similarity.`);
    else if (s.fallback === "tags")
      notes.push(`${s.name}: no similarity data, so tag matches stand in for it.`);
  }
  for (const n of snap.notices || []) notes.push(n);
  const unpicked = snap.funnel.no_confident_picks || [];
  if (unpicked.length)
    notes.push(`No confident picks for: ${unpicked.map((u) => u.artist).join(", ")}.`);
  $("notes").replaceChildren(...notes.map((n) => node("p", n, "notice")));
  const c = snap.funnel.counts;
  $("funnel").textContent =
    `Reached ${c.artists_reached ?? 0} artists → scored ${c.artists_scored ?? 0} → ` +
    `considered ${c.recordings_considered ?? 0} recordings → ${selected.length} selected + ${reserves.length} reserves.` +
    ` Dropped: ${Object.entries(snap.funnel.dropped).map(([k, v]) => `${k} ×${v}`).join(", ") || "nothing"}.`;
  $("tracks").replaceChildren();
  for (const row of selected) $("tracks").append(rowFor(row, doc, false));
  if (reserves.length) {
    const head = node("tr"),
      cell = node("td", "Reserves: used when a song is removed or can't be converted", "muted");
    cell.colSpan = 5;
    head.append(cell);
    $("tracks").append(head);
    for (const row of reserves) $("tracks").append(rowFor(row, doc, true));
  }
  $("export-result").replaceChildren();
}
async function loadGeneration(id) {
  const doc = await api(`/api/generations/${id}`);
  renderPreview(doc);
  fillSettings(doc.request);
}
async function history() {
  const docs = await api("/api/generations");
  $("history").replaceChildren();
  if (!docs.length)
    $("history").append(node("p", "Your saved generations will appear here.", "muted"));
  for (const d of docs) {
    const row = node("div", undefined, "history-row"),
      old = d.kind !== "open",
      button = node("button", (d.request.title || "Untitled playlist") + (old ? " (earlier version)" : ""));
    button.onclick = run(async () => {
      await loadGeneration(d.id);
      $("preview").scrollIntoView({ behavior: "smooth" });
    });
    row.append(
      button,
      node("small", `${d.request.count} songs · seed ${d.request.seed} · ${new Date(d.created_at).toLocaleString()}`),
    );
    $("history").append(row);
  }
}
async function job(path, body) {
  if (busy) return;
  busy = true;
  $("generate").disabled = true;
  $("refresh").disabled = true;
  $("progress").hidden = false;
  try {
    const { job_id } = await api(path, body);
    while (true) {
      const j = await api(`/api/jobs/${job_id}`);
      $("progress-text").textContent = j.message;
      if (j.status === "failed") throw new Error(j.message);
      if (j.status === "complete") {
        await loadGeneration(j.generation_id);
        await history();
        $("preview").scrollIntoView({ behavior: "smooth" });
        break;
      }
      await new Promise((resolve) => setTimeout(resolve, 900));
    }
  } finally {
    busy = false;
    $("generate").disabled = false;
    $("refresh").disabled = false;
    $("progress").hidden = true;
  }
}
$("settings-form").addEventListener(
  "submit",
  run(async (event) => {
    event.preventDefault();
    await job("/api/open/generations", requestSpec());
  }),
);
$("refresh").onclick = run(async () => {
  if (!current) return;
  await job(`/api/open/generations/${current.id}/refresh`, requestSpec());
});
$("apply").onclick = run(async () => {
  // Re-scores the saved data: no network calls. Seeds cannot change here.
  renderPreview(await api(`/api/open/generations/${current.id}/rescore`, settings()));
  await history();
});
$("save").onclick = run(async () => {
  await api(`/api/open/generations/${current.id}/convert`, {});
});
run(async () => {
  controls();
  await updateStatus();
  await history();
})();
