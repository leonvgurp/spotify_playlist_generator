"""Re-run a saved generation's request with the CURRENT code, reusing its saved walk and picks
(so only recordings for artists that were never picked are fetched). Prints songs per artist.

  pixi run python scripts/rerun_snapshot.py data/benchmark/eval/ui-playlist-combined.json ui-after
"""

import asyncio
import json
import sys
from collections import Counter
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.generate import generate
from playlist_garden.lbapi import LBApi
from playlist_garden.models import OpenRequest
from playlist_garden.open_data import DiskCache, Metrics, OpenData, RateLimiter
from playlist_garden.popularity import ListenBrainzPopularity
from playlist_garden.walk import WalkData

OUT = Path("data/benchmark/eval")


async def main(path, name):
    old = json.load(open(path))
    req = OpenRequest.model_validate(old["request"])
    settings = Settings.load()
    cache = DiskCache(OUT / "eval_cache.sqlite3")
    async with httpx.AsyncClient(timeout=30) as client:
        metrics = Metrics()
        data = OpenData(client, metrics, cache=cache, contact=settings.open_data_contact,
                        mb_limiter=RateLimiter(1.05))  # fmt: skip
        lb = LBApi(client, metrics, settings.open_data_contact)
        tok = settings.listenbrainz_token
        pop = (
            ListenBrainzPopularity(client, tok, cache=cache, metrics=metrics, pacer=lb)
            if tok
            else None
        )
        doc = await generate(
            data, req, have=WalkData.model_validate(old["snapshot"]["walk"]),
            picks_cache=old["snapshot"]["picks"], popularity=pop, lb=lb,
        )  # fmt: skip
    (OUT / f"{name}.json").write_text(json.dumps(doc, indent=1))
    for label, d in (("before", old), ("after ", doc)):
        c = Counter(r["artist_mbid"] for r in d["tracks"] if not r["locked"] and not r["reserve"])
        print(f"{label}: songs per artist {dict(sorted(Counter(c.values()).items()))}, "
              f"{sum(c.values())} songs, {len(c)} artists")  # fmt: skip
    print("MusicBrainz calls:", metrics.summary().get("mb", {}).get("calls", 0))


asyncio.run(main(sys.argv[1], sys.argv[2]))
