import pytest

from playlist_garden.models import OpenRequest, SeedInput
from playlist_garden.scoring import (
    MODES,
    params_for,
    path_similarity,
    relevance,
    seed_vector,
    shortlist,
)
from playlist_garden.walk import SeedInfo, SongNeighbour, SongSeed, WalkData


def song(key, seed, pairs):
    """A seed song whose similar-recordings neighbours are [(artist mbid, score)]."""
    return SongSeed(
        key=key,
        seed_key=seed,
        title=key,
        mbid="c-" + key,
        neighbours=[
            SongNeighbour(mbid=f"{key}-{a}", title="t", artist=a, artist_mbids=[a], score=s)
            for a, s in pairs
        ],
    )


def world(neighbours, songs=(), seeds=("S",)):
    walk = WalkData(neighbours=neighbours)
    for s in seeds:
        walk.seeds[s] = SeedInfo(key=s, name=s, mbid=s)
    for sg in songs:
        walk.songs[sg.key] = sg
    return walk


def params(**kw):
    req = OpenRequest(seeds=[SeedInput(name="S")], **kw)
    return params_for(req)


GRAPH = {"S": [("X", 100), ("Y", 50)]}


def test_one_song_and_ten_songs_weigh_the_same():
    one = world(GRAPH, [song("s1", "S", [("Y", 10)])])
    ten = world(GRAPH, [song(f"s{i}", "S", [("Y", 10)]) for i in range(10)])
    p = params()
    assert seed_vector(one, one.seeds["S"], p) == pytest.approx(seed_vector(ten, ten.seeds["S"], p))


def test_songs_without_data_are_dropped_and_no_songs_means_the_artist_alone():
    plain = world(GRAPH)
    with_empty = world(GRAPH, [SongSeed(key="s0", seed_key="S", title="s0", mbid=None)])
    p = params()
    assert seed_vector(plain, plain.seeds["S"], p) == seed_vector(
        with_empty, with_empty.seeds["S"], p
    )
    mixed = world(
        GRAPH,
        [song("s1", "S", [("Y", 10)]), SongSeed(key="s2", seed_key="S", title="s2", mbid=None)],
    )
    only = world(GRAPH, [song("s1", "S", [("Y", 10)])])
    assert seed_vector(mixed, mixed.seeds["S"], p) == seed_vector(only, only.seeds["S"], p)


def test_song_weight_moves_the_mix_at_score_level():
    walk = world(GRAPH, [song("s1", "S", [("Y", 10), ("X", 1)])])
    only_artist = relevance(walk, params(mode="within", song_weight=0.0))
    assert only_artist["X"] > only_artist["Y"]  # the artist says X is closer
    only_songs = relevance(walk, params(mode="within", song_weight=1.0))
    assert only_songs["Y"] > only_songs["X"]  # the song says Y is closer
    half = relevance(walk, params(mode="within", song_weight=0.5))
    assert half["X"] > 0 and half["Y"] > 0
    assert params().song_weight == 0.5  # default


def test_fusion_is_scale_free_across_seeds():
    walk = world(
        {"A": [("P", 1_000_000), ("Q", 500_000)], "B": [("R", 10), ("Q", 9)]}, seeds=("A", "B")
    )
    rel = relevance(walk, params(mode="within"))
    assert rel["P"] == pytest.approx(rel["R"])  # a huge raw scale buys no extra influence
    assert rel["Q"] > rel["P"]  # supported by both seeds


def test_two_hop_similarity_is_the_product_of_one_hop_similarities():
    sims = path_similarity({"S": [("A", 10)], "A": [("B", 5), ("C", 10)]}, "S", 2)
    assert sims == {"A": 1.0, "C": 1.0, "B": 0.5}


FULL = {
    "S": [("N1", 100), ("N2", 80)],
    "N1": [("H2a", 90), ("S", 50)],
    "N2": [("H2b", 70)],
    "H2a": [("H3", 60)],
}


def test_modes_differ_in_depth_and_exclusion():
    walk = world(FULL)
    a = relevance(walk, params(mode="within"))
    b = relevance(walk, params(mode="combined"))
    c = relevance(walk, params(mode="outside"))
    assert set(a) == {"S", "N1", "N2"}  # seeds + one hop
    assert {"H2a", "H2b"} <= set(b) and "H3" not in b  # one to two hops
    assert not ({"S", "N1", "N2"} & set(c)) and {"H2a", "H2b", "H3"} <= set(c)  # out of network
    assert MODES["outside"].per_artist == 1


def test_overrides_and_shortlist():
    p = params(mode="combined", gamma=0.9, lam=0.1)
    assert (p.gamma, p.lam) == (0.9, 0.1)
    preset = params(mode="combined")
    assert (preset.gamma, preset.lam) == (MODES["combined"].gamma, MODES["combined"].lam)
    assert shortlist({"a": 0.2, "b": 0.9, "c": 0.5}, 2) == ["b", "c"]
