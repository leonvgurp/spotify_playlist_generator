"""Tokenless ListenBrainz API calls (api.listenbrainz.org): lb-radio, tag radio, popularity counts.

These endpoints need no account token, so none is sent here (the token stays in popularity.py).
Calls are paced from the API's own rate-limit headers (limit 30 per window; the docs ask clients
to stay near one call per second), and one breaker per source keeps a failing source from failing
the run: it is skipped, the reason is counted, and the caller is told once.
"""

import asyncio
import time
from collections import Counter

import httpx

API = "https://api.listenbrainz.org"
USER_AGENT = "playlist-garden/0.1"
MIN_INTERVAL = 0.25  # seconds between request starts (4 per second at most)
BREAKER_AFTER = 3  # consecutive failures that stop a source for the run


class LBApi:
    def __init__(self, client: httpx.AsyncClient, metrics=None, contact=""):
        self.client, self.metrics = client, metrics
        self.user_agent = USER_AGENT + (f" ( {contact} )" if contact else "")
        self.notes: list[str] = []
        self.events: Counter = Counter()  # "<source>:<reason>" -> count (shown in the funnel)
        self.calls: Counter = Counter()
        self.stopped: dict[str, str] = {}  # source -> reason
        self.wait_s = 0.0
        self._streak: Counter = Counter()
        self._lock = asyncio.Lock()
        self._next = 0.0
        self._pause_until = 0.0

    def _note(self, text):
        if text not in self.notes:
            self.notes.append(text)

    def available(self, source):
        return source not in self.stopped

    def stop(self, source, reason, text):
        self.stopped[source] = reason
        self._note(text)

    async def _pace(self):
        async with self._lock:
            now = time.monotonic()
            wait = max(self._next - now, self._pause_until - now, 0.0)
            if wait:
                self.wait_s += wait
                if self.metrics is not None:
                    self.metrics.wait["listenbrainz:api"] += wait
                await asyncio.sleep(wait)
            self._next = time.monotonic() + MIN_INTERVAL

    def pause(self, seconds):
        """Hold every ListenBrainz request for `seconds` (the one shared pace)."""
        self._pause_until = max(self._pause_until, time.monotonic() + seconds)

    def _read_limits(self, response):
        try:
            remaining = int(response.headers.get("x-ratelimit-remaining", "99"))
            reset_in = float(response.headers.get("x-ratelimit-reset-in", "0"))
        except ValueError:
            return
        if remaining <= 2:
            self._pause_until = time.monotonic() + reset_in + 0.2

    def _failed(self, source, reason):
        self.events[f"{source}:{reason}"] += 1
        self._streak[source] += 1
        if self._streak[source] >= BREAKER_AFTER:
            self.stop(
                source,
                reason,
                f"ListenBrainz {source} kept failing ({reason}); it was skipped for the rest of "
                "this run.",
            )
        return None

    async def request(self, source, method, path, **kwargs):
        """JSON body, or None when this call failed (or the source is stopped)."""
        if not self.available(source):
            return None
        await self._pace()
        started = time.perf_counter()
        self.calls[source] += 1
        try:
            response = await self.client.request(
                method,
                f"{API}{path}",
                headers={"User-Agent": self.user_agent},
                timeout=30,
                **kwargs,
            )
        except httpx.TimeoutException:
            return self._failed(source, "timeout")
        except httpx.HTTPError as error:
            return self._failed(source, type(error).__name__)
        finally:
            if self.metrics is not None:
                self.metrics.record("listenbrainz:api", time.perf_counter() - started)
        self._read_limits(response)
        status = response.status_code
        if status == 429:
            self.events[f"{source}:http_429"] += 1
            delay = response.headers.get("Retry-After", "")
            for name in ("lb-radio", "tag-radio", "popularity-counts"):
                self.stopped.setdefault(name, "http_429")
            self._note(
                "ListenBrainz asked us to slow down (HTTP 429"
                + (f", retry after {delay} s" if delay else "")
                + "); its extra sources were skipped for the rest of this run."
            )
            return None
        if status != 200:
            return self._failed(source, f"http_{status}")
        try:
            body = response.json()
        except ValueError:
            return self._failed(source, "bad_json")
        self._streak[source] = 0
        return body

    # --- endpoints ----------------------------------------------------------------------------
    async def radio_artists(self, mbid, mode="easy", similar=50, per=5):
        """{similar artist MBID: [{"recording_mbid", "similar_artist_name", "total_listen_count"}]}.

        The server samples the seed's similarity list at random (one artist per bin of ranks, the
        bin width and offset set by `mode`), and Flask sorts the keys, so neither the order nor
        two calls' contents are stable. The seed itself is included and is removed here."""
        body = await self.request(
            "lb-radio",
            "GET",
            f"/1/lb-radio/artist/{mbid}",
            params={
                "mode": mode,
                "max_similar_artists": similar,
                "max_recordings_per_artist": per,
                "pop_begin": 0,
                "pop_end": 100,
            },
        )
        if not isinstance(body, dict):
            return None
        return {
            a: [r for r in rows if isinstance(r, dict)]
            for a, rows in body.items()
            if a != mbid and isinstance(rows, list)
        }

    async def tag_radio(self, tag, count=50):
        """[{"recording_mbid", "percent", "tag_count", "source"}] for recordings tagged `tag`."""
        body = await self.request(
            "tag-radio",
            "GET",
            "/1/lb-radio/tags",
            params={"tag": tag, "operator": "or", "pop_begin": 0, "pop_end": 100, "count": count},
        )
        if not isinstance(body, list):
            return None
        return [r for r in body if isinstance(r, dict) and r.get("recording_mbid")]

    async def recording_counts(self, mbids):
        """{recording MBID: {"listens", "listeners"}} (only MBIDs ListenBrainz has counts for)."""
        mbids = list(dict.fromkeys(mbids))
        if not mbids:
            return {}
        body = await self.request(
            "popularity-counts", "POST", "/1/popularity/recording", json={"recording_mbids": mbids}
        )
        if not isinstance(body, list):
            return None
        return {
            row["recording_mbid"]: {
                "listens": row.get("total_listen_count") or 0,
                "listeners": row.get("total_user_count") or 0,
            }
            for row in body
            if isinstance(row, dict)
            and row.get("recording_mbid")
            and row.get("total_listen_count") is not None
        }
