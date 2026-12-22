"""The recording registry: what we know about each canonical recording and which Spotify track
id stands for it. Local SQLite tables in the app store; no network, no Spotify.

Only IDs and outcome codes are kept for Spotify. Titles, artists, lengths and ISRCs come from
MusicBrainz (and are filled lazily): Spotify-sourced titles or durations are never persisted."""

import json
from datetime import UTC, datetime, timedelta

from .versions import version_class

MISS_DAYS = 14  # a 'missing' or 'mismatch' verdict is forgotten after about two weeks
HOW = ("labs", "musicbrainz-url", "search", "user-link")
STATUS = ("unverified", "confirmed-isrc", "confirmed-metadata", "mismatch", "missing", "unplayable")
GOOD = {"confirmed-isrc": 0, "confirmed-metadata": 1, "unverified": 2}  # usable, best first
SCHEMA = """
CREATE TABLE IF NOT EXISTS recording (
  mbid TEXT PRIMARY KEY, artist_mbids TEXT, credit_name TEXT, title TEXT, length_ms INTEGER,
  isrcs TEXT, version_class TEXT, first_release_year INTEGER, lb_listens INTEGER,
  lb_listeners INTEGER, lb_fetched TEXT, first_seen TEXT, last_used TEXT, times_used INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS spotify_map (
  recording_mbid TEXT NOT NULL, spotify_id TEXT NOT NULL DEFAULT '', how TEXT, status TEXT,
  chosen_by TEXT DEFAULT '', candidates_passed INTEGER DEFAULT 0, checked_at TEXT,
  audit INTEGER DEFAULT 0, PRIMARY KEY (recording_mbid, spotify_id)
);
CREATE INDEX IF NOT EXISTS spotify_map_status ON spotify_map(status);
"""


def now_iso():
    return datetime.now(UTC).isoformat()


class Registry:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript(SCHEMA)

    # --- recordings -------------------------------------------------------------------------
    def upsert_recording(self, mbid, **fields):
        """Create or update; None values never overwrite what is known."""
        if not mbid:
            return
        if "title" in fields and "version_class" not in fields and fields["title"]:
            fields["version_class"] = version_class(fields["title"])
        for key in ("artist_mbids", "isrcs"):
            if key in fields and fields[key] is not None and not isinstance(fields[key], str):
                fields[key] = json.dumps(fields[key])
        with self.store.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO recording (mbid, first_seen, times_used) VALUES (?, ?, 0)",
                (mbid, now_iso()),
            )
            for key, value in fields.items():
                if value is not None:
                    db.execute(f"UPDATE recording SET {key}=? WHERE mbid=?", (value, mbid))

    def recording(self, mbid):
        with self.store.connect() as db:
            db.row_factory = _dict
            row = db.execute("SELECT * FROM recording WHERE mbid=?", (mbid,)).fetchone()
        if row:
            for key in ("artist_mbids", "isrcs"):
                row[key] = json.loads(row[key]) if row[key] is not None else None
        return row

    def touch(self, mbids):
        with self.store.connect() as db:
            db.executemany(
                "UPDATE recording SET last_used=?, times_used=times_used+1 WHERE mbid=?",
                [(now_iso(), m) for m in mbids],
            )

    # --- Spotify ids --------------------------------------------------------------------------
    def set_map(self, mbid, spotify_id, how, status, chosen_by="", passed=0, audit=False):
        if how not in HOW or status not in STATUS:
            raise ValueError(f"unknown how/status: {how}/{status}")
        with self.store.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO spotify_map VALUES (?,?,?,?,?,?,?,?)",
                (mbid, spotify_id or "", how, status, chosen_by, passed, now_iso(), int(audit)),
            )

    def maps(self, mbid):
        with self.store.connect() as db:
            db.row_factory = _dict
            return db.execute(
                "SELECT * FROM spotify_map WHERE recording_mbid=?", (mbid,)
            ).fetchall()

    def is_fresh(self, row):
        if row["status"] not in ("missing", "mismatch"):
            return True
        return datetime.fromisoformat(row["checked_at"]) > datetime.now(UTC) - timedelta(
            days=MISS_DAYS
        )

    def best_id(self, mbid):
        """The most trustworthy usable id for a recording, or None. Never returns a mismatch,
        an unplayable track or a missing marker."""
        usable = [m for m in self.maps(mbid) if m["status"] in GOOD and m["spotify_id"]]
        if not usable:
            return None
        return min(usable, key=lambda m: (GOOD[m["status"]], m["spotify_id"]))

    def is_missing(self, mbid):
        """Searched before and nothing passed, within the last two weeks."""
        return any(m["status"] == "missing" and self.is_fresh(m) for m in self.maps(mbid))

    def mark_missing(self, mbid, chosen_by="no-candidate"):
        self.set_map(mbid, "", "search", "missing", chosen_by)

    def ids_for(self, mbids):
        return {m: b["spotify_id"] for m in mbids if (b := self.best_id(m))}

    # --- population (no Spotify, no network) -----------------------------------------------------
    def record_generation(self, doc):
        """Learn from a saved open-data generation: recordings and the labs ids on its rows."""
        n_rec = n_ids = 0
        for r in doc.get("tracks", []):
            mbid = r.get("recording_mbid")
            if not mbid:
                continue
            self.upsert_recording(
                mbid,
                artist_mbids=[r["artist_mbid"]] if r.get("artist_mbid") else None,
                credit_name=r.get("artist"),
                title=r.get("title"),
            )
            n_rec += 1
            sid = r.get("spotify_id")
            if sid and not any(m["spotify_id"] == sid for m in self.maps(mbid)):
                self.set_map(mbid, sid, "labs", "unverified")
                n_ids += 1
        return {"recordings": n_rec, "ids": n_ids}

    def populate_from_store(self):
        total = {"recordings": 0, "ids": 0, "generations": 0}
        with self.store.connect() as db:
            docs = [json.loads(raw) for (raw,) in db.execute("SELECT document FROM generations")]
        for doc in docs:
            if doc.get("kind") == "open":
                got = self.record_generation(doc)
                total["recordings"] += got["recordings"]
                total["ids"] += got["ids"]
                total["generations"] += 1
        return total

    def fill_rows(self, rows):
        """Give rows without a Spotify id the registry's best one. -> how many were filled."""
        filled = 0
        for r in rows:
            if r.get("spotify_id") or not r.get("recording_mbid"):
                continue
            best = self.best_id(r["recording_mbid"])
            if best:
                r["spotify_id"] = best["spotify_id"]
                filled += 1
        return filled


def _dict(cursor, row):
    return {col[0]: row[i] for i, col in enumerate(cursor.description)}


def main():
    """python -m playlist_garden.registry: learn from every saved generation (no network)."""
    from .config import Settings
    from .store import Store

    store = Store(Settings.load().data_dir)
    print(Registry(store).populate_from_store())


if __name__ == "__main__":
    main()
