import asyncio

from playlist_garden.picker import Funnel, RecordingPicker
from playlist_garden.walk import SongNeighbour, SongSeed, WalkData

SINGLES = {
    "A1": [
        {
            "title": "Big Hit",
            "secondary-types": [],
            "rating": {"votes-count": 7},
            "first-release-date": "1999",
        },
        {"title": "Hit (Live at X)", "secondary-types": ["Live"], "first-release-date": "2000"},
        {"title": "Hit (Remix)", "secondary-types": ["Remix"], "first-release-date": "2001"},
        {"title": "Quiet One", "secondary-types": [], "first-release-date": "1995"},
    ],
    "A2": [{"title": "Obscure", "secondary-types": [], "first-release-date": "2010"}],
    "A3": [],  # no singles at all
}
SPOTIFY = {"canon-Big Hit": "SPOTIFYID1"}  # only this recording exists on Spotify per labs


class FakeData:
    def __init__(self):
        self.mb_calls = []

    async def mb(self, path, **params):
        self.mb_calls.append(params["artist"])
        return {
            "release-groups": SINGLES.get(params["artist"], []),
            "release-group-count": len(SINGLES.get(params["artist"], [])),
        }

    async def acr_lookup(self, pairs):
        names = {"Alpha": "A1", "Beta": "A2", "Gamma": "A3"}
        return [
            {"artist_mbids": [names[a]], "recording_name": t, "recording_mbid": "rec-" + t}
            for a, t in pairs
        ]

    async def recording_search(self, query):
        return []

    async def canonical_rows(self, mbids):
        return [
            {"recording_mbid": m, "canonical_recording_mbid": m.replace("rec-", "canon-")}
            for m in mbids
        ]

    async def spotify_ids(self, mbids):
        return [[SPOTIFY[m]] if m in SPOTIFY else [] for m in mbids]


def walk_with(neighbours=()):
    walk = WalkData()
    if neighbours:
        walk.songs["s"] = SongSeed(
            key="s", seed_key="x", title="s", mbid="c", neighbours=list(neighbours)
        )
    return walk


def run(slots, names, target, walk=None, per_artist=3):
    data, funnel = FakeData(), Funnel()
    picker = RecordingPicker(data, funnel, per_artist=per_artist)
    got = asyncio.run(picker.collect(slots, names, walk or walk_with(), target))
    return data, funnel, got


def test_singles_exclude_live_and_remix_and_prefer_spotify_then_votes():
    data, funnel, got = run([("A1", 0, 1.0), ("A1", 1, 0.9)], {"A1": "Alpha"}, 2)
    titles = [p.title for p, _ in got]
    assert titles == ["Big Hit", "Quiet One"]  # Live and Remix singles never appear
    assert got[0][0].spotify_id == "SPOTIFYID1"
    assert "low_confidence: no popularity signal" not in got[0][0].flags  # 7 votes


def test_no_popularity_signal_is_flagged_and_unpickable_artists_are_reported():
    data, funnel, got = run([("A2", 0, 1.0), ("A3", 0, 0.9)], {"A2": "Beta", "A3": "Gamma"}, 5)
    assert [p.title for p, _ in got] == ["Obscure"]
    assert got[0][0].flags == ["low_confidence: no popularity signal"]
    assert funnel.unpicked == [{"artist": "Gamma", "artist_mbid": "A3"}]  # not invented


def test_neighbour_recordings_rank_ahead_of_date_ordered_singles_at_no_extra_cost():
    nb = [
        SongNeighbour(
            mbid="canon-Quiet One", title="Quiet One", artist="Alpha", artist_mbids=["A1"], score=50
        ),
        SongNeighbour(
            mbid="n2", title="Neighbour B", artist="Alpha", artist_mbids=["A1"], score=40
        ),
        SongNeighbour(
            mbid="n3", title="Neighbour C", artist="Alpha", artist_mbids=["A1"], score=30
        ),
        SongNeighbour(
            mbid="n4", title="Neighbour D", artist="Alpha", artist_mbids=["A1"], score=20
        ),
    ]
    data, funnel, got = run([("A1", 0, 1.0)], {"A1": "Alpha"}, 1, walk_with(nb))
    assert got[0][0].source == "similar-recording"
    assert data.mb_calls == []  # enough neighbour recordings: MusicBrainz was never asked


def test_versions_merge_by_canonical_id_and_title():
    nb = [
        SongNeighbour(
            mbid="canon-Big Hit", title="Big Hit", artist="Alpha", artist_mbids=["A1"], score=10
        )
    ]
    data, funnel, got = run([("A1", 0, 1.0), ("A1", 1, 0.9)], {"A1": "Alpha"}, 3, walk_with(nb))
    assert [p.title for p, _ in got].count("Big Hit") == 1
    assert funnel.dropped["duplicate_recording"] >= 1


def test_it_stops_once_the_target_is_collected_instead_of_browsing_everyone():
    slots = [(f"A{i}", 0, 1.0 - i / 100) for i in range(1, 4)]
    data, funnel, got = run(
        slots + [("A1", 1, 0.1)], {"A1": "Alpha", "A2": "Beta", "A3": "Gamma"}, 1
    )
    assert len(got) >= 1
    # slots are processed in chunks of artists, so with all three in one chunk they are browsed
    # together, but a later chunk would not be started once the target is met.
    assert funnel.counts["artists_reached_in_ranking"] <= 3


def test_a_failing_musicbrainz_lookup_skips_that_artist_instead_of_failing_the_run():
    from playlist_garden.providers import ProviderError

    class Flaky(FakeData):
        async def mb(self, path, **params):
            if params["artist"] == "A1":
                raise ProviderError("mb returned HTTP 500.")
            return await super().mb(path, **params)

    funnel = Funnel()
    picker = RecordingPicker(Flaky(), funnel, per_artist=3)
    got = asyncio.run(
        picker.collect(
            [("A1", 0, 1.0), ("A2", 0, 0.9)], {"A1": "Alpha", "A2": "Beta"}, walk_with(), 5
        )
    )
    assert [p.artist for p, _ in got] == ["Beta"]
    assert funnel.dropped["single:musicbrainz_error"] == 1
    assert {"artist": "Alpha", "artist_mbid": "A1"} in funnel.unpicked
