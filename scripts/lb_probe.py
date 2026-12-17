"""Probe the ListenBrainz popularity API with the user's token. Prints NO secrets.

Only validity, status codes, rate-limit headers and public catalogue fields are printed. The token
goes only to api.listenbrainz.org. With --record it saves a real response (public data) as a test
fixture."""

import argparse
import json
from pathlib import Path

import httpx

from playlist_garden.config import Settings

API = "https://api.listenbrainz.org"
UA = "playlist-garden/0.1"
ARTISTS = {
    "Radiohead": "a74b1b7f-71a5-4011-9441-d0b5e4122711",
    "Slowdive": "a16371b9-7d36-497a-a9d4-42b0a0440c5e",
}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--record", default="")
    args = ap.parse_args()
    settings = Settings.load()
    if not settings.listenbrainz_token:
        raise SystemExit("LISTENBRAINZ_TOKEN is not set.")
    headers = {"Authorization": f"Token {settings.listenbrainz_token}", "User-Agent": UA}
    with httpx.Client(timeout=30, follow_redirects=False) as client:
        r = client.get(f"{API}/1/validate-token", headers=headers)
        body = r.json() if r.content else {}
        print(
            f"validate-token: HTTP {r.status_code}, valid={body.get('valid')}, "
            f"keys={sorted(k for k in body if k != 'user_name')}"
        )
        for name, mbid in ARTISTS.items():
            r = client.get(f"{API}/1/popularity/top-recordings-for-artist/{mbid}", headers=headers)
            rate = {k: v for k, v in r.headers.items() if k.lower().startswith("x-ratelimit")}
            print(f"\n{name}: HTTP {r.status_code}  {rate}")
            if r.status_code != 200:
                print("  body:", r.text[:200].replace(settings.listenbrainz_token, "<token>"))
                continue
            rows = r.json()
            print(f"  {len(rows)} recordings; keys {sorted(rows[0])}")
            for row in rows[:6]:
                print(
                    f"   {row['total_listen_count']:>10,} listens {row['total_user_count']:>8,} users  "
                    f"{row['recording_name']!r}  ({row.get('release_name')!r})"
                )
            if args.record and name == "Radiohead":
                Path(args.record).parent.mkdir(parents=True, exist_ok=True)
                Path(args.record).write_text(json.dumps(rows[:25], indent=1, ensure_ascii=False))
                print(f"  recorded {min(25, len(rows))} rows to {args.record}")


if __name__ == "__main__":
    main()
