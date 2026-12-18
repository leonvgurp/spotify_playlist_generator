import pytest

from playlist_garden.scoring import (
    MODES,
    cosine,
    ppr,
    rank_slots,
    rrf,
    scale_free,
    tag_vector,
)

# Two seeds S1, S2. N1/N2 are direct neighbours. B bridges both; X1 is only reachable from S1.
EDGES = {
    "S1": [("N1", 10), ("X1", 4)],
    "S2": [("N2", 10)],
    "N1": [("B", 9), ("S1", 5)],
    "N2": [("B", 9), ("S2", 5)],
    "X1": [("Y1", 8)],
}


def restart(seed):
    return {seed: 1.0}


def test_ppr_is_a_distribution_and_scale_free():
    p = ppr(EDGES, restart("S1"))
    assert sum(p.values()) == pytest.approx(1.0)
    scaled = {k: [(n, w * 1000) for n, w in v] for k, v in EDGES.items()}
    q = ppr(scaled, restart("S1"))
    assert all(q[k] == pytest.approx(p[k]) for k in p)  # raw score scale does not matter


def test_rrf_and_scale_free_ignore_magnitude():
    assert scale_free([("a", 50), ("b", 25)]) == {"a": 1.0, "b": 0.5}
    big, small = {"a": 9000, "b": 1}, {"a": 0.9, "b": 0.1}
    assert rrf([big]) == rrf([small])


def test_lambda_diversifies_and_gamma_penalises_repeats():
    rel = {"a": 1.0, "b": 0.95, "c": 0.9}
    tags = {"a": tag_vector(["rock"]), "b": tag_vector(["rock"]), "c": tag_vector(["jazz"])}
    plain = [a for a, k, _ in rank_slots(rel, tags, 1.0, 0.0, 1, 3)]
    assert plain == ["a", "b", "c"]
    diverse = [a for a, k, _ in rank_slots(rel, tags, 1.0, 0.7, 1, 3)]
    assert diverse[:2] == ["a", "c"]  # b is a near-duplicate of a, so c jumps ahead
    # gamma: with two slots allowed, a repeat of "a" must beat a weaker artist only if gamma is high
    three = {"a": 1.0, "b": 0.5, "c": 0.1}
    keep = rank_slots(three, {}, 1.0, 0.0, 2, 4)
    assert [(a, k) for a, k, _ in keep][:2] == [("a", 0), ("a", 1)]
    damp = rank_slots(three, {}, 0.3, 0.0, 2, 4)
    assert [(a, k) for a, k, _ in damp][:2] == [("a", 0), ("b", 0)]


def test_slots_are_deterministic_and_respect_the_cap():
    rel = {f"x{i}": 1.0 for i in range(6)}  # all tied -> seeded tie-break
    a = rank_slots(rel, {}, 1.0, 0.0, 1, 6, seed=7)
    assert a == rank_slots(rel, {}, 1.0, 0.0, 1, 6, seed=7)
    assert [x for x, *_ in a] != [x for x, *_ in rank_slots(rel, {}, 1.0, 0.0, 1, 6, seed=8)]
    assert len({x for x, *_ in a}) == 6  # cap 1 -> six distinct artists


def test_presets_match_the_brief():
    a, b, c = MODES["within"], MODES["combined"], MODES["outside"]
    assert (a.depth, a.gamma, a.lam) == (1, 1.0, 0.0) and not a.exclude_near
    assert 1 < b.depth <= 2 and 0.5 <= b.gamma <= 0.7 and 0 < b.lam < c.lam <= 0.5
    assert c.exclude_near and c.per_artist == 1 and c.depth >= 2
    assert cosine(tag_vector(["x"]), tag_vector(["x"])) == pytest.approx(1.0)


def test_high_lambda_also_discourages_repeating_a_chosen_artist():
    rel = {"a": 1.0, "b": 0.6}
    tags = {"a": tag_vector(["rock"]), "b": tag_vector(["rock"])}  # b is a clone of a
    slots = rank_slots(rel, tags, 1.0, 0.8, 2, 3)
    # with gamma 1 a repeat of "a" costs lambda; a new artist costs lambda * 1.0 (identical tags)
    # a clone costs exactly as much as a repeat, so the more relevant "a" wins the second slot
    assert [x[0] for x in slots][:2] == ["a", "a"]
    tags2 = {"a": tag_vector(["rock"]), "b": tag_vector(["jazz"])}
    assert [x[0] for x in rank_slots(rel, tags2, 1.0, 0.8, 2, 3)][:2] == ["a", "b"]


def test_second_pass_slots_continue_from_taken_counts():
    rel = {"a": 1.0, "b": 0.5}
    more = rank_slots(rel, {}, 0.05, 0.0, 2, 2, already={"a": 1, "b": 1}, skip={("a", 0), ("b", 0)})
    assert [(a, k) for a, k, _ in more] == [("a", 1), ("b", 1)]


def test_untagged_artists_are_not_rewarded_for_having_no_data():
    rel = {"known": 1.0, "other": 0.9, "ghost": 0.2}
    tags = {"known": tag_vector(["rock"]), "other": tag_vector(["rock", "jazz"])}  # ghost: none
    slots = rank_slots(rel, tags, 0.0, 0.5, 1, 3)
    assert slots[0][0] == "known" and slots[-1][0] == "ghost"  # not promoted by missing tags


def test_a_steep_relevance_tail_cannot_swamp_the_diversity_term():
    # raw scores: one artist near 1, the rest near 0.05. By raw score a similarity penalty would
    # dominate; by rank the second-best artist still outranks an unrelated, much weaker one.
    rel = {"top": 1.0, "second": 0.06, "weak": 0.05, "weaker": 0.04}
    tags = {
        "top": tag_vector(["rock"]),
        "second": tag_vector(["rock", "indie"]),
        "weak": tag_vector(["jazz"]),
        "weaker": tag_vector(["jazz"]),
    }
    slots = [a for a, _, _ in rank_slots(rel, tags, 0.0, 0.2, 1, 4)]
    assert slots[:2] == ["top", "second"]


def test_presets_a_allows_repeats_b_repeats_only_for_the_top_artists_c_never():
    from collections import Counter

    from playlist_garden.scoring import MODES, window_for

    rel = {f"x{i:02d}": 1.0 - i / 80 for i in range(80)}  # a long pool with a gentle slope
    total = 40

    def counts(mode):
        p = MODES[mode]
        w = window_for(mode, total)
        slots = rank_slots(rel, {}, p.gamma, p.lam, p.per_artist, total, window=w)
        return Counter(a for a, _, _ in slots)

    a, b, c = counts("within"), counts("combined"), counts("outside")
    assert max(a.values()) == 3 and sum(1 for n in a.values() if n == 3) >= 10  # a: repeats freely
    assert max(c.values()) == 1 and len(c) == total  # c: never a second song
    repeated = {x for x, n in b.items() if n > 1}
    assert 8 <= len(repeated) <= 20 and max(b.values()) <= 3  # b: some, not everyone
    assert repeated <= {f"x{i:02d}" for i in range(25)}  # ...and only from the better artists
    assert len(b) > len(a)  # b spreads over more artists than a
