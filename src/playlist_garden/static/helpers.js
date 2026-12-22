"use strict";
// Pure helpers (no DOM, no network): tested with `node --test` (tests/js/helpers.test.js).
// Everything here works on MusicBrainz / ListenBrainz data and our own documents only.
(function (root) {
  const MAX_ARTISTS = 10,
    MAX_SONGS = 10,
    MAX_FILE_BYTES = 20 * 1024 * 1024;

  // ---- frozen (exported) generations --------------------------------------------------------
  function isFrozen(doc) {
    const status = doc && doc.export && doc.export.status;
    return Boolean(status) && status !== "not_created";
  }

  // ---- reserve chooser -------------------------------------------------------------------------
  // The reserves of one generation, as plain labels. A reserve without a MusicBrainz recording id
  // cannot be chosen (the server swaps by recording id).
  function reserveOptions(doc) {
    return doc.tracks
      .filter((r) => r.reserve)
      .map((r) => ({
        mbid: r.recording_mbid || null,
        title: r.title,
        artist: r.artist,
        source: r.source || "",
        flags: r.flags || [],
        lowConfidence: (r.flags || []).some((f) => f.startsWith("low_confidence")),
        selectable: Boolean(r.recording_mbid),
      }));
  }

  // ---- branching ---------------------------------------------------------------------------------
  // Artists of a generation that can seed a branch: the seed artists plus the artists of its
  // selected and reserve rows. Only artists with a MusicBrainz id qualify (no ambiguity picker).
  function branchArtists(doc) {
    const out = new Map();
    const entry = (mbid, name) => {
      if (!out.has(mbid)) out.set(mbid, { mbid, name, rows: [] });
      return out.get(mbid);
    };
    for (const s of doc.request.seeds) if (s.mbid) entry(s.mbid, s.name);
    for (const r of doc.tracks) {
      if (!r.artist_mbid) continue;
      entry(r.artist_mbid, r.artist).rows.push({
        recording_mbid: r.recording_mbid || null,
        title: r.title,
        source: r.source || "",
        kind: r.locked ? "locked" : r.reserve ? "reserve" : "selected",
        pickable: Boolean(r.recording_mbid),
      });
    }
    return [...out.values()];
  }
  const emptySelection = () => ({ artists: {} });
  function toggleArtist(sel, mbid) {
    const next = { artists: { ...sel.artists } };
    if (mbid in next.artists) {
      delete next.artists[mbid];
      return next;
    }
    if (Object.keys(next.artists).length >= MAX_ARTISTS)
      throw new Error(`You can pick up to ${MAX_ARTISTS} artists.`);
    next.artists[mbid] = [];
    return next;
  }
  function toggleSong(sel, artistMbid, recordingMbid) {
    if (!(artistMbid in sel.artists)) throw new Error("Tick the artist first.");
    const songs = sel.artists[artistMbid];
    const next = songs.includes(recordingMbid)
      ? songs.filter((m) => m !== recordingMbid)
      : [...songs, recordingMbid];
    if (next.length > MAX_SONGS) throw new Error(`You can pick up to ${MAX_SONGS} songs per artist.`);
    return { artists: { ...sel.artists, [artistMbid]: next } };
  }
  function picksOf(sel) {
    return Object.entries(sel.artists).map(([artist_mbid, recording_mbids]) => ({ artist_mbid, recording_mbids }));
  }

  // ---- history: children under their parent -------------------------------------------------------
  // docs: newest first, each {id, parent_id}. -> [{doc, depth}] with every child directly under its
  // parent (when the parent is in the list), otherwise at the top level.
  function historyTree(docs) {
    const ids = new Set(docs.map((d) => d.id));
    const kids = new Map();
    for (const d of docs) {
      if (d.parent_id && ids.has(d.parent_id) && d.parent_id !== d.id) {
        if (!kids.has(d.parent_id)) kids.set(d.parent_id, []);
        kids.get(d.parent_id).push(d);
      }
    }
    const out = [],
      seen = new Set();
    const walk = (d, depth) => {
      if (seen.has(d.id)) return;
      seen.add(d.id);
      out.push({ doc: d, depth });
      for (const k of kids.get(d.id) || []) walk(k, depth + 1);
    };
    for (const d of docs) if (!(d.parent_id && ids.has(d.parent_id) && d.parent_id !== d.id)) walk(d, 0);
    for (const d of docs) walk(d, 0); // anything left (a cycle) still shows
    return out;
  }
  function exportBadge(doc) {
    const s = doc.export_status;
    if (!s || s === "not_created") return "";
    if (s === "complete") return "exported";
    return "export started";
  }

  // ---- recipe import: checked in the browser before anything is sent --------------------------------
  function fileProblem(file) {
    if (!file) return "Choose a file.";
    if (!/\.json$/i.test(file.name || "")) return "Choose a .json recipe file.";
    if (file.size > MAX_FILE_BYTES) return "The file is larger than 20 MB.";
    if (file.size === 0) return "The file is empty.";
    return "";
  }

  const api = {
    MAX_ARTISTS, MAX_SONGS, MAX_FILE_BYTES,
    isFrozen, reserveOptions, branchArtists, emptySelection, toggleArtist, toggleSong, picksOf,
    historyTree, exportBadge, fileProblem,
  };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Garden = api;
})(typeof window !== "undefined" ? window : globalThis);
