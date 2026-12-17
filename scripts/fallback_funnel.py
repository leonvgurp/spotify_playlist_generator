"""Route-B fallback: unmatched-single funnel BEFORE (acr-lookup only) vs AFTER (non-song skip,
double-A split, recording-search rescue), on the same artists. MusicBrainz singles come from the
warm cache; labs is live. No Spotify, no token."""

import asyncio
import json
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter
from playlist_garden.picker import Funnel, RecordingPicker
from playlist_garden.walk import WalkData

EVAL = Path("data/benchmark/eval")
SETS = {"mainstream": "mainstream-outside.json", "niche": "niche-outside.json"}


def artists_of(path, limit=40):
    walk = WalkData.model_validate(json.loads(path.read_text())["snapshot"]["walk"])
    seeds = {i.mbid for i in walk.seeds.values() if i.mbid}
    return [(m, walk.names[m]) for m in walk.hops if m not in seeds and walk.names.get(m)][:limit]


async def run(client, cache, contact, artists, fallback):
    metrics = Metrics()
    data = OpenData(client, metrics, cache=cache, contact=contact, mb_limiter=RateLimiter(1.05))
    funnel = Funnel()
    picker = RecordingPicker(data, funnel, per_artist=3, fallback=fallback)
    for i in range(0, len(artists), 8):
        await picker.prepare(artists[i : i + 8], WalkData())
    return funnel, picker, metrics


async def main():
    contact = Settings.load().open_data_contact
    cache = DiskCache(EVAL / "eval_cache.sqlite3")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for label, file in SETS.items():
            artists = artists_of(EVAL / file)
            print(f"\n=== {label}: {len(artists)} artists")
            for name, fallback in (
                ("BEFORE (acr-lookup only)", False),
                ("AFTER (with fallback)", True),
            ):
                funnel, picker, metrics = await run(client, cache, contact, artists, fallback)
                c, d = funnel.counts, funnel.dropped
                options = sum(len(v) for v in picker.cache.values())
                with_picks = sum(1 for v in picker.cache.values() if v)
                mb = metrics.summary().get("mb", {}).get("calls", 0)
                print(f"  {name}")
                print(
                    f"    mapped via acr-lookup: {c['single:acr_matched']}"
                    f" (of which from split double A-sides: {c['single:split_matched']})"
                    f" | rescued by recording-search: {c['single:search_rescued']}"
                    f" (attempts {c['single:search_attempts']})"
                )
                print(
                    f"    still unmatched: no_acr_match {d['single:no_acr_match']},"
                    f" acr_title_mismatch {d['single:acr_title_mismatch']},"
                    f" search_artist_unverified {d['single:search_artist_unverified']};"
                    f" skipped as non-songs: {d['single:non_song_title']}"
                )
                print(
                    f"    candidate recordings kept: {options}; artists with >=1 candidate:"
                    f" {with_picks}/{len(artists)}; MusicBrainz calls: {mb}"
                )


if __name__ == "__main__":
    asyncio.run(main())
