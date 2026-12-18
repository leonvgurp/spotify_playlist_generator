"""Evaluate Spotify-free generation: seed sets x modes, printing what a listener would judge.

No Spotify import, no Spotify call. Talks only to MusicBrainz and ListenBrainz labs, with a
fresh MusicBrainz-only disk cache (so the first run is genuinely cold and later runs show the
cache's effect).

  pixi run python scripts/eval_generation.py [--sets mainstream,songs,...] [--count 30]
  pixi run python scripts/eval_generation.py --custom "Artist A; Artist B | Song 1, Song 2" --name mine
"""

import argparse
import asyncio
import json
import time
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.generate import generate
from playlist_garden.lbapi import LBApi
from playlist_garden.models import OpenRequest, SeedInput, SongInput
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter
from playlist_garden.popularity import ListenBrainzPopularity

OUT = Path("data/benchmark/eval")


def seeds(*items):
    """'Artist' or 'Artist:Song 1|Song 2'."""
    out = []
    for item in items:
        name, _, songs = item.partition(":")
        out.append(SeedInput(name=name, songs=[SongInput(title=t) for t in songs.split("|") if t]))
    return out


SETS = {
    "mainstream": seeds(
        "Radiohead", "Taylor Swift", "Portishead", "Massive Attack", "Nirvana", "Blur"
    ),
    "with songs": seeds(
        "Radiohead:Karma Police|Paranoid Android",
        "Portishead:Glory Box",
        "Massive Attack:Teardrop|Angel",
        "Björk:Hyperballad",
    ),
    "niche": seeds("Gnod", "Bardo Pond", "Grails", "Yellow Swans", "Sunn O)))"),
    "mixed genre": seeds(
        "Miles Davis", "Daft Punk", "Johnny Cash", "Björk", "Fela Kuti", "Nirvana"
    ),
    "sparse": seeds("Watter", "Anthroprophh", "Rope Sect", "caroline", "Dele Sosimi"),
}


async def run_one(
    client, cache, limiter, contact, name, mode, seed_list, count, source="auto", token=""
):
    metrics = Metrics()
    data = OpenData(client, metrics, cache=cache, contact=contact, mb_limiter=limiter)
    cache.hits.clear()
    cache.misses.clear()
    req = OpenRequest(seeds=seed_list, mode=mode, count=count, length_mode="total", seed=42)
    started = time.perf_counter()
    try:
        lb = LBApi(client, metrics, contact)
        pop = (
            ListenBrainzPopularity(client, token, cache=cache, metrics=metrics, pacer=lb)
            if token
            else None
        )
        doc = await generate(data, req, popularity=pop, candidate_source=source, lb=lb)
    except Exception as exc:  # report, keep going
        print(f"\n### {name} / {mode}: FAILED {type(exc).__name__}: {exc}")
        return None
    wall = time.perf_counter() - started
    summary = metrics.summary()
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / f"{name.replace(' ', '_')}-{mode}.json").write_text(json.dumps(doc, indent=1))
    lines = await input_song_lines(data, doc) if doc["snapshot"]["walk"]["songs"] else []
    show(name, mode, wall, summary, cache.hit_rates(), doc, lines)
    return {
        "set": name,
        "mode": mode,
        "wall_s": round(wall, 1),
        "sources": summary,
        "funnel": doc["snapshot"]["funnel"],
        "status": doc["status"],
    }


def show(name, mode, wall, summary, hit_rates, doc, song_lines=()):
    c = doc["snapshot"]["funnel"]["counts"]
    seeds_ = doc["snapshot"]["walk"]["seeds"]
    print(f"\n### {name} / {mode}   wall {wall:.1f}s   status {doc['status']}")
    mb = summary.get("mb", {})
    labs = {k: v for k, v in summary.items() if k.startswith("labs:")}
    print(
        f"  MusicBrainz: {mb.get('calls', 0)} calls; limiter wait {mb.get('wait_s', 0)}s | "
        f"503 backoff {mb.get('backoff_s', 0)}s ({mb.get('throttled', 0)} throttled) | "
        f"response time {mb.get('time_s', 0)}s"
    )
    api = summary.get("listenbrainz:api")
    if api:
        print(
            f"  ListenBrainz API (lb-radio / tag radio / counts): {api['calls']} calls, response "
            f"time {api['time_s']}s, paced wait {api['wait_s']}s; "
            f"events {doc['snapshot']['funnel']['dropped'] and {k: v for k, v in doc['snapshot']['funnel']['dropped'].items() if k.startswith('listenbrainz:')} or 'none'}"
        )
    lb = summary.get("listenbrainz:popularity")
    if lb:
        why = {
            k.split(":", 1)[1]: v
            for k, v in doc["snapshot"]["funnel"]["dropped"].items()
            if k.startswith("listenbrainz_popularity:")
        }
        print(
            f"  ListenBrainz popularity: {lb['calls']} calls, response time {lb['time_s']}s "
            f"(p50 {lb['p50_s']}s, p95 {lb['p95_s']}s), paused for the rate limit {lb['wait_s']}s, "
            f"queued for a slot {c.get('listenbrainz_popularity_queue_s', 0)}s; "
            f"lookups used {c.get('listenbrainz_artists', 0)}, fell back "
            f"{c.get('listenbrainz_fallback_artists', 0)}; reasons {why or 'none'}"
        )
    print(
        "  labs: "
        + ", ".join(
            f"{k[5:]} {v['calls']} (peak {v['peak_inflight']}, busy {v['busy_s']}s)"
            for k, v in labs.items()
        )
    )
    print(
        "  cache hits: "
        + (
            ", ".join(f"{k} {v['hits']}/{v['hits'] + v['misses']}" for k, v in hit_rates.items())
            or "none"
        )
    )
    print(
        f"  funnel: reached {c.get('artists_reached', 0)} -> scored {c.get('artists_scored', 0)} "
        f"-> artists picked {c.get('artists_picked', 0)} (browsed {c.get('artists_browsed', 0)}) "
        f"-> recordings {c.get('recordings_considered', 0)} "
        f"-> {sum(1 for r in doc['tracks'] if not r['reserve'] and not r['locked'])} selected "
        f"+ {sum(1 for r in doc['tracks'] if r['reserve'])} reserves; "
        f"labs says on Spotify: {c.get('on_spotify_per_labs', 0)}"
    )
    print(f"  dropped: {doc['snapshot']['funnel']['dropped'] or 'nothing'}")
    for s in seeds_.values():
        if not s["mbid"]:
            print(f"  NOTE {s['name']}: not found in MusicBrainz")
        elif s["fallback"]:
            print(f"  NOTE {s['name']}: no similarity data, tags stand in")
    if doc["snapshot"]["funnel"]["no_confident_picks"]:
        print(
            "  no confident picks for:",
            [u["artist"] for u in doc["snapshot"]["funnel"]["no_confident_picks"]],
        )
    snap = doc["snapshot"]
    print(f"  candidate source resolved to: {snap.get('candidate_source')}")
    for note in snap.get("notices", []):
        print(f"  NOTICE: {note}")
    for line in song_lines:
        print(line)
    seed_mbids = {s["mbid"] for s in seeds_.values() if s["mbid"]}
    names = {
        "similar-recording": "neighbour recording",
        "listenbrainz-popularity": "ListenBrainz listens",
        "single": "MusicBrainz single",
        "seed song": "your input song",
    }
    print("\n  per-seed contribution (picks = selected; reserves in brackets)")
    for c in snap.get("contributions", []):
        songs = (
            ", ".join(
                f"{s['title']}:{s['neighbour_recordings']}"
                + (f" via {','.join(s['via'])}" if s.get("via") else "")
                + (
                    f" [{s['choice'].get('how')}]"
                    if s.get("choice", {}).get("how") not in (None, "acr-lookup", "given")
                    else ""
                )
                + (f" NOTE: {s['note']}" if s.get("note") else "")
                for s in c["songs"]
            )
            or "-"
        )
        print(
            f"    {c['seed'][:20]:20s} picks {c['picks_supported']:>2} ({c['reserves_supported']}) "
            f"best-of {c['best_supporter_of']:>2} mean share {c['mean_share']:.2f} | "
            f"similarity data: {'yes' if c['has_similarity'] else 'NO'} | "
            f"data: {', '.join(c['data_used']) or 'none'} | artist neighbours {c['artist_neighbours']}"
            f" | song neighbours {songs}"
        )
    print(f"\n  {'#':>3} {'artist':24s} {'title':36s} {'source':22s} spotify  flags / notes")
    for r in doc["tracks"]:
        tag = "RESERVE " if r["reserve"] else ("LOCKED " if r["locked"] else "")
        flags = [f.replace("low_confidence: no popularity signal", "LOW-CONF") for f in r["flags"]]
        if r["artist_mbid"] in seed_mbids and not r["locked"]:
            flags.append("SEED ARTIST'S OWN SONG")
        source = names.get(r["source"], r["source"])
        if r.get("listens"):
            source += f" ({r['listens']:,})"
        proxy = (r["proxy"] or "").split(":")[0] if r["source"] != "seed song" else ""
        print(
            f"  {r['rank']:>3} {r['artist'][:24]:24s} {r['title'][:36]:36s} {source:22s} "
            f"{'labs: yes' if r['spotify_id'] else 'labs: no ':9s} {tag}{'; '.join(flags)}"
            + (f"  [{proxy}]" if proxy else "")
            + (
                f"  <- {', '.join(r['supported_by_seeds'])} [{', '.join(r['supported_by_sources'])}]"
                if r.get("supported_by_seeds") and not r["locked"]
                else ""
            )
        )


async def input_song_lines(data, doc):
    """For set 1: was each input song found in MusicBrainz, and if not, what did labs return?"""
    walk = doc["snapshot"]["walk"]
    out = ["  input songs:"]
    for song in walk["songs"].values():
        artist = walk["seeds"].get(song["seed_key"], {}).get("name", "?")
        if song["mbid"]:
            out.append(
                f"    FOUND      {artist}: {song['title']!r} -> {song['mbid']}"
                f" ({len(song['neighbours'])} neighbour recordings)"
            )
            continue
        (row,) = await data.acr_lookup([(artist, song["title"])])
        if not row:
            why = "labs acr-lookup returned nothing"
        else:
            why = (
                f"labs matched {row.get('artist_credit_name')!r} / {row.get('recording_name')!r}, "
                "which does not match the artist or the title"
            )
        out.append(
            f"    NOT FOUND  {artist}: {song['title']!r}: {why} (kept locked, left out of the song average)"
        )
    return out


async def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sets", default=",".join(SETS))
    ap.add_argument("--modes", default="within,combined,outside")
    ap.add_argument("--count", type=int, default=30)
    ap.add_argument(
        "--candidate-source",
        default="auto",
        choices=["auto", "musicbrainz", "listenbrainz"],
        help="auto = ListenBrainz listens when the token is set, MusicBrainz singles per artist "
        "where listens are thin (the app default)",
    )
    ap.add_argument("--cache", default="", help="MusicBrainz cache file (default: the shared one)")
    ap.add_argument("--custom", default="", help='"Artist A; Artist B:Song 1|Song 2"')
    ap.add_argument("--name", default="custom")
    ap.add_argument(
        "--clear-lb-cache",
        action="store_true",
        help="delete only the cached ListenBrainz popularity entries (the MusicBrainz cache stays)",
    )
    ap.add_argument(
        "--fresh-cache", action="store_true", help="delete the MusicBrainz cache first (cold run)"
    )
    args = ap.parse_args()
    sets = dict(SETS)
    if args.custom:
        sets = {args.name: seeds(*[s.strip() for s in args.custom.split(";") if s.strip()])}
        args.sets = args.name
    settings = Settings.load()
    contact = settings.open_data_contact
    # the token is used ONLY for the ListenBrainz client; it is never printed or stored
    token = settings.listenbrainz_token if args.candidate_source != "musicbrainz" else ""
    if args.candidate_source == "listenbrainz" and not token:
        raise SystemExit("LISTENBRAINZ_TOKEN is not set.")
    print(
        f"candidate_source={args.candidate_source}; ListenBrainz token: "
        f"{'present, length ' + str(len(settings.listenbrainz_token)) if settings.listenbrainz_token else 'absent'}"
    )
    path = Path(args.cache) if args.cache else OUT / "eval_cache.sqlite3"
    OUT.mkdir(parents=True, exist_ok=True)
    if args.fresh_cache:
        path.unlink(missing_ok=True)
    cache, limiter = DiskCache(path), RateLimiter(1.05)
    if args.clear_lb_cache:
        cache.db.execute("DELETE FROM cache WHERE key LIKE '[\"lbpop\"%'")
        cache.db.commit()
    results = []
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for name in [s.strip() for s in args.sets.split(",")]:
            for mode in args.modes.split(","):
                res = await run_one(
                    client,
                    cache,
                    limiter,
                    contact,
                    name,
                    mode,
                    sets[name],
                    args.count,
                    args.candidate_source,
                    token,
                )
                if res:
                    results.append(res)
    (OUT / "summary.json").write_text(json.dumps(results, indent=1))
    print("\n== wall seconds (cold in-process; MusicBrainz cache warms as runs proceed)")
    for r in results:
        print(
            f"  {r['set']:12s} {r['mode']:9s} {r['wall_s']:7.1f}s  MB calls {r['sources'].get('mb', {}).get('calls', 0)}"
        )


if __name__ == "__main__":
    asyncio.run(main())
