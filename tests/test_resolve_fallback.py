import asyncio

import pytest

from playlist_garden.providers import ProviderError
from playlist_garden.resolve_inputs import resolve_artist

ROWS = [
    {"recording_name": "back to friends", "recording_mbid": "r1", "artist_credit_name": "sombr"},
    {"recording_name": "crushing", "recording_mbid": "r2", "artist_credit_name": "sombr"},
    {"recording_name": "Sombr Song", "recording_mbid": "r3", "artist_credit_name": "Sombr I Yahn"},
    {"recording_name": "duet", "recording_mbid": "r4", "artist_credit_name": "sombr"},
]
CREDITS = {"r1": ["A"], "r2": ["A"], "r3": ["B"], "r4": ["A", "C"]}


class Data:
    def __init__(self, mb_down=True, labs_down=False):
        self.mb_down, self.labs_down, self.calls = mb_down, labs_down, []

    async def mb(self, path, **params):
        self.calls.append("mb")
        if self.mb_down:
            raise ProviderError("MusicBrainz is overloaded or unavailable right now (HTTP 503)")
        return {"artists": [{"id": "M", "name": "sombr", "score": 100}]}

    async def labs_post(self, endpoint, rows):
        self.calls.append(endpoint)
        if self.labs_down:
            raise ProviderError("ListenBrainz is overloaded")
        return ROWS

    async def canonical_rows(self, mbids):
        return [{"recording_mbid": m, "artist_credit_mbids": CREDITS[m]} for m in mbids]


def test_artist_lookup_falls_back_to_listenbrainz_when_musicbrainz_is_down():
    data = Data()
    got = asyncio.run(resolve_artist(data, "sombr"))
    assert [c["mbid"] for c in got["choices"]] == ["A"]  # exact name only; collaboration skipped
    assert got["choices"][0]["how"] == "listenbrainz-search"
    assert "back to friends" in got["choices"][0]["disambiguation"]
    assert "MusicBrainz is overloaded" in got["note"] and not got["ambiguous"]
    assert data.calls == ["mb", "recording-search"]


def test_two_artists_with_the_same_name_stay_ambiguous():
    rows = ROWS + [{"recording_name": "x", "recording_mbid": "r5", "artist_credit_name": "sombr"}]
    CREDITS["r5"] = ["Z"]
    data = Data()

    async def labs_post(endpoint, r):
        return rows

    data.labs_post = labs_post
    got = asyncio.run(resolve_artist(data, "sombr"))
    assert {c["mbid"] for c in got["choices"]} == {"A", "Z"} and got["ambiguous"]


def test_musicbrainz_is_used_when_it_works_and_the_original_error_survives_a_double_failure():
    data = Data(mb_down=False)
    got = asyncio.run(resolve_artist(data, "sombr"))
    assert got["choices"][0]["how"] == "musicbrainz-search" and data.calls == ["mb"]
    both = Data(labs_down=True)
    with pytest.raises(ProviderError, match="MusicBrainz is overloaded"):
        asyncio.run(resolve_artist(both, "sombr"))
