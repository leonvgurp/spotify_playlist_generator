"""Live clients for MusicBrainz and ListenBrainz labs, with batching and instrumentation.

Endpoint shapes were verified live on 2026-12-17:
  * labs POST /acr-lookup/json            [{artist_credit_name, recording_name}] -> rows with
    `index` (results are NOT returned in request order), `artist_mbids`, canonical `recording_mbid`.
  * labs POST /recording-mbid-lookup/json [{recording_mbid}] -> `canonical_recording_mbid`.
  * labs POST /spotify-id-from-mbid/json  [{recording_mbid}] -> `spotify_track_ids`; only works
    for canonical MBIDs (non-canonical returns []).
  * labs GET  /similar-artists/json?artist_mbids=..&algorithm=..
  * labs GET  /similar-recordings/json?recording_mbids=..&algorithm=.. (canonical MBIDs only)
  * MusicBrainz web service, 1 request/second, bursts return HTTP 503.
"""

import asyncio
import json
import os
import re
import sqlite3
import statistics
import time
from collections import defaultdict

import httpx

from .providers import ProviderError

USER_AGENT = "playlist-garden/0.1 (personal local tool)"
MB = "https://musicbrainz.org/ws/2"
LABS = "https://labs.api.listenbrainz.org"


def service_name(source):
    return "MusicBrainz" if source == "mb" else "ListenBrainz"


class Metrics:
    """Per-source call counts, latencies, rate-limiter waits, 429s and errors."""

    def __init__(self):
        self.latency = defaultdict(list)
        self.wait = defaultdict(float)
        self.throttled = defaultdict(int)
        self.errors = defaultdict(int)
        self.backoff = defaultdict(float)  # seconds slept after 429/503/network errors
        self.peak = defaultdict(int)  # max requests in flight at once
        self.busy = defaultdict(float)  # wall seconds with at least one request in flight
        self._inflight = defaultdict(int)
        self._busy_since = {}
        self.started = time.perf_counter()

    def begin(self, source):
        if self._inflight[source] == 0:
            self._busy_since[source] = time.perf_counter()
        self._inflight[source] += 1
        self.peak[source] = max(self.peak[source], self._inflight[source])

    def end(self, source):
        self._inflight[source] -= 1
        if self._inflight[source] == 0:
            self.busy[source] += time.perf_counter() - self._busy_since.pop(source)

    def record(self, source, seconds):
        self.latency[source].append(seconds)

    def summary(self):
        rows = {}
        for source, values in sorted(self.latency.items()):
            values = sorted(values)
            p95 = values[min(len(values) - 1, int(0.95 * len(values)))]
            rows[source] = {
                "calls": len(values),
                "time_s": round(sum(values), 2),
                "p50_s": round(statistics.median(values), 3),
                "p95_s": round(p95, 3),
                "wait_s": round(self.wait[source], 2),
                "backoff_s": round(self.backoff[source], 2),
                "peak_inflight": self.peak[source],
                "busy_s": round(self.busy[source], 2),
                "throttled": self.throttled[source],
                "errors": self.errors[source],
            }
        return rows

    def calls(self, prefix):
        return sum(len(v) for k, v in self.latency.items() if k.startswith(prefix))


class RateLimiter:
    def __init__(self, interval):
        self.interval, self.next_at, self.lock = interval, 0.0, asyncio.Lock()

    async def wait(self):
        async with self.lock:
            now = time.monotonic()
            delay = max(0.0, self.next_at - now)
            self.next_at = max(now, self.next_at) + self.interval
        if delay:
            await asyncio.sleep(delay)
        return delay


PERSISTED = {"mb", "tags", "lbpop"}  # MusicBrainz lookups + public ListenBrainz counts


class DiskCache:
    """30-day persistent cache for MusicBrainz lookups only (never Spotify, never labs).

    Name -> MBID matches, artist tags and per-artist single candidates change slowly, and MB is
    the rate-limited source. Misses are cached too.

    Stored values are public catalogue data keyed by MBID or by the names the user typed, in a
    file under the git-ignored data directory with owner-only permissions.
    """

    def __init__(self, path, ttl=30 * 24 * 3600):
        self.ttl = ttl
        self.db = sqlite3.connect(path)
        self.db.execute(
            "CREATE TABLE IF NOT EXISTS cache (key TEXT PRIMARY KEY, value TEXT, expires REAL)"
        )
        self.db.commit()
        os.chmod(path, 0o600)
        self.hits, self.misses = defaultdict(int), defaultdict(int)

    @staticmethod
    def source_of(key):
        try:
            parts = json.loads(key)
            kind = parts[0]
        except (ValueError, IndexError, TypeError):
            return "other"
        if kind == "labs":
            return f"labs:{parts[1]}"
        return {
            "acr": "labs:acr-lookup",
            "canon": "labs:recording-mbid-lookup",
            "sp": "labs:spotify-id-from-mbid",
            "tags": "mb",  # batched MusicBrainz artist search
            "lbpop": "listenbrainz:popularity",
        }.get(kind, kind)

    def get(self, key):
        source = self.source_of(key)
        row = self.db.execute("SELECT value, expires FROM cache WHERE key=?", (key,)).fetchone()
        if row and row[1] > time.time():
            self.hits[source] += 1
            return True, json.loads(row[0])
        self.misses[source] += 1
        return False, None

    def hit_rates(self):
        out = {}
        for source in sorted(set(self.hits) | set(self.misses)):
            h, m = self.hits[source], self.misses[source]
            out[source] = {"hits": h, "misses": m, "rate": round(h / (h + m), 2)}
        return out

    def put(self, key, value):
        self.db.execute(
            "INSERT OR REPLACE INTO cache VALUES (?, ?, ?)",
            (key, json.dumps(value), time.time() + self.ttl),
        )
        self.db.commit()


class OpenData:
    """In-process memoised access. The memo lives only as long as this object."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        metrics: Metrics | None = None,
        labs_slots=4,
        cache: DiskCache | None = None,
        contact: str = "",
        mb_limiter: "RateLimiter | None" = None,
        max_attempts=9,
        max_pause=20,
    ):
        self.client = client
        self.user_agent = USER_AGENT + (f" ( {contact} )" if contact else "")
        self.cache = cache
        self.metrics = metrics or Metrics()
        # Shared across instances in the app so concurrent requests keep to ~1 MB request/second.
        self.mb_limiter = mb_limiter or RateLimiter(1.05)
        self.labs_slots = asyncio.Semaphore(labs_slots)
        self.memo: dict = {}
        # Interactive lookups (a person is waiting) use few attempts and short pauses.
        self.max_attempts, self.max_pause = max_attempts, max_pause

    async def _request(self, source, method, url, *, limiter=None, slots=None, **kwargs):
        headers = {"User-Agent": self.user_agent, **kwargs.pop("headers", {})}
        for attempt in range(self.max_attempts):
            if limiter:
                self.metrics.wait[source] += await limiter.wait()
            started = time.perf_counter()
            try:
                if slots:
                    async with slots:
                        self.metrics.begin(source)
                        try:
                            response = await self.client.request(
                                method, url, headers=headers, **kwargs
                            )
                        finally:
                            self.metrics.end(source)
                else:
                    self.metrics.begin(source)
                    try:
                        response = await self.client.request(method, url, headers=headers, **kwargs)
                    finally:
                        self.metrics.end(source)
            except httpx.RequestError:
                self.metrics.record(source, time.perf_counter() - started)
                self.metrics.errors[source] += 1
                if attempt < self.max_attempts - 1:
                    self.metrics.backoff[source] += 1 + attempt
                    await asyncio.sleep(1 + attempt)
                    continue
                raise ProviderError(
                    f"{service_name(source)} could not be reached after {self.max_attempts} "
                    "tries. Check your connection, wait a moment, and try again."
                ) from None
            self.metrics.record(source, time.perf_counter() - started)
            if response.status_code in (429, 500, 502, 503, 504):
                self.metrics.throttled[source] += 1
                try:
                    delay = float(response.headers.get("Retry-After", "2"))
                except ValueError:
                    delay = 2
                if attempt < self.max_attempts - 1:
                    # MB's 503s come from a global limiter shared by all clients (header
                    # x-ratelimit-zone: global), so be patient rather than fail the run.
                    pause = min(max(delay, 1.0) * 1.6**attempt, self.max_pause)
                    self.metrics.backoff[source] += pause
                    await asyncio.sleep(pause)
                    continue
            if response.status_code >= 400:
                self.metrics.errors[source] += 1
                if response.status_code in (429, 500, 502, 503, 504):
                    raise ProviderError(
                        f"{service_name(source)} is overloaded or unavailable right now (HTTP "
                        f"{response.status_code}, still failing after {self.max_attempts} "
                        f"{'try' if self.max_attempts == 1 else 'tries'}). This is on their side, "
                        "not yours. Wait a minute or two and try again."
                    )
                raise ProviderError(f"{service_name(source)} returned HTTP {response.status_code}.")
            try:
                return response.json()
            except ValueError:
                self.metrics.errors[source] += 1
                raise ProviderError(f"{source} returned an invalid response.") from None
        raise ProviderError(f"{source} request failed.")

    def _lookup(self, key):
        """In-process memo first, then the disk cache. Returns (hit, value)."""
        if key in self.memo:
            return True, self.memo[key]
        if self.cache and key[0] in PERSISTED:
            hit, value = self.cache.get(json.dumps(key, default=str))
            if hit:
                self.memo[key] = value
                return True, value
        return False, None

    def _store(self, key, value):
        self.memo[key] = value
        if self.cache and key[0] in PERSISTED:
            self.cache.put(json.dumps(key, default=str), value)
        return value

    async def mb(self, path, **params):
        key = ("mb", path, tuple(sorted(params.items())))
        hit, value = self._lookup(key)
        if hit:
            return value
        return self._store(
            key,
            await self._request(
                "mb",
                "GET",
                f"{MB}/{path}",
                limiter=self.mb_limiter,
                params={**params, "fmt": "json"},
            ),
        )

    async def labs_post(self, endpoint, rows):
        return await self._request(
            f"labs:{endpoint}",
            "POST",
            f"{LABS}/{endpoint}/json",
            slots=self.labs_slots,
            json=rows,
        )

    async def permitted(self, endpoint):
        """The algorithm strings labs accepts for `endpoint`, read from its own 400 response.

        [] when labs can't be asked: callers then use the pinned string only."""
        key = ("permitted", endpoint)
        if key in self.memo:
            return self.memo[key]
        param = "artist_mbids" if endpoint == "similar-artists" else "recording_mbids"
        found: list[str] = []
        try:
            async with self.labs_slots:
                response = await self.client.get(
                    f"{LABS}/{endpoint}/json",
                    params={param: "00000000-0000-0000-0000-000000000000", "algorithm": "x"},
                    headers={"User-Agent": self.user_agent},
                )
            if response.status_code == 400 and "permitted:" in response.text:
                listed = response.text.split("permitted:")[1].split("(type=")[0]
                found = re.findall(r"&#39;([^&]+)&#39;", listed)
        except httpx.HTTPError:
            found = []
        self.memo[key] = found
        return found

    async def labs_get(self, endpoint, **params):
        key = ("labs", endpoint, tuple(sorted(params.items())))
        hit, value = self._lookup(key)
        if hit:
            return value
        return self._store(
            key,
            await self._request(
                f"labs:{endpoint}",
                "GET",
                f"{LABS}/{endpoint}/json",
                slots=self.labs_slots,
                params=params,
            ),
        )

    # --- batched labs lookups (one request per call, list input) -------------------------

    async def acr_lookup(self, pairs):
        """pairs: [(artist_name, recording_name)] -> rows in request order (None if absent)."""
        pairs = list(pairs)
        missing = [p for p in dict.fromkeys(pairs) if not self._lookup(("acr", p))[0]]
        if missing:
            rows = await self.labs_post(
                "acr-lookup",
                [{"artist_credit_name": a, "recording_name": r} for a, r in missing],
            )
            by_index = {r.get("index"): r for r in rows}
            for i, pair in enumerate(missing):
                self._store(("acr", pair), by_index.get(i))
        return [self._lookup(("acr", p))[1] for p in pairs]

    async def canonical_rows(self, mbids):
        """Any recording MBIDs -> lookup rows (canonical MBID, length, artist MBIDs, names)."""
        mbids = list(mbids)
        missing = [m for m in dict.fromkeys(mbids) if not self._lookup(("canon", m))[0]]
        if missing:
            rows = await self.labs_post(
                "recording-mbid-lookup", [{"recording_mbid": m} for m in missing]
            )
            found = {r["recording_mbid"]: r for r in rows}
            for m in missing:
                self._store(
                    ("canon", m),
                    found.get(m) or {"recording_mbid": m, "canonical_recording_mbid": m},
                )
        return [self._lookup(("canon", m))[1] for m in mbids]

    async def canonical(self, mbids):
        rows = await self.canonical_rows(mbids)
        return [r["canonical_recording_mbid"] for r in rows]

    async def spotify_ids(self, canonical_mbids):
        """Canonical recording MBIDs -> list of Spotify track IDs (possibly empty)."""
        mbids = list(canonical_mbids)
        missing = [m for m in dict.fromkeys(mbids) if not self._lookup(("sp", m))[0]]
        if missing:
            rows = await self.labs_post(
                "spotify-id-from-mbid", [{"recording_mbid": m} for m in missing]
            )
            found = {r["recording_mbid"]: r.get("spotify_track_ids") or [] for r in rows}
            for m in missing:
                self._store(("sp", m), found.get(m, []))
        return [self._lookup(("sp", m))[1] for m in mbids]

    async def artist_cards(self, mbids):
        """{mbid: {"name", "tags"}} for many artists: ONE MB search per 25 (`arid:(a OR b ...)`).

        Cached per artist (30 days on disk), so a repeat run costs no MusicBrainz calls."""
        mbids = list(dict.fromkeys(mbids))
        missing = [m for m in mbids if not self._lookup(("tags", m))[0]]
        for i in range(0, len(missing), 25):
            chunk = missing[i : i + 25]
            found = await self._request(
                "mb",
                "GET",
                f"{MB}/artist",
                limiter=self.mb_limiter,
                params={"query": "arid:(" + " OR ".join(chunk) + ")", "limit": 100, "fmt": "json"},
            )
            by_id = {a["id"]: a for a in found.get("artists", [])}
            for m in chunk:
                card = by_id.get(m, {})
                tags = sorted(card.get("tags", []), key=lambda t: -t["count"])
                self._store(
                    ("tags", m),
                    {"name": card.get("name", ""), "tags": [t["name"] for t in tags][:10]},
                )
        return {m: self._lookup(("tags", m))[1] for m in mbids}

    async def artist_tags(self, mbids):
        return {m: c["tags"] for m, c in (await self.artist_cards(mbids)).items()}
