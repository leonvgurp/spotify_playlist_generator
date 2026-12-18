import asyncio

import pytest

from playlist_garden.generate import generate, rescore, target_counts
from playlist_garden.models import OpenRequest, SeedInput, SongInput

NBR = {"S": [(f"N{i}", 100 - i) for i in range(1, 7)]}
for i in range(1, 7):
    NBR[f"N{i}"] = [(f"H{i}a", 90), (f"H{i}b", 60), ("S", 50)]
for i in range(1, 7):
    for s in "ab":
        NBR[f"H{i}{s}"] = [(f"Z{i}{s}", 50)]
ARTISTS = {a for v in NBR.values() for a, _ in v} | set(NBR)


class FakeData:
    """Every MusicBrainz/labs call it serves is recorded. There is no Spotify here at all."""

    def __init__(self):
        self.calls = []

    async def acr_lookup(self, pairs):
        self.calls.append("acr")
        out = []
        for artist, title in pairs:
            if artist == "Seed Band":
                out.append(
                    {
                        "artist_mbids": ["S"],
                        "artist_credit_name": artist,
                        "recording_name": title or "x",
                        "recording_mbid": "rec-" + (title or "x"),
                    }
                )
            else:  # single titles of other artists
                out.append(
                    {
                        "artist_mbids": [artist.upper()],
                        "artist_credit_name": artist,
                        "recording_name": title,
                        "recording_mbid": f"rec-{artist}-{title}",
                    }
                )
        return out

    async def canonical_rows(self, mbids):
        self.calls.append("canon")
        return [
            {
                "recording_mbid": m,
                "canonical_recording_mbid": "canon-" + m,
                "artist_credit_mbids": ["N1"],
                "length": 200000,
            }
            for m in mbids
        ]

    async def artist_cards(self, mbids):
        self.calls.append("cards")
        return {
            m: {
                "name": m.lower() if m != "S" else "Seed Band",
                "tags": ["rock"] if m.startswith(("N", "S")) else ["jazz"],
            }
            for m in mbids
        }

    async def spotify_ids(self, mbids):
        self.calls.append("sp")
        return [[f"sp-{m}"] for m in mbids]

    async def mb(self, path, **params):
        self.calls.append("mb:" + path)
        if path == "release-group":
            a = params["artist"]
            titles = [f"{a} one", f"{a} two", f"{a} three", f"{a} four"]
            return {
                "release-groups": [
                    {
                        "title": t,
                        "secondary-types": [],
                        "rating": {"votes-count": 5 - i},
                        "first-release-date": f"199{i}",
                    }
                    for i, t in enumerate(titles)
                ],
                "release-group-count": 4,
            }
        return {}

    async def permitted(self, endpoint):
        return []

    async def labs_get(self, endpoint, **params):
        self.calls.append("labs:" + endpoint)
        if endpoint == "similar-recordings":
            return [
                {
                    "recording_mbid": "rx",
                    "recording_name": "Neighbour",
                    "artist_credit_name": "n1",
                    "score": 30,
                    "artist_credit_mbids": None,
                }
            ]
        return [
            {"artist_mbid": n, "name": n.lower(), "score": s}
            for n, s in NBR.get(params["artist_mbids"], [])
        ]


def request(**kw):
    seeds = [
        SeedInput(name="Seed Band", songs=[SongInput(title="Locked Song", spotify_id="x" * 22)])
    ]
    return OpenRequest(seeds=seeds, **kw)


def run(req, **kw):
    data = FakeData()
    doc = asyncio.run(generate(data, req, **kw))
    return data, doc


def test_generation_never_touches_spotify_and_labels_the_proxy():
    data, doc = run(request(mode="combined", count=10))
    assert not any("spotify" in c.lower() and c != "sp" for c in data.calls)
    selected = [r for r in doc["tracks"] if not r["reserve"]]
    assert len(selected) == 10 and doc["algorithm_version"] == "open-data-v1"
    assert all(r["proxy"] for r in selected if not r["locked"])
    assert doc["snapshot"]["data_version"]["algorithm"].startswith("session_based")


def test_total_counts_locked_inputs_and_add_does_not():
    _, total = run(request(mode="within", count=10, length_mode="total"))
    _, add = run(request(mode="within", count=10, length_mode="add"))
    sel = lambda d: [r for r in d["tracks"] if not r["reserve"]]  # noqa: E731
    assert len(sel(total)) == 10 and sum(r["locked"] for r in sel(total)) == 1
    assert len(sel(add)) == 11 and sum(r["locked"] for r in sel(add)) == 1
    assert total["tracks"][0]["locked"] and total["tracks"][0]["title"] == "Locked Song"


def test_reserves_are_about_thirty_percent_and_flagged():
    _, doc = run(request(mode="within", count=10, reserve_percent=30))
    reserves = [r for r in doc["tracks"] if r["reserve"]]
    assert len(reserves) == 3 and all(not r["locked"] for r in reserves)


def test_modes_pick_different_artists():
    _, a = run(request(mode="within", count=10))
    _, c = run(request(mode="outside", count=10))
    arts = lambda d: {r["artist_mbid"] for r in d["tracks"] if not r["locked"]}  # noqa: E731
    assert not ({"S"} | {f"N{i}" for i in range(1, 7)}) & arts(c)  # out of network
    assert arts(a) <= {"S"} | {f"N{i}" for i in range(1, 7)}
    per_artist = [r["artist_mbid"] for r in c["tracks"] if not r["locked"] and not r["reserve"]]
    assert len(per_artist) == len(set(per_artist))  # max one track per artist in mode c


def test_rescore_makes_no_network_calls_and_responds_to_settings():
    _, doc = run(request(mode="combined", count=12, gamma=1.0, lam=0.0))
    first = [(r["artist_mbid"], r["title"]) for r in doc["tracks"]]
    changed = request(mode="combined", count=12, gamma=0.1, lam=0.8, song_weight=0.2)
    again = asyncio.run(rescore(changed, doc["snapshot"]))  # data=None: any call would crash
    assert again["status"] == "ready" and again["shortage"] is None
    assert len([r for r in again["tracks"] if not r["reserve"]]) == 12
    assert [(r["artist_mbid"], r["title"]) for r in again["tracks"]] != first
    smaller = asyncio.run(rescore(request(mode="combined", count=5), doc["snapshot"]))
    assert sum(1 for r in smaller["tracks"] if not r["reserve"]) == 5


def test_refresh_with_a_deeper_mode_fetches_only_missing_hops():
    first_data, doc = run(request(mode="within", count=8))
    from playlist_garden.walk import WalkData

    walk = WalkData.model_validate(doc["snapshot"]["walk"])
    data = FakeData()
    asyncio.run(
        generate(
            data, request(mode="combined", count=8), have=walk, picks_cache=doc["snapshot"]["picks"]
        )
    )
    labs = [c for c in data.calls if c == "labs:similar-artists"]
    assert len(labs) == 6  # the six hop-1 artists, not the seed again
    assert "labs:similar-recordings" not in data.calls  # songs were already in the snapshot


def test_too_small_a_total_is_a_clear_error():
    with pytest.raises(ValueError, match="above 1"):
        target_counts(request(count=1, length_mode="total"), 1)


def test_own_songs_off_limited_and_all():
    def seed_rows(**kw):
        _, doc = run(request(mode="within", count=6, length_mode="add", **kw))
        rows = [r for r in doc["tracks"] if not r["reserve"] and not r["locked"]]
        return sum(r["artist_mbid"] == "S" for r in rows), len(rows)

    off, n_off = seed_rows(own_songs="off")
    limited, n_lim = seed_rows(own_songs="limited")
    every, n_all = seed_rows(own_songs="all")
    assert off == 0 and n_off == 6
    assert limited <= 2 < every <= 3  # cap ceil(6 / 3) = 2; per-artist limit stays 3
    assert n_lim == n_all == 6


def test_own_songs_is_a_rescore_setting():
    _, doc = run(request(mode="within", count=6, length_mode="add", own_songs="all"))
    again = asyncio.run(
        rescore(
            request(mode="within", count=6, length_mode="add", own_songs="off"), doc["snapshot"]
        )
    )
    assert not any(r["artist_mbid"] == "S" for r in again["tracks"] if not r["locked"])


def test_rescore_asking_for_more_than_the_snapshot_holds_reports_a_shortage():
    _, doc = run(request(mode="combined", count=12))
    big = asyncio.run(rescore(request(mode="combined", count=60), doc["snapshot"]))
    assert big["status"] == "shortage"
    got = len([r for r in big["tracks"] if not r["reserve"] and not r["locked"]])
    assert 0 < got < 59 and big["shortage"]["wanted"] == 59 and big["shortage"]["got"] == got
    assert "refresh recommendations" in big["shortage"]["message"].lower()


def test_rows_say_which_seeds_and_data_support_them_and_the_table_adds_up():
    _, doc = run(request(mode="combined", count=10))
    body = [r for r in doc["tracks"] if not r["locked"]]
    assert all(r["supported_by_seeds"] and r["supported_by_seed_count"] >= 1 for r in body)
    for r in body:
        assert abs(sum(r["seed_shares"].values()) - 1.0) < 0.01
        assert r["supported_by_sources"]
    locked = [r for r in doc["tracks"] if r["locked"]]
    assert locked[0]["supported_by_sources"] == ["input"]
    table = doc["snapshot"]["contributions"]
    assert table[0]["seed"] == "Seed Band" and table[0]["has_similarity"]
    assert table[0]["picks_supported"] == len([r for r in body if not r["reserve"]])
    assert table[0]["best_supporter_of"] == len(body)
    assert "similarity" in table[0]["data_used"]


def test_attribution_survives_an_offline_rescore():
    _, doc = run(request(mode="combined", count=6))
    again = asyncio.run(rescore(request(mode="combined", count=6), doc["snapshot"]))
    rows = [r for r in again["tracks"] if not r["locked"]]
    assert rows and all(r["supported_by_seeds"] == ["Seed Band"] for r in rows)


class RadioOnly(FakeData):
    """The seed has no similarity data; lb-radio knows its neighbours."""

    async def labs_get(self, endpoint, **params):
        if params.get("artist_mbids") == "S":
            return []
        return await super().labs_get(endpoint, **params)


class FakeLB:
    def __init__(self, fail=False):
        self.notes, self.events, self.calls, self.fail = [], {}, {}, fail

    def available(self, source):
        return True

    async def radio_artists(self, mbid, *a, **k):
        if self.fail:
            return None
        return {
            f"N{i}": [{"recording_mbid": f"r{i}", "total_listen_count": 5}] for i in range(1, 7)
        }

    async def tag_radio(self, *a, **k):
        return []

    async def recording_counts(self, mbids):
        return {}


def test_a_seed_without_similarity_is_served_by_lb_radio_in_every_mode_and_says_so():
    for mode in ("within", "combined", "outside"):
        doc = asyncio.run(
            generate(RadioOnly(), request(mode=mode, count=6, length_mode="add"), lb=FakeLB())
        )
        row = doc["snapshot"]["contributions"][0]
        assert not row["has_similarity"] and "lb-radio" in row["data_used"]
        picks = [r for r in doc["tracks"] if not r["locked"] and not r["reserve"]]
        if mode != "outside":  # the tiny fixture graph has no far artists for mode c
            assert picks and all(
                "lb-radio" in r["supported_by_sources"]
                or r["supported_by_sources"] == ["seed artist"]
                for r in picks
            )


def bare(**kw):
    return OpenRequest(seeds=[SeedInput(name="Seed Band")], **kw)


def test_a_seed_with_no_data_in_any_source_gets_a_notice_and_the_run_still_finishes():
    doc = asyncio.run(
        generate(
            RadioOnly(), bare(mode="combined", count=6, length_mode="add"), lb=FakeLB(fail=True)
        )
    )
    notices = doc["snapshot"]["notices"]
    assert any("No similarity data for Seed Band" in n for n in notices)
    assert doc["status"] in ("ready", "shortage")


def test_source_choices_and_support_bonus_rescore_offline():
    req = bare(mode="within", count=6, length_mode="add")
    doc = asyncio.run(generate(RadioOnly(), req, lb=FakeLB()))
    assert doc["snapshot"]["contributions"][0]["picks_supported"] > 0
    only = bare(mode="within", count=6, length_mode="add", sources=["similarity"], support_bonus=0)
    again = asyncio.run(rescore(only, doc["snapshot"]))
    used = {s for r in again["tracks"] if not r["locked"] for s in r["supported_by_sources"]}
    assert "lb-radio" not in used  # the radio list was not used


def test_support_lists_seeds_with_at_least_ten_percent_plus_the_best_one():
    from types import SimpleNamespace

    from playlist_garden.generate import attribution
    from playlist_garden.walk import SeedInfo, WalkData

    walk = WalkData(seeds={k: SeedInfo(key=k, name=k.upper(), mbid=k) for k in ("a", "b", "c")})
    funnel = SimpleNamespace(
        attribution=(
            {"X": {"a": 0.80, "b": 0.12, "c": 0.08}, "Y": {"a": 0.06, "b": 0.05, "c": 0.04}},
            {
                "X": {"a": ["similarity"], "b": ["lb-radio"], "c": ["tag-radio"]},
                "Y": {"a": ["similarity"]},
            },
        )
    )
    got = attribution(walk, funnel, "X")
    assert got["supported_by_seeds"] == ["A", "B"] and got["supported_by_seed_count"] == 2
    assert got["supported_by_sources"] == ["lb-radio", "similarity"]  # C is below 10%: not counted
    assert set(got["seed_shares"]) == {"A", "B", "C"}  # but its share is still shown
    assert attribution(walk, funnel, "Y")["supported_by_seeds"] == ["A"]  # best one always listed
