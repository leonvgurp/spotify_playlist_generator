"""Recheck of the audit round-1 cases that were not confirmed, under the current classifier.

`pixi run spotify-stage audit-recheck` (only after the owner's "go audit recheck"): re-fetch ONLY
the round-1 ids whose outcome was not confirmed (ids from the registry and the saved sample; one
GET /tracks request, one unit per id), judge them with the new classifier, and print aggregates:
counts per new category and, per case, the MBID, the old category, the new category and numeric
deltas. Labelled detail goes only to an encrypted review file for the owner."""

import json
from collections import Counter
from pathlib import Path

from .artists import recording_with_equivalents
from .audit import CATEGORIES, classify, deltas, legacy_classify
from .registry import id_key
from .review import ReviewFiles
from .spotify_pick import Recording, candidate_from

MAX_IDS = 50  # one request
NOT_CONFIRMED = ("mismatch", "unplayable")


def items(data_dir, registry, round_no=1):
    """Round-`round_no` sample items whose recorded outcome is not a confirmation, each with the
    third-party id it was checked under (in memory only)."""
    path = Path(data_dir) / "audit" / "sample.json"
    if not path.exists():
        return []
    out = []
    for item in json.loads(path.read_text())["items"]:
        if item.get("round") != round_no:
            continue
        maps = registry.maps(item["mbid"])
        want = "labs" if item["side"] == "labs" else "musicbrainz-url"
        third = [m for m in maps if m["source_kind"] == "third-party" and m["spotify_id"] and m["how"] == want]  # fmt: skip
        if not third and item["stratum"].endswith("both-agree"):
            third = [m for m in maps if m["source_kind"] == "third-party" and m["spotify_id"]]
        if not third:
            continue
        sid = third[0]["spotify_id"]
        outcome = [m for m in maps if m["source_kind"] == "spotify" and m["audit"] and m["id_key"] == id_key(sid)]  # fmt: skip
        if outcome and outcome[0]["status"] in NOT_CONFIRMED:
            out.append({**item, "_id": sid})
    return out


async def recheck(todo, spotify, registry, data, store, settings):
    """One GET /tracks, then judge. Prints aggregates and writes the encrypted review file.
    -> the number of requests sent (0 or 1)."""
    if not todo:
        print("Nothing to recheck: no round-1 case is recorded as not confirmed.")
        return 0
    if len(todo) > MAX_IDS:
        raise ValueError(f"{len(todo)} ids is more than one request of {MAX_IDS}.")
    got = await spotify.call("GET", "/tracks", params={"ids": ",".join(i["_id"] for i in todo)})
    by = {}
    for d in got.get("tracks", []):
        if d:
            by[d["id"]] = (candidate_from(d), bool(d.get("linked_from")))
            if (d.get("linked_from") or {}).get("id"):
                by[d["linked_from"]["id"]] = (candidate_from(d), True)
    cases, lines = [], []
    for i in todo:
        cand, linked = by.get(i["_id"], (None, False))
        known = registry.recording(i["mbid"]) or {}
        old_rec = Recording(known.get("title") or "", [known.get("credit_name") or ""], known.get("length_ms") or None, known.get("isrcs") or [])  # fmt: skip
        new_rec = await recording_with_equivalents(data, i["mbid"])
        old, new = legacy_classify(cand, old_rec, linked), classify(cand, new_rec, linked)
        cases.append({"mbid": i["mbid"], "frame": i["frame"], "side": i["side"], "old": old, "new": new, "deltas": deltas(cand, new_rec)})  # fmt: skip
        sp = f"{', '.join(cand.artists)} - {cand.name} ({cand.duration_ms // 1000}s)" if cand else "(nothing)"  # fmt: skip
        lines.append(f"{old} -> {new}  {i['mbid']}\n  MusicBrainz: {', '.join(new_rec.artists)} - {new_rec.title} ({(new_rec.length_ms or 0) // 1000}s); equivalent names: {len(new_rec.equivalents)}\n  Spotify:     {sp}")  # fmt: skip
    print(f"rechecked {len(todo)} ids in 1 request")
    counts = Counter(c["new"] for c in cases)
    print("new categories:", {k: counts[k] for k in CATEGORIES if counts[k]})
    print("old -> new:", dict(Counter(f"{c['old']} -> {c['new']}" for c in cases)))
    for c in cases:  # codes, MBIDs and numbers only
        print(" ", c["mbid"], c["old"], "->", c["new"], c["deltas"])
    path = ReviewFiles(settings.data_dir, store.vault, settings.review_file_ttl_hours).write("audit-recheck", "\n".join(lines))  # fmt: skip
    print(f"labelled detail saved ENCRYPTED: pixi run review show {path.stem} (interactive terminal only)")  # fmt: skip
    return 1
