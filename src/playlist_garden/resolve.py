"""Turn ranked artists into verified Spotify tracks, and count every step (the funnel).

Recording-popularity proxy per artist (always a proxy, never plays):
  C (primary)  Spotify search `artist:"X"` result order, de-duplicated on normalized title,
               excluding alternate versions by title and compilation/live albums.
  B (fallback) MusicBrainz singles (rating votes, then date) -> labs acr-lookup -> canonical MBID
               -> labs spotify-id-from-mbid -> budgeted Spotify title search.
Only tracks that pass the final batched `GET /tracks?ids=` verification count as resolved.
"""

import asyncio
from collections import Counter
from dataclasses import dataclass, field

from .matching import candidate_problem, title_key, verify_track
from .providers import ProviderError, track_from
from .proxies import accept_titles, single_candidates


@dataclass
class Funnel:
    counts: Counter = field(default_factory=Counter)
    dropped: Counter = field(default_factory=Counter)

    def drop(self, reason, n=1):
        self.dropped[reason] += n

    def as_dict(self):
        return {"counts": dict(self.counts), "dropped": dict(self.dropped)}


@dataclass
class Pick:
    artist_mbid: str
    artist: str
    track_id: str
    title: str
    proxy: str  # "C" | "B"
    how: str  # spotify-search-order | labs-mapping | spotify-title-search
    length_ms: int | None = None  # MusicBrainz length, when known
    isrc: str | None = None
    verified: str = ""


class Resolver:
    def __init__(self, data, spotify, funnel: Funnel, search_cap=150):
        self.data, self.spotify, self.funnel = data, spotify, funnel
        self.search_cap, self.searches = search_cap, 0
        self.slots = asyncio.Semaphore(4)

    async def search(self, query):
        """One Spotify search page(s); returns tracks or None when the budget is spent."""
        if self.searches >= self.search_cap:
            self.funnel.drop("search_cap_reached")
            return None
        self.searches += 1
        self.funnel.counts["spotify_searches"] += 1
        async with self.slots:
            result = await self.spotify.call(
                "GET", "/search", params={"q": query, "type": "track", "limit": 10}
            )
        return [track_from(d) for d in result.get("tracks", {}).get("items", []) if d]

    # --- C: Spotify search order -----------------------------------------------------------
    async def proxy_c(self, artist, need):
        query = 'artist:"' + artist.replace('"', "") + '"'
        try:
            tracks = await self.search(query)
        except ProviderError:
            self.funnel.drop("spotify_search_error")
            return []
        valid, seen = [], set()
        for t in tracks or []:
            problem = candidate_problem(t, artist)
            if problem:
                self.funnel.drop("c:" + problem)
            elif title_key(t.name) in seen:
                self.funnel.drop("c:duplicate_title")
            else:
                seen.add(title_key(t.name))
                valid.append(t)
        self.funnel.counts["c_candidates"] += len(valid)
        return valid[:need]

    # --- B: MusicBrainz singles + labs mapping ------------------------------------------------
    async def proxy_b(self, shortfalls):
        """shortfalls: [(artist_mbid, name, need)] -> picks (spotify ids from labs or search)."""
        windows = {}
        for mbid, name, need in shortfalls:
            try:
                windows[mbid] = (await single_candidates(self.data, mbid, need))[0]
            except ProviderError:
                self.funnel.drop("b:musicbrainz_error")
        pairs = [(n, g["title"]) for m, n, _ in shortfalls for g in windows.get(m, [])]
        rows = []
        for i in range(0, len(pairs), 100):
            rows += await self.data.acr_lookup(pairs[i : i + 100])
        ranked, k = [], 0
        for mbid, name, need in shortfalls:
            w = windows.get(mbid, [])
            titles = accept_titles(mbid, w, rows[k : k + len(w)], need)
            k += len(w)
            self.funnel.drop("b:no_single_mapped", max(0, need - len(titles)))
            ranked += [(mbid, name, t.split(" [")[0], rec) for t, rec in titles]
        canon = []
        for i in range(0, len(ranked), 100):
            canon += await self.data.canonical_rows([r[3] for r in ranked[i : i + 100]])
        unique = {}
        for (mbid, name, title, _), row in zip(ranked, canon):
            key = row["canonical_recording_mbid"]
            if key in unique:
                self.funnel.drop("b:duplicate_canonical")
            else:
                unique[key] = (mbid, name, title, row)
        self.funnel.counts["b_candidates"] += len(unique)
        keys = list(unique)
        ids = []
        for i in range(0, len(keys), 100):
            ids += await self.data.spotify_ids(keys[i : i + 100])
        picks = []
        for key, found in zip(keys, ids):
            mbid, name, title, row = unique[key]
            length = row.get("length")
            if found:
                self.funnel.counts["labs_mapped"] += 1
                picks.append(Pick(mbid, name, found[0], title, "B", "labs-mapping", length))
                continue
            # Unmapped: budgeted Spotify title search, verified by the same rules.
            self.funnel.counts["title_searched"] += 1
            try:
                results = await self.search(
                    f'artist:"{name.replace(chr(34), "")}" track:"{title.replace(chr(34), "")}"'
                )
            except ProviderError:
                self.funnel.drop("spotify_search_error")
                continue
            if results is None:
                continue
            verdicts = [(verify_track(t, name, title, length), t) for t in results]
            good = [t for v, t in verdicts if v == "ok"]
            if good:
                best = min(good, key=lambda t: abs(t.duration_ms - (length or t.duration_ms)))
                self.funnel.counts["search_hits"] += 1
                picks.append(
                    Pick(mbid, name, best.id, title, "B", "spotify-title-search", length, best.isrc)
                )
            else:
                reasons = Counter(v for v, _ in verdicts) or Counter({"no_results": 1})
                # report the most informative reason: prefer duration/title over artist noise
                for reason in ("duration_mismatch", "alternate_version", "title_mismatch"):
                    if reasons.get(reason):
                        break
                else:
                    reason = reasons.most_common(1)[0][0]
                self.funnel.drop("search_miss:" + reason)
        return picks

    # --- verification ---------------------------------------------------------------------------
    async def verify(self, picks, known):
        """Batched GET /tracks?ids= (<=50 each). `known` maps track id -> Track from search."""
        fetched = {}
        ids = [p.track_id for p in picks]
        for i in range(0, len(ids), 50):
            result = await self.spotify.call(
                "GET", "/tracks", params={"ids": ",".join(ids[i : i + 50])}
            )
            self.funnel.counts["verify_calls"] += 1
            for d in result.get("tracks", []):
                if d:
                    fetched[d["id"]] = track_from(d)
        good = []
        for p in picks:
            t = fetched.get(p.track_id)
            seen = known.get(p.track_id)
            # Spotify-search-order picks are verified against what the search showed.
            title = seen.name if seen else p.title
            length = seen.duration_ms if seen else p.length_ms
            isrc = seen.isrc if seen else p.isrc
            verdict = verify_track(t, p.artist, title, length, isrc)
            p.verified = verdict
            if verdict == "ok":
                good.append(p)
            else:
                self.funnel.drop("verify:" + verdict)
        self.funnel.counts["verified"] += len(good)
        return good

    async def run(self, pool, names, per_artist, target):
        """Walk `pool` (artist MBIDs, best first) in chunks until `target` tracks are verified."""
        done: list[Pick] = []
        chunk = max(4, 12 // per_artist)
        seen_ids = set()
        for i in range(0, len(pool), chunk):
            if len(done) >= target:
                break
            part = pool[i : i + chunk]
            self.funnel.counts["artists_considered"] += len(part)
            c_results = await asyncio.gather(*(self.proxy_c(names[m], per_artist) for m in part))
            picks, known, shortfalls = [], {}, []
            for mbid, tracks in zip(part, c_results):
                for t in tracks:
                    known[t.id] = t
                    picks.append(
                        Pick(
                            mbid,
                            names[mbid],
                            t.id,
                            t.name,
                            "C",
                            "spotify-search-order",
                            isrc=t.isrc,
                        )
                    )
                if len(tracks) < per_artist:
                    shortfalls.append((mbid, names[mbid], per_artist - len(tracks)))
            self.funnel.counts["c_picks"] += len(picks)
            if shortfalls:
                self.funnel.counts["b_artists"] += len(shortfalls)
                picks += await self.proxy_b(shortfalls)
            fresh = []
            for p in picks:
                if p.track_id in seen_ids:
                    self.funnel.drop("duplicate_track")
                else:
                    seen_ids.add(p.track_id)
                    fresh.append(p)
            if fresh:
                done += await self.verify(fresh, known)
        return done[:target] if len(done) > target else done
