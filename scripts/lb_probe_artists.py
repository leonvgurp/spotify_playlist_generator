"""Why do ListenBrainz popularity lookups fall back? Calls the endpoint ONE AT A TIME for artists
taken from a saved evaluation snapshot and prints status, latency, payload size and the
rate-limit headers. Never prints the token or any header other than X-RateLimit-*."""

import argparse
import json
import time
from collections import Counter
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.walk import WalkData

API = "https://api.listenbrainz.org"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--snapshot", default="data/benchmark/eval/taste1-outside.json")
    ap.add_argument("--limit", type=int, default=30)
    ap.add_argument("--timeout", type=float, default=60)
    ap.add_argument("--concurrency", type=int, default=1, help="calls in flight at once")
    args = ap.parse_args()
    token = Settings.load().listenbrainz_token
    if not token:
        raise SystemExit("LISTENBRAINZ_TOKEN is not set.")
    walk = WalkData.model_validate(json.loads(Path(args.snapshot).read_text())["snapshot"]["walk"])
    artists = [(m, walk.names.get(m, "?")) for m, h in walk.hops.items() if h >= 2][: args.limit]
    headers = {"Authorization": f"Token {token}", "User-Agent": "playlist-garden/0.1"}
    tally, slow = Counter(), []

    def one(item):
        mbid, name = item
        started = time.perf_counter()
        try:
            r = client.get(f"{API}/1/popularity/top-recordings-for-artist/{mbid}", headers=headers)
            took = time.perf_counter() - started
            rate = {
                k.lower()[12:]: v
                for k, v in r.headers.items()
                if k.lower().startswith("x-ratelimit")
            }
            line = f"{name[:28]:28s} HTTP {r.status_code}  {took:5.1f}s  {len(r.content) / 1024:8.0f} KB  {rate}"
            return str(r.status_code), took, name, line
        except httpx.HTTPError as exc:
            took = time.perf_counter() - started
            return (
                type(exc).__name__,
                took,
                name,
                f"{name[:28]:28s} {type(exc).__name__} after {took:5.1f}s",
            )

    from concurrent.futures import ThreadPoolExecutor

    with httpx.Client(timeout=args.timeout, follow_redirects=False) as client:
        with ThreadPoolExecutor(args.concurrency) as pool:
            for kind, took, name, line in pool.map(one, artists):
                print(line)
                tally[kind] += 1
                if took > 5:
                    slow.append((name, round(took, 1)))
    print("\nstatus tally:", dict(tally))
    print("slower than 5 s:", slow)


if __name__ == "__main__":
    main()
