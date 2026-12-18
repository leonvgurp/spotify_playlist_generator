"""Which artists give ListenBrainz 'bad_response' (200 OK but our parser rejects it), and why.
Prints public facts only (artist, status, size, shape, the missing key). The token is sent only
to api.listenbrainz.org and never printed.

  pixi run python scripts/lb_bad_response.py data/benchmark/eval/ui-playlist-combined.json
"""

import asyncio
import json
import sys
from collections import Counter

import httpx

from playlist_garden.config import Settings
from playlist_garden.popularity import API, USER_AGENT, ListenBrainzPopularity


PACE = float(sys.argv[2]) if len(sys.argv) > 2 else 0.3


async def main(path):
    doc = json.load(open(path))
    names = doc["snapshot"]["walk"]["names"]
    artists = list(doc["snapshot"]["picks"])
    token = Settings.load().listenbrainz_token
    bad, ok = [], 0
    async with httpx.AsyncClient(timeout=60) as client:
        for mbid in artists:
            await asyncio.sleep(PACE)
            r = await client.get(
                f"{API}/1/popularity/top-recordings-for-artist/{mbid}",
                headers={"Authorization": f"Token {token}", "User-Agent": USER_AGENT},
            )
            size = len(r.content)
            try:
                body = r.json()
            except ValueError:
                head = r.text.replace(token, "<token>")[:400].replace("\n", " ")
                keep = {
                    k: v
                    for k, v in r.headers.items()
                    if k.lower().startswith(("x-ratelimit", "retry", "content-type"))
                }
                bad.append(
                    (
                        mbid,
                        r.status_code,
                        size,
                        f"not JSON; headers {keep}; body starts: {head!r}",
                        "",
                    )
                )
                continue
            try:
                ListenBrainzPopularity.compact(body)
                ok += 1
            except Exception as exc:  # noqa: BLE001
                shape = type(body).__name__ + (
                    f" of {len(body)}" if hasattr(body, "__len__") else ""
                )
                missing = ""
                if isinstance(body, list):
                    keys = Counter(
                        k
                        for row in body
                        if isinstance(row, dict)
                        for k in ("recording_mbid", "recording_name")
                        if not row.get(k)
                    )
                    missing = f"rows missing {dict(keys)}" if keys else ""
                    nulls = sum(
                        1
                        for row in body
                        if isinstance(row, dict) and row.get("total_listen_count") is None
                    )
                    missing += f"; {nulls} with null listen count" if nulls else ""
                bad.append(
                    (mbid, r.status_code, size, f"{shape}: {type(exc).__name__} {exc}", missing)
                )
    print(f"{len(artists)} artists: {ok} parsed, {len(bad)} rejected")
    for mbid, status, size, why, missing in bad:
        print(f"  {names.get(mbid, '?')} {mbid}: HTTP {status}, {size:,} bytes, {why} {missing}")


asyncio.run(main(sys.argv[1]))
