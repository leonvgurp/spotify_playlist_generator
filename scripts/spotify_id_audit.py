"""One-off Spotify ID audit. SAFE TO DELETE after use (with src/playlist_garden/audit.py).

  pixi run python scripts/spotify_id_audit.py sample     # no Spotify: build the sample (MBIDs + strata)
  pixi run python scripts/spotify_id_audit.py plan N     # what round N would call (no HTTP)
  pixi run python scripts/spotify_id_audit.py live N     # ONLY after "go audit round N"

Two rounds of 100 ids (2 requests of 50 each); an optional round 3 only if the owner says so. Two
frames, never pooled in the headline numbers:
  playlist-like (about 60%): selected and reserve rows with a labs id from saved generations, plus
     top-ranked recordings (rank 10 or better) of artists drawn from the neighbour sets of those
     generations' seed artists, mirroring what ships;
  stress (about 40%): tail ranks (101+), MusicBrainz-only ids, labs/MusicBrainz disagreements
     (each side counts as one id).
Fixed seed. data/audit/sample.json holds MBIDs and strata ONLY: ids come from the registry
(third-party rows) when a round runs. Output here: counts, statuses, units, rates with 95% Wilson
intervals, and for non-confirmed cases MBID + category + numeric deltas. The labelled side-by-side
report goes ONLY to an encrypted review file (pixi run review show ...). Nothing is decided
automatically.
"""

import argparse
import asyncio
import json
import os
import random
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path

import httpx

from playlist_garden.audit import (
    CATEGORIES,
    band_of,
    classify,
    deltas,
    frame_split,
    id_source,
    rates,
)  # noqa: E501
from playlist_garden.config import Settings
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter
from playlist_garden.providers import ProviderError, Spotify
from playlist_garden.quota import Quota
from playlist_garden.registry import Registry
from playlist_garden.resolve_inputs import resolve_artist
from playlist_garden.review import ReviewFiles
from playlist_garden.secure import Vault
from playlist_garden.spotify_pick import Recording, candidate_from
from playlist_garden.store import Store
from playlist_garden.walk import ALGORITHM

SEED = 42


def audit_dir():
    return Settings.load().data_dir / "audit"


ROUND = 100
FRAME = ["The Beatles", "Miles Davis", "Johnny Cash", "Nirvana", "Radiohead", "Björk", "Fela Kuti", "Daft Punk", "Kendrick Lamar", "Taylor Swift", "Metallica", "Portishead", "Burial", "Khruangbin", "Sigur Rós", "Aphex Twin", "ABBA", "Bob Marley", "Billie Eilish", "Slowdive", "Tame Impala", "Joni Mitchell", "Kraftwerk", "Wu-Tang Clan", "BTS"]  # fmt: skip
SPOTIFY_URL = "open.spotify.com/track/"


def mb_ids(rec):
    out = []
    for rel in rec.get("relations", []):
        res = (rel.get("url") or {}).get("resource", "")
        if SPOTIFY_URL in res:
            out.append(res.split(SPOTIFY_URL)[1].split("?")[0])
    return out


def facts(rec):
    names = [c.get("name") or c["artist"]["name"] for c in rec.get("artist-credit", []) if isinstance(c, dict)]  # fmt: skip
    return {"title": rec.get("title", ""), "artists": names, "length_ms": rec.get("length"), "isrcs": rec.get("isrcs") or []}  # fmt: skip


def saved_rows(store):
    """Selected and reserve rows with a labs id from saved OPEN-DATA generations only (legacy
    generations may hold Spotify Content and are never read), plus the evaluation outputs."""
    docs = []
    with store.connect() as db:
        docs += [json.loads(raw) for (raw,) in db.execute("SELECT document FROM generations WHERE json_extract(document,'$.algorithm_version')='open-data-v1'")]  # fmt: skip
    for path in sorted(Path("data/benchmark/eval").glob("*.json")):
        try:
            d = json.loads(path.read_text())
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("kind") == "open":
            docs.append(d)
    rows, seen, seeds = [], set(), {}
    for d in docs:
        for s in d.get("snapshot", {}).get("walk", {}).get("seeds", {}).values():
            if s.get("mbid"):
                seeds[s["mbid"]] = s["name"]
        for r in d.get("tracks", []):
            m = r.get("recording_mbid")
            if m and r.get("spotify_id") and not r.get("locked") and m not in seen:
                seen.add(m)
                rows.append({"mbid": m, "labs_id": r["spotify_id"]})
    random.Random(SEED).shuffle(rows)
    return rows, seeds


async def lb_top(client, token, mbid):
    """top-recordings-for-artist as a list, or None (a page, an error or a dropped connection)."""
    for _ in range(2):
        try:
            r = await client.get(f"https://api.listenbrainz.org/1/popularity/top-recordings-for-artist/{mbid}", headers={"Authorization": f"Token {token}", "User-Agent": "playlist-garden/0.1"})  # fmt: skip
            await asyncio.sleep(0.5)
            body = r.json() if r.status_code == 200 else None
            return body if isinstance(body, list) else None
        except (httpx.HTTPError, ValueError):
            await asyncio.sleep(2)
    return None


async def build_sample(args):
    settings = Settings.load()
    store = Store(settings.data_dir, Vault(settings.key_file))
    registry = Registry(store, settings.spotify_data_ttl_days)
    rng = random.Random(SEED)
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        cache = DiskCache(settings.data_dir / "musicbrainz_cache.sqlite3")
        data = OpenData(client, Metrics(), cache=cache, contact=settings.open_data_contact, mb_limiter=RateLimiter(1.05))  # fmt: skip
        saved, seeds = saved_rows(store)
        print(f"saved open-data generations: {len(saved)} usable rows, {len(seeds)} seed artists")
        playlist, stress = [], []

        async def describe(m, frame, rank=None):
            try:
                rec = await data.mb(f"recording/{m}", inc="url-rels+isrcs+artist-credits")
            except ProviderError:
                return None
            labs = (await data.spotify_ids([m]))[0]
            labs_id = labs[0] if labs else None
            mbs = mb_ids(rec)
            f = facts(rec)
            registry.upsert_recording(m, title=f["title"], credit_name=(f["artists"] or [""])[0], length_ms=f["length_ms"] or 0, isrcs=f["isrcs"])  # fmt: skip
            if labs_id:
                registry.set_map(m, labs_id, "labs", "unverified")
            for i in mbs:
                registry.set_map(m, i, "musicbrainz-url", "unverified")
            return {"mbid": m, "frame": frame, "rank": rank, "source": id_source(labs_id, mbs), "labs": bool(labs_id), "mb": bool(mbs), "disagree": bool(labs_id and mbs and labs_id not in mbs)}  # fmt: skip

        # frame 1 (playlist-like): saved rows with a labs id, then top recordings of neighbours
        for r in saved[:80]:
            d = await describe(r["mbid"], "playlist-like")
            if d:
                playlist.append(d)
        near = {}
        for m in list(seeds)[:20]:
            rows = await data.labs_get("similar-artists", artist_mbids=m, algorithm=ALGORITHM)
            near.update(
                {n["artist_mbid"]: n["name"] for n in rng.sample(rows[:30], min(3, len(rows)))}
            )
        token = settings.listenbrainz_token
        for m in list(near)[:40]:
            body = await lb_top(client, token, m)
            if body:
                top = sorted(body, key=lambda x: -(x.get("total_listen_count") or 0))[:10]
                for rec in rng.sample(top, min(1, len(top))):
                    c = (await data.canonical_rows([rec["recording_mbid"]]))[0]
                    d = await describe(c["canonical_recording_mbid"], "playlist-like", band_of(1))
                    if d:
                        playlist.append(d)
        # frame 2 (stress): tail ranks, MusicBrainz-only ids, labs/MusicBrainz disagreements
        names = {}
        for name in FRAME:
            found = await resolve_artist(data, name)
            exact = [c for c in found["choices"] if c["name"].casefold() == name.casefold()]
            if exact:
                names[exact[0]["mbid"]] = name
        for m in list(names):
            body = await lb_top(client, token, m)
            if not body:
                continue
            top = sorted(body, key=lambda x: -(x.get("total_listen_count") or 0))
            tail = top[100:]
            for rec in rng.sample(tail, min(5, len(tail))):
                c = (await data.canonical_rows([rec["recording_mbid"]]))[0]
                d = await describe(c["canonical_recording_mbid"], "stress", 101)
                if d:
                    stress.append(d)
    keep_p = [d for d in playlist if d["labs"] or d["mb"]]
    keep_s = [d for d in stress if d["mb"] and not d["labs"] or d["disagree"] or d["labs"]]
    rng.shuffle(keep_p)
    rng.shuffle(keep_s)
    # a disagreement gives two ids (one per side); everything else one
    items = []
    for d in keep_p + keep_s:
        sides = (
            ["labs", "musicbrainz"] if d["disagree"] else ["labs" if d["labs"] else "musicbrainz"]
        )
        for side in sides:
            items.append(
                {
                    "mbid": d["mbid"],
                    "frame": d["frame"],
                    "stratum": f"{d['frame']}/{d['source']}",
                    "side": side,
                }
            )
    p_items = [i for i in items if i["frame"] == "playlist-like"]
    s_items = [i for i in items if i["frame"] == "stress"]
    n_play, n_stress = frame_split(ROUND)
    rounds = []
    for r in range(3):  # round 3 exists only if the owner asks for it
        rounds.append(
            p_items[r * n_play : (r + 1) * n_play] + s_items[r * n_stress : (r + 1) * n_stress]
        )
    out = [dict(i, round=n + 1) for n, lst in enumerate(rounds) for i in lst]
    audit_dir().mkdir(parents=True, exist_ok=True)
    (audit_dir() / "sample.json").write_text(json.dumps({"seed": SEED, "created": datetime.now().isoformat(), "items": out}, indent=1))  # fmt: skip
    print("items per round:", dict(Counter(i["round"] for i in out)))
    print("per round and frame:", dict(Counter((i["round"], i["frame"]) for i in out)))
    print("per stratum:", dict(Counter(i["stratum"] for i in out)))


def round_items(n):
    data = json.loads((audit_dir() / "sample.json").read_text())["items"]
    return [i for i in data if i["round"] == n]


async def live(args):
    settings = Settings.load()
    store = Store(settings.data_dir, Vault(settings.key_file))
    registry = Registry(store, settings.spotify_data_ttl_days)
    quota = Quota.open(settings.data_dir)
    quota.default_source = "stage-audit"
    items = []
    for i in round_items(args.n):
        best = [m for m in registry.maps(i["mbid"]) if m["source_kind"] == "third-party" and m["spotify_id"] and m["how"] == ("labs" if i["side"] == "labs" else "musicbrainz-url")]  # fmt: skip
        if best:
            items.append({**i, "_id": best[0]["spotify_id"]})
    units = {"tracks": len(items)}
    info = quota.project_by_group(units)
    print(
        f"round {args.n}: {len(items)} ids -> {-(-len(items) // 50)} requests of GET /tracks = {len(items)} units"
    )
    print(
        "verdicts:", {g: v["verdict"] for g, v in info["groups"].items()}, "| gate:", info["gate"]
    )
    if args.plan:
        return 0
    from playlist_garden.compliance import check, critical_failures, report

    results = check(settings, store, registry, quota)
    if critical_failures(results):
        print(report(settings, results))
        print("Refused: compliance-check has a critical FAIL. Nothing was sent.")
        return 3
    if not store.get("token") or quota.block() or info["gate"] in ("likely exceeds", "blocked"):
        print(
            "Refused (not connected, blocked, or the meter says likely exceeds). Nothing was sent."
        )
        return 3
    os.environ["ALLOW_LIVE_SPOTIFY"] = "1"
    started = datetime.now().timestamp()
    outcomes = []
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            spotify = Spotify(settings, store, client, quota=quota, live_only=True)
            sent = 0
            for start in range(0, len(items), 50):
                batch = items[start : start + 50]
                got = await spotify.call(
                    "GET", "/tracks", params={"ids": ",".join(i["_id"] for i in batch)}
                )
                sent += 1
                rows = quota.rows(since=started)
                if len(rows) != sent or any(r["status"] != 200 for r in rows):
                    raise ProviderError(
                        "The ledger and the requests sent disagree, or a request failed."
                    )
                by = {}
                for d in got.get("tracks", []):
                    if d:
                        by[d["id"]] = (candidate_from(d), bool(d.get("linked_from")))
                        if d.get("linked_from", {}).get("id"):
                            by[d["linked_from"]["id"]] = (candidate_from(d), True)
                for i in batch:
                    cand, linked = by.get(i["_id"], (None, False))
                    known = registry.recording(i["mbid"]) or {}
                    rec = Recording(known.get("title") or "", [known.get("credit_name") or ""], known.get("length_ms") or None, known.get("isrcs") or [])  # fmt: skip
                    cat = classify(cand, rec, linked)
                    outcomes.append({"item": i, "category": cat, "cand": cand, "rec": rec})
                    status = {"confirmed-isrc": "confirmed-isrc", "confirmed-metadata": "confirmed-metadata", "unplayable": "unplayable", "not-found": "mismatch"}.get(cat, "mismatch")  # fmt: skip
                    registry.set_map(i["mbid"], i["_id"], "labs" if i["side"] == "labs" else "musicbrainz-url", status, audit=True)  # fmt: skip
                await asyncio.sleep(1.0)
    except ProviderError as exc:
        print(f"STOPPED: {exc}")
        return 4
    finally:
        os.environ.pop("ALLOW_LIVE_SPOTIFY", None)
    report_round(args.n, outcomes, quota.rows(since=started), store, settings)
    return 0


def report_round(n, outcomes, ledger, store, settings):
    cats = [o["category"] for o in outcomes]
    print("\ncategories:", {c: cats.count(c) for c in CATEGORIES})
    for frame in ("playlist-like", "stress", "ALL (not a headline)"):
        mine = [
            o["category"]
            for o in outcomes
            if frame.startswith("ALL") or o["item"]["frame"] == frame
        ]
        r = rates(mine)
        print(f"{frame:22} n={r['n']:3} hard {r['hard']} ({r['hard_rate']:.1%}, 95% {r['hard_ci'][0]:.1%}-{r['hard_ci'][1]:.1%})  soft {r['soft']} ({r['soft_rate']:.1%}, 95% {r['soft_ci'][0]:.1%}-{r['soft_ci'][1]:.1%})")  # fmt: skip
    print(
        "units used:",
        sum(r["units"] for r in ledger if r["counted"]),
        "from",
        len(ledger),
        "requests",
    )
    print("non-confirmed (MBID, category, numeric deltas):")
    for o in outcomes:
        if not o["category"].startswith("confirmed"):
            print(" ", o["item"]["mbid"], o["category"], deltas(o["cand"], o["rec"]))
    hard = sum(
        1 for c in cats if c in ("different-artist", "same-artist-different-song", "not-found")
    )
    print(f"\nrecommendation: {'STOP EARLY: hard errors are frequent (5 or more); talk first.' if hard >= 5 else 'hard errors are few; continue with the next round if you agree.'}")  # fmt: skip
    confirmed = [o for o in outcomes if o["category"].startswith("confirmed")]
    sample = random.Random(SEED).sample(confirmed, min(15, len(confirmed)))
    lines = []
    for label, group in (
        ("NOT CONFIRMED", [o for o in outcomes if o not in confirmed]),
        ("CONFIRMED (random 15)", sample),
    ):
        lines.append(f"## {label}: {len(group)}")
        for o in group:
            c, rec = o["cand"], o["rec"]
            sp = (
                f"{', '.join(c.artists)} - {c.name} ({c.duration_ms // 1000}s)"
                if c
                else "(nothing)"
            )
            lines.append(f"{o['category']:28} {o['item']['mbid']} side {o['item']['side']} {o['item']['stratum']}\\n  MusicBrainz: {', '.join(rec.artists)} - {rec.title} ({(rec.length_ms or 0) // 1000}s)\\n  Spotify:     {sp}")  # fmt: skip
    path = ReviewFiles(settings.data_dir, store.vault, settings.review_file_ttl_hours).write(f"audit-round-{n}", "\n".join(lines))  # fmt: skip
    print(f"labelled side-by-side report saved ENCRYPTED: pixi run review show {path.stem} (interactive terminal only)")  # fmt: skip


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["sample", "plan", "live"])
    ap.add_argument("n", nargs="?", type=int, default=1)
    args = ap.parse_args()
    args.plan = args.mode == "plan"
    if args.mode == "sample":
        asyncio.run(build_sample(args))
        return 0
    return asyncio.run(live(args))


if __name__ == "__main__":
    sys.exit(main())
