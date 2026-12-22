import random

from playlist_garden.spotify_pick import Candidate, Recording, candidate_from, gate, pick

REC = Recording("Wonderwall", ["Oasis"], 258000, ["GBAYE9500001"])


def c(id, name="Wonderwall", artists=("Oasis",), isrc="", dur=258000, album="(What's the Story) Morning Glory?", typ="album", date="1995-10-02", playable=True):  # fmt: skip
    return Candidate(id, name, list(artists), isrc, dur, album, typ, date, playable)


def test_the_gate_needs_the_artist_and_either_the_isrc_or_title_plus_duration():
    assert (
        gate(c("a", isrc="GBAYE9500001", dur=1), REC) == "confirmed-isrc"
    )  # ISRC wins over length
    assert gate(c("a", dur=259500), REC) == "confirmed-metadata"  # 1.5 s off: fine
    assert gate(c("a", dur=262000), REC, strict_length=True) is None  # 4 s off: no when strict
    assert gate(c("a", dur=262000), REC) == "same-song-edit"  # an edit of the song: soft pass
    assert gate(c("a", name="Other Song"), REC) is None  # right length, wrong title
    assert (
        gate(c("a", artists=("Blur",), isrc="GBAYE9500001"), REC) is None
    )  # right ISRC, wrong artist
    assert (
        gate(c("a", artists=("Oasis", "Guest")), REC) == "confirmed-metadata"
    )  # credit contains it
    assert gate(c("a", name="Wonderwall (Remastered)", dur=258100), REC) == "confirmed-metadata"


def test_version_class_order_remaster_studio_live_other():
    cands = [
        c("4", name="Wonderwall - Acoustic", dur=258500),
        c("3", name="Wonderwall (Live at Knebworth)", dur=258500),
        c("2", dur=258500),
        c("1", name="Wonderwall - Remastered", dur=258500),
    ]
    p = pick(cands, REC)
    assert p.id == "1" and p.chosen_by == "version-class" and p.passed == 4
    assert pick(cands[:3], REC).id == "2"  # studio before live
    p = pick([c("3", name="Wonderwall (Live)", dur=258500)], REC)
    assert p.id == "3" and p.flags == ["version:live"] and p.chosen_by == "only-candidate"
    live = Recording("Wonderwall (Live)", ["Oasis"], 258000, [])
    assert pick([c("s", dur=258500), c("l", name="Wonderwall (Live)", dur=258500)], live).id == "l"


def test_tie_break_order_isrc_then_duration_then_compilation_then_date_then_id():
    base = dict(dur=258000)
    assert (
        pick([c("m", **base), c("i", isrc="GBAYE9500001", dur=258900)], REC).id == "i"
    )  # ISRC first
    p = pick([c("far", dur=259500), c("near", dur=258200)], REC)
    assert p.id == "near" and p.chosen_by == "duration"
    p = pick([c("comp", typ="compilation", album="Hits"), c("album")], REC)
    assert p.id == "album" and p.chosen_by == "non-compilation"
    p = pick([c("late", date="2009-01-01"), c("early", date="1995-10-02")], REC)
    assert p.id == "early" and p.chosen_by == "release-date"
    p = pick([c("bbb"), c("aaa")], REC)
    assert p.id == "aaa" and p.chosen_by == "spotify-id"


def test_the_same_pick_whatever_order_spotify_returned_the_candidates():
    pool = [c(f"{i:02d}", dur=258000 + (i % 3) * 700, date=f"199{i % 5}-01-01", typ="compilation" if i % 4 == 0 else "album", isrc="GBAYE9500001" if i % 5 == 0 else "") for i in range(12)]  # fmt: skip
    pool.append(c("zz", artists=("Someone Else",), isrc="GBAYE9500001"))  # fails the gate
    expected = pick(pool, REC)
    rng = random.Random(1)
    for _ in range(50):
        shuffled = pool[:]
        rng.shuffle(shuffled)
        got = pick(shuffled, REC)
        assert (got.id, got.chosen_by, got.passed) == (
            expected.id,
            expected.chosen_by,
            expected.passed,
        )


def test_nothing_passing_means_no_pick_and_unplayable_tracks_are_skipped():
    assert pick([c("a", artists=("Blur",))], REC) is None
    assert pick([c("a", playable=False)], REC) is None
    assert pick([], REC) is None
    assert pick([c("a", dur=0)], Recording("X", ["Oasis"], None, [])) is None  # no length, no ISRC


def test_non_latin_titles_and_artists_match_exactly():
    rec = Recording("メギツネ", ["BABYMETAL"], 240000, [])
    assert (
        gate(c("a", name="メギツネ", artists=("BABYMETAL",), dur=240500), rec)
        == "confirmed-metadata"
    )
    assert (
        gate(c("a", name="メキツネ", artists=("BABYMETAL",), dur=240500), rec) is None
    )  # ガ != カ style
    rus = Recording("Мой друг", ["Кино"], 200000, [])
    assert gate(c("a", name="Мой друг", artists=("Кино",), dur=200000), rus) == "confirmed-metadata"
    assert gate(c("a", name="Мой друг", artists=("Кинп",), dur=200000), rus) is None


def test_isrc_check_is_against_musicbrainz_isrcs_case_insensitively():
    rec = Recording("Song", ["A"], None, ["usabc1234567", "USABC7654321"])
    assert (
        gate(c("a", name="Whatever", artists=("A",), isrc="usabc7654321", dur=1), rec)
        == "confirmed-isrc"
    )


def test_candidate_from_reads_only_what_it_needs_and_ignores_popularity():
    item = {"id": "x" * 22, "name": "S", "popularity": 99, "artists": [{"name": "A", "followers": {"total": 5}}], "duration_ms": 1000, "external_ids": {"isrc": "abc"}, "album": {"name": "Al", "album_type": "single", "release_date": "2000"}}  # fmt: skip
    cand = candidate_from(item)
    assert cand.isrc == "ABC" and cand.album_type == "single" and cand.playable
    assert not hasattr(cand, "popularity") and candidate_from({"name": "no id"}) is None
    assert candidate_from({**item, "restrictions": {"reason": "market"}}).playable is False
