"""Spotify-free recording picker. Popularity here is always a PROXY, never play counts.

Per chosen artist, in rank order and in chunks (so we stop as soon as N + reserves are collected):
  1. recordings already seen in fetched labs `similar-recordings` data (free: no extra calls);
  2. MusicBrainz singles (type=single, ratings, paged) -> one batched labs acr-lookup per chunk
     -> canonical recording MBIDs; Live/Remix/DJ-mix/Compilation and alternate titles excluded;
  3. labs `spotify-id-from-mbid` (a ListenBrainz service, not Spotify quota), batched, stored.
Ordering within an artist prefers recordings labs says exist on Spotify, then recordings seen as
listening neighbours, then rating votes, then the earliest release. An artist whose best pick has
no rating votes and no neighbour evidence is flagged `low_confidence`.
"""

import asyncio
import re
from collections import Counter
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from .matching import LIVE_ALBUM, alternate_edit, alternate_version, normalized, title_key
from .open_data import OpenData
from .popularity import LABEL as LB_LABEL
from .providers import ProviderError
from .proxies import single_candidates

PROXY_LABEL = "popularity proxy: neighbour listens, then MusicBrainz single ratings, then date"
CHUNK = 8


# Release-group titles that are not songs (fan-club releases, "Volume N" compilations, ...). A
# deliberately conservative rule: a false "non-song" costs one candidate, never a wrong pick.
NON_SONG = re.compile(
    r"\b(fan\s*club|volume\s+(?:\d+|[ivxlc]+|one|two|three|four|five|six|seven|eight|nine|ten)"
    r"|vol\.?\s*\d+|greatest\s+hits|best\s+of|singles\s+collection|sampler|bootleg"
    r"|promo(?:tional)?\s+(?:single|cd|only))\b",
    re.I,
)
MAX_SEARCHES = 30  # labs recording-search calls per chunk of artists


def is_non_song(title):
    return bool(NON_SONG.search(title))


def split_double_a(title):
    """'A / B' -> ['A', 'B'] (a double A-side). 'AC/DC' and 'White Light/White Heat' stay whole."""
    parts = [p.strip() for p in title.split(" / ")]
    return parts if len(parts) > 1 and all(len(p) >= 2 for p in parts) else [title]


class PickRow(BaseModel):
    artist: str
    artist_mbid: str
    title: str
    recording_mbid: str  # canonical
    source: str  # "similar-recording" | "single"
    proxy: str = PROXY_LABEL
    votes: int = 0
    first_release: str = ""
    neighbour_score: float = 0.0
    listens: int = 0  # ListenBrainz total listens, when that source was used
    spotify_id: str | None = None
    flags: list[str] = Field(default_factory=list)


@dataclass
class Funnel:
    counts: Counter = field(default_factory=Counter)
    dropped: Counter = field(default_factory=Counter)
    unpicked: list = field(default_factory=list)  # artists with no confident pick

    def as_dict(self):
        return {
            "counts": dict(self.counts),
            "dropped": dict(self.dropped),
            "no_confident_picks": self.unpicked,
        }


def neighbour_picks(walk, artist_mbid, name):
    """Recordings by this artist already present in the fetched similar-recordings data."""
    best = {}
    for song in walk.songs.values():
        for n in song.neighbours:
            if artist_mbid in n.artist_mbids and not alternate_version(n.title):
                row = best.get(n.mbid)
                if row is None or n.score > row.neighbour_score:
                    best[n.mbid] = PickRow(
                        artist=name,
                        artist_mbid=artist_mbid,
                        title=n.title,
                        recording_mbid=n.mbid,
                        source="similar-recording",
                        neighbour_score=n.score,
                    )
    return sorted(best.values(), key=lambda r: -r.neighbour_score)


def tier(row):
    """0 neighbour evidence, 1 ListenBrainz listens, 2 single ratings/date (the agreed order)."""
    if row.source == "similar-recording":
        return 0
    return 1 if row.listens > 0 else 2


def order_options(rows, listens_first):
    """Order one artist's candidate recordings.

    Without ListenBrainz: Spotify-available first, then neighbour evidence, votes, earliest date.
    With it: neighbour evidence, then listens, then single ratings/date; within a tier,
    Spotify-available recordings come first."""

    def key(r):
        base = (
            r.spotify_id is None,
            -r.neighbour_score,
            -r.listens,
            -r.votes,
            r.first_release or "9999",
            r.title,
        )
        if listens_first:
            return (tier(r), *base)
        return (r.spotify_id is None, r.source != "similar-recording", *base[1:])

    return sorted(rows, key=key)


class RecordingPicker:
    def __init__(
        self,
        data: OpenData,
        funnel: Funnel,
        per_artist=3,
        popularity=None,
        source="musicbrainz",
        fallback=True,
    ):
        self.data, self.funnel, self.per_artist = data, funnel, per_artist
        self.fallback = fallback  # double-A split, non-song skip and recording-search rescue
        self.popularity = popularity  # optional ListenBrainzPopularity
        self.source = source  # "listenbrainz" makes listens the candidate source (experiment)
        self.cache: dict[str, list[PickRow]] = {}

    def _lb_rows(self, artist, mbid, rows):
        """ListenBrainz rows -> PickRows, excluding live/remix-looking titles and live releases."""
        out, seen = [], set()
        for r in rows:
            title = r["title"]
            if alternate_edit(title) or LIVE_ALBUM.search(r.get("release", "")):
                self.funnel.dropped["listenbrainz:alternate_or_live"] += 1
                continue
            key = title_key(title)
            if key in seen:
                continue
            seen.add(key)
            out.append(
                PickRow(
                    artist=artist,
                    artist_mbid=mbid,
                    title=title,
                    recording_mbid=r["recording_mbid"],
                    source="listenbrainz-popularity",
                    proxy=LB_LABEL,
                    listens=r["listens"],
                )
            )
        return out[:8]

    async def merge_many(self, items):
        """Add ListenBrainz recordings to several artists' options at once.

        items: [(artist name, artist mbid, ListenBrainz rows, existing options)].
        One batched labs canonical lookup and one batched Spotify-availability lookup cover the
        whole chunk, instead of one pair of calls per artist."""
        fresh = {m: self._lb_rows(n, m, rows) for n, m, rows, _ in items}
        flat = [r for rows in fresh.values() for r in rows]
        canon = []
        for i in range(0, len(flat), 100):
            canon += await self.data.canonical_rows([r.recording_mbid for r in flat[i : i + 100]])
        for r, c in zip(flat, canon):
            r.recording_mbid = c["canonical_recording_mbid"]
        merged, added = {}, []
        for _, m, _, existing in items:
            options = [r.model_copy(deep=True) for r in existing]
            by_mbid = {r.recording_mbid: r for r in options}
            by_title = {title_key(r.title): r for r in options}
            for r in fresh[m]:
                match = by_mbid.get(r.recording_mbid) or by_title.get(title_key(r.title))
                if match is not None:
                    match.listens = max(match.listens, r.listens)
                    if match.source == "single":  # the listens now explain this row's rank
                        match.source, match.proxy = "listenbrainz-popularity", LB_LABEL
                    match.flags = [f for f in match.flags if not f.startswith("low_confidence")]
                else:
                    options.append(r)
                    added.append(r)
            merged[m] = options
        ids = []
        for i in range(0, len(added), 100):
            ids += await self.data.spotify_ids([r.recording_mbid for r in added[i : i + 100]])
        for r, got in zip(added, ids):
            r.spotify_id = got[0] if got else None
        for m, options in merged.items():
            options = order_options(options, listens_first=True)
            if options and options[0].source == "single" and options[0].votes == 0:
                options[0].flags.append("low_confidence: no popularity signal")
            merged[m] = options
        return merged

    async def merge_listens(self, artist, mbid, lb_rows, existing):
        return (await self.merge_many([(artist, mbid, lb_rows, existing)]))[mbid]

    async def refine(self, chosen):
        """Re-rank picks with ListenBrainz listens, for the FINAL selected artists only."""
        pop = self.popularity
        if pop is None or not pop.enabled:
            return chosen
        artists = list(dict.fromkeys(p.artist_mbid for p, _ in chosen))
        names = {p.artist_mbid: p.artist for p, _ in chosen}
        results = await asyncio.gather(*(pop.top_recordings(m) for m in artists))
        items = []
        for mbid, rows in zip(artists, results):
            if rows is None:
                self.funnel.counts["listenbrainz_fallback_artists"] += 1
                continue
            self.funnel.counts["listenbrainz_artists"] += 1
            items.append((names[mbid], mbid, rows, self.cache.get(mbid, [])))
        if items:
            self.cache.update(await self.merge_many(items))
        used = {p.recording_mbid for p, _ in chosen}
        taken, out = Counter(), []
        for pick, score in chosen:
            options = self.cache.get(pick.artist_mbid, [])
            k = taken[pick.artist_mbid]
            taken[pick.artist_mbid] += 1
            better = options[k].model_copy(deep=True) if k < len(options) else None
            if better and better.recording_mbid != pick.recording_mbid:
                if better.recording_mbid in used:
                    out.append((pick, score))
                    continue
                used.discard(pick.recording_mbid)
                used.add(better.recording_mbid)
                out.append((better, score))
            else:
                out.append((better or pick, score))
        return out

    async def match_singles(self, need_singles, windows):
        """Map MusicBrainz singles to recording MBIDs: {artist: [(group, recording mbid, name)]}.

        1. batched labs acr-lookup on the single's title;
        2. (fallback) non-song titles are skipped and "A / B" double A-sides are split, both halves
           going into the SAME batch;
        3. (fallback) what is still unmatched is tried with labs recording-search, accepted only if
           the credit and title match AND the canonical recording lists this artist."""
        cands = []  # (artist mbid, name, title, group, was split)
        for m, n in need_singles:
            for g in windows[m]:
                if self.fallback and is_non_song(g["title"]):
                    self.funnel.dropped["single:non_song_title"] += 1
                    continue
                parts = split_double_a(g["title"]) if self.fallback else [g["title"]]
                cands += [(m, n, part, g, len(parts) > 1) for part in parts]
        pairs = [(n, t) for _, n, t, _, _ in cands]
        rows = []
        for i in range(0, len(pairs), 100):
            rows += await self.data.acr_lookup(pairs[i : i + 100])
        singles, pending = {}, []
        for (m, n, title, g, was_split), row in zip(cands, rows):
            if (
                row
                and m in (row.get("artist_mbids") or [])
                and (title_key(row["recording_name"]) == title_key(title))
            ):
                singles.setdefault(m, []).append(({**g, "title": title}, row["recording_mbid"], n))
                self.funnel.counts["single:acr_matched"] += 1
                if was_split:
                    self.funnel.counts["single:split_matched"] += 1
            else:
                reason = (
                    "no_acr_match"
                    if not row or m not in (row.get("artist_mbids") or [])
                    else ("acr_title_mismatch")
                )
                pending.append((m, n, title, g, reason))
        rescued = await self.search_rescue(pending) if self.fallback and pending else {}
        for key, (m, n, title, g, reason) in enumerate(pending):
            if key in rescued:
                singles.setdefault(m, []).append(({**g, "title": title}, rescued[key], n))
                self.funnel.counts["single:search_rescued"] += 1
            else:
                self.funnel.dropped["single:" + reason] += 1
        return singles

    async def search_rescue(self, pending):
        """labs recording-search for the remainder. Returns {index in pending: recording mbid}."""
        todo = pending[:MAX_SEARCHES]
        self.funnel.counts["single:search_attempts"] += len(todo)
        sem = asyncio.Semaphore(3)

        async def one(m, n, title):
            async with sem:
                try:
                    return await self.data.recording_search(f"{n} {title}")
                except ProviderError:
                    return []

        found = await asyncio.gather(*(one(m, n, t) for m, n, t, _, _ in todo))
        accepted = {}
        for idx, ((m, n, title, _, _), rows) in enumerate(zip(todo, found)):
            for r in rows:
                if (
                    normalized(r.get("artist_credit_name", "")) == normalized(n)
                    and title_key(r.get("recording_name", "")) == title_key(title)
                    and not alternate_edit(r.get("recording_name", ""))
                ):
                    accepted[idx] = r["recording_mbid"]
                    break
        if not accepted:
            return {}
        canon = await self.data.canonical_rows(list(accepted.values()))
        out = {}
        for (idx, _), c in zip(accepted.items(), canon):
            m = todo[idx][0]
            if m in (c.get("artist_credit_mbids") or []):  # the credit must be THIS artist
                out[idx] = c["canonical_recording_mbid"]
            else:
                self.funnel.dropped["single:search_artist_unverified"] += 1
        return out

    async def prepare(self, artists, walk):
        """Fill self.cache for a chunk of [(mbid, name)] with ordered candidate recordings."""
        todo = [(m, n) for m, n in artists if m not in self.cache]
        if not todo:
            return
        found = {m: neighbour_picks(walk, m, n) for m, n in todo}
        if self.source == "listenbrainz" and self.popularity is not None:
            rows = await asyncio.gather(*(self.popularity.top_recordings(m) for m, _ in todo))
            items = []
            for (m, n), lb in zip(todo, rows):
                if lb is None:
                    self.funnel.counts["listenbrainz_fallback_artists"] += 1
                    continue
                self.funnel.counts["listenbrainz_artists"] += 1
                items.append((n, m, lb, found[m]))
            if items:
                found.update(await self.merge_many(items))
        want = self.per_artist + 1  # a spare in case one is dropped as a duplicate
        need_singles = [(m, n) for m, n in todo if len(found[m]) < want]
        windows = {}
        for m, n in need_singles:
            try:
                windows[m] = (await single_candidates(self.data, m, want))[0]
            except ProviderError:  # one failing MusicBrainz lookup must not sink the whole run
                windows[m] = []
                self.funnel.dropped["single:musicbrainz_error"] += 1
            self.funnel.counts["artists_browsed"] += 1
        singles = await self.match_singles(need_singles, windows)
        flat = [(m, g, rec, n) for m, items in singles.items() for g, rec, n in items]
        canon = []
        for i in range(0, len(flat), 100):
            canon += await self.data.canonical_rows([f[2] for f in flat[i : i + 100]])
        for (m, g, rec, n), row in zip(flat, canon):
            found[m].append(
                PickRow(
                    artist=n,
                    artist_mbid=m,
                    title=g["title"],
                    recording_mbid=row["canonical_recording_mbid"],
                    source="single",
                    votes=(g.get("rating") or {}).get("votes-count", 0),
                    first_release=g.get("first-release-date") or "",
                )
            )
        # dedupe within an artist: canonical MBID and normalised title (versions merge)
        everything = []
        for m, n in todo:
            seen_mbid, seen_title, keep = set(), set(), []
            for r in found[m]:
                key = title_key(r.title)
                if r.recording_mbid in seen_mbid or key in seen_title:
                    self.funnel.dropped["duplicate_recording"] += 1
                    continue
                seen_mbid.add(r.recording_mbid)
                seen_title.add(key)
                keep.append(r)
            found[m] = keep
            everything += keep
        # labs: which of these exist on Spotify? (ListenBrainz service; stored, never Spotify)
        ids = []
        unique = list(dict.fromkeys(r.recording_mbid for r in everything))
        for i in range(0, len(unique), 100):
            ids += await self.data.spotify_ids(unique[i : i + 100])
        spotify = {u: (v[0] if v else None) for u, v in zip(unique, ids)}
        for m, n in todo:
            for r in found[m]:
                r.spotify_id = spotify.get(r.recording_mbid)
            found[m] = order_options(found[m], listens_first=any(r.listens for r in found[m]))
            if found[m] and found[m][0].source == "single" and found[m][0].votes == 0:
                found[m][0].flags.append("low_confidence: no popularity signal")
            if not found[m]:
                self.funnel.unpicked.append({"artist": n, "artist_mbid": m})
                self.funnel.dropped["artist:no_confident_picks"] += 1
            self.cache[m] = found[m]
            self.funnel.counts["artists_picked"] += bool(found[m])
        self.funnel.counts["recordings_considered"] += len(everything)
        self.funnel.counts["on_spotify_per_labs"] += sum(1 for v in spotify.values() if v)

    async def collect(self, slots, names, walk, target, exclude=()):
        """Walk ranked (artist, k) slots in chunks until `target` picks are collected.

        `exclude` holds canonical MBIDs and title keys that must not appear (locked inputs)."""
        chosen, used = [], set(exclude)
        i = 0
        while i < len(slots) and len(chosen) < target:
            part, artists = [], []
            while i < len(slots) and len(artists) < CHUNK:
                part.append(slots[i])
                if slots[i][0] not in {a for a, _ in artists}:
                    artists.append((slots[i][0], names.get(slots[i][0], "")))
                i += 1
            await self.prepare(artists, walk)
            self.funnel.counts["artists_reached_in_ranking"] += len(artists)
            for artist, k, score in part:
                if len(chosen) >= target:
                    break
                options = self.cache.get(artist, [])
                if k >= len(options):
                    if options:
                        self.funnel.dropped["slot:no_further_pick"] += 1
                    continue
                pick = options[k].model_copy(deep=True)
                tk = normalized(pick.artist) + "|" + title_key(pick.title)
                if pick.recording_mbid in used or tk in used:
                    self.funnel.dropped["duplicate_or_locked"] += 1
                    continue
                used.update({pick.recording_mbid, tk})
                chosen.append((pick, score))
        return chosen
