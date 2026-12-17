"""Compare the labs similar-recordings / similar-artists algorithm strings on a few seeds."""

import asyncio
import re

import httpx

from playlist_garden.open_data import LABS, USER_AGENT, OpenData

SEEDS = [
    ("Radiohead", "Creep"),
    ("Portishead", "Glory Box"),
    ("Khruangbin", "Maria También"),
    ("Slowdive", "When the Sun Hits"),
    ("Fela Kuti", "Water No Get Enemy"),
]


async def algorithms(client):
    r = await client.get(
        f"{LABS}/similar-recordings/json",
        headers={"User-Agent": USER_AGENT},
        params={"recording_mbids": "00000000-0000-0000-0000-000000000000", "algorithm": "x"},
    )
    return re.findall(r"&#39;([^&]+)&#39;", r.text.split("permitted:")[1].split("(type=")[0])


async def main():
    async with httpx.AsyncClient(timeout=30) as client:
        data = OpenData(client)
        algos = await algorithms(client)
        print(len(algos), "algorithms")
        rows = await data.acr_lookup(SEEDS)
        canon = await data.canonical([r["recording_mbid"] for r in rows if r])
        top = {}
        for (artist, song), c in zip(SEEDS, canon):
            print(f"\n## seed {artist} - {song} canonical={c}")
            for algo in algos:
                result = await data.labs_get(
                    "similar-recordings", recording_mbids=c, algorithm=algo
                )
                top[(c, algo)] = [r["recording_mbid"] for r in result]
                short = re.sub(r"_threshold_15_limit_50_skip_30", "", algo)
                names = "; ".join(
                    f"{r['artist_credit_name']} - {r['recording_name']}" for r in result[:4]
                )
                scores = [r["score"] for r in result]
                no_mbid = sum(1 for r in result if not r.get("artist_credit_mbids"))
                print(
                    f"- {short}\n    n={len(result)} score {min(scores, default=0)}..{max(scores, default=0)}"
                    f" no-artist-mbid={no_mbid}\n    {names}"
                )
        print("\n## top-50 overlap with the 9000-day algorithm (mean over seeds)")
        base = next(a for a in algos if "days_9000" in a)
        for algo in algos:
            vals = []
            for _, c in zip(SEEDS, canon):
                a, b = set(top[(c, algo)][:50]), set(top[(c, base)][:50])
                vals.append(len(a & b) / max(1, len(a | b)))
            print(f"  {algo[:70]}: {sum(vals) / len(vals):.2f}")


asyncio.run(main())
