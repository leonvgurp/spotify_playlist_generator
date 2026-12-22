"""One-off Spotify ID audit. SAFE TO DELETE after use (with src/playlist_garden/audit.py).

  pixi run python scripts/spotify_id_audit.py sample      # no Spotify: build and describe the sample
  pixi run python scripts/spotify_id_audit.py plan        # what the live run would call, units, verdicts
  pixi run python scripts/spotify_id_audit.py live        # ONLY after "go audit": batches of 50
  pixi run python scripts/spotify_id_audit.py live --show-labels   # run this yourself; see below

Sample: about 50 non-locked rows with a labs id from saved generations, plus recordings from a
wider frame (about 25 artists across genres and eras, two ListenBrainz neighbours each, and
recordings at random ranks from top-recordings-for-artist). Strata: popularity band x id source.

Live: GET /tracks?ids= in batches of 50, with pauses; stops on any 429, 401, 403, 5xx or when the
ledger and the requests sent disagree. Each id is judged in code against MusicBrainz. NO automatic
decision: the report lists every non-confirmed case and some confirmed ones. Spotify titles go to
data/audit/report-labels.txt only; they are printed with --show-labels, which you should run
yourself (Spotify's Terms bar feeding Spotify Content to AI development tools).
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

from playlist_garden.audit import BANDS, CATEGORIES, SOURCES, band_of, classify, id_source, select
from playlist_garden.config import Settings
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter
from playlist_garden.providers import ProviderError, Spotify
from playlist_garden.quota import Quota
from playlist_garden.resolve_inputs import resolve_artist
from playlist_garden.spotify_pick import Recording, candidate_from
from playlist_garden.store import Store

SEED = 42
AUDIT = Path("data/audit")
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


async def build_sample(args):
    settings = Settings.load()
    rng = random.Random(SEED)
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        cache = DiskCache(settings.data_dir / "musicbrainz_cache.sqlite3")
        data = OpenData(client, Metrics(), cache=cache, contact=settings.open_data_contact, mb_limiter=RateLimiter(1.05))  # fmt: skip
        from playlist_garden.lbapi import USER_AGENT

        saved = saved_rows()
        print(f"saved generations: {len(saved)} non-locked rows with a labs id")
        recs = []  # (mbid, artist name, rank in artist's listens, origin)
        token = settings.listenbrainz_token
        artists = {}
        for name in FRAME:
            found = await resolve_artist(data, name)
            exact = [c for c in found["choices"] if c["name"].casefold() == name.casefold()]
            if exact:
                artists[exact[0]["mbid"]] = name
        for m, name in list(artists.items()):
            near = await data.labs_get(
                "similar-artists", artist_mbids=m, algorithm=data_algorithm()
            )
            for n in rng.sample(near[:30], min(2, len(near))):
                artists.setdefault(n["artist_mbid"], n["name"])
        print(f"frame artists: {len(artists)}")
        for m, name in artists.items():
            r = await client.get(f"https://api.listenbrainz.org/1/popularity/top-recordings-for-artist/{m}", headers={"Authorization": f"Token {token}", "User-Agent": USER_AGENT})  # fmt: skip
            await asyncio.sleep(0.4)
            if r.status_code != 200:
                continue
            top = sorted(r.json(), key=lambda x: -(x.get("total_listen_count") or 0))
            ranks = set()
            for lo, hi in ((1, 10), (11, 100), (101, len(top))):
                span = [k for k in range(lo, min(hi, len(top)) + 1)]
                ranks.update(rng.sample(span, min(2, len(span))) if span else [])
            recs += [(top[k - 1]["recording_mbid"], name, k, "frame") for k in sorted(ranks)]
        canon = await data.canonical_rows([m for m, *_ in recs])
        canon_of = {c["recording_mbid"]: c["canonical_recording_mbid"] for c in canon if c}
        labs = dict(zip([canon_of.get(m, m) for m, *_ in recs], await data.spotify_ids([canon_of.get(m, m) for m, *_ in recs])))  # fmt: skip
        pool = []
        for m, name, rank, origin in recs[: args.mb_cap]:
            c = canon_of.get(m, m)
            try:
                rec = await data.mb(f"recording/{c}", inc="url-rels+isrcs+artist-credits")
            except ProviderError:
                continue  # a merged or removed MBID: skip it
            f, ids = facts(rec), mb_ids(rec)
            labs_id = (labs.get(c) or [None])[0]
            pool.append({"mbid": c, "band": band_of(rank), "rank_in_artist": rank, "origin": origin, "labs_id": labs_id, "mb_ids": ids, "id_source": id_source(labs_id, ids), **f})  # fmt: skip
        for r in saved[:50]:
            rec = await data.mb(
                f"recording/{r['recording_mbid']}", inc="url-rels+isrcs+artist-credits"
            )
            ids = mb_ids(rec)
            pool.append({"mbid": r["recording_mbid"], "band": "saved", "rank_in_artist": 0, "origin": "saved", "labs_id": r["spotify_id"], "mb_ids": ids, "id_source": id_source(r["spotify_id"], ids), **facts(rec)})  # fmt: skip
    chosen = select(pool, SEED)
    items = []
    for c in chosen:
        ids = [c["labs_id"]] if c["labs_id"] else []
        ids += [i for i in c["mb_ids"] if i not in ids][
            : 1 if c["id_source"] != "both-disagree" else 2
        ]
        for i in ids or [None]:
            items.append({**c, "spotify_id": i, "tested_from": "labs" if i == c["labs_id"] else "musicbrainz"})  # fmt: skip
    AUDIT.mkdir(parents=True, exist_ok=True)
    (AUDIT / "sample.json").write_text(json.dumps({"seed": SEED, "created": datetime.now().isoformat(), "items": items}, indent=1))  # fmt: skip
    describe(pool, items)


def data_algorithm():
    from playlist_garden.walk import ALGORITHM

    return ALGORITHM


def saved_rows():
    """Non-locked selected rows with a labs id: saved generations plus the evaluation outputs."""
    rows, seen = [], set()
    docs = []
    store = Store(Settings.load().data_dir)
    with store.connect() as db:
        docs += [json.loads(raw) for (raw,) in db.execute("SELECT document FROM generations")]
    for path in sorted(Path("data/benchmark/eval").glob("*.json")):
        try:
            docs.append(json.loads(path.read_text()))
        except ValueError:
            pass
    for d in docs:
        for r in d.get("tracks", []) if isinstance(d, dict) else []:
            if r.get("spotify_id") and not r.get("locked") and not r.get("reserve") and r.get("recording_mbid") and r["recording_mbid"] not in seen:  # fmt: skip
                seen.add(r["recording_mbid"])
                rows.append(r)
    random.Random(SEED).shuffle(rows)
    return rows


def describe(pool, items):
    print("\nlabs vs MusicBrainz, whole candidate pool (free of Spotify quota):")
    for src in SOURCES:
        n = sum(1 for c in pool if c["id_source"] == src)
        print(f"  {src:15} {n}")
    both = [c for c in pool if c["labs_id"] and c["mb_ids"]]
    if both:
        print(f"  where both have an id: agree {sum(1 for c in both if c['labs_id'] in c['mb_ids'])} of {len(both)}")  # fmt: skip
    print("labs coverage by popularity band (candidates with a labs id / all):")
    for band in (*BANDS, "saved"):
        mine = [c for c in pool if c["band"] == band]
        if mine:
            print(f"  {band:6} {sum(1 for c in mine if c['labs_id'])}/{len(mine)}")
    strata = Counter((i["band"], i["id_source"]) for i in items)
    print(f"selected {len(items)} ids to test; per stratum:", dict(sorted(strata.items())))
    ids = [i for i in items if i["spotify_id"]]
    print(f"live cost: {len(ids)} ids -> {-(-len(ids) // 50)} calls of GET /tracks = {len(ids)} units (1 per id)")  # fmt: skip


async def live(args):
    path = AUDIT / "sample.json"
    items = [i for i in json.loads(path.read_text())["items"] if i["spotify_id"]]
    settings = Settings.load()
    store, quota = Store(settings.data_dir), Quota.open(settings.data_dir)
    units = {"tracks": len(items)}
    info = quota.project_by_group(units)
    print("planned:", units, "| verdicts:", {g: v["verdict"] for g, v in info["groups"].items()}, "| gate:", info["gate"])  # fmt: skip
    if args.plan:
        return 0
    if not store.get("token") or quota.block() or info["gate"] in ("likely exceeds", "blocked"):
        print(
            "Refused (not connected, blocked, or the meter says likely exceeds). Nothing was sent."
        )
        return 3
    os.environ["ALLOW_LIVE_SPOTIFY"] = "1"
    started = datetime.now().timestamp()
    results = []
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            spotify = Spotify(settings, store, client, quota=quota, live_only=True)
            sent = 0
            for start in range(0, len(items), 50):
                batch = items[start : start + 50]
                got = await spotify.call("GET", "/tracks", params={"ids": ",".join(i["spotify_id"] for i in batch)})  # fmt: skip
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
                    cand, linked = by.get(i["spotify_id"], (None, False))
                    rec = Recording(i["title"], i["artists"], i["length_ms"], i["isrcs"])
                    results.append(
                        {"item": i, "category": classify(cand, rec, linked), "cand": cand}
                    )
                await asyncio.sleep(1.0)
    except ProviderError as exc:
        print(f"STOPPED: {exc}")
        return 4
    finally:
        os.environ.pop("ALLOW_LIVE_SPOTIFY", None)
    report(results, quota.rows(since=started), args.show_labels)
    return 0


def report(results, ledger, show_labels):
    by_cat = Counter(r["category"] for r in results)
    print("\ncategories:", {c: by_cat.get(c, 0) for c in CATEGORIES})
    print("per stratum (band, id source): " + str({k: dict(Counter(r["category"] for r in results if (r["item"]["band"], r["item"]["id_source"]) == k)) for k in sorted({(r["item"]["band"], r["item"]["id_source"]) for r in results})}))  # fmt: skip
    print(
        "units used:",
        sum(r["units"] for r in ledger if r["counted"]),
        "from",
        len(ledger),
        "requests",
    )
    confirmed = [r for r in results if r["category"].startswith("confirmed")]
    odd = [r for r in results if not r["category"].startswith("confirmed")]
    sample = random.Random(SEED).sample(confirmed, min(15, len(confirmed)))
    lines = []
    for label, group in (("NOT CONFIRMED", odd), ("CONFIRMED (random 15)", sample)):
        lines.append(f"\n## {label}: {len(group)}")
        for r in group:
            i, c = r["item"], r["cand"]
            sp = (
                f"{', '.join(c.artists)} - {c.name} ({c.duration_ms // 1000}s)"
                if c
                else "(nothing)"
            )
            lines.append(f"{r['category']:28} {i['mbid']} id from {i['tested_from']}, stratum {i['band']}/{i['id_source']}\n    MusicBrainz: {', '.join(i['artists'])} - {i['title']} ({(i['length_ms'] or 0) // 1000}s)\n    Spotify:     {sp}")  # fmt: skip
    text = "\n".join(lines)
    (AUDIT / "report-labels.txt").write_text(text)
    os.chmod(AUDIT / "report-labels.txt", 0o600)
    print(
        f"\nnon-confirmed cases: {len(odd)}; the labelled report is in {AUDIT / 'report-labels.txt'}"
    )
    if show_labels:
        print(text)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["sample", "plan", "live"])
    ap.add_argument("--mb-cap", type=int, default=320, help="most MusicBrainz lookups for the wider frame")  # fmt: skip
    ap.add_argument("--show-labels", action="store_true")
    args = ap.parse_args()
    args.plan = args.mode == "plan"
    if args.mode == "sample":
        asyncio.run(build_sample(args))
        return 0
    return asyncio.run(live(args))


if __name__ == "__main__":
    sys.exit(main())
