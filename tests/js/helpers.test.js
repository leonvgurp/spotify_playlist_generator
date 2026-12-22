"use strict";
const test = require("node:test");
const assert = require("node:assert");
const H = require("../../src/playlist_garden/static/helpers.js");

const doc = {
  request: { seeds: [{ name: "Seed", mbid: "A1" }, { name: "No Id", mbid: null }] },
  export: {},
  tracks: [
    { rank: 1, locked: true, reserve: false, artist: "Seed", artist_mbid: "A1", title: "Locked", recording_mbid: "R1", source: "seed song" },
    { rank: 2, locked: false, reserve: false, artist: "Other", artist_mbid: "A2", title: "Pick", recording_mbid: "R2", source: "similarity" },
    { rank: 3, locked: false, reserve: true, artist: "Other", artist_mbid: "A2", title: "Spare", recording_mbid: "R3", source: "lb-radio", flags: ["low_confidence: no popularity signal"] },
    { rank: 4, locked: false, reserve: true, artist: "Third", artist_mbid: null, title: "No ids", recording_mbid: null, source: "tags", flags: [] },
    { rank: 5, locked: false, reserve: true, artist: "Fourth", artist_mbid: "A4", title: "No rec", recording_mbid: null, source: "x" },
  ],
};

test("frozen follows the export status", () => {
  assert.equal(H.isFrozen(doc), false);
  assert.equal(H.isFrozen({ export: { status: "not_created" } }), false);
  assert.equal(H.isFrozen({ export: { status: "complete" } }), true);
  assert.equal(H.isFrozen({ export: { status: "paused-quota" } }), true);
});

test("reserve options carry labels, sources and flags; no recording id means not selectable", () => {
  const o = H.reserveOptions(doc);
  assert.deepEqual(o.map((r) => r.title), ["Spare", "No ids", "No rec"]);
  assert.equal(o[0].lowConfidence, true);
  assert.equal(o[0].source, "lb-radio");
  assert.deepEqual(o.map((r) => r.selectable), [true, false, false]);
});

test("branch artists: seeds plus row artists, only with a MusicBrainz id, rows by kind", () => {
  const a = H.branchArtists(doc);
  assert.deepEqual(a.map((x) => x.mbid), ["A1", "A2", "A4"]);
  assert.deepEqual(a[1].rows.map((r) => r.kind), ["selected", "reserve"]);
  assert.deepEqual(a[0].rows.map((r) => r.kind), ["locked"]);
  assert.equal(a[2].rows[0].pickable, false);
});

test("selection limits: 10 artists, 10 songs per artist, tick the artist first", () => {
  let sel = H.emptySelection();
  assert.throws(() => H.toggleSong(sel, "A1", "R1"), /Tick the artist first/);
  for (let i = 0; i < 10; i++) sel = H.toggleArtist(sel, `A${i}`);
  assert.throws(() => H.toggleArtist(sel, "A10"), /up to 10 artists/);
  sel = H.toggleArtist(sel, "A0"); // untick
  assert.equal(Object.keys(sel.artists).length, 9);
  sel = H.toggleArtist(sel, "A0");
  for (let i = 0; i < 10; i++) sel = H.toggleSong(sel, "A0", `R${i}`);
  assert.throws(() => H.toggleSong(sel, "A0", "R10"), /up to 10 songs/);
  sel = H.toggleSong(sel, "A0", "R3"); // untick one
  assert.equal(sel.artists.A0.length, 9);
  const before = JSON.stringify(sel);
  H.toggleSong(sel, "A0", "R3");
  assert.equal(JSON.stringify(sel), before); // never mutates its input
  assert.equal(H.picksOf(sel).find((p) => p.artist_mbid === "A0").recording_mbids.length, 9);
  assert.equal(H.picksOf(sel).length, 10);
});

test("history tree puts children under their parent and survives cycles and missing parents", () => {
  const docs = [
    { id: "c2", parent_id: "p" },
    { id: "x", parent_id: null },
    { id: "c1", parent_id: "p" },
    { id: "gc", parent_id: "c1" },
    { id: "p", parent_id: null },
    { id: "orphan", parent_id: "gone" },
  ];
  const t = H.historyTree(docs).map((e) => `${e.doc.id}:${e.depth}`);
  assert.deepEqual(t, ["x:0", "p:0", "c2:1", "c1:1", "gc:2", "orphan:0"]);
  const cyc = H.historyTree([{ id: "a", parent_id: "b" }, { id: "b", parent_id: "a" }]);
  assert.equal(cyc.length, 2);
  assert.equal(H.historyTree([{ id: "s", parent_id: "s" }]).length, 1);
});

test("export badge", () => {
  assert.equal(H.exportBadge({}), "");
  assert.equal(H.exportBadge({ export_status: "complete" }), "exported");
  assert.equal(H.exportBadge({ export_status: "paused-quota" }), "export started");
});

test("file checks: .json only, at most 20 MB, not empty", () => {
  assert.match(H.fileProblem(null), /Choose a file/);
  assert.match(H.fileProblem({ name: "x.txt", size: 10 }), /\.json/);
  assert.match(H.fileProblem({ name: "x.json", size: 20 * 1024 * 1024 + 1 }), /20 MB/);
  assert.equal(H.fileProblem({ name: "x.JSON", size: 20 * 1024 * 1024 }), "");
  assert.match(H.fileProblem({ name: "x.json", size: 0 }), /empty/);
});
