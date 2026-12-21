"""Compare three recording-popularity proxies for artist-only seeds. Prints, never decides.

  A  MB recording search (official, non-live/remix/compilation) + distinct release-group count
     from a recording lookup of the first candidates.
  B  MB release-group browse (type=single, ratings), drop Live/Remix/DJ-mix/Compilation and
     remix-looking titles, rank by rating votes then earliest date, map titles through labs
     acr-lookup to canonical recording MBIDs.
  C  Spotify search artist:"X" result order (ids, durations, ISRCs recorded).

Usage: pixi run python scripts/popularity_bakeoff.py [--artists "A;B;C"] [--per-artist 5]
Needs a connected Spotify account for proxy C (connect through the app first).
"""

import argparse
import asyncio
import time

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import OpenData
from playlist_garden.providers import ProviderError, Spotify
from playlist_garden.proxies import artist_mbid, proxy_a, proxy_b, proxy_c
from playlist_garden.store import Store

ARTISTS = [
    "Taylor Swift",
    "Radiohead",
    "Portishead",
    "Fela Kuti",
    "Slowdive",
    "Boards of Canada",
    "Khruangbin",
    "Black Country, New Road",
    "Mount Eerie",
    "Sunn O)))",
]


async def main():
    import os

    if os.getenv("ALLOW_LIVE_SPOTIFY") != "1":
        raise SystemExit(
            "This script calls live Spotify. Spotify is rate-limited and generation is "
            "Spotify-free now; set ALLOW_LIVE_SPOTIFY=1 only deliberately."
        )
    ap = argparse.ArgumentParser()
    ap.add_argument("--artists", default="")
    ap.add_argument("--per-artist", type=int, default=5)
    args = ap.parse_args()
    names = [a.strip() for a in args.artists.split(";") if a.strip()] or ARTISTS
    settings = Settings.load()
    store = Store(settings.data_dir)
    if not store.get("token"):
        raise SystemExit("No Spotify token in data/: connect through the app, then rerun.")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        spotify = Spotify(settings, store, client)
        spotify.quota.default_source = "script"
        data = OpenData(client)
        totals = {"A": [0, 0], "B": [0, 0], "C": [0]}
        for name in names:
            print(f"\n=== {name}")
            try:
                mbid, note = await artist_mbid(data, name)
            except ProviderError as exc:
                print(f"MBID lookup failed: {exc}")
                continue
            print(f"MBID {mbid} {note}")
            if not mbid:
                continue
            for label, fn in (("A", proxy_a), ("B", proxy_b)):
                b = data.metrics.calls("mb"), data.metrics.calls("labs")
                try:
                    result = await fn(data, mbid, name, args.per_artist)
                except ProviderError as exc:
                    print(f"{label}: failed: {exc}")
                    continue
                picks, *info = result
                a = data.metrics.calls("mb"), data.metrics.calls("labs")
                totals[label][0] += a[0] - b[0]
                totals[label][1] += a[1] - b[1]
                print(f"{label} (MB calls {a[0] - b[0]}, labs calls {a[1] - b[1]}, info {info})")
                for i, (title, c) in enumerate(picks, 1):
                    print(f"   {i}. {title}  canonical={c}")
            try:
                started = time.perf_counter()
                picks, n_results = await proxy_c(spotify, name, args.per_artist)
                data.metrics.record("spotify", time.perf_counter() - started)
                totals["C"][0] += 1
                print(f"C (Spotify calls {'1+'}, results {n_results})")
                for i, (title, _id) in enumerate(picks, 1):
                    print(f"   {i}. {title}")
            except ProviderError as exc:
                print(f"C: failed: {exc}")
        print(
            "\nTOTAL calls  A: MB %d labs %d | B: MB %d labs %d | C: Spotify search %d"
            % (*totals["A"], *totals["B"], totals["C"][0])
        )
        print(data.metrics.summary())


if __name__ == "__main__":
    asyncio.run(main())
