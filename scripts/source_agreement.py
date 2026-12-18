"""Consistency across the ListenBrainz views of one seed. Print only; no quality judgement.

IMPORTANT: ListenBrainz similarity, lb-radio and recording-neighbour artists are all built from
the same ListenBrainz listener population. Agreement between them shows consistency across
algorithms on the same listeners, NOT independent confirmation.

Overlap is by MBID. Similarity is ranked, so its top 30 is meaningful. lb-radio is a random
sample with no order, and the recording-neighbour artists are ranked by their best song score;
so the table reports, for each ordered pair (X -> Y), how many of X's top 30 appear anywhere in
Y's list. lb-radio's top 30 is its 30 most frequently returned artists (ties arbitrary).

  pixi run python scripts/source_agreement.py --set taste1
"""

import argparse
import asyncio
import sys
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).parent))
from eval_generation import OUT, seeds  # noqa: E402

from playlist_garden.config import Settings  # noqa: E402
from playlist_garden.generate import generate  # noqa: E402
from playlist_garden.lbapi import LBApi  # noqa: E402
from playlist_garden.models import OpenRequest  # noqa: E402
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter  # noqa: E402
from playlist_garden.popularity import ListenBrainzPopularity  # noqa: E402
from playlist_garden.scoring import song_distribution  # noqa: E402
from playlist_garden.walk import WalkData  # noqa: E402

TASTE1 = (
    "Olivia Rodrigo:the cure|drivers license|bad idea right?|get him back!; "
    "Chappell Roan:expectations|pink pony club|hot to go!; "
    "sombr:homewrecker|my body isnt ready|back to friends|undressed; "
    "Sabrina Carpenter:manchild|please please please"
)
SETS = {
    "taste1": TASTE1,
    "taste2": "Avenged Sevenfold; Machine Head; Slipknot; Architects; Korn; Evanescence; "
    "Within Temptation; Nightwish",
    "recent": "sombr; Olivia Rodrigo; Chappell Roan; Sabrina Carpenter; Benson Boone; "
    "Gracie Abrams; Role Model",
}
VIEWS = ("similarity", "lb-radio", "recording-neighbours")


def views(walk: WalkData, info):
    out = {}
    lists = walk.sources.get(info.mbid, {})
    out["similarity"] = [
        i.mbid for i in sorted(lists.get("similarity", []), key=lambda i: -i.score)
    ]
    out["lb-radio"] = [
        i.mbid for i in sorted(lists.get("lb-radio", []), key=lambda i: (-i.score, i.mbid))
    ]
    best = {}
    for song in walk.songs.values():
        if song.seed_key == info.key and song.neighbours:
            for artist, score in song_distribution(song).items():
                best[artist] = max(best.get(artist, 0.0), score)
    out["recording-neighbours"] = sorted(best, key=lambda a: (-best[a], a))
    out["recording-neighbours"] = [a for a in out["recording-neighbours"] if a != info.mbid]
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--set", default="taste1,taste2,recent")
    args = ap.parse_args()
    settings = Settings.load()
    cache, limiter = DiskCache(OUT / "eval_cache.sqlite3"), RateLimiter(1.05)
    print(__doc__.split("Overlap")[0].strip())
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for name in args.set.split(","):
            metrics = Metrics()
            data = OpenData(
                client, metrics, cache=cache, contact=settings.open_data_contact, mb_limiter=limiter
            )
            lb = LBApi(client, metrics, settings.open_data_contact)
            token = settings.listenbrainz_token
            pop = (
                ListenBrainzPopularity(client, token, cache=cache, metrics=metrics)
                if token
                else None
            )
            req = OpenRequest(
                seeds=seeds(*[s.strip() for s in SETS[name].split(";")]),
                mode="combined", count=30, length_mode="total",
                sources=["similarity", "lb-radio"],  # lb-radio for EVERY seed, for the comparison
            )  # fmt: skip
            doc = await generate(data, req, popularity=pop, lb=lb)
            walk = WalkData.model_validate(doc["snapshot"]["walk"])
            print(
                f"\n## {name}  (generation: combined, sources similarity + lb-radio for every seed)"
            )
            print(
                f"  lb API: {sum(lb.calls.values())} calls, paced wait {lb.wait_s:.1f}s, events {dict(lb.events) or 'none'}"
            )
            single = []
            for info in walk.seeds.values():
                if not info.mbid:
                    print(f"  {info.name}: not found in MusicBrainz")
                    continue
                v = views(walk, info)
                counts = {k: len(x) for k, x in v.items()}
                print(
                    f"\n  {info.name}: neighbours "
                    + ", ".join(f"{k}={n}" for k, n in counts.items())
                )
                for a in VIEWS:
                    for b in VIEWS:
                        if a == b or not v[a] or not v[b]:
                            continue
                        hit = len(set(v[a][:30]) & set(v[b]))
                        print(f"    top {min(30, len(v[a]))} of {a:22} found in {b:22}: {hit}")
                served = [k for k, n in counts.items() if n]
                if len(served) <= 1:
                    single.append((info.name, served))
            body = [r for r in doc["tracks"] if not r["locked"] and not r["reserve"]]
            multi = sum(1 for r in body if r["supported_by_source_count"] >= 2)
            print(
                f"\n  picks supported by 2+ sources: {multi}; by 1: {len(body) - multi}; of {len(body)} selected"
            )
            print(f"  seeds served by one source or none: {single or 'none'}")


if __name__ == "__main__":
    asyncio.run(main())
