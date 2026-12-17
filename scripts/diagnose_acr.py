"""Why does a MusicBrainz single fail to map through labs acr-lookup? (Route B coverage)

Takes artists from saved evaluation snapshots, browses their singles (MusicBrainz cache kept),
sends them through ONE batched acr-lookup, samples the failures and classifies each:

  labs returned nothing           acr-lookup gave no row at all
  artist-credit mismatch          row title matches, but credited to another name (feat., VA, ...)
  homonym                         row title matches, same credit name, different artist MBID
  title mismatch (other song)     labs matched a different recording title
  title formatting (MB check)     MusicBrainz itself has no recording with that exact title for the
                                  artist (single named "X - EP", "Part 1", remix label...)
  missing in labs (MB has it)     MusicBrainz HAS the recording; labs acr did not map it

No Spotify. Output is for a human to judge; nothing is changed.
"""

import argparse
import asyncio
import json
import random
from collections import Counter
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.matching import normalized, title_key
from playlist_garden.open_data import DiskCache, OpenData, RateLimiter
from playlist_garden.proxies import single_candidates
from playlist_garden.walk import WalkData

EVAL = Path("data/benchmark/eval")


def artists_of(path, limit):
    walk = WalkData.model_validate(json.loads(path.read_text())["snapshot"]["walk"])
    seeds = {i.mbid for i in walk.seeds.values() if i.mbid}
    ids = [m for m in walk.hops if m not in seeds and walk.names.get(m)]
    return [(m, walk.names[m]) for m in ids[:limit]]


async def classify(data, mbid, name, single, row):
    title = single["title"]
    if not row:
        reason = "labs returned nothing"
    elif row.get("artist_mbids") and mbid in row["artist_mbids"]:
        return None  # not a failure on the artist side; maybe a title mismatch handled elsewhere
    elif title_key(row.get("recording_name", "")) != title_key(title):
        reason = "title mismatch (other song)"
    elif normalized(row.get("artist_credit_name", "")) == normalized(name):
        reason = "homonym"
    else:
        reason = "artist-credit mismatch"
    if reason in ("labs returned nothing", "title mismatch (other song)"):
        found = await data.mb(
            "recording",
            query=f'arid:{mbid} AND recording:"{title.replace(chr(34), "")}"',
            limit=3,
        )
        has = any(title_key(r["title"]) == title_key(title) for r in found.get("recordings", []))
        reason = "missing in labs (MB has it)" if has else "title formatting (MB check)"
    return reason


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--per-set", type=int, default=10)
    ap.add_argument("--artists", type=int, default=40)
    args = ap.parse_args()
    rng = random.Random(7)
    cache, limiter = DiskCache(EVAL / "eval_cache.sqlite3"), RateLimiter(1.05)
    contact = Settings.load().open_data_contact
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        data = OpenData(client, cache=cache, contact=contact, mb_limiter=limiter)
        sample = []
        for label, file in (
            ("mainstream", "mainstream-outside.json"),
            ("niche", "niche-outside.json"),
        ):
            cases = []
            for mbid, name in artists_of(EVAL / file, args.artists):
                window = (await single_candidates(data, mbid, 3))[0]
                cases += [(mbid, name, g) for g in window]
            rows = []
            for i in range(0, len(cases), 100):
                rows += await data.acr_lookup([(n, g["title"]) for _, n, g in cases[i : i + 100]])
            failures = [
                (m, n, g, r)
                for (m, n, g), r in zip(cases, rows)
                if not r or m not in (r.get("artist_mbids") or [])
            ]
            print(
                f"\n{label}: {len(cases)} singles looked up, {len(failures)} not mapped to this artist "
                f"({100 * len(failures) / max(1, len(cases)):.0f}%)"
            )
            rng.shuffle(failures)
            sample += [(label, *f) for f in failures[: args.per_set]]
        tally = Counter()
        print(f"\nSample of {len(sample)} failures:")
        for label, mbid, name, single, row in sample:
            reason = await classify(data, mbid, name, single, row)
            tally[reason] += 1
            got = (
                f"labs gave '{row['artist_credit_name']}' / '{row['recording_name']}'"
                if row
                else "labs gave nothing"
            )
            print(f"  [{label}] {name} - {single['title']!r}: {reason}\n      {got}")
        print("\nCauses:", dict(tally.most_common()))


if __name__ == "__main__":
    asyncio.run(main())
