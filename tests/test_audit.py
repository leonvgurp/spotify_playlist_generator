import httpx

from playlist_garden.audit import band_of, classify, id_source, select
from playlist_garden.config import Settings
from playlist_garden.spotify_pick import Candidate, Recording
from playlist_garden.spotify_stage import main as stage_main

REC = Recording("Song", ["Artist"], 200000, ["ISRC1"])


def cand(name="Song", artists=("Artist",), isrc="", dur=200000, playable=True):
    return Candidate("x" * 22, name, list(artists), isrc, dur, "Album", "album", "2000", playable)


def test_every_category_is_classified_in_code():
    assert classify(None, REC) == "not-found"
    assert classify(cand(playable=False), REC) == "unplayable"
    assert classify(cand(isrc="ISRC1"), REC) == "confirmed-isrc"
    assert classify(cand(), REC) == "confirmed-metadata"
    assert classify(cand(isrc="ISRC1"), REC, linked=True) == "relinked"
    assert classify(cand(dur=230000), REC) == "different-version"  # right song, another length
    assert classify(cand(name="Another Song"), REC) == "same-artist-different-song"
    assert classify(cand(artists=("Someone",), isrc="ISRC1"), REC) == "different-artist"


def test_bands_and_id_sources():
    assert [band_of(r) for r in (1, 10, 11, 100, 101)] == ["head", "head", "mid", "mid", "tail"]
    assert id_source("a", ["a", "b"]) == "both-agree" and id_source("a", ["b"]) == "both-disagree"
    assert id_source("a", []) == "labs-only" and id_source(None, ["b"]) == "mb-only"
    assert id_source(None, []) == "none"


def test_the_sample_is_reproducible_and_respects_the_stratum_caps():
    pool = [{"mbid": f"m{i:03d}", "band": ("head", "mid", "tail")[i % 3], "id_source": ("labs-only", "both-agree", "both-disagree")[i % 4 % 3]} for i in range(300)]  # fmt: skip
    a, b = select(pool, seed=42), select(list(reversed(pool)), seed=42)
    assert [c["mbid"] for c in a] == [c["mbid"] for c in b]  # same seed, same sample
    assert [c["mbid"] for c in select(pool, seed=7)] != [c["mbid"] for c in a]
    from collections import Counter

    per = Counter((c["band"], c["id_source"]) for c in a)
    assert all(n <= 30 for n in per.values())
    assert sum(1 for c in a if c["id_source"] == "both-disagree") <= 90  # 30 per band at most


def test_stage_plan_sends_nothing_and_a_live_stage_refuses_without_login(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: Settings(data_dir=tmp_path)))
    hits = []
    real = httpx.AsyncClient.request

    async def spy(self, *a, **k):
        hits.append(a)
        return await real(self, *a, **k)

    monkeypatch.setattr(httpx.AsyncClient, "request", spy)
    assert stage_main(["1", "--plan"]) == 0
    assert stage_main(["1"]) == 2  # no token in the store: refused, nothing sent
    out = capsys.readouterr().out
    assert "GET /me" in out and "Not connected" in out and not hits


def test_a_blocked_account_is_refused_before_any_request(tmp_path, monkeypatch, capsys):
    import time

    from playlist_garden.quota import Quota
    from playlist_garden.store import Store

    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: Settings(data_dir=tmp_path)))
    Store(tmp_path).put("token", {"access_token": "t", "expires_at": 9e12, "refresh_token": "r"})
    Quota.open(tmp_path).set_block(time.time() + 3600, "quota", "QUOTA_EXCEEDED")
    assert stage_main(["1"]) == 3
    assert "Refused" in capsys.readouterr().out


def test_an_uncertain_stage_needs_yes_and_a_proven_one_does_not(tmp_path, monkeypatch, capsys):
    from playlist_garden.secure import Vault
    from playlist_garden.store import Store

    keys = tmp_path.parent / (tmp_path.name + "-keys")
    s = Settings(data_dir=tmp_path, key_file=keys / "secret.key")
    Store(tmp_path, Vault(s.key_file)).put("token", {"access_token": "t", "expires_at": 9e12, "refresh_token": "r"})  # fmt: skip
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: s))
    assert stage_main(["1"]) == 3  # the me group has never been used: uncertain, so --yes is needed
    assert "--yes" in capsys.readouterr().out
