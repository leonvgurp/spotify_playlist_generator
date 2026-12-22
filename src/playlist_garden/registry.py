"""The recording registry: what we know about each canonical recording and which Spotify track
id stands for it. Local SQLite tables in the app store; no network, no Spotify.

Only IDs and outcome codes are kept for Spotify. Titles, artists, lengths and ISRCs come from
MusicBrainz (and are filled lazily): Spotify-sourced titles or durations are never persisted."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from .secure import Vault
from .versions import version_class

DEFAULT_TTL_DAYS = 7  # SPOTIFY_DATA_TTL_DAYS: lifetime of anything learned through the Spotify API
HOW = ("labs", "musicbrainz-url", "search", "user-link")
STATUS = ("unverified", "confirmed-isrc", "confirmed-metadata", "confirmed-credit-variant", "same-song-edit", "mismatch", "missing", "unplayable")  # fmt: skip
GOOD = {"confirmed-isrc": 0, "confirmed-metadata": 1, "confirmed-credit-variant": 2, "same-song-edit": 3, "unverified": 4}  # fmt: skip  # usable, best first
THIRD, SPOTIFY = "third-party", "spotify"
SCHEMA = """
CREATE TABLE IF NOT EXISTS recording (
  mbid TEXT PRIMARY KEY, artist_mbids TEXT, credit_name TEXT, title TEXT, length_ms INTEGER,
  isrcs TEXT, version_class TEXT, first_release_year INTEGER, lb_listens INTEGER,
  lb_listeners INTEGER, lb_fetched TEXT, first_seen TEXT, last_used TEXT, times_used INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS spotify_map (
  recording_mbid TEXT NOT NULL, id_key TEXT NOT NULL DEFAULT '', spotify_id TEXT NOT NULL DEFAULT '',
  how TEXT, status TEXT, chosen_by TEXT DEFAULT '', candidates_passed INTEGER DEFAULT 0,
  checked_at TEXT, audit INTEGER DEFAULT 0, source_kind TEXT NOT NULL DEFAULT 'third-party',
  expires_at TEXT, PRIMARY KEY (recording_mbid, id_key, source_kind)
);
CREATE INDEX IF NOT EXISTS spotify_map_status ON spotify_map(status);
"""


def now_iso():
    return datetime.now(UTC).isoformat()


def id_key(spotify_id):
    """A one-way key for an id, so rows can be matched without storing a readable id."""
    return hashlib.sha256(spotify_id.encode()).hexdigest()[:20] if spotify_id else ""


class Registry:
    """third-party rows (ids from labs / MusicBrainz / you): plain, no expiry. spotify rows
    (anything learned through the Spotify API): the id is encrypted and the row expires after
    `ttl_days`; expiry deletes it, never extends it."""

    def __init__(self, store, ttl_days=DEFAULT_TTL_DAYS):
        self.store, self.ttl_days = store, ttl_days
        with store.connect() as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(spotify_map)")}
            old = []
            if cols and "source_kind" not in cols:
                # An older registry: keep only ids that labs / MusicBrainz / you supplied; what the
                # Spotify API told us is not carried over (it is disposable by design).
                old = db.execute(
                    "SELECT recording_mbid, spotify_id, how FROM spotify_map "
                    "WHERE status='unverified' AND how IN ('labs','musicbrainz-url','user-link') AND spotify_id!=''"
                ).fetchall()
                db.execute("DROP TABLE spotify_map")
            db.executescript(SCHEMA)
            for mbid, sid, how in old:
                db.execute(
                    "INSERT OR IGNORE INTO spotify_map VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (mbid, id_key(sid), sid, how, "unverified", "", 0, now_iso(), 0, THIRD, None),
                )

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
    def set_map(
        self, mbid, spotify_id, how, status, chosen_by="", passed=0, audit=False, kind=None
    ):
        """kind: 'third-party' for ids handed to us by labs / MusicBrainz / you (status
        unverified), 'spotify' for anything the Spotify API told us (search picks, verification
        outcomes, missing). Only 'spotify' rows expire."""
        if how not in HOW or status not in STATUS:
            raise ValueError(f"unknown how/status: {how}/{status}")
        kind = kind or (THIRD if status == "unverified" and how != "search" else SPOTIFY)
        key = id_key(spotify_id)
        stored = spotify_id or ""
        expires = None
        if kind == SPOTIFY:
            expires = (datetime.now(UTC) + timedelta(days=self.ttl_days)).isoformat()
            stored = self.store.vault.encrypt(spotify_id) if spotify_id else ""
        with self.store.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO spotify_map VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    mbid,
                    key,
                    stored,
                    how,
                    status,
                    chosen_by,
                    passed,
                    now_iso(),
                    int(audit),
                    kind,
                    expires,
                ),  # fmt: skip
            )

    def _live(self, row):
        return row["expires_at"] is None or datetime.fromisoformat(row["expires_at"]) > datetime.now(UTC)  # fmt: skip

    def maps(self, mbid):
        """Unexpired rows for a recording (ids decrypted for use in memory)."""
        with self.store.connect() as db:
            db.row_factory = _dict
            rows = db.execute(
                "SELECT * FROM spotify_map WHERE recording_mbid=?", (mbid,)
            ).fetchall()
        out = []
        for r in rows:
            if not self._live(r):
                continue
            if Vault.is_encrypted(r["spotify_id"]):
                r["spotify_id"] = self.store.vault.decrypt(r["spotify_id"])
            out.append(r)
        return out

    def best_id(self, mbid, kinds=(THIRD, SPOTIFY)):
        """The most trustworthy usable id, or None. A third-party id takes its status from any
        unexpired Spotify-derived outcome for the same id. `kinds=('third-party',)` returns only
        what labs / MusicBrainz / you supplied (this is what may go into generation documents)."""
        rows = self.maps(mbid)
        ids, status = {}, {}
        for r in rows:
            if r["source_kind"] == THIRD and r["spotify_id"]:
                ids[r["id_key"]] = (r["spotify_id"], r)
            elif r["source_kind"] == SPOTIFY and r["spotify_id"]:
                ids.setdefault(r["id_key"], (r["spotify_id"], r))
            if r["source_kind"] == SPOTIFY and r["id_key"]:
                status[r["id_key"]] = r
        usable = []
        for key, (sid, base) in ids.items():
            if base["source_kind"] not in kinds:
                continue
            outcome = status.get(key)
            if outcome and THIRD in kinds and SPOTIFY not in kinds:
                outcome = None  # Spotify-derived outcomes stay out of third-party-only reads
            use = outcome or base
            if use["status"] in GOOD:
                usable.append({**use, "spotify_id": sid, "how": base["how"]})
        return min(usable, key=lambda m: (GOOD[m["status"]], m["spotify_id"])) if usable else None

    def is_missing(self, mbid):
        """Searched before and nothing passed, and the verdict has not expired."""
        return any(m["status"] == "missing" for m in self.maps(mbid))

    def mark_missing(self, mbid, chosen_by="no-candidate"):
        self.set_map(mbid, "", "search", "missing", chosen_by)

    def ids_for(self, mbids, kinds=(THIRD, SPOTIFY)):
        return {m: b["spotify_id"] for m in mbids if (b := self.best_id(m, kinds))}

    # --- expiry and purge -----------------------------------------------------------------------
    def purge_expired(self):
        with self.store.connect() as db:
            return db.execute(
                "DELETE FROM spotify_map WHERE source_kind='spotify' AND expires_at IS NOT NULL AND expires_at <= ?",  # fmt: skip
                (now_iso(),),
            ).rowcount

    def purge_spotify_derived(self):
        """Disconnect (or `purge-spotify-data`): every Spotify-derived row goes."""
        with self.store.connect() as db:
            return db.execute("DELETE FROM spotify_map WHERE source_kind='spotify'").rowcount

    def counts(self):
        """Aggregates only: how many rows of each kind and status (never an id)."""
        with self.store.connect() as db:
            return db.execute("SELECT source_kind, status, COUNT(*) FROM spotify_map GROUP BY 1,2 ORDER BY 1,2").fetchall()  # fmt: skip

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
            # Open-data generations only: legacy ones may hold Spotify Content and are not read.
            docs = [
                json.loads(raw)
                for (raw,) in db.execute(
                    "SELECT document FROM generations "
                    "WHERE json_extract(document,'$.algorithm_version')='open-data-v1'"
                )
            ]
        for doc in docs:
            if doc.get("kind") == "open":
                got = self.record_generation(doc)
                total["recordings"] += got["recordings"]
                total["ids"] += got["ids"]
                total["generations"] += 1
        return total

    def fill_rows(self, rows):
        """Give rows without a Spotify id the best THIRD-PARTY one (from labs or MusicBrainz).
        Spotify-derived ids never go into generation documents. -> how many were filled."""
        filled = 0
        for r in rows:
            if r.get("spotify_id") or not r.get("recording_mbid"):
                continue
            best = self.best_id(r["recording_mbid"], kinds=(THIRD,))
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
