import pytest

from playlist_garden.scoring import (
    MODES,
    cosine,
    outside_scores,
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


def test_outside_excludes_near_artists_and_prefers_bridges_between_seeds():
    excluded = {"S1", "S2", "N1", "N2", "X1"}
    scores = outside_scores(
        EDGES, ["S1", "S2"], {"S1": restart("S1"), "S2": restart("S2")}, excluded
    )
    assert set(scores) == {"B", "Y1"}
    assert scores["B"] > scores["Y1"]  # B is reached from both seeds; Y1 only from S1


def test_single_seed_uses_plain_closeness():
    scores = outside_scores(EDGES, ["S1"], {"S1": restart("S1")}, {"S1", "N1", "X1"})
    assert scores["B"] > 0 and scores["Y1"] > 0 and max(scores.values()) == pytest.approx(1.0)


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
    keep = rank_slots({"a": 1.0, "b": 0.5}, {}, 1.0, 0.0, 2, 4)
    assert [(a, k) for a, k, _ in keep][:2] == [("a", 0), ("a", 1)]
    damp = rank_slots({"a": 1.0, "b": 0.5}, {}, 0.3, 0.0, 2, 4)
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
    assert 1 < b.depth <= 2 and 0.5 <= b.gamma <= 0.7 and 0 < b.lam < c.lam
    assert c.exclude_near and c.per_artist == 1 and c.depth >= 2
    assert cosine(tag_vector(["x"]), tag_vector(["x"])) == pytest.approx(1.0)
