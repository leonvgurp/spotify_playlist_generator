"""Bake-off: candidate recordings per artist from (a) the MusicBrainz singles chain vs (b)
ListenBrainz listens. Prints the top 5 picks per artist with call counts and wall time per arm.
It does NOT choose a default. Both arms run cold (fresh temporary caches); artist MBIDs are
resolved once, up front, and counted separately. No Spotify. The token is never printed."""

import asyncio
import tempfile
import time
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter
from playlist_garden.picker import Funnel, RecordingPicker
from playlist_garden.popularity import ListenBrainzPopularity
from playlist_garden.resolve_inputs import resolve_artist
from playlist_garden.walk import WalkData

ARTISTS = [
    "The Beatles",
    "Slowdive",
    "Khruangbin",
    "Fela Kuti",
    "Boards of Canada",
    "Black Country, New Road",
    "Mount Eerie",
    "Sunn O)))",
    "Taylor Swift",
    "Portishead",
]


def line(r):
    extra = (
        f"{r.listens:,} listens" if r.listens else (f"{r.votes} votes" if r.votes else "no signal")
    )
    return f"{r.title[:44]:44s} [{r.source}; {extra}]{' *' if r.spotify_id else ''}"


async def arm(client, contact, label, artists, token, source):
    tmp = Path(tempfile.mkdtemp(prefix="bakeoff-"))
    cache = DiskCache(tmp / "c.sqlite3")
    metrics = Metrics()
    data = OpenData(client, metrics, cache=cache, contact=contact, mb_limiter=RateLimiter(1.05))
    pop = ListenBrainzPopularity(client, token, cache=cache, metrics=metrics) if source else None
    funnel = Funnel()
    picker = RecordingPicker(
        data, funnel, per_artist=5, popularity=pop, source=source or "musicbrainz"
    )
    started = time.perf_counter()
    lists = {}
    for mbid, name in artists:
        await picker.prepare([(mbid, name)], WalkData())
        lists[name] = picker.cache[mbid][:5]
    wall = time.perf_counter() - started
    summary = metrics.summary()
    mb = summary.get("mb", {})
    labs = sum(v["calls"] for k, v in summary.items() if k.startswith("labs:"))
    lb = summary.get("listenbrainz:popularity", {})
    print(
        f"\n######## ARM {label}: wall {wall:.0f}s | MusicBrainz calls {mb.get('calls', 0)} "
        f"(limiter wait {mb.get('wait_s', 0)}s, 503 backoff {mb.get('backoff_s', 0)}s, "
        f"{mb.get('throttled', 0)} throttled) | ListenBrainz calls {lb.get('calls', 0)} | labs calls {labs}"
    )
    if pop is not None:
        print(f"         LB fallbacks (no data / error): {pop.fallbacks}; notes: {pop.notes}")
    for name, rows in lists.items():
        print(f"\n  {name}")
        for i, r in enumerate(rows, 1):
            print(f"    {i}. {line(r)}")
        if not rows:
            print("    (no confident picks)")
    return wall


async def main():
    settings = Settings.load()
    if not settings.listenbrainz_token:
        raise SystemExit("LISTENBRAINZ_TOKEN is not set.")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        # shared setup, counted separately: artist name -> MBID (cached MusicBrainz search)
        shared = OpenData(
            client,
            cache=DiskCache(Path("data/benchmark/eval/eval_cache.sqlite3")),
            contact=settings.open_data_contact,
            mb_limiter=RateLimiter(1.05),
        )
        artists = []
        for name in ARTISTS:
            found = await resolve_artist(shared, name)
            exact = [
                c
                for c in found["choices"]
                if c["name"].lower().replace(",", "") == name.lower().replace(",", "")
            ]
            c = (exact or found["choices"])[0]
            artists.append((c["mbid"], c["name"]))
        print("resolved:", [n for _, n in artists])
        await arm(
            client, settings.open_data_contact, "(a) MusicBrainz singles chain", artists, "", None
        )
        await arm(
            client,
            settings.open_data_contact,
            "(b) ListenBrainz listens",
            artists,
            settings.listenbrainz_token,
            "listenbrainz",
        )


if __name__ == "__main__":
    asyncio.run(main())
