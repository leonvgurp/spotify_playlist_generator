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

from collections import Counter
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from .matching import alternate_version, normalized, title_key
from .open_data import OpenData
from .proxies import single_candidates

PROXY_LABEL = "popularity proxy: neighbour listens, then MusicBrainz single ratings, then date"
CHUNK = 8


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


class RecordingPicker:
    def __init__(self, data: OpenData, funnel: Funnel, per_artist=3):
        self.data, self.funnel, self.per_artist = data, funnel, per_artist
        self.cache: dict[str, list[PickRow]] = {}

    async def prepare(self, artists, walk):
        """Fill self.cache for a chunk of [(mbid, name)] with ordered candidate recordings."""
        todo = [(m, n) for m, n in artists if m not in self.cache]
        if not todo:
            return
        found = {m: neighbour_picks(walk, m, n) for m, n in todo}
        want = self.per_artist + 1  # a spare in case one is dropped as a duplicate
        need_singles = [(m, n) for m, n in todo if len(found[m]) < want]
        windows = {}
        for m, n in need_singles:
            windows[m] = (await single_candidates(self.data, m, want))[0]
            self.funnel.counts["artists_browsed"] += 1
        pairs = [(n, g["title"]) for m, n in need_singles for g in windows[m]]
        rows = []
        for i in range(0, len(pairs), 100):
            rows += await self.data.acr_lookup(pairs[i : i + 100])
        k = 0
        singles = {}
        for m, n in need_singles:
            w = windows[m]
            mine = rows[k : k + len(w)]
            k += len(w)
            for g, row in zip(w, mine):
                if not row or m not in (row.get("artist_mbids") or []):
                    self.funnel.dropped["single:no_acr_match"] += 1
                elif title_key(row["recording_name"]) != title_key(g["title"]):
                    self.funnel.dropped["single:acr_title_mismatch"] += 1
                else:
                    singles.setdefault(m, []).append((g, row["recording_mbid"], n))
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
            found[m].sort(
                key=lambda r: (
                    r.spotify_id is None,
                    r.source != "similar-recording",
                    -r.neighbour_score,
                    -r.votes,
                    r.first_release or "9999",
                    r.title,
                )
            )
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
