"""Build the read-only music graph database from extracted MusicBrainz tables.

Stages (each idempotent and resumable at stage granularity):
  1. build_artists: every MB artist (name, tags, Spotify artist links). Spans all artists so
     input seeds outside the similarity crawl can still be mapped to an MBID.
  2. build_recording_indexes: ISRC and Spotify-recording-link indexes for all recordings.
  3. build_recordings: slim recording table for a chosen set of artists (e.g. crawled ones).
  4. coverage_report: how many recordings have public Spotify links.
"""

import json
import re
import sqlite3
from collections import defaultdict
from pathlib import Path

from ..matching import normalized
from .mbdump import check_schema_sequence, rows

SPOTIFY_ARTIST = re.compile(r"^https?://open\.spotify\.com/artist/([A-Za-z0-9]{22})")
SPOTIFY_TRACK = re.compile(r"^https?://open\.spotify\.com/track/([A-Za-z0-9]{22})")
ALTERNATE_COMMENT = re.compile(
    r"\b(live|acoustic|instrumental|karaoke|demo|remix|radio edit|edit|medley|a cappella)\b", re.I
)
EXCLUDED_SECONDARY = {"Live", "Remix", "DJ-mix", "Compilation"}

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS artist (
    mbid TEXT PRIMARY KEY, name TEXT NOT NULL, name_norm TEXT NOT NULL,
    comment TEXT, type TEXT, tags TEXT NOT NULL DEFAULT '[]',
    plays INTEGER NOT NULL DEFAULT 0, has_similarity INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS artist_name ON artist (name_norm);
CREATE TABLE IF NOT EXISTS artist_spotify (
    spotify_id TEXT PRIMARY KEY, artist_mbid TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artist_edge (
    a TEXT NOT NULL, b TEXT NOT NULL, source TEXT NOT NULL, score REAL NOT NULL,
    PRIMARY KEY (a, b, source)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS recording_isrc (isrc TEXT NOT NULL, recording_mbid TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS recording_isrc_isrc ON recording_isrc (isrc);
CREATE TABLE IF NOT EXISTS spotify_map (
    recording_mbid TEXT NOT NULL, spotify_id TEXT NOT NULL, source TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0, checked_at TEXT, status TEXT NOT NULL DEFAULT 'ok',
    PRIMARY KEY (recording_mbid, spotify_id)
);
CREATE INDEX IF NOT EXISTS spotify_map_id ON spotify_map (spotify_id);
CREATE TABLE IF NOT EXISTS recording (
    mbid TEXT PRIMARY KEY, artist_mbid TEXT NOT NULL, work_id TEXT, title TEXT NOT NULL,
    title_norm TEXT NOT NULL, length_ms INTEGER, comment TEXT,
    flags INTEGER NOT NULL DEFAULT 0,   -- bit0 alternate comment, bit1 remix-of, bit2 only-excluded
    rg_count INTEGER NOT NULL DEFAULT 0, on_single INTEGER NOT NULL DEFAULT 0,
    on_album INTEGER NOT NULL DEFAULT 0, plays INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS recording_artist ON recording (artist_mbid);
"""

FLAG_ALTERNATE, FLAG_REMIX_OF, FLAG_ONLY_EXCLUDED = 1, 2, 4


def connect(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    return db


def table_path(dump_dir: Path, table: str) -> Path:
    return dump_dir / "mbdump" / table


def batched(iterable, size=50_000):
    batch = []
    for item in iterable:
        batch.append(item)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


def _link_type_ids(dump_dir: Path, entity0: str, entity1: str, name: str) -> set[str]:
    return {
        r["id"]
        for r in rows(table_path(dump_dir, "link_type"), "link_type")
        if r["entity_type0"] == entity0 and r["entity_type1"] == entity1 and r["name"] == name
    }


def _links_of_type(dump_dir: Path, type_ids: set[str]) -> set[str]:
    return {
        r["id"] for r in rows(table_path(dump_dir, "link"), "link") if r["link_type"] in type_ids
    }


def build_artists(db, dump_dir: Path, max_tags=10):
    check_schema_sequence(dump_dir)
    tag_names = {r["id"]: r["name"] for r in rows(table_path(dump_dir, "tag"), "tag")}
    by_id: dict[str, str] = {}
    artists = []
    for r in rows(table_path(dump_dir, "artist"), "artist"):
        by_id[r["id"]] = r["gid"]
        artists.append(r)
    tags = defaultdict(list)
    for r in rows(table_path(dump_dir, "artist_tag"), "artist_tag"):
        if int(r["count"] or 0) > 0 and r["tag"] in tag_names:
            tags[r["artist"]].append((int(r["count"]), tag_names[r["tag"]]))
    for batch in batched(artists):
        db.executemany(
            "INSERT OR REPLACE INTO artist (mbid, name, name_norm, comment, type, tags) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    r["gid"],
                    r["name"],
                    normalized(r["name"]),
                    r["comment"] or "",
                    r["type"],
                    json.dumps([n for _, n in sorted(tags[r["id"]], reverse=True)[:max_tags]]),
                )
                for r in batch
            ],
        )
    urls = {r["id"]: r["url"] for r in rows(table_path(dump_dir, "url"), "url")}
    pairs = []
    for r in rows(table_path(dump_dir, "l_artist_url"), "l_artist_url"):
        if r["entity0"] not in by_id:
            continue
        m = SPOTIFY_ARTIST.match(urls.get(r["entity1"], ""))
        if m:
            pairs.append((m.group(1), by_id[r["entity0"]]))
    db.executemany("INSERT OR REPLACE INTO artist_spotify VALUES (?, ?)", pairs)
    db.commit()
    return {"artists": len(artists), "spotify_artist_links": len(pairs)}


def build_recording_indexes(db, dump_dir: Path):
    gid = {}
    for r in rows(table_path(dump_dir, "recording"), "recording"):
        gid[r["id"]] = r["gid"]
    isrcs = [
        (r["isrc"].upper(), gid[r["recording"]])
        for r in rows(table_path(dump_dir, "isrc"), "isrc")
        if r["recording"] in gid and r["isrc"]
    ]
    db.execute("DELETE FROM recording_isrc")
    db.executemany("INSERT INTO recording_isrc VALUES (?, ?)", isrcs)
    urls = {r["id"]: r["url"] for r in rows(table_path(dump_dir, "url"), "url")}
    mapped = []
    for r in rows(table_path(dump_dir, "l_recording_url"), "l_recording_url"):
        if r["entity0"] not in gid:
            continue
        m = SPOTIFY_TRACK.match(urls.get(r["entity1"], ""))
        if m:
            mapped.append((gid[r["entity0"]], m.group(1), "musicbrainz-url", 1))
    db.execute("DELETE FROM spotify_map WHERE source='musicbrainz-url'")
    db.executemany(
        "INSERT OR REPLACE INTO spotify_map (recording_mbid, spotify_id, source, verified) "
        "VALUES (?, ?, ?, ?)",
        mapped,
    )
    db.commit()
    return {"isrcs": len(isrcs), "spotify_recording_links": len(mapped), "recordings": len(gid)}


def _remix_sides(dump_dir: Path) -> tuple[set[str], str]:
    """Return remix link ids and which entity is the remix, decided from the phrase text."""
    types = {
        r["id"]: r
        for r in rows(table_path(dump_dir, "link_type"), "link_type")
        if r["entity_type0"] == r["entity_type1"] == "recording" and r["name"] == "remix"
    }
    if not types:
        raise SystemExit(
            "No recording-recording link type named 'remix' in this dump; "
            "check ingest/build.py against link_type before continuing."
        )
    links = _links_of_type(dump_dir, set(types))
    phrases = [(t["link_phrase"] or "").lower() for t in types.values()]
    # Direction is decided from the stored phrase and printed in the ingest report so a human
    # can confirm it; "... remix of" read entity0 -> entity1 means entity0 is the remix.
    side = "entity0" if any("remix of" in p for p in phrases) else "entity1"
    return links, side


def build_recordings(db, dump_dir: Path, artist_mbids: set[str]):
    """Slim recording rows (with popularity proxy) for the given artists."""
    mb_artist = {}
    for r in rows(table_path(dump_dir, "artist"), "artist"):
        if r["gid"] in artist_mbids:
            mb_artist[r["id"]] = r["gid"]
    credit_artist = {}
    for r in rows(table_path(dump_dir, "artist_credit_name"), "artist_credit_name"):
        if r["position"] == "0" and r["artist"] in mb_artist:
            credit_artist[r["artist_credit"]] = mb_artist[r["artist"]]
    recs = {}
    for r in rows(table_path(dump_dir, "recording"), "recording"):
        a = credit_artist.get(r["artist_credit"])
        if a:
            recs[r["id"]] = (r, a)

    secondary = {
        r["id"]: r["name"]
        for r in rows(
            table_path(dump_dir, "release_group_secondary_type"), "release_group_secondary_type"
        )
    }
    primary = {
        r["id"]: r["name"]
        for r in rows(
            table_path(dump_dir, "release_group_primary_type"), "release_group_primary_type"
        )
    }
    rg_secondary = defaultdict(set)
    for r in rows(
        table_path(dump_dir, "release_group_secondary_type_join"),
        "release_group_secondary_type_join",
    ):
        rg_secondary[r["release_group"]].add(secondary.get(r["secondary_type"], ""))
    rg_info = {}
    for r in rows(table_path(dump_dir, "release_group"), "release_group"):
        kinds = rg_secondary.get(r["id"], set())
        rg_info[r["id"]] = (primary.get(r["type"], ""), bool(kinds & EXCLUDED_SECONDARY))
    release_rg = {
        r["id"]: r["release_group"] for r in rows(table_path(dump_dir, "release"), "release")
    }
    medium_rg = {}
    for r in rows(table_path(dump_dir, "medium"), "medium"):
        rg = release_rg.get(r["release"])
        if rg:
            medium_rg[r["id"]] = rg
    seen = defaultdict(set)  # recording -> set of non-excluded release groups
    seen_excluded = defaultdict(set)
    for r in rows(table_path(dump_dir, "track"), "track"):
        if r["recording"] not in recs:
            continue
        rg = medium_rg.get(r["medium"])
        if not rg:
            continue
        (seen_excluded if rg_info[rg][1] else seen)[r["recording"]].add(rg)

    remix_links, side = _remix_sides(dump_dir)
    remix_of = {
        r[side]
        for r in rows(table_path(dump_dir, "l_recording_recording"), "l_recording_recording")
        if r["link"] in remix_links
    }
    work_of = {}
    for r in rows(table_path(dump_dir, "l_recording_work"), "l_recording_work"):
        if r["entity0"] in recs:
            work_of.setdefault(r["entity0"], r["entity1"])

    out = []
    for rid, (r, artist) in recs.items():
        good = seen.get(rid, set())
        pool = good or seen_excluded.get(rid, set())
        flags = 0
        if ALTERNATE_COMMENT.search(r["comment"] or ""):
            flags |= FLAG_ALTERNATE
        if rid in remix_of:
            flags |= FLAG_REMIX_OF
        if not good and pool:
            flags |= FLAG_ONLY_EXCLUDED
        kinds = {rg_info[g][0] for g in pool}
        out.append(
            (
                r["gid"],
                artist,
                work_of.get(rid),
                r["name"],
                normalized(r["name"]),
                int(r["length"]) if r["length"] else None,
                r["comment"] or "",
                flags,
                len(pool),
                int("Single" in kinds),
                int("Album" in kinds),
            )
        )
    for batch in batched(out):
        db.executemany(
            "INSERT OR REPLACE INTO recording (mbid, artist_mbid, work_id, title, title_norm, "
            "length_ms, comment, flags, rg_count, on_single, on_album) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
    db.commit()
    return {"recordings": len(out), "remix_side": side}


def coverage_report(db, top_per_artist=5):
    """Share of recordings (and of each artist's most popular ones) with a Spotify mapping."""
    total = db.execute("SELECT COUNT(*) FROM recording").fetchone()[0]
    mapped = db.execute(
        "SELECT COUNT(*) FROM recording WHERE EXISTS "
        "(SELECT 1 FROM spotify_map m WHERE m.recording_mbid = recording.mbid)"
    ).fetchone()[0]
    ranked = db.execute(
        "SELECT mbid, artist_mbid FROM recording WHERE flags & 7 = 0 "
        "ORDER BY artist_mbid, rg_count DESC, on_single DESC, on_album DESC, mbid"
    ).fetchall()
    taken, top, top_mapped = defaultdict(int), 0, 0
    mapped_ids = {r[0] for r in db.execute("SELECT recording_mbid FROM spotify_map")}
    for mbid, artist in ranked:
        if taken[artist] >= top_per_artist:
            continue
        taken[artist] += 1
        top += 1
        top_mapped += mbid in mapped_ids
    return {
        "recordings": total,
        "with_spotify_link": mapped,
        "top_recordings": top,
        "top_with_spotify_link": top_mapped,
        "top_share": (top_mapped / top) if top else 0.0,
    }
