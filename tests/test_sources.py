import asyncio
import json

import httpx

from playlist_garden.lbapi import LBApi
from playlist_garden.models import SeedInput, SongInput
from playlist_garden.scoring import rrf_weighted
from playlist_garden.walk import ALGORITHM, BeamWalk, fuse_seed_lists, similar_chain, title_ok

OTHERS = ["algo_b", "algo_c"]


def artist_rows(*pairs):
    return [{"artist_mbid": a, "name": a.lower(), "score": s} for a, s in pairs]


class Data:
    """Scripted labs / MusicBrainz. `tables` maps (endpoint, mbid, algorithm) to rows."""

    def __init__(self, tables, recordings=None, canon=None):
        self.tables, self.recordings, self.canon = tables, recordings or {}, canon or {}
        self.calls = []

    async def permitted(self, endpoint):
        self.calls.append("permitted")
        return [ALGORITHM, *OTHERS]

    async def labs_get(self, endpoint, **params):
        param = "artist_mbids" if endpoint == "similar-artists" else "recording_mbids"
        self.calls.append((endpoint, params[param], params["algorithm"]))
        return self.tables.get((endpoint, params[param], params["algorithm"]), [])

    async def acr_lookup(self, pairs):
        return [None for _ in pairs]

    async def canonical_rows(self, mbids):
        return [
            {
                "recording_mbid": m,
                "canonical_recording_mbid": self.canon.get(m, m),
                "artist_credit_mbids": ["Z"],
            }
            for m in mbids
        ]

    async def artist_cards(self, mbids):
        return {m: {"name": m, "tags": ["indie pop"]} for m in mbids}

    async def mb(self, path, **params):
        if path == "recording":
            return {"recordings": self.recordings.get(params["query"], [])}
        return {"artists": []}


def song_rows(*ids):
    return [
        {
            "recording_mbid": i,
            "recording_name": i,
            "artist_credit_name": "X",
            "artist_credit_mbids": ["Z"],
            "score": 10,
        }
        for i in ids
    ]


def test_pinned_string_with_enough_neighbours_is_used_alone_and_unchanged():
    rows = artist_rows(*[(f"A{i}", 100 - i) for i in range(10)])
    data = Data({("similar-artists", "S", ALGORITHM): rows})
    got, via = asyncio.run(
        similar_chain(data, "similar-artists", "artist_mbids", "S", ALGORITHM, "artist_mbid")
    )
    assert got == rows and via == {}
    assert data.calls == [("similar-artists", "S", ALGORITHM)]  # no other string was asked


def test_thin_pinned_result_is_fused_with_the_other_strings_and_provenance_is_kept():
    data = Data(
        {
            ("similar-artists", "S", ALGORITHM): artist_rows(("A", 5)),
            ("similar-artists", "S", "algo_b"): artist_rows(("A", 9), ("B", 8)),
            ("similar-artists", "S", "algo_c"): artist_rows(("C", 7)),
        }
    )
    extra = {}
    rows, via = asyncio.run(
        similar_chain(data, "similar-artists", "artist_mbids", "S", ALGORITHM, "artist_mbid", extra)
    )
    assert {r["artist_mbid"] for r in rows} == {"A", "B", "C"}
    assert rows[0]["artist_mbid"] == "A"  # in two lists
    assert len(via["A"]) == 2 and len(via["B"]) == 1
    assert extra["similar-artists"] == 2  # the extra calls are counted


def test_thin_song_gets_neighbours_from_other_strings_and_stores_them_per_song():
    s = SeedInput(name="Seed", songs=[SongInput(title="Song", mbid="rec")])
    data = Data(
        {("similar-recordings", "rec", "algo_b"): song_rows("n1", "n2")},
        canon={},
    )
    data.tables[("similar-artists", "S", ALGORITHM)] = artist_rows(
        *[(f"A{i}", 9) for i in range(12)]
    )

    async def seed(self, *a, **k):
        pass

    walk = asyncio.run(_walk_with_seed(data, s))
    (song,) = walk.songs.values()
    assert [n.mbid for n in song.neighbours] == ["n1", "n2"]
    assert all(n.via for n in song.neighbours)


async def _walk_with_seed(data, seed_input, lb=None, **kw):
    seed_input = seed_input.model_copy(update={"mbid": "S"})
    return await BeamWalk(data, lb).run([seed_input], "within", **kw)


def test_weighted_rrf_gives_unranked_ties_one_rank():
    fused = rrf_weighted({"radio": {"a": 1.0, "b": 1.0, "c": 1.0}, "sim": {"c": 5, "a": 4}})
    assert abs(fused["a"] - fused["b"]) < 0.02  # a and b tie in the radio list
    assert fused["c"] > fused["b"]
    heavy = rrf_weighted({"radio": {"a": 1.0}, "sim": {"b": 1.0}}, {"radio": 3.0})
    assert heavy["a"] > heavy["b"]


# --- lb-radio / tag radio / failures ------------------------------------------------------------
def api(handler, **kw):
    return LBApi(httpx.AsyncClient(transport=httpx.MockTransport(handler)), **kw)


def test_lb_radio_parses_drops_the_seed_and_sends_no_token():
    seen = {}

    def handler(request):
        seen["headers"] = dict(request.headers)
        seen["url"] = str(request.url)
        return httpx.Response(
            200,
            json={
                "S": [{"recording_mbid": "r0", "similar_artist_mbid": "S"}],
                "A": [
                    {
                        "recording_mbid": "r1",
                        "similar_artist_mbid": "A",
                        "similar_artist_name": "Aa",
                        "total_listen_count": 7,
                    }
                ],
            },
            headers={"x-ratelimit-remaining": "20", "x-ratelimit-reset-in": "3"},
        )

    lb = api(handler)
    out = asyncio.run(lb.radio_artists("S", "easy", 50, 5))
    assert list(out) == ["A"] and out["A"][0]["total_listen_count"] == 7
    assert "authorization" not in seen["headers"]
    assert "mode=easy" in seen["url"] and "max_similar_artists=50" in seen["url"]


def test_a_thin_seed_is_served_by_lb_radio_and_keeps_its_quota():
    def handler(request):
        radio = {
            "A1": [{"recording_mbid": "r", "similar_artist_name": "A1", "total_listen_count": 3}],
            "A2": [{"recording_mbid": "r2", "similar_artist_name": "A2", "total_listen_count": 2}],
        }
        return httpx.Response(200, json=radio)

    data = Data({})  # labs knows nothing about this seed
    lb = api(handler)
    walk = asyncio.run(_walk_with_seed(data, SeedInput(name="Seed"), lb=lb))
    info = walk.seeds["S"]
    assert not info.has_similarity and info.fallback == ""  # radio is not a tag fallback
    assert {i.mbid for i in walk.sources["S"]["lb-radio"]} == {"A1", "A2"}
    assert walk.sources["S"]["lb-radio"][0].score == 3.0  # returned by all three sample calls
    assert [n for n, _ in walk.neighbours["S"]] == ["A1", "A2"]
    assert walk.radio_recordings["A1"][0]["listens"] == 3


def test_seeds_with_enough_pinned_neighbours_never_call_lb_radio_by_default():
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(200, json={})

    rows = artist_rows(*[(f"A{i}", 100 - i) for i in range(12)])
    data = Data({("similar-artists", "S", ALGORITHM): rows})
    asyncio.run(_walk_with_seed(data, SeedInput(name="Seed"), lb=api(handler)))
    assert calls == []
    asyncio.run(
        _walk_with_seed(
            data, SeedInput(name="Seed"), lb=api(handler), sources=["similarity", "lb-radio"]
        )
    )
    assert calls  # asked for explicitly


def test_failing_source_is_skipped_with_a_notice_and_never_fails_the_run():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(503)

    lb = api(handler)
    for _ in range(5):
        assert asyncio.run(lb.radio_artists("S")) is None
    assert len(calls) == 3  # the breaker stopped asking after three failures in a row
    assert not lb.available("lb-radio") and lb.available("tag-radio")
    assert lb.events["lb-radio:http_503"] == 3 and any("lb-radio" in n for n in lb.notes)

    def limited(request):
        return httpx.Response(429, headers={"Retry-After": "12"})

    lb = api(limited)
    assert asyncio.run(lb.radio_artists("S")) is None
    assert not lb.available("tag-radio") and "429" in lb.notes[0]


def test_thin_seed_with_no_listenbrainz_data_falls_back_to_tags_and_says_so():
    def handler(request):
        return httpx.Response(200, json={} if "artist" in request.url.path else [])

    data = Data({})
    walk = asyncio.run(_walk_with_seed(data, SeedInput(name="Seed"), lb=api(handler)))
    info = walk.seeds["S"]
    assert not info.has_similarity and walk.sources["S"].get("mb-tags") == []
    assert info.fallback == ""  # nothing at all to stand in


def test_tag_radio_artists_come_from_the_recordings_credited_artists():
    def handler(request):
        if "/tags" in request.url.path:
            return httpx.Response(
                200, json=[{"recording_mbid": "r1", "percent": 100, "tag_count": 3}]
            )
        return httpx.Response(200, json={})

    data = Data({})
    walk = asyncio.run(_walk_with_seed(data, SeedInput(name="Seed"), lb=api(handler)))
    assert [i.mbid for i in walk.sources["S"]["tag-radio"]] == ["Z"]
    assert walk.seeds["S"].fallback == "tags"  # only tag data: rows get `data: tags`


def test_fusing_one_list_keeps_its_raw_scores_and_sources_can_be_chosen():
    data = Data(
        {("similar-artists", "S", ALGORITHM): artist_rows(*[(f"A{i}", 100 - i) for i in range(12)])}
    )
    walk = asyncio.run(_walk_with_seed(data, SeedInput(name="Seed")))
    assert walk.neighbours["S"][0] == ("A0", 100.0)
    fuse_seed_lists(walk, ["lb-radio"])  # asked for a source we do not have
    assert walk.neighbours["S"] == []


# --- the song rescue (A: lookup miss, B: split MBIDs, C: genuinely thin) ---------------------------
def rec(i, title, **kw):
    return {"id": i, "title": title, **kw}


def test_title_ok_accepts_feature_credits_and_rejects_alternate_versions():
    assert title_ok("expectations", "expectations (feat. Chappell Roan)")
    assert title_ok("expectations", "Expectations")
    assert not title_ok("expectations", "expectations (lyric video)")
    assert not title_ok("expectations", "expectations (wheel of misfortune)")
    assert not title_ok("the cure", "the cure (live)")


def test_a_song_acr_cannot_find_is_found_by_title_with_the_seed_as_any_credited_artist():
    query = 'recording:"expectations" AND arid:S'
    data = Data(
        {("similar-recordings", "rec-good", ALGORITHM): song_rows(*[f"n{i}" for i in range(10)])},
        recordings={
            query: [rec("rec-video", "expectations (lyric video)"), rec("rec-good", "expectations")]
        },
    )
    s = SeedInput(name="Seed", songs=[SongInput(title="expectations")])
    walk = asyncio.run(_walk_with_seed(data, s))
    (song,) = walk.songs.values()
    assert song.seed_key == "S" and song.mbid == "rec-good"
    assert song.choice["how"] == "musicbrainz-search" and len(song.neighbours) == 10


def test_another_recording_with_more_listens_or_neighbours_wins_and_the_choice_is_stored():
    query = 'recording:"hit" AND arid:S'

    class Counts:
        def __init__(self):
            self.notes, self.events, self.calls = [], {}, {}

        def available(self, source):
            return True

        async def recording_counts(self, mbids):
            return {
                "rec-b": {"listens": 900, "listeners": 80},
                "rec-a": {"listens": 5, "listeners": 2},
            }

        async def radio_artists(self, *a, **k):
            return {}

        async def tag_radio(self, *a, **k):
            return []

    data = Data(
        {("similar-recordings", "rec-b", "algo_b"): song_rows("n1", "n2")},
        recordings={query: [rec("rec-a", "hit"), rec("rec-b", "hit")]},
    )

    # acr "finds" rec-a by returning it, so the first match is rec-a (no neighbours anywhere).
    async def acr(pairs):
        return [
            {
                "recording_mbid": "rec-a",
                "artist_mbids": ["S"],
                "artist_credit_name": "Seed",
                "recording_name": "hit",
            }
            for _ in pairs
        ]

    data.acr_lookup = acr
    s = SeedInput(name="Seed", songs=[SongInput(title="hit")])
    walk = asyncio.run(_walk_with_seed(data, s, lb=Counts()))
    (song,) = walk.songs.values()
    assert song.mbid == "rec-b" and len(song.neighbours) == 2
    assert song.choice["how"] == "other-recording"
    assert {c["mbid"] for c in song.choice["candidates"]} == {"rec-a", "rec-b"}


def test_a_song_with_no_data_anywhere_is_kept_with_a_note_not_forced():
    query = 'recording:"quiet" AND arid:S'

    class Counts:
        notes: list = []

        async def recording_counts(self, mbids):
            return {"rec-q": {"listens": 1234, "listeners": 56}}

        async def radio_artists(self, *a, **k):
            return {}

        async def tag_radio(self, *a, **k):
            return []

    async def acr(pairs):
        return [
            {
                "recording_mbid": "rec-q",
                "artist_mbids": ["S"],
                "artist_credit_name": "Seed",
                "recording_name": "quiet",
            }
            for _ in pairs
        ]

    data = Data({}, recordings={query: [rec("rec-q", "quiet")]})
    data.acr_lookup = acr
    s = SeedInput(name="Seed", songs=[SongInput(title="quiet")])
    walk = asyncio.run(_walk_with_seed(data, s, lb=Counts()))
    (song,) = walk.songs.values()
    assert song.mbid == "rec-q" and not song.neighbours
    assert "1,234 listens from 56 listeners" in song.note
    assert json.loads(walk.model_dump_json())  # and it all serialises


def test_the_walk_does_not_edit_the_callers_seeds():
    s = SeedInput(name="Seed", mbid="S", songs=[SongInput(title="Song")])
    data = Data({}, recordings={})
    asyncio.run(BeamWalk(data).run([s], "within"))
    assert s.songs[0].mbid is None
