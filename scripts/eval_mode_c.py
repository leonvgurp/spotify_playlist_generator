"""Compare mode c strategies: one blended centroid vs per-seed merge (sqrt and 1/x discounting).

Spotify-free (MusicBrainz + labs only, MusicBrainz cache kept). Prints, per seed set, the top
artists under each strategy and the share whose tag cosine to their best seed is at least the
floor, then the final song lists for centroid vs per-seed.
"""

import argparse
import asyncio
import time
from pathlib import Path

import httpx

from playlist_garden import scoring
from playlist_garden.config import Settings
from playlist_garden.generate import generate
from playlist_garden.models import OpenRequest, SeedInput
from playlist_garden.open_data import DiskCache, OpenData, RateLimiter
from playlist_garden.scoring import (
    cosine,
    params_for,
    rank_slots,
    relevance_ex,
    shortlist,
    tag_vector,
    usable_seeds,
)
from playlist_garden.walk import BeamWalk

SETS = {
    "tight (trip-hop)": ["Portishead", "Massive Attack", "Tricky", "Morcheeba"],
    "niche drone/psych": ["Gnod", "Bardo Pond", "Grails", "Yellow Swans", "Sunn O)))"],
    "mixed": ["Taylor Swift", "Nirvana", "Portishead", "Blur"],
    "sparse": ["Watter", "Anthroprophh", "Rope Sect", "caroline", "Dele Sosimi"],
}
# The centroid strategy was measured against these and removed (it lost on every set). Its
# results are in the commit history and the report; only the discount variants remain.
VARIANTS = [("per-seed sqrt", "per_seed", 0.5), ("per-seed 1/x", "per_seed", 1.0)]


def best_seed_cos(walk, artist):
    mine = tag_vector(walk.tags.get(artist, []))
    if not mine:
        return None
    vals = [
        cosine(mine, tag_vector(walk.tags[i.mbid]))
        for i in usable_seeds(walk)
        if walk.tags.get(i.mbid)
    ]
    return max(vals) if vals else None


def coherence(walk, artists, floor):
    cos = [best_seed_cos(walk, a) for a in artists]
    known = [c for c in cos if c is not None]
    above = sum(c >= floor for c in known)
    return above, len(known), len(cos) - len(known)


async def artist_level(data, name, seeds, floor, n=30):
    print(f"\n=== {name}: artist ranking (top {n}), seeds {[s.name for s in seeds]}")
    walk = await BeamWalk(data).run(seeds, "outside", 25, songs=False)
    rows = {}
    for label, method, beta in VARIANTS:
        scoring.OUTSIDE_BETA, scoring.OUTSIDE_FLOOR = beta, floor
        req = OpenRequest(seeds=seeds, mode="outside", count=n)
        params = params_for(req)
        res = relevance_ex(walk, params, n)
        await BeamWalk(data).fetch_tags(res.shortlist + shortlist(res.rel, 60), walk)
        res = relevance_ex(walk, params, n)
        tags = {a: tag_vector(t) for a, t in walk.tags.items() if t}
        rel = {a: v for a, v in res.rel.items() if walk.names.get(a)}
        slots = rank_slots(
            rel,
            tags,
            params.gamma,
            params.lam,
            1,
            n,
            params.seed,
            bonus={a: 1.0 for a in res.protected},
        )
        artists = [a for a, _, _ in slots]
        # measure fairly: every listed artist gets tags first, so none is merely "unknown"
        await BeamWalk(data).fetch_tags(artists, walk)
        above, known, unknown = coherence(walk, artists, floor)
        rows[label] = artists
        print(
            f"  [{label}] coherent {above}/{known} tagged (+{unknown} untagged); "
            f"{len(res.protected)} protected"
        )
        print("    " + "; ".join(walk.names.get(a, a) for a in artists[:20]))
        for note in res.notes:
            print("    NOTE:", note)
    return walk


async def song_level(data, name, seeds, floor, count):
    print(f"\n=== {name}: final songs (count {count})")
    for label, method, beta in VARIANTS:
        scoring.OUTSIDE_BETA, scoring.OUTSIDE_FLOOR = beta, floor
        req = OpenRequest(seeds=seeds, mode="outside", count=count)
        started = time.perf_counter()
        doc = await generate(data, req)
        walk_artists = [
            r["artist_mbid"] for r in doc["tracks"] if not r["reserve"] and not r["locked"]
        ]
        from playlist_garden.walk import WalkData

        walk = WalkData.model_validate(doc["snapshot"]["walk"])
        await BeamWalk(data).fetch_tags(walk_artists, walk)  # judge every pick, not just some
        above, known, unknown = coherence(walk, walk_artists, floor)
        gaps = doc["snapshot"]["funnel"]["no_confident_picks"]
        picked = [r for r in doc["tracks"] if not r["reserve"] and not r["locked"]]
        low = sum(any("low_confidence" in f for f in r["flags"]) for r in picked)
        print(
            f"  [{label}] {time.perf_counter() - started:.0f}s; {len(picked)} picks, coherent "
            f"{above}/{known} (+{unknown} untagged); LOW-CONF {low}; artists with no confident "
            f"picks {len(gaps)}; notices {len(doc['snapshot']['notices'])}"
        )
        for r in doc["tracks"]:
            if not r["reserve"]:
                print(f"    {r['rank']:>2} {r['artist'][:26]:26s} {r['title'][:36]}")


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--floor", type=float, default=0.15)
    ap.add_argument("--count", type=int, default=20)
    ap.add_argument("--sets", default=",".join(SETS))
    ap.add_argument("--songs", action="store_true", help="also print final song lists")
    args = ap.parse_args()
    contact = Settings.load().open_data_contact
    cache, limiter = DiskCache(Path("data/benchmark/eval/eval_cache.sqlite3")), RateLimiter(1.05)
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        data = OpenData(client, cache=cache, contact=contact, mb_limiter=limiter)
        for name in args.sets.split(","):
            seeds = [SeedInput(name=n) for n in SETS[name]]
            await artist_level(data, name, seeds, args.floor)
            if args.songs:
                await song_level(
                    OpenData(client, cache=cache, contact=contact, mb_limiter=limiter),
                    name,
                    seeds,
                    args.floor,
                    args.count,
                )


if __name__ == "__main__":
    asyncio.run(main())
