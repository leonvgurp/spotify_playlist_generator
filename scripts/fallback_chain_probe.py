"""Step 3.2: what a fallback chain over the permitted algorithm strings would add. Read-only
measurement on taste1: neighbour counts per string, pinned vs fused, extra calls. Public data."""

import asyncio
import re

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import LABS, OpenData
from playlist_garden.scoring import rrf
from playlist_garden.walk import ALGORITHM

SEEDS = {
    "Olivia Rodrigo": ["the cure", "drivers license", "bad idea right?", "get him back!"],
    "Chappell Roan": ["expectations", "pink pony club", "hot to go!"],
    "sombr": ["homewrecker", "my body isnt ready", "back to friends", "undressed"],
    "Sabrina Carpenter": ["manchild", "please please please"],
}
THIN = 10


async def permitted(client, endpoint, param):
    r = await client.get(
        f"{LABS}/{endpoint}/json",
        params={param: "0" * 8 + "-0000-0000-0000-" + "0" * 12, "algorithm": "x"},
    )
    return re.findall(r"&#39;([^&]+)&#39;", r.text.split("permitted:")[1].split("(type=")[0])


def short(a):
    return (
        re.sub(r"_threshold_\d+_limit_\d+_skip_\d+", "", a)
        .replace("session_based_", "")
        .replace("_session_300", "")
    )


async def main():
    s = Settings.load()
    async with httpx.AsyncClient(timeout=30) as client:
        data = OpenData(client, contact=s.open_data_contact)
        art_algos = await permitted(client, "similar-artists", "artist_mbids")
        rec_algos = await permitted(client, "similar-recordings", "recording_mbids")
        print(f"permitted: {len(art_algos)} artist strings, {len(rec_algos)} recording strings")
        pin_rec = next(a for a in rec_algos if a == ALGORITHM)
        extra_calls = 0
        print("\n## artists (pinned first; fallback when < %d)" % THIN)
        for name in SEEDS:
            res = await data.mb("artist", query=f'artist:"{name}"', limit=1)
            mbid = res["artists"][0]["id"]
            counts, lists = {}, {}
            for a in art_algos:
                rows = await data.labs_get("similar-artists", artist_mbids=mbid, algorithm=a)
                lists[a] = rows
                counts[a] = len(rows)
            pinned = lists[ALGORITHM]
            thin = len(pinned) < THIN
            fused = rrf(
                [{r["artist_mbid"]: r["score"] for r in lists[a]} for a in art_algos if lists[a]]
            )
            if thin:
                extra_calls += len(art_algos) - 1
            overlap = len(
                {r["artist_mbid"] for r in pinned[:30]}
                & set(sorted(fused, key=fused.get, reverse=True)[:30])
            )
            print(
                f"  {name:18} pinned {len(pinned):3} thin={thin!s:5} | per string "
                + ", ".join(f"{short(a)}={counts[a]}" for a in art_algos)
                + f" | fused {len(fused)} | top-30 overlap pinned vs fused {overlap}"
            )
        print("\n## recordings")
        for name, songs in SEEDS.items():
            rows = await data.acr_lookup([(name, t) for t in songs])
            canon = await data.canonical([r["recording_mbid"] if r else "" for r in rows])
            for t, c in zip(songs, canon):
                if not c:
                    print(f"  {name} / {t}: not found")
                    continue
                lists = {}
                for a in rec_algos:
                    lists[a] = await data.labs_get(
                        "similar-recordings", recording_mbids=c, algorithm=a
                    )
                pinned = lists[pin_rec]
                thin = len(pinned) < THIN
                fused = rrf(
                    [
                        {r["recording_mbid"]: r["score"] for r in lists[a]}
                        for a in rec_algos
                        if lists[a]
                    ]
                )
                if thin:
                    extra_calls += len(rec_algos) - 1
                print(
                    f"  {name[:12]:12} {t[:20]:20} pinned {len(pinned):3} thin={thin!s:5} | "
                    + ", ".join(f"{short(a)}={len(lists[a])}" for a in rec_algos)
                    + f" | fused {len(fused)}"
                )
        print(
            f"\nextra labs calls the chain would make for taste1's seeds and songs: {extra_calls}"
        )


asyncio.run(main())
