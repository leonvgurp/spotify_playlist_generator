"""Optional ListenBrainz listen counts for an artist's recordings (needs LISTENBRAINZ_TOKEN).

SECURITY: the token is a full ListenBrainz account credential. It lives in this object only; it is
sent solely as an `Authorization` header to api.listenbrainz.org, and is never placed in a URL,
cache key or value, log line, exception, snapshot or export. `__repr__` hides it. What is cached
is public catalogue data (recording MBIDs, titles, listen counts) keyed by artist MBID.

Failure policy:
  401 / 403   token rejected: stop popularity calls for this run, note it once, use the proxy
  429         stop for this run and remember Retry-After (`blocked_until`)
  5xx / timeouts / bad JSON / 400   fall back for that artist only
"""

import asyncio
import json
import time
from collections import Counter

import httpx

API = "https://api.listenbrainz.org"
USER_AGENT = "playlist-garden/0.1"
LABEL = "popularity: ListenBrainz listens"
KEEP = 40  # recordings kept per artist (the API returns every recording, often thousands)


class ListenBrainzPopularity:
    def __init__(
        self,
        client: httpx.AsyncClient,
        token: str,
        cache=None,
        metrics=None,
        blocked_until=0.0,
        concurrency=3,
        pacer=None,
    ):
        self._token = token
        self.pacer = pacer  # optional LBApi: one shared pace for every ListenBrainz call
        self.client, self.cache, self.metrics = client, cache, metrics
        self.blocked_until = blocked_until
        self.stopped = False  # no further calls this run
        self.notes: list[str] = []
        self.calls = self.hits = self.fallbacks = 0
        # Why lookups failed or were slow: aggregated by reason, plus the first few raw events
        # (status, exception type, seconds, Retry-After, attempt). Public facts only.
        self.reasons: Counter = Counter()
        self.events: list[dict] = []
        self.sleep_s = 0.0  # time spent pausing for the rate limit (not response time)
        self.queue_s = 0.0  # time spent waiting for a free slot (not response time)
        self._slots = asyncio.Semaphore(concurrency)
        self._pause_until = 0.0

    def __repr__(self):
        return f"ListenBrainzPopularity(enabled={bool(self._token)})"

    @property
    def enabled(self):
        return bool(self._token) and not self.stopped and time.time() >= self.blocked_until

    def _event(self, reason, elapsed, status=None, error=None, retry_after=None, **extra):
        self.reasons[reason] += 1
        if len(self.events) < 60:
            self.events.append(
                {
                    "reason": reason,
                    "status": status,
                    "exception": error,
                    "elapsed_s": round(elapsed, 2),
                    "retry_after": retry_after,
                    "attempt": 1,  # lookups are never retried
                    **extra,
                }
            )

    def _describe(self, response):
        """Public facts about a body we could not parse (never the token)."""
        kind = response.headers.get("content-type", "")
        info = {"content_type": kind, "bytes": len(response.content)}
        try:
            body = response.json()
            info["shape"] = type(body).__name__ + (
                f" of {len(body)}" if hasattr(body, "__len__") else ""
            )
        except ValueError:
            head = response.text[:160].replace("\n", " ")
            info["shape"] = "not JSON"
            info["body_head"] = head.replace(self._token, "<token>") if self._token else head
        return info

    def _note(self, text):
        if text not in self.notes:
            self.notes.append(text)

    @staticmethod
    def compact(rows):
        """Keep only public fields for the top recordings, so the cache stays small."""
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise TypeError("unexpected response shape")
        out = []
        for r in sorted(rows, key=lambda r: -(r.get("total_listen_count") or 0))[:KEEP]:
            out.append(
                {
                    "recording_mbid": r["recording_mbid"],
                    "title": r["recording_name"],
                    "release": r.get("release_name") or "",
                    "artist_mbids": r.get("artist_mbids") or [],
                    "length": r.get("length"),
                    "listens": r.get("total_listen_count") or 0,
                    "users": r.get("total_user_count") or 0,
                }
            )
        return out

    async def top_recordings(self, artist_mbid):
        """Compact top recordings for an artist, or None when unavailable (caller falls back)."""
        key = ["lbpop", artist_mbid]
        if self.cache:
            hit, value = self.cache.get(json.dumps(key))
            if hit:
                self.hits += 1
                return value
        if not self.enabled:
            return None
        queued = time.perf_counter()
        async with self._slots:
            self.queue_s += time.perf_counter() - queued
            if not self.enabled:
                return None
            wait = self._pause_until - time.monotonic()
            if wait > 0:
                self.sleep_s += min(wait, 15)
                if self.metrics is not None:
                    self.metrics.wait["listenbrainz:popularity"] += min(wait, 15)
                await asyncio.sleep(min(wait, 15))
            if self.pacer is not None:
                await self.pacer._pace()
            started = time.perf_counter()
            self.calls += 1
            try:
                response = await self.client.get(
                    f"{API}/1/popularity/top-recordings-for-artist/{artist_mbid}",
                    headers={"Authorization": f"Token {self._token}", "User-Agent": USER_AGENT},
                    timeout=30,
                )
            except httpx.HTTPError as error:
                self.fallbacks += 1
                kind = "timeout" if isinstance(error, httpx.TimeoutException) else "network"
                self._event(kind, time.perf_counter() - started, error=type(error).__name__)
                return None
            finally:
                elapsed = time.perf_counter() - started
                if self.metrics is not None:
                    self.metrics.record("listenbrainz:popularity", elapsed)
            self._read_limits(response)
            if self.pacer is not None:
                self.pacer._read_limits(response)
            status = response.status_code
            if status != 200 or elapsed > 5:
                self._event(
                    f"http_{status}" if status != 200 else "slow_ok",
                    elapsed,
                    status=status,
                    retry_after=response.headers.get("Retry-After"),
                )
            if status in (401, 403):
                self.stopped = True
                self._note("ListenBrainz token rejected; using the popularity proxy instead.")
                return None
            if status == 429:
                try:
                    delay = float(response.headers.get("Retry-After", "30"))
                except ValueError:
                    delay = 30.0
                self.stopped = True
                self.blocked_until = time.time() + delay
                self._note(
                    "ListenBrainz rate limit reached; using the popularity proxy for the rest."
                )
                return None
            if status != 200:
                self.fallbacks += 1
                return None
            try:
                rows = self.compact(response.json())
            except (ValueError, KeyError, TypeError):
                self.fallbacks += 1
                self._event("bad_response", elapsed, status=status, **self._describe(response))
                return None
        if self.cache:
            self.cache.put(json.dumps(key), rows)
        return rows

    def _read_limits(self, response):
        """Slow down before the window is spent, using the API's own headers."""
        try:
            remaining = int(response.headers.get("x-ratelimit-remaining", "99"))
            reset_in = float(response.headers.get("x-ratelimit-reset-in", "0"))
        except ValueError:
            return
        if remaining <= 2:
            self._pause_until = time.monotonic() + reset_in + 0.2
