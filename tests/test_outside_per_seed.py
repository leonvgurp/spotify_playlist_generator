import dataclasses

from test_scoring import params, world

from playlist_garden.scoring import outside_per_seed, rank_slots

# Two unrelated seeds. Each has direct neighbours (excluded) that lead to its own far artists.
GRAPH = {
    "A": [("A1", 10)],
    "A1": [("Ajazz1", 9), ("Ajazz2", 8), ("HUB", 7)],
    "B": [("B1", 10)],
    "B1": [("Bmetal1", 9), ("Bmetal2", 8), ("HUB", 7)],
    "C": [("C1", 10)],
    "C1": [("HUB", 9), ("Cfolk", 8)],
}
TAGS = {
    "A": ["jazz"],
    "B": ["metal"],
    "C": ["folk"],
    "Ajazz1": ["jazz"],
    "Ajazz2": ["jazz"],
    "Bmetal1": ["metal"],
    "Bmetal2": ["metal"],
    "Cfolk": ["folk"],
    "HUB": ["pop"],
}


def setup(**kw):
    walk = world(GRAPH, seeds=("A", "B", "C"))
    walk.tags = {k: list(v) for k, v in TAGS.items()}
    return walk, dataclasses.replace(params(mode="outside"), **kw)


def test_each_seed_gets_its_own_candidates_and_a_minimum_quota():
    walk, p = setup()
    res = outside_per_seed(walk, p, add=12)
    # quota = ceil(12 / (2 * 3)) = 2 per seed, so every seed's best artists are protected
    assert {"Ajazz1", "Ajazz2", "Bmetal1", "Bmetal2"} <= res.protected
    assert "Cfolk" in res.protected
    assert not ({"A", "B", "C", "A1", "B1", "C1"} & set(res.rel))  # seeds + neighbours excluded


def test_degree_discount_demotes_a_hub_within_a_seeds_own_list():
    # From seed A, HUB scores slightly higher than Ajazz1, but 3 other lists also point at HUB.
    graph = {
        "A": [("A1", 10)],
        "A1": [("HUB", 10), ("Ajazz1", 9)],
        "X": [("HUB", 5)],
        "Y": [("HUB", 5)],
        "Z": [("HUB", 5)],
    }
    walk = world(graph, seeds=("A",))
    walk.tags = {"A": ["jazz"]}  # candidates untagged: only the discounted walk ranks them
    base = setup()[1]
    plain = outside_per_seed(walk, dataclasses.replace(base, beta=0.0, floor=0.0), 4)
    discounted = outside_per_seed(walk, dataclasses.replace(base, beta=1.0, floor=0.0), 4)
    assert plain.rel["HUB"] > plain.rel["Ajazz1"]
    assert discounted.rel["Ajazz1"] > discounted.rel["HUB"]


def test_coherence_gate_drops_off_profile_artists_but_never_untagged_ones():
    walk, p = setup(floor=0.15)
    res = outside_per_seed(walk, p, add=6)
    assert res.rel.get("HUB", 0) < res.rel["Ajazz1"]  # pop is far from every jazz/metal/folk seed
    del walk.tags["Ajazz2"]  # now untagged: kept with a neutral penalty, not removed
    assert "Ajazz2" in outside_per_seed(walk, p, add=6).rel


def test_far_apart_seeds_produce_a_notice_and_close_seeds_do_not():
    walk, p = setup()
    assert any("far apart" in n for n in outside_per_seed(walk, p, add=6).notes)
    close = world(GRAPH, seeds=("A", "B"))
    close.tags = {k: ["jazz"] for k in TAGS}
    assert outside_per_seed(close, p, add=6).notes == []


def test_protected_artists_survive_a_strong_diversity_penalty():
    walk, p = setup()
    res = outside_per_seed(walk, p, add=12)
    tag_vecs = {a: {t: 1.0 for t in tags} for a, tags in walk.tags.items()}
    slots = rank_slots(res.rel, tag_vecs, 0.0, 0.9, 1, 8, bonus={a: 1.0 for a in res.protected})
    assert res.protected <= {a for a, _, _ in slots}


def test_group_cap_limits_seed_artist_share():
    rel = {"seedA": 1.0, "seedB": 0.99, "n1": 0.5, "n2": 0.4, "n3": 0.3}
    capped = rank_slots(rel, {}, 1.0, 0.0, 3, 6, group_cap=({"seedA", "seedB"}, 2))
    assert sum(a in {"seedA", "seedB"} for a, _, _ in capped) == 2
    free = rank_slots(rel, {}, 1.0, 0.0, 3, 6)
    assert sum(a in {"seedA", "seedB"} for a, _, _ in free) == 6


def test_discount_is_a_request_setting_mapped_to_the_exponent():
    from test_scoring import params as make_params

    assert make_params(mode="outside").beta == 0.5  # default: sqrt
    assert make_params(mode="outside", discount="sqrt").beta == 0.5
    assert make_params(mode="outside", discount="inverse").beta == 1.0


def test_outside_shares_split_between_the_seeds_that_found_an_artist():
    walk, p = setup()
    res = outside_per_seed(walk, p, add=12)
    assert res.shares["Ajazz1"].keys() == {"A"}  # only seed A reaches the jazz artists
    for shares in res.shares.values():
        assert abs(sum(shares.values()) - 1.0) < 1e-9
    assert res.evidence["Ajazz1"]["A"] == ["similarity"]
