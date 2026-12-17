"""Beam walk over ListenBrainz labs artist similarity, with all fetched data kept in `WalkData`.

`WalkData` is stored in the generation snapshot. Re-scoring (γ, λ, song_weight, length) is a
pure function of it and makes no network calls. Changing seeds, mode or beam size calls
`BeamWalk.run(..., have=previous)`, which fetches only the hops that are missing.
"""

import asyncio
from datetime import UTC, datetime

from pydantic import BaseModel, Field

from .matching import normalized
from .open_data import OpenData

# Pinned after comparing all seven strings on five seeds (see scripts/similarity_algorithms.py):
# it returned neighbours for every seed, including niche ones, and its top neighbours were the
# most plausible. The same string is accepted by similar-artists and similar-recordings.
ALGORITHM = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
STORED_NEIGHBOURS = 50
MODE_DEPTH = {"within": 1, "combined": 2, "outside": 3}


class SeedInfo(BaseModel):
    spotify_id: str
    name: str
    mbid: str | None = None
    how: str = ""  # which lookup produced the MBID (shown to the user for confirmation)
    verified: bool = False  # Spotify artist link present on the MusicBrainz artist


class WalkData(BaseModel):
    algorithm: str = ALGORITHM
    captured_at: str = ""
    seeds: dict[str, SeedInfo] = Field(default_factory=dict)  # by Spotify artist id
    neighbours: dict[str, list[tuple[str, float]]] = Field(default_factory=dict)  # by MBID
    neighbour_total: dict[str, int] = Field(default_factory=dict)  # raw rows labs returned
    names: dict[str, str] = Field(default_factory=dict)
    tags: dict[str, list[str]] = Field(default_factory=dict)
    hops: dict[str, int] = Field(default_factory=dict)  # shortest distance from any seed
    scores: dict[str, float] = Field(default_factory=dict)  # best scale-free beam score
    picks: dict[str, list[dict]] = Field(default_factory=dict)  # artist MBID -> recordings
    spotify: dict[str, list[str]] = Field(default_factory=dict)  # canonical MBID -> track ids
    proxy: str = ""  # which popularity proxy produced `picks`; always a proxy, never plays
    fetched: dict[str, int] = Field(default_factory=dict)


class BeamWalk:
    def __init__(self, data: OpenData):
        self.data = data

    async def resolve_seeds(self, bands, walk: WalkData):
        """Artist MBIDs via acr-lookup (using a song when one is given), then MB search."""
        todo = [b for b in bands if b.artist.id not in walk.seeds]
        pairs = [(b.artist.name, b.tracks[0].name if b.tracks else "") for b in todo]
        rows = await self.data.acr_lookup(pairs) if pairs else []
        for band, row in zip(todo, rows):
            info = SeedInfo(spotify_id=band.artist.id, name=band.artist.name)
            wanted = normalized(band.artist.name)
            if row and row.get("artist_mbids") and normalized(row["artist_credit_name"]) == wanted:
                info.mbid, info.how = row["artist_mbids"][0], "acr-lookup"
            else:
                found = await self.data.mb(
                    "artist", query=f'artist:"{band.artist.name.replace(chr(34), "")}"', limit=5
                )
                exact = [a for a in found.get("artists", []) if normalized(a["name"]) == wanted]
                if exact:
                    info.mbid, info.how = exact[0]["id"], "musicbrainz-search"
            walk.seeds[band.artist.id] = info
        # One MB lookup per new seed: tags (for the tag fallback) and Spotify-link verification.
        for info in walk.seeds.values():
            if info.mbid and info.mbid not in walk.tags:
                detail = await self.data.mb(f"artist/{info.mbid}", inc="tags+url-rels")
                walk.tags[info.mbid] = [
                    t["name"] for t in sorted(detail.get("tags", []), key=lambda t: -t["count"])
                ][:10]
                walk.names[info.mbid] = detail.get("name", info.name)
                info.verified = any(
                    info.spotify_id in r.get("url", {}).get("resource", "")
                    for r in detail.get("relations", [])
                )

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

    async def run(self, bands, mode, beam=25, have: WalkData | None = None):
        walk = have.model_copy(deep=True) if have else WalkData()
        walk.captured_at = datetime.now(UTC).isoformat()
        await self.resolve_seeds(bands, walk)
        # Hops and scores depend on mode and beam, so recompute them; neighbour lists are reused.
        walk.hops, walk.scores = {}, {}
        seeds = [s.mbid for s in walk.seeds.values() if s.mbid]
        for s in seeds:
            walk.hops[s] = 0
        frontier = list(dict.fromkeys(seeds))
        depth = MODE_DEPTH[mode]
        for hop in range(1, depth + 1):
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
        return walk

    async def fetch_tags(self, mbids, walk: WalkData):
        """Lazily fetch MB tags, only for artists that actually need a tag distance."""
        need = [m for m in mbids if m not in walk.tags]
        walk.tags.update(await self.data.artist_tags(need))
