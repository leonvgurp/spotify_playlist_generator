"""Beam walk over ListenBrainz labs similarity, with everything fetched kept in `WalkData`.

`WalkData` is stored in the generation snapshot. Re-scoring (gamma, lambda, song_weight, length)
is a pure function of it and makes no network calls. Changing seeds, mode or beam size calls
`BeamWalk.run(..., have=previous)`, which fetches only the hops and songs that are missing.
"""

import asyncio
import re
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from .matching import normalized, title_key
from .models import SeedInput, SongInput
from .open_data import OpenData

# Pinned after comparing all seven strings on five seeds (scripts/similarity_algorithms.py): it
# returned neighbours for every seed, including niche ones, with the most plausible top
# neighbours. The same string is accepted by similar-artists and similar-recordings.
ALGORITHM = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
STORED_NEIGHBOURS = 50
SONG_NEIGHBOURS = 30
MODE_DEPTH = {"within": 1, "combined": 2, "outside": 3}
SPOTIFY_ARTIST = re.compile(r"open\.spotify\.com/artist/([A-Za-z0-9]{22})")


class SeedInfo(BaseModel):
    key: str
    name: str
    mbid: str | None = None
    spotify_id: str | None = None
    how: str = ""  # which lookup produced the MBID (shown to the user for confirmation)
    verified: bool = False  # the MusicBrainz artist carries this Spotify artist link
    has_similarity: bool = True
    fallback: str = ""  # "tags" when labs knows nothing and MB tag search stood in


class SongNeighbour(BaseModel):
    mbid: str  # canonical recording
    title: str
    artist: str
    artist_mbids: list[str] = Field(default_factory=list)
    score: float


class SongSeed(BaseModel):
    key: str
    seed_key: str
    title: str
    mbid: str | None = None  # canonical recording MBID; None when MusicBrainz has no match
    spotify_id: str | None = None
    neighbours: list[SongNeighbour] = Field(default_factory=list)


class WalkData(BaseModel):
    algorithm: str = ALGORITHM
    captured_at: str = ""
    seeds: dict[str, SeedInfo] = Field(default_factory=dict)
    songs: dict[str, SongSeed] = Field(default_factory=dict)
    neighbours: dict[str, list[tuple[str, float]]] = Field(default_factory=dict)  # by MBID
    neighbour_total: dict[str, int] = Field(default_factory=dict)  # raw rows labs returned
    names: dict[str, str] = Field(default_factory=dict)
    tags: dict[str, list[str]] = Field(default_factory=dict)
    hops: dict[str, int] = Field(default_factory=dict)  # shortest distance from any seed
    scores: dict[str, float] = Field(default_factory=dict)  # best scale-free beam score
    fetched: dict[str, int] = Field(default_factory=dict)


def as_seed(item):
    """Accept a SeedInput, or a legacy BandInput (Spotify artist plus tracks)."""
    if isinstance(item, SeedInput):
        return item
    return SeedInput(
        name=item.artist.name,
        spotify_id=item.artist.id,
        songs=[SongInput(title=t.name, spotify_id=t.id) for t in item.tracks],
    )


class BeamWalk:
    def __init__(self, data: OpenData):
        self.data = data

    # --- seeds ------------------------------------------------------------------------------------
    async def resolve_seeds(self, seeds, walk: WalkData):
        """Artist MBIDs: given > Spotify link via MusicBrainz > acr-lookup > MB artist search."""
        todo = [s for s in seeds if s.key not in walk.seeds]
        for s in todo:
            walk.seeds[s.key] = SeedInfo(
                key=s.key,
                name=s.name,
                spotify_id=s.spotify_id,
                mbid=s.mbid,
                how="given" if s.mbid else "",
            )
        for s in todo:
            info = walk.seeds[s.key]
            if info.mbid or not s.spotify_id:
                continue
            found = await self.data.mb(
                "url",
                resource=f"https://open.spotify.com/artist/{s.spotify_id}",
                inc="artist-rels",
            )
            artists = [r["artist"]["id"] for r in found.get("relations", []) if r.get("artist")]
            if artists:
                info.mbid, info.how, info.verified = artists[0], "musicbrainz-url", True
        pending = [s for s in todo if not walk.seeds[s.key].mbid]
        rows = (
            await self.data.acr_lookup(
                [(s.name, s.songs[0].title if s.songs else "") for s in pending]
            )
            if pending
            else []
        )
        for s, row in zip(pending, rows):
            info = walk.seeds[s.key]
            if (
                row
                and row.get("artist_mbids")
                and normalized(row["artist_credit_name"]) == normalized(s.name)
            ):
                info.mbid, info.how = row["artist_mbids"][0], "acr-lookup"
                continue
            found = await self.data.mb(
                "artist", query=f'artist:"{s.name.replace(chr(34), "")}"', limit=5
            )
            exact = [
                a for a in found.get("artists", []) if normalized(a["name"]) == normalized(s.name)
            ]
            if exact:
                info.mbid, info.how = exact[0]["id"], "musicbrainz-search"
        mbids = [walk.seeds[s.key].mbid for s in todo if walk.seeds[s.key].mbid]
        for m in mbids:
            walk.names.setdefault(m, next(s.name for s in todo if walk.seeds[s.key].mbid == m))
        need = [m for m in mbids if m not in walk.tags]
        await self.add_cards(need, walk)

    async def add_cards(self, mbids, walk: WalkData):
        if not mbids:
            return
        for m, card in (await self.data.artist_cards(mbids)).items():
            walk.tags[m] = card["tags"]
            if card["name"]:
                walk.names.setdefault(m, card["name"])

    # --- artist graph -----------------------------------------------------------------------------
    async def neighbours_of(self, mbid, walk: WalkData):
        if mbid in walk.neighbours:
            return
        rows = await self.data.labs_get(
            "similar-artists", artist_mbids=mbid, algorithm=walk.algorithm
        )
        walk.fetched["similar-artists"] = walk.fetched.get("similar-artists", 0) + 1
        walk.neighbour_total[mbid] = len(rows)
        top = sorted(rows, key=lambda r: -r["score"])[:STORED_NEIGHBOURS]
        walk.neighbours[mbid] = [(r["artist_mbid"], float(r["score"])) for r in top]
        for r in top:
            walk.names.setdefault(r["artist_mbid"], r["name"])

    async def tag_fallback(self, info: SeedInfo, walk: WalkData):
        """No similarity data for this seed: stand in with artists sharing its top MB tag."""
        tags = walk.tags.get(info.mbid, [])
        info.has_similarity = False
        if not tags:
            return
        found = await self.data.mb(
            "artist", query=f'tag:"{tags[0].replace(chr(34), "")}"', limit=50
        )
        rows = [
            (a["id"], float(a.get("score", 1)))
            for a in found.get("artists", [])
            if a["id"] != info.mbid
        ]
        walk.neighbours[info.mbid] = rows
        info.fallback = "tags"
        for a in found.get("artists", []):
            walk.names.setdefault(a["id"], a["name"])

    # --- songs ------------------------------------------------------------------------------------
    async def song_data(self, seeds, walk: WalkData):
        """Canonical MBIDs for input songs, then labs similar-recordings for those found."""
        todo = [
            (s, song)
            for s in seeds
            for song in s.songs
            if f"{s.key}|{title_key(song.title)}" not in walk.songs
        ]
        if not todo:
            return
        explicit = [(s, song) for s, song in todo if song.mbid]
        by_name = [(s, song) for s, song in todo if not song.mbid]
        rows = (
            await self.data.acr_lookup([(s.name, song.title) for s, song in by_name])
            if by_name
            else []
        )
        for (s, song), row in zip(by_name, rows):
            info = walk.seeds.get(s.key)
            ok = (
                row
                and info
                and info.mbid in (row.get("artist_mbids") or [])
                and title_key(row.get("recording_name", "")) == title_key(song.title)
            )
            song.mbid = row["recording_mbid"] if ok else None
        todo = explicit + by_name
        canon = await self.data.canonical_rows([song.mbid for _, song in todo if song.mbid])
        by_original = {r["recording_mbid"]: r["canonical_recording_mbid"] for r in canon}
        for s, song in todo:
            key = f"{s.key}|{title_key(song.title)}"
            walk.songs[key] = SongSeed(
                key=key,
                seed_key=s.key,
                title=song.title,
                spotify_id=song.spotify_id,
                mbid=by_original.get(song.mbid) if song.mbid else None,
            )

        async def neighbours(song: SongSeed):
            rows = await self.data.labs_get(
                "similar-recordings", recording_mbids=song.mbid, algorithm=walk.algorithm
            )
            walk.fetched["similar-recordings"] = walk.fetched.get("similar-recordings", 0) + 1
            return sorted(rows, key=lambda r: -r["score"])[:SONG_NEIGHBOURS]

        fresh = [s for s in walk.songs.values() if s.mbid and not s.neighbours]
        fetched = await asyncio.gather(*(neighbours(s) for s in fresh))
        ids = [r["recording_mbid"] for rows in fetched for r in rows]
        details = {}
        for i in range(0, len(ids), 100):
            for row in await self.data.canonical_rows(ids[i : i + 100]):
                details[row["recording_mbid"]] = row
        for song, rows in zip(fresh, fetched):
            for r in rows:
                d = details.get(r["recording_mbid"], {})
                song.neighbours.append(
                    SongNeighbour(
                        mbid=d.get("canonical_recording_mbid", r["recording_mbid"]),
                        title=r["recording_name"],
                        artist=r["artist_credit_name"],
                        artist_mbids=d.get("artist_credit_mbids")
                        or r.get("artist_credit_mbids")
                        or [],
                        score=float(r["score"]),
                    )
                )

    # --- the walk -----------------------------------------------------------------------------------
    async def run(self, seeds, mode, beam=25, have: WalkData | None = None, songs=True):
        seeds = [as_seed(s) for s in seeds]
        walk = have.model_copy(deep=True) if have else WalkData()
        walk.captured_at = datetime.now(UTC).isoformat()
        await self.resolve_seeds(seeds, walk)
        roots = [walk.seeds[s.key].mbid for s in seeds if walk.seeds[s.key].mbid]
        # Hops and scores depend on mode and beam, so recompute them; neighbour lists are reused.
        walk.hops, walk.scores = {}, {}
        for m in roots:
            walk.hops[m] = 0
        frontier = list(dict.fromkeys(roots))
        await asyncio.gather(*(self.neighbours_of(m, walk) for m in frontier))
        for info in walk.seeds.values():
            if info.mbid and not walk.neighbours.get(info.mbid) and not info.fallback:
                await self.tag_fallback(info, walk)
        for hop in range(1, MODE_DEPTH[mode] + 1):
            if hop > 1:
                await asyncio.gather(*(self.neighbours_of(m, walk) for m in frontier))
            # Scale-free: each parent's neighbours are weighted by score / that parent's maximum,
            # so a popular seed does not dominate the beam.
            gain: dict[str, float] = {}
            for parent in frontier:
                edges = walk.neighbours.get(parent, [])
                top = max((s for _, s in edges), default=0) or 1
                for child, score in edges:
                    if child not in walk.hops:
                        gain[child] = max(gain.get(child, 0), score / top)
            ranked = sorted(gain, key=lambda c: (-gain[c], c))[:beam]
            for child in ranked:
                walk.hops[child] = hop
                walk.scores[child] = gain[child]
            frontier = ranked
        if songs:
            await self.song_data(seeds, walk)
        return walk

    async def fetch_tags(self, mbids, walk: WalkData):
        """Lazily fetch MB tags (one search per 25), only for artists that need a tag distance."""
        need = [m for m in dict.fromkeys(mbids) if m not in walk.tags]
        await self.add_cards(need, walk)
