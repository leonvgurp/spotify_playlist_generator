"""Era profile of a saved generation. Print only; changes nothing.

Release years come from data already in the snapshot where it exists (single rows carry a first
release date); otherwise from MusicBrainz recording lookups (`first-release-date`), at most 40
per run, seed songs first, cached for 30 days. Years that stay unknown are counted.
Also shows, per pick, which seed song's neighbour list supports it (from the snapshot).

  pixi run python scripts/era_report.py data/benchmark/eval/ui-playlist-combined.json
"""

import asyncio
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter
from playlist_garden.providers import ProviderError

CAP = 40


def decade(year):
    return f"{year // 10 * 10}s"


async def year_of(data, mbid):
    try:
        rec = await data.mb(f"recording/{mbid}")
    except ProviderError:
        return None
    date = (rec.get("first-release-date") or "")[:4]
    return int(date) if date.isdigit() else None


def histogram(years):
    c = Counter(decade(y) for y in years)
    return "  ".join(f"{k}: {c[k]}" for k in sorted(c)) or "none"


async def main(path):
    doc = json.load(open(path))
    walk = doc["snapshot"]["walk"]
    songs = list(walk["songs"].values())
    picks = [r for r in doc["tracks"] if not r["locked"]]
    selected = [r for r in picks if not r["reserve"]]
    known = {}
    for artist_picks in doc["snapshot"]["picks"].values():
        for p in artist_picks:
            if p.get("first_release", "")[:4].isdigit():
                known[p["recording_mbid"]] = int(p["first_release"][:4])
    settings = Settings.load()
    cache = DiskCache(Path("data/benchmark/eval/eval_cache.sqlite3"))
    looked = 0
    async with httpx.AsyncClient(timeout=30) as client:
        data = OpenData(client, Metrics(), cache=cache, contact=settings.open_data_contact,
                        mb_limiter=RateLimiter(1.05), max_attempts=3, max_pause=3)  # fmt: skip
        want = [s["mbid"] for s in songs if s["mbid"]] + [r["recording_mbid"] for r in selected]
        for mbid in dict.fromkeys(want):
            if mbid in known or looked >= CAP:
                continue
            looked += 1
            year = await year_of(data, mbid)
            if year:
                known[mbid] = year
    seed_years = [(s["title"], known.get(s["mbid"])) for s in songs if s["mbid"]]
    pick_years = [known.get(r["recording_mbid"]) for r in selected]
    print(
        f"{path}: {len(selected)} selected picks, {len(songs)} seed songs; MusicBrainz lookups used: {looked} (cap {CAP})"
    )
    print("\nSeed songs by year:", ", ".join(f"{t} {y or '?'}" for t, y in seed_years))
    print(
        "  seed songs by decade:",
        histogram([y for _, y in seed_years if y]),
        f"  (unknown: {sum(1 for _, y in seed_years if not y)})",
    )
    print(
        "Picks by decade:",
        histogram([y for y in pick_years if y]),
        f"  (unknown: {sum(1 for y in pick_years if not y)} of {len(pick_years)})",
    )
    years = sorted(y for y in pick_years if y)
    if years:
        print(f"  pick years: min {years[0]}, median {years[len(years) // 2]}, max {years[-1]}")

    # which seed song's neighbour list supports each pick
    title = {s["key"]: s["title"] for s in songs}
    year_by_song = {s["key"]: known.get(s["mbid"]) for s in songs}
    support = defaultdict(list)  # artist mbid -> [(score, song key, via recording?)]
    for s in songs:
        best = max((n["score"] for n in s["neighbours"]), default=0) or 1
        for n in s["neighbours"]:
            for artist in n["artist_mbids"]:
                support[artist].append((n["score"] / best, s["key"], n["mbid"]))
    drives = Counter()
    print("\nPer pick (song-derived support from recording-neighbour lists):")
    for r in selected:
        mine = sorted(support.get(r["artist_mbid"], []), reverse=True)
        year = known.get(r["recording_mbid"])
        if mine:
            score, key, rec = mine[0]
            drives[key] += 1
            exact = " (this recording)" if rec == r["recording_mbid"] else ""
            more = len({k for _, k, _ in mine})
            print(
                f"  {r['artist'][:24]:24} {r['title'][:30]:30} {year or '?'}  <- {title[key]} ({year_by_song[key] or '?'}) {score:.2f}{exact}; {more} seed song(s) list this artist"
            )
        else:
            print(
                f"  {r['artist'][:24]:24} {r['title'][:30]:30} {year or '?'}  <- no recording-neighbour support (artist-level similarity only)"
            )
    print("\nPicks whose strongest song support is each seed song:")
    for key, n in drives.most_common():
        print(f"  {title[key]} ({year_by_song[key] or '?'}): {n}")
    print(f"  picks with no song support: {len(selected) - sum(drives.values())}")


asyncio.run(main(sys.argv[1]))
