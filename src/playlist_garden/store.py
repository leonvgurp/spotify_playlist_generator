import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from .secure import Vault

ENCRYPTED_KEYS = {"token", "oauth"}  # the Spotify token record and the pending login (PKCE)


class Store:
    def __init__(self, directory: Path, vault: Vault | None = None):
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = directory / "playlist.sqlite3"
        self.vault = vault or Vault.default()
        with self.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS kv (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS generations (
                    id TEXT PRIMARY KEY, document TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS export_records (
                    generation_id TEXT PRIMARY KEY, record TEXT NOT NULL
                );
            """)
        os.chmod(self.path, 0o600)
        self.migrate_plaintext()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path)
        db.execute("PRAGMA secure_delete=ON")  # overwritten rows leave no plaintext behind
        try:
            with db:
                yield db
        finally:
            db.close()

    def migrate_plaintext(self):
        """Encrypt token records written before encryption existed, then VACUUM once so no
        plaintext remnants stay in free pages."""
        moved = False
        for key in ENCRYPTED_KEYS:
            with self.connect() as db:
                row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
            if row and not Vault.is_encrypted(row[0]):
                self.put(key, json.loads(row[0]))
                moved = True
        if moved or self.get("vacuumed_after_encryption") is None:
            db = sqlite3.connect(self.path)
            try:
                db.execute("PRAGMA secure_delete=ON")
                db.execute("VACUUM")
            finally:
                db.close()
            self.put("vacuumed_after_encryption", True)

    def vacuum(self):
        """Rewrite the database file with secure_delete on, so deleted rows leave no remnants."""
        db = sqlite3.connect(self.path)
        try:
            db.execute("PRAGMA secure_delete=ON")
            db.execute("VACUUM")
        finally:
            db.close()

    def get(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        value = row[0]
        if Vault.is_encrypted(value):
            value = self.vault.decrypt(value)
        return json.loads(value)

    def put(self, key, value):
        text = json.dumps(value)
        if key in ENCRYPTED_KEYS:
            text = self.vault.encrypt(text)
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (key, text))

    # --- export records: Spotify-derived ids live ONLY here (encrypted) and in the registry ----
    def export_record(self, generation_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT record FROM export_records WHERE generation_id=?", (generation_id,)
            ).fetchone()
        return json.loads(self.vault.decrypt(row[0])) if row else {}

    def save_export_record(self, generation_id, record):
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO export_records VALUES (?, ?)",
                (generation_id, self.vault.encrypt(json.dumps(record))),
            )

    def delete(self, key):
        with self.connect() as db:
            db.execute("DELETE FROM kv WHERE key=?", (key,))

    def save(self, document):
        document.setdefault("id", uuid4().hex)
        document.setdefault("created_at", datetime.now(UTC).isoformat())
        with self.connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO generations VALUES (?, ?)",
                (document["id"], json.dumps(document)),
            )
        return document

    def generation(self, generation_id):
        with self.connect() as db:
            row = db.execute(
                "SELECT document FROM generations WHERE id=?", (generation_id,)
            ).fetchone()
        if not row:
            raise KeyError(generation_id)
        return json.loads(row[0])

    def recent(self):
        with self.connect() as db:
            rows = db.execute(
                "SELECT document FROM generations ORDER BY rowid DESC LIMIT 30"
            ).fetchall()
        return [
            {
                **{k: d.get(k) for k in ("id", "created_at", "request", "status", "kind")},
                "parent_id": d.get("parent_id"),
                "imported_from": d.get("imported_from"),
                "export_status": (d.get("export") or {}).get("status"),
            }
            for (raw,) in rows
            if (d := json.loads(raw))
        ]

    def children(self, parent_id):
        """How many generations were branched from this one."""
        with self.connect() as db:
            return db.execute(
                "SELECT COUNT(*) FROM generations WHERE json_extract(document,'$.parent_id')=?",
                (parent_id,),
            ).fetchone()[0]

    def clear_account_exports(self, exports_dir=None):
        """Disconnect: forget everything tied to the Spotify account (playlist ids and links,
        export state, saved export results). Registry ids are catalogue facts and stay."""
        with self.connect() as db:
            # In SQL, so no document (legacy ones may hold Spotify Content) is read into Python.
            cleared = db.execute(
                "UPDATE generations SET document=json_set(document,'$.export',json('{}')) "
                "WHERE json_extract(document,'$.export') IS NOT NULL "
                "AND json_extract(document,'$.export') != json('{}')"
            ).rowcount
        with self.connect() as db:
            db.execute("DELETE FROM export_records")
        if exports_dir and Path(exports_dir).is_dir():
            for f in [*Path(exports_dir).glob("*.json"), *Path(exports_dir).glob("*.enc")]:
                f.unlink()
        return cleared
