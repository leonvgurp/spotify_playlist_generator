"""Does a contact in the User-Agent change MusicBrainz's 503 rate? 30 identical calls per arm.

Requests alternate between the two User-Agents (A, B, A, B, ...) at the same ~1 request/second
pace, one attempt each (no retries, so every 503 is counted). Sample sizes this small cannot
prove a difference; the point is to see whether there is an obvious one.
"""

import asyncio
import time

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import MB, USER_AGENT, RateLimiter

URL = f"{MB}/artist/a74b1b7f-71a5-4011-9441-d0b5e4122711"  # Radiohead, identical every time


async def main(n=30):
    contact = Settings.load().open_data_contact
    arms = {"with contact": f"{USER_AGENT} ( {contact} )", "without contact": USER_AGENT}
    stats = {k: {"ok": 0, "503": 0, "other": 0, "latency": []} for k in arms}
    limiter = RateLimiter(1.05)
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        for _ in range(n):
            for arm, agent in arms.items():  # strictly interleaved
                await limiter.wait()
                started = time.perf_counter()
                r = await client.get(URL, params={"fmt": "json"}, headers={"User-Agent": agent})
                stats[arm]["latency"].append(time.perf_counter() - started)
                key = "ok" if r.status_code == 200 else "503" if r.status_code == 503 else "other"
                stats[arm][key] += 1
    for arm, s in stats.items():
        print(
            f"{arm:16s} 200: {s['ok']:2d}   503: {s['503']:2d} ({100 * s['503'] / n:.0f}%)   "
            f"other: {s['other']}   median latency {sorted(s['latency'])[n // 2] * 1000:.0f} ms"
        )


if __name__ == "__main__":
    asyncio.run(main())
