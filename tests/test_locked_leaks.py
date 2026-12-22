import asyncio

import pytest
from test_generate import FakeData, request

from playlist_garden.generate import generate, rescore
from playlist_garden.matching import normalized, title_key
from playlist_garden.picker import Funnel, PickRow, RecordingPicker, reassign


class LeakData(FakeData):
    """The locked input also comes back as a neighbour recording under ANOTHER canonical id."""

    async def labs_get(self, endpoint, **params):
        if endpoint == "similar-recordings":
            return [
                {
                    "recording_mbid": "rleak",
                    "recording_name": "Locked Song",
                    "artist_credit_name": "Seed Band",
                    "score": 99,
                    "artist_credit_mbids": ["S"],
                },  # fmt: skip
                {
                    "recording_mbid": "rx",
                    "recording_name": "Neighbour",
                    "artist_credit_name": "n1",
                    "score": 30,
                    "artist_credit_mbids": None,
                },  # fmt: skip
            ]
        return await super().labs_get(endpoint, **params)

    async def canonical_rows(self, mbids):
        rows = await super().canonical_rows(mbids)
        for r in rows:
            if r["recording_mbid"] == "rleak":
                r["artist_credit_mbids"] = ["S"]
        return rows


def leaks(doc):
    locked = [r for r in doc["tracks"] if r["locked"]]
    keys = {r["recording_mbid"] for r in locked if r["recording_mbid"]}
    keys |= {normalized(r["artist"]) + "|" + title_key(r["title"]) for r in locked}
    return [
        r
        for r in doc["tracks"]
        if not r["locked"]
        and (
            r["recording_mbid"] in keys
            or normalized(r["artist"]) + "|" + title_key(r["title"]) in keys
        )  # fmt: skip
    ]


@pytest.mark.parametrize("mode", ["within", "combined", "outside"])
@pytest.mark.parametrize("own", ["all", "limited"])
def test_a_locked_input_never_comes_back_as_another_row_in_any_mode_or_rescore(mode, own):
    req = request(mode=mode, own_songs=own, count=8, reserve_percent=50)
    doc = asyncio.run(generate(LeakData(), req))
    assert not leaks(doc), [r["title"] for r in leaks(doc)]
    again = asyncio.run(rescore(req, doc["snapshot"]))
    assert not leaks(again)


def option(title, mbid, artist="Seed Band", amb="S"):
    return PickRow(
        artist=artist, artist_mbid=amb, title=title, recording_mbid=mbid, source="single"
    )


def test_collect_advances_to_the_artists_next_option_instead_of_losing_the_slot():
    picker = RecordingPicker(FakeData(), Funnel())
    picker.cache = {
        "S": [option("Locked Song", "m1"), option("Second", "m2"), option("Third", "m3")]
    }

    async def prepare(artists, walk):
        return None

    picker.prepare = prepare
    locked = {"m1", normalized("Seed Band") + "|" + title_key("Locked Song")}
    got = asyncio.run(
        picker.collect([("S", 0, 1.0), ("S", 1, 0.9)], {"S": "Seed Band"}, None, 2, locked)
    )
    assert [p.title for p, _ in got] == ["Second", "Third"]  # the slot was not dropped


def test_listens_reranking_cannot_reintroduce_a_locked_input():
    cache = {
        "S": [option("Locked Song", "m9"), option("Hit", "m1"), option("Deep Cut", "m2")]
    }  # listens put the locked song first
    chosen = [(option("Hit", "m1"), 1.0), (option("Deep Cut", "m2"), 0.9)]
    locked = {"m9", normalized("Seed Band") + "|" + title_key("Locked Song")}
    out = reassign(chosen, cache, locked)
    assert [p.title for p, _ in out] == ["Hit", "Deep Cut"]
    unlocked = reassign(chosen, cache, set())
    assert [p.title for p, _ in unlocked][
        0
    ] == "Locked Song"  # without the lock the order would win
