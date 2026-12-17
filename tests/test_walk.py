import asyncio

from playlist_garden.models import Artist, BandInput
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


class FakeData:
    """Stands in for OpenData: counts every network-shaped call."""

    def __init__(self):
        self.calls, self.metrics = [], Metrics()

    async def acr_lookup(self, pairs):
        self.calls.append("acr")
        return [
            {"artist_mbids": ["S"], "artist_credit_name": a, "recording_mbid": "r"}
            for a, _ in pairs
        ]

    async def mb(self, path, **params):
        self.calls.append("mb:" + path)
        return {"name": "Seed", "tags": [{"name": "rock", "count": 3}], "relations": []}

    async def labs_get(self, endpoint, **params):
        assert params["algorithm"] == ALGORITHM
        mbid = params["artist_mbids"]
        self.calls.append("labs:" + mbid)
        return [{"artist_mbid": n, "name": n.lower(), "score": s} for n, s in GRAPH.get(mbid, [])]


def band():
    return [BandInput(artist=Artist(id="x" * 22, name="Seed"))]


def test_walk_is_scale_free_and_beam_limited():
    walk = asyncio.run(BeamWalk(FakeData()).run(band(), "within", beam=2))
    # Beam 2 keeps the two best of A (1.0), B (0.5), C (0.1).
    assert {m for m, h in walk.hops.items() if h == 1} == {"A", "B"}
    assert walk.scores["A"] == 1.0 and walk.scores["B"] == 0.5


def test_rescoring_inputs_need_no_network_and_deeper_walks_fetch_only_missing_hops():
    first = FakeData()
    walk = asyncio.run(BeamWalk(first).run(band(), "within", beam=25))
    assert walk.fetched["similar-artists"] == 1  # only the seed's neighbours

    # Same walk from the stored snapshot: zero labs calls, and no seed re-resolution.
    again = FakeData()
    replay = asyncio.run(BeamWalk(again).run(band(), "within", beam=25, have=walk))
    assert again.calls == []
    assert replay.hops == walk.hops

    # A deeper mode fetches only the hops it has not got: hop-1 artists, not the seed again.
    deeper = FakeData()
    asyncio.run(BeamWalk(deeper).run(band(), "combined", beam=25, have=walk))
    labs = [c for c in deeper.calls if c.startswith("labs:")]
    assert "labs:S" not in labs and set(labs) == {"labs:A", "labs:B", "labs:C"}
    assert not [c for c in deeper.calls if c in ("acr", "mb:artist/S")]


def test_walk_data_round_trips_through_json():
    walk = asyncio.run(BeamWalk(FakeData()).run(band(), "combined", beam=25))
    assert WalkData.model_validate_json(walk.model_dump_json()) == walk
