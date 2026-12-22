"""Scan saved generations for a locked input that came back as another row.

A non-locked row (selected or reserve) duplicates a locked input when it has the same recording
MBID or the same normalised artist + title key. Exits non-zero if any generation leaks.

  pixi run python scripts/check_locked_leaks.py [files or directories ...]
Default: the app store's generations and data/benchmark/eval/*.json.
"""

import json
import sys
from pathlib import Path

from playlist_garden.config import Settings
from playlist_garden.matching import normalized, title_key
from playlist_garden.store import Store


def leaks_in(doc):
    rows = doc.get("tracks", [])
    locked = [r for r in rows if r.get("locked")]
    mbids = {r["recording_mbid"] for r in locked if r.get("recording_mbid")}
    keys = {normalized(r["artist"]) + "|" + title_key(r["title"]) for r in locked}
    return [
        (r["rank"], r["artist"], r["title"])
        for r in rows
        if not r.get("locked")
        and (
            r.get("recording_mbid") in mbids
            or normalized(r["artist"]) + "|" + title_key(r["title"]) in keys
        )  # fmt: skip
    ]


def documents(paths):
    if not paths:
        store = Store(Settings.load().data_dir)
        with store.connect() as db:
            # Only open-data generations are read: legacy ones may hold Spotify Content.
            for gid, raw in db.execute(
                "SELECT id, document FROM generations WHERE json_extract(document,'$.algorithm_version')=?",
                ("open-data-v1",),
            ):
                yield f"store:{gid[:8]}", json.loads(raw)
        paths = ["data/benchmark/eval"]
    for p in map(Path, paths):
        for f in sorted(p.glob("*.json")) if p.is_dir() else [p]:
            try:
                data = json.loads(f.read_text())
            except ValueError:
                continue
            if isinstance(data, dict) and data.get("kind") == "open" and "tracks" in data:
                yield f.name, data


def main(argv):
    bad = scanned = 0
    for name, doc in documents(argv):
        scanned += 1
        found = leaks_in(doc)
        if found:
            bad += 1
            print(f"LEAK {name}: " + "; ".join(f"#{r} {a} - {t}" for r, a, t in found[:5]))
    print(f"{scanned} generations scanned, {bad} with a leak")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
