import asyncio

from playlist_garden.matching import candidate_problem, verify_track
from playlist_garden.models import Artist, Track
from playlist_garden.resolve import Funnel, Resolver


def trk(i, name="Song", artist="Band", ms=200_000, isrc=None, album="Album", kind="album"):
    return Track(
        id=f"{i:022d}",
        name=name,
        artists=[Artist(id="a", name=artist)],
        album=album,
        album_type=kind,
        isrc=isrc or f"ISRC{i}",
        duration_ms=ms,
    )


def raw(t):
    return {
        "id": t.id,
        "name": t.name,
        "artists": [{"id": "a", "name": t.artists[0].name}],
        "album": {"name": t.album, "album_type": t.album_type},
        "duration_ms": t.duration_ms,
        "external_ids": {"isrc": t.isrc},
    }


def test_verify_rules():
    t = trk(1, "Song (feat. Guest)", ms=200_000)
    assert verify_track(t, "Band", "Song", 201_000) == "ok"  # parenthetical stripped
    assert verify_track(t, "Band", "Song", 203_500) == "duration_mismatch"  # > 3 s
    assert verify_track(t, "Other", "Song", None) == "artist_mismatch"
    assert verify_track(t, "Band", "Different", None) == "title_mismatch"
    assert verify_track(trk(2, "Song - Live"), "Band", "Song") == "alternate_version"
    # a matching ISRC is accepted outright, even if the duration disagrees
    assert verify_track(trk(3, ms=999_999, isrc="X1"), "Band", "Song", 100, isrc="x1") == "ok"
    assert verify_track(None, "Band", "Song") == "missing"


def test_candidate_filters():
    assert candidate_problem(trk(1, kind="compilation"), "Band") == "compilation_album"
    assert candidate_problem(trk(2, album="Live at Wembley"), "Band") == "live_album"
    assert candidate_problem(trk(3, "Song (Remix)"), "Band") == "alternate_title"
    assert candidate_problem(trk(4), "Band") is None


class FakeSpotify:
    def __init__(self, catalogue):
        self.catalogue, self.searches, self.batches = catalogue, [], []

    async def call(self, method, path, params=None):
        if path == "/search":
            self.searches.append(params["q"])
            artist = params["q"].split('"')[1]
            return {"tracks": {"items": [raw(t) for t in self.catalogue.get(artist, [])]}}
        ids = params["ids"].split(",")
        self.batches.append(ids)
        every = {t.id: t for ts in self.catalogue.values() for t in ts}
        return {"tracks": [raw(every[i]) if i in every else None for i in ids]}


class FakeData:
    """No singles for anyone except 'Niche', which maps through labs to a Spotify id."""

    def __init__(self, spotify_id):
        self.spotify_id, self.calls = spotify_id, []

    async def mb(self, path, **params):
        self.calls.append(path)
        if params.get("artist") == "niche-mbid":
            return {
                "release-groups": [{"title": "Hidden Gem", "secondary-types": []}],
                "release-group-count": 1,
            }
        return {"release-groups": [], "release-group-count": 0}

    async def acr_lookup(self, pairs):
        return [
            {"artist_mbids": ["niche-mbid"], "recording_name": t, "recording_mbid": "rec1"}
            for _, t in pairs
        ]

    async def canonical_rows(self, mbids):
        return [{"canonical_recording_mbid": "canon1", "length": 180_000} for _ in mbids]

    async def spotify_ids(self, mbids):
        return [[self.spotify_id] for _ in mbids]


def test_c_primary_b_fallback_and_only_verified_count():
    gem = trk(9, "Hidden Gem", "Niche", ms=181_000)
    catalogue = {
        "Big": [
            trk(1, "Hit", "Big"),
            trk(2, "Hit (Remix)", "Big"),
            trk(3, "Hit", "Big"),
            trk(4, "Other", "Big", kind="compilation"),
        ],
        "Niche": [],  # Spotify search shows nothing usable -> fall back to B
        "Gem": [gem],
    }
    spotify, funnel = FakeSpotify(catalogue), Funnel()
    names = {"big": "Big", "niche-mbid": "Niche"}
    resolver = Resolver(FakeData(gem.id), spotify, funnel)
    picks = asyncio.run(resolver.run(["big", "niche-mbid"], names, per_artist=1, target=5))

    assert [(p.artist, p.proxy) for p in picks] == [("Big", "C"), ("Niche", "B")]
    assert picks[1].how == "labs-mapping" and picks[1].verified == "ok"
    assert funnel.counts["b_artists"] == 1 and funnel.counts["labs_mapped"] == 1
    assert funnel.counts["spotify_searches"] == 2  # one artist search each; no title search
    assert funnel.dropped["c:alternate_title"] == 1  # remix by title
    assert funnel.dropped["c:duplicate_title"] == 1  # second "Hit"
    assert funnel.dropped["c:compilation_album"] == 1
    assert funnel.counts["verified"] == 2


def test_unverified_track_is_dropped_with_a_reason():
    good, ghost = trk(1, "Hit", "Big"), trk(2, "Hit2", "Big")

    class Vanishing(FakeSpotify):
        async def call(self, method, path, params=None):
            result = await super().call(method, path, params)
            if path == "/tracks":  # Spotify no longer returns the second track
                result["tracks"] = [x for x in result["tracks"] if x["id"] != ghost.id] + [None]
            return result

    funnel = Funnel()
    resolver = Resolver(FakeData("x"), Vanishing({"Big": [good, ghost]}), funnel)
    picks = asyncio.run(resolver.run(["big"], {"big": "Big"}, per_artist=2, target=5))
    assert [p.track_id for p in picks] == [good.id]
    assert funnel.dropped["verify:missing"] == 1


def test_search_cap_is_hard():
    funnel = Funnel()
    resolver = Resolver(
        FakeData("x"), FakeSpotify({"A": [trk(1, artist="A")]}), funnel, search_cap=1
    )
    picks = asyncio.run(resolver.run(["a", "b"], {"a": "A", "b": "B"}, per_artist=1, target=5))
    assert len(picks) == 1 and resolver.searches == 1
    assert funnel.dropped["search_cap_reached"] >= 1


def test_remaster_is_not_an_alternate_but_live_still_is():
    remaster = trk(1, "Song - Remastered 2011", ms=200_500)
    assert candidate_problem(remaster, "Band") is None
    assert verify_track(remaster, "Band", "Song", 200_000) == "ok"
    # a remaster with a clearly different edit is still caught by the duration rule
    assert verify_track(trk(2, "Song - Remastered 2011", ms=260_000), "Band", "Song", 200_000) == (
        "duration_mismatch"
    )
    assert verify_track(trk(3, "Song - Live in Paris"), "Band", "Song") == "alternate_version"


def test_titles_match_across_hyphens_and_spacing():
    from playlist_garden.matching import title_key

    assert title_key("Hyperballad") == title_key("Hyper‐Ballad") == title_key("Hyper Ballad")
    assert title_key("Song (feat. X)") == title_key("Song")


def test_title_key_keeps_distinctions_that_matter_in_non_latin_scripts():
    from playlist_garden.matching import normalized, title_key

    assert title_key("ガ") != title_key("カ")  # Japanese dakuten
    assert title_key("Йод") != title_key("Иод")  # Cyrillic breve
    assert title_key("कि") != title_key("क")  # Devanagari vowel sign
    assert title_key("한국") == title_key("한국")  # Hangul composed == decomposed
    assert title_key("ＡＢＣ") == title_key("ABC")  # width variants
    assert title_key("Björk") == title_key("Bjork") == title_key("Björk")  # Latin folds
    assert title_key("Beyoncé") == title_key("beyonce")
    assert normalized("μ‐Ziq") == "μ ziq"  # Greek letter and Unicode hyphen
    assert title_key("Sigur Rós") == title_key("Sigur Ros")
