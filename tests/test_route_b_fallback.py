import asyncio

from playlist_garden.picker import Funnel, RecordingPicker, is_non_song, split_double_a
from playlist_garden.walk import WalkData

ARTIST, NAME = "A1", "Band"


class Data:
    """MusicBrainz singles for one artist; acr-lookup knows only some titles."""

    def __init__(self, singles, acr_known, search_rows=None, canon_artists=None):
        self.singles, self.acr_known = singles, set(acr_known)
        self.search_rows = search_rows or {}
        self.canon_artists = canon_artists if canon_artists is not None else [ARTIST]
        self.acr_batches, self.searches = [], []

    async def mb(self, path, **params):
        groups = [
            {"title": t, "secondary-types": [], "first-release-date": "1999"} for t in self.singles
        ]
        return {"release-groups": groups, "release-group-count": len(groups)}

    async def acr_lookup(self, pairs):
        self.acr_batches.append([t for _, t in pairs])
        return [
            {"artist_mbids": [ARTIST], "recording_name": t, "recording_mbid": "rec-" + t}
            if t in self.acr_known
            else None
            for _, t in pairs
        ]

    async def recording_search(self, query):
        self.searches.append(query)
        return self.search_rows.get(query, [])

    async def canonical_rows(self, mbids):
        return [
            {
                "recording_mbid": m,
                "canonical_recording_mbid": "canon-" + m.replace("rec-", ""),
                "artist_credit_mbids": self.canon_artists,
            }
            for m in mbids
        ]

    async def spotify_ids(self, mbids):
        return [[] for _ in mbids]


def prepare(data, fallback=True):
    funnel = Funnel()
    picker = RecordingPicker(data, funnel, per_artist=5, fallback=fallback)
    asyncio.run(picker.prepare([(ARTIST, NAME)], WalkData()))
    return funnel, [r.title for r in picker.cache[ARTIST]]


def test_title_rules():
    assert split_double_a("Time Is on My Side / Congratulations") == [
        "Time Is on My Side",
        "Congratulations",
    ]
    assert split_double_a("AC/DC") == ["AC/DC"]
    assert split_double_a("White Light/White Heat") == ["White Light/White Heat"]
    for title in (
        "2015 Fanclub Single",
        "Japanese Heavy Rock Hits, Volume 2",
        "Tsuki, Volume One",
        "Greatest Hits",
        "Singles Collection",
        "Fan Club",
    ):
        assert is_non_song(title), title
    # conservative: ordinary song titles that merely contain a similar word are kept
    for title in ("Volume", "Hits from the Bong", "Best Friend", "Vol", "Fan"):
        assert not is_non_song(title), title


def test_non_songs_are_skipped_and_double_a_sides_are_split_into_one_batch():
    data = Data(["Alpha / Beta", "Gamma, Volume 2", "Delta"], ["Alpha", "Beta", "Delta"])
    funnel, titles = prepare(data)
    assert sorted(titles) == ["Alpha", "Beta", "Delta"]
    assert len(data.acr_batches) == 1 and sorted(data.acr_batches[0]) == ["Alpha", "Beta", "Delta"]
    assert "Gamma, Volume 2" not in data.acr_batches[0]  # a non-song is never looked up
    assert funnel.dropped["single:non_song_title"] == 1
    assert funnel.counts["single:split_matched"] == 2


def test_without_the_fallback_the_old_behaviour_is_kept_and_counted_as_misses():
    data = Data(["Alpha / Beta", "Gamma, Volume 2", "Delta"], ["Alpha", "Beta", "Delta"])
    funnel, titles = prepare(data, fallback=False)
    assert titles == ["Delta"]
    assert (
        funnel.dropped["single:no_acr_match"] == 2 and not funnel.dropped["single:non_song_title"]
    )


def row(artist, title, mbid):
    return {"artist_credit_name": artist, "recording_name": title, "recording_mbid": mbid}


def test_recording_search_rescues_only_when_credit_title_and_canonical_artist_all_match():
    rows = {
        f"{NAME} Good": [
            row("Somebody Else", "Good", "x1"),  # a cover credited to someone else
            row(NAME, "Good (Live)", "x2"),  # an alternate version
            row(NAME, "Good", "rec-good"),
        ],  # the match
        f"{NAME} Other Song": [row(NAME, "A Different Song", "x3")],  # title does not match
    }
    data = Data(["Good", "Other Song", "Known"], ["Known"], rows)
    funnel, titles = prepare(data)
    assert sorted(titles) == ["Good", "Known"]
    assert funnel.counts["single:search_rescued"] == 1
    assert funnel.dropped["single:no_acr_match"] == 1  # "Other Song" stays a miss
    assert len(data.searches) == 2


def test_a_search_hit_is_rejected_when_the_canonical_recording_belongs_to_another_artist():
    rows = {f"{NAME} Good": [row(NAME, "Good", "rec-good")]}
    data = Data(["Good"], [], rows, canon_artists=["SOMEONE-ELSE"])
    funnel, titles = prepare(data)
    assert titles == [] and funnel.dropped["single:search_artist_unverified"] == 1


def test_no_search_is_made_when_acr_already_matched_everything():
    data = Data(["One", "Two"], ["One", "Two"])
    funnel, titles = prepare(data)
    assert sorted(titles) == ["One", "Two"] and data.searches == []
