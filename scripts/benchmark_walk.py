"""Benchmark the live beam walk: wall time and per-source calls, latency, waits and errors.

  pixi run python scripts/benchmark_walk.py --prepare            # resolve Spotify inputs once
  pixi run python scripts/benchmark_walk.py --rounds 3 --gap 900  # cold x3 spaced in time + warm
  pixi run python scripts/benchmark_walk.py --report              # print table + recommendation

Cold = fresh in-process memo (and, unless --disk-cache is given, no persistent cache). Warm = an
immediate repeat reusing the same in-process memo. Recording popularity is always a proxy, never
plays: C = Spotify search order (primary), B = MusicBrainz singles via labs (fallback when C
yields fewer than N valid tracks); A was removed. Inputs are resolved once, outside the timing.
"""

import argparse
import asyncio
import json
import math
import re
import statistics
import time
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.matching import normalized
from playlist_garden.models import Artist, BandInput
from playlist_garden.open_data import DiskCache, Metrics, OpenData
from playlist_garden.providers import ProviderError, Spotify, artist_from, track_from
from playlist_garden.resolve import Funnel, Resolver
from playlist_garden.store import Store
from playlist_garden.walk import ALGORITHM, BeamWalk

OUT = Path("data/benchmark")
MAINSTREAM = [
    "Radiohead",
    "Taylor Swift",
    "Portishead",
    "Massive Attack",
    "Nirvana",
    "The Smiths",
    "Blur",
    "Björk",
    "Daft Punk",
    "Arcade Fire",
]
NICHE_POOL = [
    "Gnod",
    "Bardo Pond",
    "Grails",
    "Yellow Swans",
    "Mount Eerie",
    "Sunn O)))",
    "Khruangbin",
    "Black Country, New Road",
    "Fela Kuti",
    "Slowdive",
]
CACHE = None  # set from --disk-cache
COUNT, OVERGENERATE, SEARCH_CAP, BEAM = 50, 1.3, 150, 25
CONTACT = ""  # set from OPEN_DATA_CONTACT / --contact
SET_B = [
    "The Cure",
    "Joy Division",
    "Pixies",
    "Sonic Youth",
    "Pavement",
    "Beck",
    "Bon Iver",
    "Fleet Foxes",
    "LCD Soundsystem",
    "The National",
]


class TimedSpotify:
    """Wraps Spotify.call so its calls land in the same Metrics, split by endpoint."""

    def __init__(self, spotify, metrics):
        self.spotify, self.metrics = spotify, metrics

    async def call(self, method, path, **kwargs):
        source = "spotify:" + path.strip("/").split("/")[0]
        started = time.perf_counter()
        self.metrics.begin(source)
        try:
            return await self.spotify.call(method, path, **kwargs)
        except ProviderError:
            self.metrics.errors[source] += 1
            raise
        finally:
            self.metrics.end(source)
            self.metrics.record(source, time.perf_counter() - started)


async def songs_for(spotify, artist, n=10):
    """Up to n tracks credited to the artist; search returns few per page, so page twice."""
    out = []
    for offset in (0, 10):
        result = await spotify.call(
            "GET",
            "/search",
            params={
                "q": 'artist:"' + artist.name.replace('"', "") + '"',
                "type": "track",
                "limit": 10,
                "offset": offset,
            },
        )
        for item in result.get("tracks", {}).get("items", []):
            t = track_from(item)
            if any(a.id == artist.id for a in t.artists) and all(t.id != o.id for o in out):
                out.append(t)
    return out[:n]


async def find_sparse(spotify, data, walker, seeds_pool, want=5, skip=()):
    """Genuinely sparse seeds: tail neighbours of niche artists whose own list is short."""
    found = []
    tails = []
    for mbid in seeds_pool:
        rows = await data.labs_get("similar-artists", artist_mbids=mbid, algorithm=ALGORITHM)
        tails += [r["artist_mbid"] for r in sorted(rows, key=lambda r: -r["score"])[-25:]]
    for mbid in dict.fromkeys(tails):
        rows = await data.labs_get("similar-artists", artist_mbids=mbid, algorithm=ALGORITHM)
        if not 1 <= len(rows) <= 15 or mbid in skip:
            continue
        detail = await data.mb(f"artist/{mbid}", inc="url-rels")
        ids = [
            re.search(r"artist/([A-Za-z0-9]{22})", r["url"]["resource"])
            for r in detail.get("relations", [])
            if "open.spotify.com/artist/" in r.get("url", {}).get("resource", "")
        ]
        if not ids:
            continue
        artist = artist_from(await spotify.call("GET", f"/artists/{ids[0].group(1)}"))
        tracks = await songs_for(spotify, artist)
        found.append((detail["name"], artist, tracks, len(rows)))
        print(f"sparse seed: {detail['name']} neighbours={len(rows)} songs={len(tracks)}")
        if len(found) >= want:
            break
    return found


async def prepare(client, spotify, data):
    """Resolve Spotify artist+songs for the scenario seeds and a genuinely sparse niche set."""
    inputs = {}
    walker = BeamWalk(data)
    pool_mbids = []
    for name in [*MAINSTREAM, *NICHE_POOL]:
        found = await spotify.search(name, "artist")
        exact = [a for a in found if normalized(a.name) == normalized(name)]
        if not exact:
            print("skip (no exact Spotify artist):", name)
            continue
        artist = exact[0]
        own = await songs_for(spotify, artist)
        band = BandInput(artist=Artist(id=artist.id, name=artist.name), tracks=own)
        walk = await walker.run([band], "within", beam=BEAM)
        info = next(iter(walk.seeds.values()))
        n = walk.neighbour_total.get(info.mbid, 0) if info.mbid else 0
        inputs[name] = {
            "band": band.model_dump(),
            "mbid": info.mbid,
            "neighbours": n,
            "sparse": False,
        }
        if name in NICHE_POOL[:4] and info.mbid:
            pool_mbids.append(info.mbid)
        print(f"{name:28s} mbid={info.mbid} neighbours={n} songs={len(own)}")
    for name, artist, tracks, n in await find_sparse(spotify, data, walker, pool_mbids):
        band = BandInput(artist=Artist(id=artist.id, name=artist.name), tracks=tracks)
        inputs["sparse:" + name] = {
            "band": band.model_dump(),
            "mbid": None,
            "neighbours": n,
            "sparse": True,
        }
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "inputs.json").write_text(json.dumps(inputs, indent=1))


async def add_sparse(spotify, data):
    path = OUT / "inputs.json"
    inputs = json.loads(path.read_text())
    pool = [v["mbid"] for k, v in inputs.items() if v["mbid"] and not v["sparse"]]
    have = {k for k in inputs if k.startswith("sparse:")}
    for name, artist, tracks, n in await find_sparse(spotify, data, None, pool, want=6):
        if "sparse:" + name in have:
            continue
        band = BandInput(artist=Artist(id=artist.id, name=artist.name), tracks=tracks)
        inputs["sparse:" + name] = {
            "band": band.model_dump(),
            "mbid": None,
            "neighbours": n,
            "sparse": True,
        }
    path.write_text(json.dumps(inputs, indent=1))


def scenarios(inputs):
    bands = {k: BandInput.model_validate(v["band"]) for k, v in inputs.items()}

    def bare(b):
        return BandInput(artist=b.artist)

    main = [bands[n] for n in MAINSTREAM if n in bands]
    niche = [n for n, v in inputs.items() if v["sparse"]][:5]
    return {
        "1 artist": [bare(main[0])],
        "10 artists": [bare(b) for b in main[:10]],
        "10 artists x 10 songs": main[:10],
        "niche (sparse)": [bare(bands[n]) for n in niche],
        "10 artists (set B)": [bare(bands[n]) for n in inputs if n.startswith("B:")][:10],
    }


async def prepare_b(spotify):
    path = OUT / "inputs.json"
    inputs = json.loads(path.read_text())
    for name in SET_B:
        found = [
            a
            for a in await spotify.search(name, "artist")
            if normalized(a.name) == normalized(name)
        ]
        if not found:
            print("skip (no exact Spotify artist):", name)
            continue
        band = BandInput(artist=Artist(id=found[0].id, name=found[0].name))
        inputs["B:" + name] = {
            "band": band.model_dump(),
            "mbid": None,
            "neighbours": 0,
            "sparse": False,
        }
        print("set B:", name)
    path.write_text(json.dumps(inputs, indent=1))


async def pipeline(bands, mode, data, spotify):
    """Walk -> pool -> Resolver (C primary, B fallback, batched verification) -> lazy tags."""
    stage, t0 = {}, time.perf_counter()

    def mark(name):
        nonlocal t0
        stage[name] = round(time.perf_counter() - t0, 2)
        t0 = time.perf_counter()

    walker = BeamWalk(data)
    walk = await walker.run(bands, mode, beam=BEAM)
    mark("walk")
    per_artist = 1 if mode == "outside" else 3
    wanted_hops = {0, 1} if mode == "within" else {2, 3}
    pool = sorted(
        (m for m, h in walk.hops.items() if h in wanted_hops and m in walk.names),
        key=lambda m: (-walk.scores.get(m, 1.0), m),
    )[: math.ceil(COUNT * OVERGENERATE / per_artist)]
    funnel = Funnel()
    funnel.counts["artists_reached"] = len(walk.hops)
    funnel.counts["artists_in_pool"] = len(pool)
    picks = await Resolver(data, spotify, funnel, search_cap=SEARCH_CAP).run(
        pool, walk.names, per_artist, COUNT
    )
    mark("resolve")
    if mode == "outside":  # tag distance (MMR) is only needed for artists actually chosen
        await walker.fetch_tags(dict.fromkeys(p.artist_mbid for p in picks), walk)
    mark("tags")
    return {
        "stage_s": stage,
        "funnel": funnel.as_dict(),
        "resolved": min(len(picks), COUNT),
        "by_proxy": {k: sum(p.proxy == k for p in picks) for k in "CB"},
    }


async def one_run(client, spotify_raw, bands, mode, data=None):
    # a warm repeat gets zeroed Metrics but the SAME in-process memo
    metrics = Metrics()
    if data is None:
        data = OpenData(client, metrics, cache=CACHE, contact=CONTACT)
    data.metrics = metrics
    if CACHE is not None:
        CACHE.hits.clear()
        CACHE.misses.clear()
    timed = TimedSpotify(spotify_raw, metrics)
    started = time.perf_counter()
    result = await pipeline(bands, mode, data, timed)
    result["wall_s"] = round(time.perf_counter() - started, 2)
    result["sources"] = metrics.summary()
    result["cache"] = CACHE.hit_rates() if CACHE is not None else {}
    return result, data


def log(result, name, mode, kind, rnd, logfile):
    result.update(round=rnd, scenario=name, mode=mode, kind=kind, at=time.strftime("%H:%M:%S"))
    with open(OUT / logfile, "a") as f:
        f.write(json.dumps(result) + "\n")
    f_ = result["funnel"]["counts"]
    print(
        f"round {rnd} {name:22s} {mode:8s} {kind:5s}: {result['wall_s']:6.1f}s "
        f"resolved={result['resolved']} (C {result['by_proxy']['C']}, B {result['by_proxy']['B']}) "
        f"spotify searches={f_.get('spotify_searches', 0)}",
        flush=True,
    )


async def bench(args):
    global CACHE, CONTACT
    import os

    if os.getenv("ALLOW_LIVE_SPOTIFY") != "1":
        raise SystemExit(
            "This script calls live Spotify. Spotify is rate-limited and generation is "
            "Spotify-free now; set ALLOW_LIVE_SPOTIFY=1 only deliberately."
        )
    settings = Settings.load()
    CONTACT = args.contact or settings.open_data_contact
    if not CONTACT:
        print("WARNING: no contact in the User-Agent (set OPEN_DATA_CONTACT or --contact).")
    store = Store(settings.data_dir)
    if not store.get("token"):
        raise SystemExit("No Spotify token in data/: connect through the app, then rerun.")
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        spotify = Spotify(settings, store, client)
        spotify.quota.default_source = "script"
        if args.sparse_only:
            return await add_sparse(spotify, OpenData(client, contact=CONTACT))
        if args.prepare:
            return await prepare(client, spotify, OpenData(client, contact=CONTACT))
        if args.prepare_b:
            return await prepare_b(spotify)
        inputs = json.loads((OUT / "inputs.json").read_text())
        sets = scenarios(inputs)
        if args.cache_study:  # seed set A, then a different set B, sharing one fresh disk cache
            path = OUT / "study_cache.sqlite3"
            path.unlink(missing_ok=True)
            CACHE = DiskCache(path)
            for label, name in (("A", "10 artists"), ("B", "10 artists (set B)")):
                result, _ = await one_run(client, spotify, sets[name], "outside")
                log(result, name, "outside", "study-" + label, 0, "study.jsonl")
            return
        if args.disk_cache:
            CACHE = DiskCache(args.disk_cache)
        for rnd in range(args.rounds):
            for name, bands in sets.items():
                if (args.only and args.only != name) or (not args.only and "set B" in name):
                    continue
                for mode in ("within", "outside"):
                    for kind in ("cold", "warm"):
                        try:
                            if kind == "cold":
                                result, data = await one_run(client, spotify, bands, mode)
                            else:
                                result, _ = await one_run(client, spotify, bands, mode, data)
                        except ProviderError as exc:
                            print(f"round {rnd} {name} {mode} {kind}: FAILED {exc}", flush=True)
                            break
                        log(result, name, mode, kind, rnd, args.log)
            if rnd < args.rounds - 1:
                print(f"sleeping {args.gap}s before the next cold round", flush=True)
                await asyncio.sleep(args.gap)


FUNNEL_ORDER = [
    "artists_reached",
    "artists_in_pool",
    "artists_considered",
    "c_candidates",
    "c_picks",
    "b_artists",
    "b_candidates",
    "labs_mapped",
    "title_searched",
    "search_hits",
    "spotify_searches",
    "verify_calls",
    "verified",
]


def show_run(r):
    print(f"  wall {r['wall_s']}s  stages {r['stage_s']}  proxy use {r['by_proxy']}")
    print(
        f"  {'source':28s}{'calls':>6s}{'time':>7s}{'p50':>6s}{'p95':>6s}{'limiter':>8s}"
        f"{'backoff':>8s}{'503':>5s}{'err':>4s}{'peak':>5s}{'busy':>7s}"
    )
    for src, v in r["sources"].items():
        print(
            f"  {src:28s}{v['calls']:6d}{v['time_s']:7.1f}{v['p50_s']:6.2f}{v['p95_s']:6.2f}"
            f"{v['wait_s']:8.1f}{v['backoff_s']:8.1f}{v['throttled']:5d}{v['errors']:4d}"
            f"{v['peak_inflight']:5d}{v['busy_s']:7.1f}"
        )
    c = r["funnel"]["counts"]
    print(
        "  funnel:",
        " -> ".join(f"{k}={c[k]}" for k in FUNNEL_ORDER if k in c),
        f"-> resolved={r['resolved']}",
    )
    print("  dropped:", dict(sorted(r["funnel"]["dropped"].items(), key=lambda kv: -kv[1])))


def report():
    runs = [json.loads(line) for line in (OUT / args.log).read_text().splitlines()]
    print(
        f"{'scenario':24s} {'mode':8s} {'cold wall s (min/med/max)':28s} {'n':>3s} {'warm s':>7s}"
        f" {'resolved':>9s}"
    )
    for scen in dict.fromkeys(r["scenario"] for r in runs):
        for mode in ("within", "outside"):
            cold, warm = (
                [
                    r
                    for r in runs
                    if r["scenario"] == scen and r["mode"] == mode and r["kind"] == kind
                ]
                for kind in ("cold", "warm")
            )
            if not cold:
                continue
            w = [r["wall_s"] for r in cold]
            print(
                f"{scen:24s} {mode:8s} {min(w):7.1f} /{statistics.median(w):7.1f} /{max(w):7.1f}"
                f"   {len(w):3d} {statistics.median([r['wall_s'] for r in warm]) if warm else float('nan'):7.1f}"
                f" {[r['resolved'] for r in cold]}"
            )
    for scen in dict.fromkeys(r["scenario"] for r in runs):
        for mode in ("within", "outside"):
            cold = [
                r
                for r in runs
                if r["scenario"] == scen and r["mode"] == mode and r["kind"] == "cold"
            ]
            if cold:
                print(f"\n## {scen} / {mode} (first cold run)")
                show_run(cold[0])
    heavy = [
        (statistics.median([r["wall_s"] for r in c]), s, c)
        for s in dict.fromkeys(r["scenario"] for r in runs)
        if s.startswith("10 artists")
        for c in [
            [
                r
                for r in runs
                if r["scenario"] == s and r["mode"] == "outside" and r["kind"] == "cold"
            ]
        ]
        if c
    ]
    if heavy:
        med, scen, _ = max(heavy)
        rule = (
            "none"
            if med < 15
            else "per-source persistent cache (24h)"
            if med <= 60
            else "24h disk cache for the whole walk"
        )
        print(f"\nHeaviest cold run (10 seeds, mode c): '{scen}' median {med:.1f}s -> rule: {rule}")


def study_report():
    runs = [json.loads(line) for line in (OUT / "study.jsonl").read_text().splitlines()]
    for r in runs:
        print(
            f"\n## {r['kind']} ({r['scenario']}): cold wall {r['wall_s']}s, resolved {r['resolved']}"
        )
        print("  hit rate per source (disk cache):")
        for src, v in r["cache"].items():
            print(f"    {src:30s} hits={v['hits']:4d} misses={v['misses']:4d} rate={v['rate']:.2f}")
        show_run(r)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--prepare", action="store_true")
    ap.add_argument("--prepare-b", action="store_true")
    ap.add_argument("--sparse-only", action="store_true")
    ap.add_argument("--cache-study", action="store_true")
    ap.add_argument("--study-report", action="store_true")
    ap.add_argument("--contact", default="")
    ap.add_argument("--only", default="", help="exact scenario name")
    ap.add_argument("--log", default="runs.jsonl")
    ap.add_argument("--disk-cache", default="", help="path of a persistent cache file")
    ap.add_argument("--rounds", type=int, default=3)
    ap.add_argument("--gap", type=int, default=900)
    ap.add_argument("--report", action="store_true")
    args = ap.parse_args()
    if args.study_report:
        study_report()
    elif args.report:
        report()
    else:
        asyncio.run(bench(args))
