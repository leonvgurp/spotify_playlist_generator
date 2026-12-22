"""The audit classifier: MusicBrainz artist equivalence, soft and hard categories, normalisation.
Everything here is hand-written synthetic data."""

from playlist_garden.artists import names_in
from playlist_garden.audit import (
    HARD,
    SOFT,
    classify,
    export_decision,
    legacy_classify,
    rates,
)
from playlist_garden.matching import title_key
from playlist_garden.spotify_pick import Candidate, Recording, gate, pick
from playlist_garden.versions import live_marker, version_class

REC = Recording("Song", ["Artist"], 200000, ["ISRC1"])


def cand(name="Song", artists=("Artist",), isrc="", dur=200000, playable=True, album="Album"):
    return Candidate("x" * 22, name, list(artists), isrc, dur, album, "album", "2000", playable)


def test_every_category_is_classified_in_code():
    assert classify(None, REC) == "not-found"
    assert classify(cand(playable=False), REC) == "unplayable"
    assert classify(cand(isrc="ISRC1"), REC) == "confirmed-isrc"
    assert classify(cand(), REC) == "confirmed-metadata"
    assert classify(cand(isrc="ISRC1"), REC, linked=True) == "relinked"
    assert classify(cand(artists=("Someone Else",), dur=201000), REC) == "confirmed-credit-variant"
    assert classify(cand(dur=230000), REC) == "same-song-edit"  # same artist and title, 30 s longer
    assert classify(cand(name="Song (Live)", dur=201000), REC) == "different-version"
    assert classify(cand(name="Another Song"), REC) == "different-song"
    assert classify(cand(artists=("Someone",), name="Another Song"), REC) == "different-artist"
    assert classify(cand(artists=("Someone",), dur=230000), REC) == "different-artist"


def test_hard_errors_stay_hard_and_the_split_is_exhaustive():
    assert set(HARD) == {"different-artist", "different-song", "not-found", "unplayable"}
    assert set(SOFT) == {"confirmed-credit-variant", "same-song-edit", "different-version", "relinked"}  # fmt: skip
    assert not set(HARD) & set(SOFT)


def test_alias_group_and_member_names_make_a_credit_equivalent():
    mb_artist = {
        "name": "Main Name",
        "aliases": [{"name": "Stage Alias", "sort-name": "Alias, Stage"}],
        "relations": [
            {"type": "member of band", "artist": {"name": "The Band"}},
            {"type": "producer", "artist": {"name": "Not Related"}},
        ],
    }
    names = names_in(mb_artist)
    assert {"main name", "stage alias", "the band"} <= names and "not related" not in names
    rec = Recording("Song", ["Main Name"], 200000, [], equivalents=names)
    for credit in ("Stage Alias", "The Band", "Main Name"):
        assert classify(cand(artists=(credit,)), rec) == "confirmed-metadata"
    assert classify(cand(artists=("Not Related",)), rec) == "confirmed-credit-variant"
    # without the MusicBrainz data the same credits are only credit variants
    assert classify(cand(artists=("Stage Alias",)), REC) == "confirmed-credit-variant"


def test_superset_credits_still_match():
    rec = Recording("Song", ["Artist"], 200000, [], equivalents={"the band"})
    assert classify(cand(artists=("Guest", "Artist")), rec) == "confirmed-metadata"
    assert classify(cand(artists=("Guest", "The Band")), rec) == "confirmed-metadata"


def test_the_old_classifier_is_kept_for_the_recheck_only():
    assert legacy_classify(cand(dur=230000), REC) == "different-version"
    assert legacy_classify(cand(name="Another Song"), REC) == "same-artist-different-song"
    assert legacy_classify(cand(artists=("Someone",), dur=201000), REC) == "different-artist"


def test_normalisation_dotted_abbreviations_and_middle_dots():
    assert title_key("Mr. Brightside") == title_key("Mr Brightside")
    assert title_key("S.O.S.") == title_key("SOS")
    assert title_key("Don’t Stop") == title_key("Don't Stop") == title_key("Dont Stop")
    assert title_key("Track · Two") == title_key("Track - Two".replace(" - ", " ")) == "tracktwo"
    assert title_key("Song (Live at Wembley, 1986)") == title_key("Song")


def test_venue_and_date_brackets_are_a_live_marker_but_remaster_stays_remaster():
    assert version_class("Song (Wembley Stadium, 1986-07-12)") == "live"
    assert version_class("Song (12 July 1986)") == "live"
    assert version_class("Song - Live at Budokan") == "live"
    assert version_class("Song [Live in Paris]") == "live"
    assert version_class("Song (Remastered 2011)") == "remaster"
    assert version_class("Song - 2011 Remaster") == "remaster"
    assert version_class("Song (2011)") == "studio"
    assert not live_marker("Song (Remastered 2011-05-03)")  # remaster marker wins over a date


def test_live_versus_studio_is_a_version_mismatch_either_way():
    live_rec = Recording("Song (Live in Paris)", ["Artist"], 200000, [])
    assert classify(cand(name="Song", dur=200500), live_rec) == "different-version"
    assert classify(cand(name="Song (Live in Paris)", dur=200500), live_rec) == "confirmed-metadata"
    # remaster of a studio song is not a mismatch
    assert classify(cand(name="Song - Remastered 2011", dur=200500), REC) == "confirmed-metadata"


def test_export_decisions_edits_pass_unless_strict_and_live_or_hard_fail():
    edit = cand(dur=230000)
    assert export_decision("same-song-edit", edit, REC) == "edit-variant"
    assert export_decision("same-song-edit", edit, REC, strict_length=True) == "fail"
    assert export_decision("confirmed-credit-variant", cand(), REC) == "ok"
    live = cand(name="Song (Live)", dur=201000)
    assert export_decision("different-version", live, REC) == "fail"
    radio = cand(name="Song (Radio Edit)", dur=201000)
    assert classify(radio, REC) == "different-version"
    assert export_decision("different-version", radio, REC) == "ok"
    for hard in HARD:
        assert export_decision(hard, cand(), REC) == "fail"


def test_gate_and_pick_accept_edits_unless_strict_and_never_a_live_edit():
    edit = cand(dur=230000)
    assert gate(edit, REC) == "same-song-edit" and gate(edit, REC, strict_length=True) is None
    assert gate(cand(name="Song (Live)", dur=230000), REC) is None  # live versus studio: no
    exact, longer = cand(dur=200500), cand(dur=230000)
    longer.id = "a" * 22
    for order in ([exact, longer], [longer, exact]):  # input order never matters
        assert pick(order, REC).id == exact.id
    only = pick([longer], REC)
    assert only.level == "same-song-edit" and pick([longer], REC, strict_length=True) is None


def test_rates_report_hard_and_soft_separately_with_intervals():
    cats = ["confirmed-isrc"] * 90 + ["same-song-edit"] * 6 + ["different-artist"] * 4
    r = rates(cats)
    assert (r["n"], r["hard"], r["soft"]) == (100, 4, 6)
    assert 0 < r["hard_ci"][0] < r["hard_rate"] < r["hard_ci"][1] < 0.15


def test_an_isrc_match_under_another_credit_is_flagged_not_a_hard_error():
    other = cand(artists=("Unrelated Credit",), isrc="ISRC1", dur=201000)
    assert classify(other, REC) == "confirmed-credit-variant"
    assert classify(cand(artists=("Unrelated Credit",), isrc="ISRC1", name="Other Song"), REC) == "different-artist"  # fmt: skip
    assert export_decision("relinked", cand(), REC) == "ok"  # a relinked id passes
