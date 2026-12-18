import asyncio

from playlist_garden.models import OpenRequest, SeedInput, SongInput
from playlist_garden.open_data import Metrics
from playlist_garden.walk import ALGORITHM, BeamWalk, WalkData

GRAPH = {  # artist -> [(neighbour, score)]
    "S": [("A", 100), ("B", 50), ("C", 10)],
    "A": [("D", 80), ("S", 70)],
    "B": [("E", 40)],
    "C": [],
    "D": [("F", 9)],
    "E": [],
}
SONG_NEIGHBOURS = [
    {
        "recording_mbid": "r1",
        "recording_name": "Other Song",
        "artist_credit_name": "Zed",
        "score": 40,
        "artist_credit_mbids": None,
    },
]


class FakeData:
    """Stands in for OpenData: counts every network-shaped call."""

    def __init__(self):
        self.calls, self.metrics = [], Metrics()

    async def acr_lookup(self, pairs):
        self.calls.append("acr")
        return [
            {
                "artist_mbids": ["S"],
                "artist_credit_name": a,
                "recording_name": t or "x",
                "recording_mbid": "song-orig",
            }
            for a, t in pairs
        ]

    async def canonical_rows(self, mbids):
        self.calls.append("canon")
        return [
            {
                "recording_mbid": m,
                "canonical_recording_mbid": "canon-" + m,
                "artist_credit_mbids": ["Z-mbid"],
                "length": 200000,
            }
            for m in mbids
        ]

    async def artist_cards(self, mbids):
        self.calls.append("cards")
        return {m: {"name": "Seed", "tags": ["rock"]} for m in mbids}

    async def mb(self, path, **params):
        self.calls.append("mb:" + path)
        return {}

    async def permitted(self, endpoint):
        return []

    async def labs_get(self, endpoint, **params):
        assert params["algorithm"] == ALGORITHM
        if endpoint == "similar-recordings":
            self.calls.append("labs:songs")
            return SONG_NEIGHBOURS
        mbid = params["artist_mbids"]
        self.calls.append("labs:" + mbid)
        return [{"artist_mbid": n, "name": n.lower(), "score": s} for n, s in GRAPH.get(mbid, [])]


def seeds(songs=()):
    return [SeedInput(name="Seed", songs=[SongInput(title=t) for t in songs])]


def test_walk_is_scale_free_and_beam_limited():
    walk = asyncio.run(BeamWalk(FakeData()).run(seeds(), "within", beam=2))
    assert {m for m, h in walk.hops.items() if h == 1} == {"A", "B"}
    assert walk.scores["A"] == 1.0 and walk.scores["B"] == 0.5


def test_replay_needs_no_network_and_deeper_walks_fetch_only_missing_hops():
    first = FakeData()
    walk = asyncio.run(BeamWalk(first).run(seeds(["Song"]), "within", beam=25))
    assert walk.fetched["similar-artists"] == 1 and walk.fetched["similar-recordings"] == 1

    again = FakeData()  # same snapshot: nothing is fetched, nothing is re-resolved
    replay = asyncio.run(BeamWalk(again).run(seeds(["Song"]), "within", beam=25, have=walk))
    assert again.calls == [] and replay.hops == walk.hops

    deeper = FakeData()
    asyncio.run(BeamWalk(deeper).run(seeds(["Song"]), "combined", beam=25, have=walk))
    labs = [c for c in deeper.calls if c.startswith("labs:")]
    assert set(labs) == {"labs:A", "labs:B", "labs:C"}  # hop 1 artists only; not the seed again
    assert not [c for c in deeper.calls if c in ("acr", "cards", "labs:songs")]


def test_song_neighbours_get_canonical_ids_and_artist_mbids():
    walk = asyncio.run(BeamWalk(FakeData()).run(seeds(["Song"]), "within"))
    (song,) = walk.songs.values()
    assert song.mbid == "canon-song-orig"
    assert (
        song.neighbours[0].artist_mbids == ["Z-mbid"] and song.neighbours[0].title == "Other Song"
    )


def test_walk_data_round_trips_through_json():
    walk = asyncio.run(BeamWalk(FakeData()).run(seeds(["Song"]), "combined"))
    assert WalkData.model_validate_json(walk.model_dump_json()) == walk


def test_request_defaults_and_validation():
    req = OpenRequest(seeds=seeds())
    assert req.song_weight == 0.5 and req.mode == "combined" and req.gamma is None
