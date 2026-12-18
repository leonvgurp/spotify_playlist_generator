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
from .scoring import TAG_SOURCES, rrf_weighted

# Pinned after comparing all seven strings on five seeds (scripts/similarity_algorithms.py): it
# returned neighbours for every seed, including niche ones, with the most plausible top
# neighbours. The same string is accepted by similar-artists and similar-recordings.
ALGORITHM = "session_based_days_9000_session_300_contribution_5_threshold_15_limit_50_skip_30"
STORED_NEIGHBOURS = 50
SONG_NEIGHBOURS = 30
MODE_DEPTH = {"within": 1, "combined": 2, "outside": 3}
THIN = 10  # fewer neighbours than this under the pinned string: try the other strings / sources
RADIO_CALLS = 3  # lb-radio samples at random, so a few calls give a steadier set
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


class SourceItem(BaseModel):
    """One artist in one source's list for a seed. `via` says which strings produced it."""

    mbid: str
    score: float
    via: list[str] = Field(default_factory=list)


class SongNeighbour(BaseModel):
    mbid: str  # canonical recording
    title: str
    artist: str
    artist_mbids: list[str] = Field(default_factory=list)
    score: float
    via: list[str] = Field(default_factory=list)  # algorithm strings that produced it


class SongSeed(BaseModel):
    key: str
    seed_key: str
    title: str
    mbid: str | None = None  # canonical recording MBID; None when MusicBrainz has no match
    spotify_id: str | None = None
    neighbours: list[SongNeighbour] = Field(default_factory=list)
    choice: dict = Field(default_factory=dict)  # which MBID was used and why
    listens: int | None = None  # ListenBrainz listens for the chosen recording (when asked)
    listeners: int | None = None
    note: str = ""  # shown in the contribution table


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
    # Per seed artist: each artist-level source's own list (similarity, lb-radio, tag-radio,
    # mb-tags). `neighbours[seed]` is the fusion of these, recomputed by `fuse_seed_lists`.
    sources: dict[str, dict[str, list[SourceItem]]] = Field(default_factory=dict)
    radio_recordings: dict[str, list[dict]] = Field(default_factory=dict)


def as_seed(item):
    """Accept a SeedInput, or a legacy BandInput (Spotify artist plus tracks)."""
    if isinstance(item, SeedInput):
        return item
    return SeedInput(
        name=item.artist.name,
        spotify_id=item.artist.id,
        songs=[SongInput(title=t.name, spotify_id=t.id) for t in item.tracks],
    )


def algo_label(algorithm):
    """A short name for a labs algorithm string, e.g. days_7500/top_n."""
    m = re.search(r"days_(\d+)|listens", algorithm)
    tail = "/top_n" if "top_n" in algorithm else ("/sqrt" if "sqrt" in algorithm else "")
    contribution = re.search(r"contribution_(\w+?)(?:_top_n|_threshold|$)", algorithm)
    base = (m.group(0) if m else algorithm[:14]) + tail
    return base + (f"/c{contribution.group(1)}" if contribution else "")


def title_ok(wanted, found):
    """A MusicBrainz recording title that is the song itself. A '(feat. X)' credit is allowed;
    any other marker ('(lyric video)', '(live)', '(demo version)', a remix name) is a different
    recording and is rejected."""
    stripped = re.sub(r"\s*[(\[](?:feat|ft|with)\b[^)\]]*[)\]]", "", found, flags=re.I).strip()
    return normalized(stripped) == normalized(wanted)


def fuse_seed_lists(walk, wanted=None, weights=None):
    """Recompute each seed artist's `neighbours` from its sources (pure; no network).

    `wanted` None = every list the walk fetched; otherwise only those names. One list alone keeps
    its own scores, so an artist with enough pinned neighbours behaves exactly as before; several
    lists are fused by weighted reciprocal rank."""
    for mbid, lists in walk.sources.items():
        use = {s: items for s, items in lists.items() if items and (wanted is None or s in wanted)}
        if not use:
            walk.neighbours[mbid] = []
        elif len(use) == 1:
            items = next(iter(use.values()))
            walk.neighbours[mbid] = [
                (i.mbid, i.score) for i in sorted(items, key=lambda i: -i.score)
            ][:STORED_NEIGHBOURS]
        else:
            fused = rrf_weighted(
                {s: {i.mbid: i.score for i in items} for s, items in use.items()}, weights
            )
            top = sorted(fused, key=lambda a: (-fused[a], a))[:STORED_NEIGHBOURS]
            walk.neighbours[mbid] = [(a, fused[a]) for a in top]


async def similar_chain(data, endpoint, param, mbid, pinned, id_key, counter=None):
    """Pinned string first; when it gives fewer than THIN rows, the other permitted strings are
    queried and fused by equal-weight reciprocal rank. Returns (rows, {id: [string labels]}).

    With THIN or more pinned rows nothing else is called and the rows are returned unchanged."""
    rows = await data.labs_get(endpoint, **{param: mbid}, algorithm=pinned)
    if len(rows) >= THIN:
        return rows, {}
    others = [a for a in await data.permitted(endpoint) if a != pinned]
    if not others:
        return rows, {}
    lists = {pinned: rows}
    for algorithm in others:
        lists[algorithm] = await data.labs_get(endpoint, **{param: mbid}, algorithm=algorithm)
        if counter is not None:
            counter[endpoint] = counter.get(endpoint, 0) + 1
    present = {a: r for a, r in lists.items() if r}
    if not present:
        return rows, {}
    first = {}
    for a, rs in present.items():
        for r in rs:
            first.setdefault(r[id_key], r)
    fused = rrf_weighted({a: {r[id_key]: r["score"] for r in rs} for a, rs in present.items()})
    via = {
        i: [algo_label(a) for a, rs in present.items() if any(r[id_key] == i for r in rs)]
        for i in fused
    }
    out = [{**first[i], "score": fused[i]} for i in sorted(fused, key=lambda x: (-fused[x], x))]
    return out, via


class BeamWalk:
    def __init__(self, data: OpenData, lb=None):
        self.data = data
        self.lb = lb  # optional LBApi (lb-radio, tag radio, recording counts)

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

    async def seed_sources(self, info: SeedInfo, walk: WalkData, wanted=None):
        """Fetch this seed's artist-level lists once (cached on the walk), cheapest source first.

        similarity (pinned string, then the other strings when thin) -> lb-radio (thin seeds, or
        when asked for) -> tag radio, then MusicBrainz tags, only if nothing else has data."""
        lists = walk.sources.setdefault(info.mbid, {})
        if "similarity" not in lists:
            rows, via = await similar_chain(
                self.data, "similar-artists", "artist_mbids", info.mbid, walk.algorithm,
                "artist_mbid", walk.fetched,
            )  # fmt: skip
            walk.fetched["similar-artists"] = walk.fetched.get("similar-artists", 0) + 1
            walk.neighbour_total[info.mbid] = len(rows)
            top = sorted(rows, key=lambda r: -r["score"])[:STORED_NEIGHBOURS]
            lists["similarity"] = [
                SourceItem(
                    mbid=r["artist_mbid"],
                    score=float(r["score"]),
                    via=via.get(r["artist_mbid"], []),
                )
                for r in top
            ]
            for r in top:
                walk.names.setdefault(r["artist_mbid"], r["name"])
        thin = len(lists["similarity"]) < THIN
        if (
            "lb-radio" not in lists
            and self.lb
            and ((wanted is None and thin) or (wanted and "lb-radio" in wanted))
        ):
            await self.radio(info, walk, lists)
        have_data = any(lists.get(s) for s in ("similarity", "lb-radio"))
        if (
            not have_data
            and "tag-radio" not in lists
            and self.lb
            and (wanted is None or "tag-radio" in wanted)
        ):
            await self.tag_radio_artists(info, walk, lists)
        if not any(lists.get(s) for s in ("similarity", "lb-radio", "tag-radio")):
            if "mb-tags" not in lists:
                await self.tag_fallback(info, walk, lists)
        info.has_similarity = bool(lists["similarity"])
        tag_only = not any(lists.get(s) for s in ("similarity", "lb-radio"))
        info.fallback = "tags" if tag_only and any(lists.get(s) for s in TAG_SOURCES) else ""

    async def radio(self, info, walk, lists):
        """lb-radio (easy: samples the whole top of the seed's list, bins of ~2 ranks).

        A random sample, so a few calls are merged. An artist's score is how many calls returned
        it; the returned order carries no information (keys are sorted by MBID)."""
        seen: dict[str, int] = {}
        for _ in range(RADIO_CALLS):
            got = await self.lb.radio_artists(info.mbid, "easy", 50, 5)
            walk.fetched["lb-radio"] = walk.fetched.get("lb-radio", 0) + 1
            if got is None:
                break
            for artist, rows in got.items():
                seen[artist] = seen.get(artist, 0) + 1
                for r in rows:
                    if r.get("similar_artist_name"):
                        walk.names.setdefault(artist, r["similar_artist_name"])
                known = {x["recording_mbid"] for x in walk.radio_recordings.get(artist, [])}
                walk.radio_recordings.setdefault(artist, []).extend(
                    {
                        "recording_mbid": r["recording_mbid"],
                        "listens": r.get("total_listen_count") or 0,
                        "mode": "easy",
                    }
                    for r in rows
                    if r.get("recording_mbid") and r["recording_mbid"] not in known
                )
        lists["lb-radio"] = [
            SourceItem(mbid=a, score=float(n), via=["easy"])
            for a, n in sorted(seen.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

    async def tag_radio_artists(self, info, walk, lists):
        """Tag radio (recordings tagged like the seed) -> their credited artists."""
        scores: dict[str, float] = {}
        for tag in walk.tags.get(info.mbid, [])[:2]:
            rows = await self.lb.tag_radio(tag.replace('"', ""), 50)
            walk.fetched["tag-radio"] = walk.fetched.get("tag-radio", 0) + 1
            if not rows:
                continue
            canon = await self.data.canonical_rows([r["recording_mbid"] for r in rows])
            by = {c["recording_mbid"]: c for c in canon if c}
            for r in rows:
                for artist in (by.get(r["recording_mbid"]) or {}).get("artist_credit_mbids") or []:
                    if artist != info.mbid:
                        scores[artist] = scores.get(artist, 0.0) + float(r.get("percent") or 1)
        lists["tag-radio"] = [
            SourceItem(mbid=a, score=s, via=["tag-radio"])
            for a, s in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:STORED_NEIGHBOURS]
        ]

    async def tag_fallback(self, info: SeedInfo, walk: WalkData, lists):
        """Last resort: artists sharing the seed's top MusicBrainz tag."""
        lists["mb-tags"] = []
        tags = walk.tags.get(info.mbid, [])
        if not tags:
            return
        found = await self.data.mb(
            "artist", query=f'tag:"{tags[0].replace(chr(34), "")}"', limit=50
        )
        lists["mb-tags"] = [
            SourceItem(mbid=a["id"], score=float(a.get("score", 1)), via=["mb-tags"])
            for a in found.get("artists", [])
            if a["id"] != info.mbid
        ]
        for a in found.get("artists", []):
            walk.names.setdefault(a["id"], a["name"])

    # --- songs ------------------------------------------------------------------------------------
    async def song_data(self, seeds, walk: WalkData):
        """Canonical MBIDs for input songs, then labs similar-recordings for those found.

        Songs that are not found, or have no neighbours, get one rescue pass: MusicBrainz
        recordings by title where the seed is ANY credited artist (so '(feat. X)' credits count),
        then the canonical MBID with data wins. What was chosen and why is stored per song."""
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
        added = []
        for s, song in todo:
            key = f"{s.key}|{title_key(song.title)}"
            walk.songs[key] = SongSeed(
                key=key,
                seed_key=s.key,
                title=song.title,
                spotify_id=song.spotify_id,
                mbid=by_original.get(song.mbid) if song.mbid else None,
                choice={"how": "given" if song.mbid and (s, song) in explicit else "acr-lookup"}
                if song.mbid
                else {},
            )
            added.append((s, song, walk.songs[key], bool(song.mbid and (s, song) in explicit)))

        fresh = [seed_song for _, _, seed_song, _ in added if seed_song.mbid]
        for seed_song, found in zip(
            fresh, await asyncio.gather(*(self.recording_neighbours(x, walk) for x in fresh))
        ):
            seed_song.neighbours = found
        for s, song, seed_song, given in added:
            if not given and not seed_song.neighbours:
                await self.rescue_song(s, seed_song, walk)

    async def recording_neighbours(self, song: SongSeed, walk: WalkData, mbid=None):
        rows, via = await similar_chain(
            self.data, "similar-recordings", "recording_mbids", mbid or song.mbid,
            walk.algorithm, "recording_mbid", walk.fetched,
        )  # fmt: skip
        walk.fetched["similar-recordings"] = walk.fetched.get("similar-recordings", 0) + 1
        top = sorted(rows, key=lambda r: -r["score"])[:SONG_NEIGHBOURS]
        details = {}
        ids = [r["recording_mbid"] for r in top]
        for i in range(0, len(ids), 100):
            for row in await self.data.canonical_rows(ids[i : i + 100]):
                details[row["recording_mbid"]] = row
        out = []
        for r in top:
            d = details.get(r["recording_mbid"], {})
            out.append(
                SongNeighbour(
                    mbid=d.get("canonical_recording_mbid", r["recording_mbid"]),
                    title=r["recording_name"],
                    artist=r["artist_credit_name"],
                    artist_mbids=d.get("artist_credit_mbids") or r.get("artist_credit_mbids") or [],
                    score=float(r["score"]),
                    via=via.get(r["recording_mbid"], []),
                )
            )
        return out

    async def rescue_song(self, s, song: SongSeed, walk: WalkData):
        """Not found, or found but without neighbours: look at the other recordings of this song."""
        info = walk.seeds.get(s.key)
        title = s.songs and next(
            (x.title for x in s.songs if title_key(x.title) == title_key(song.title)), song.title
        )
        found_ids: list[str] = []
        if info and info.mbid:
            query = f'recording:"{title.replace(chr(34), "")}" AND arid:{info.mbid}'
            result = await self.data.mb("recording", query=query, limit=10)
            found_ids = [
                r["id"] for r in result.get("recordings", []) if title_ok(title, r.get("title", ""))
            ]
        canon_rows = await self.data.canonical_rows(found_ids) if found_ids else []
        candidates = list(
            dict.fromkeys(
                ([song.mbid] if song.mbid else [])
                + [c["canonical_recording_mbid"] for c in canon_rows if c]
            )
        )
        if not candidates:
            song.note = "not found in MusicBrainz"
            return
        counts = await self.lb.recording_counts(candidates + found_ids) if self.lb else None
        counts = counts or {}
        # Look at the most-listened canonical MBIDs first; at most four extra similarity lookups.
        order = sorted(candidates, key=lambda c: -(counts.get(c) or {}).get("listens", 0))[:4]
        report = []
        best = None
        for c in order:
            neighbours = (
                song.neighbours
                if c == song.mbid
                else await self.recording_neighbours(song, walk, c)
            )
            listens = (counts.get(c) or {}).get("listens", 0)
            report.append(
                {
                    "mbid": c,
                    "listens": listens,
                    "listeners": (counts.get(c) or {}).get("listeners", 0),
                    "neighbours": len(neighbours),
                }
            )
            rank = (bool(neighbours), listens, len(neighbours))
            if best is None or rank > best[0]:
                best = (rank, c, neighbours)
        _, chosen, neighbours = best
        was = song.mbid
        song.mbid, song.neighbours = chosen, neighbours
        chosen_row = next(r for r in report if r["mbid"] == chosen)
        song.listens, song.listeners = (
            (chosen_row["listens"], chosen_row["listeners"]) if counts else (None, None)
        )
        how = (
            "musicbrainz-search"
            if was is None
            else ("acr-lookup" if chosen == was else "other-recording")
        )
        reason = (
            "not found by acr-lookup; found by title with the seed artist as any credited artist"
            if was is None
            else (
                "kept the first match (no other recording had more data)"
                if chosen == was
                else "another recording of the same song has neighbours or more listens"
            )
        )
        song.choice = {"how": how, "reason": reason, "candidates": report}
        if not neighbours:
            heard = (
                f"ListenBrainz has {song.listens:,} listens from {song.listeners:,} listeners"
                if song.listens is not None
                else "ListenBrainz counts were unavailable"
            )
            song.note = f"no similar-recordings data under any string; {heard}"

    # --- the walk -----------------------------------------------------------------------------------
    async def run(
        self,
        seeds,
        mode,
        beam=25,
        have: WalkData | None = None,
        songs=True,
        sources=None,
        weights=None,
    ):
        seeds = [as_seed(s).model_copy(deep=True) for s in seeds]  # never edit the caller's
        walk = have.model_copy(deep=True) if have else WalkData()
        walk.captured_at = datetime.now(UTC).isoformat()
        await self.resolve_seeds(seeds, walk)
        roots = [walk.seeds[s.key].mbid for s in seeds if walk.seeds[s.key].mbid]
        # Hops and scores depend on mode and beam, so recompute them; neighbour lists are reused.
        walk.hops, walk.scores = {}, {}
        for m in roots:
            walk.hops[m] = 0
        frontier = list(dict.fromkeys(roots))
        for info in {i.mbid: i for i in walk.seeds.values() if i.mbid}.values():
            await self.seed_sources(info, walk, sources)
        fuse_seed_lists(walk, sources, weights)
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
