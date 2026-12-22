"""The recheck stage and review show, with hand-written marker data only."""

import asyncio
import json

from playlist_garden import review
from playlist_garden.audit_recheck import MAX_IDS, items, recheck
from playlist_garden.config import Settings
from playlist_garden.registry import Registry
from playlist_garden.review import ReviewFiles
from playlist_garden.secure import Vault
from playlist_garden.store import Store

MARK = "ZZMARKER"


def sid(n):
    return f"sp{n:020d}"


class FakeData:
    """MusicBrainz, hand-written: recording n is credited to artist-n, whose alias is 'Alias n'."""

    async def mb(self, path, **params):
        n = int(path.split("-")[-1])
        if path.startswith("recording/"):
            return {"title": f"Song {n}", "length": 200000, "isrcs": [], "artist-credit": [{"name": f"Artist {n}", "artist": {"id": f"artist-{n}", "name": f"Artist {n}"}}]}  # fmt: skip
        return {"name": f"Artist {n}", "aliases": [{"name": f"Alias {n}"}], "relations": []}


class FakeSpotify:
    def __init__(self):
        self.calls = []

    async def call(self, method, path, **kw):
        self.calls.append((method, path, kw["params"]["ids"].count(",") + 1))
        tracks = []
        for i in kw["params"]["ids"].split(","):
            n = int(i[2:])
            if n == 3:  # a credit variant: the alias, which MusicBrainz knows
                tracks.append({"id": i, "name": f"Song {n}", "artists": [{"name": f"Alias {n}"}], "duration_ms": 201000, "album": {}})  # fmt: skip
            elif n == 4:  # an edit: same song, 70 s longer
                tracks.append({"id": i, "name": f"Song {n}", "artists": [{"name": f"Artist {n}"}], "duration_ms": 270000, "album": {}})  # fmt: skip
            else:  # a different artist and song
                tracks.append({"id": i, "name": f"{MARK} other", "artists": [{"name": f"{MARK} someone"}], "duration_ms": 100, "album": {}})  # fmt: skip
        return {"tracks": tracks}


def setup(tmp_path, n=4):
    keys = tmp_path.parent / (tmp_path.name + "-keys")
    s = Settings(data_dir=tmp_path, key_file=keys / "secret.key")
    store = Store(tmp_path, Vault(s.key_file))
    reg = Registry(store)
    sample = []
    for k in range(1, n + 1):
        m = f"mbid-{k}"
        reg.upsert_recording(m, title=f"Song {k}", credit_name=f"Artist {k}", length_ms=200000, isrcs=[])  # fmt: skip
        reg.set_map(m, sid(k), "labs", "unverified")
        reg.set_map(m, sid(k), "labs", "mismatch", audit=True)  # round 1 outcome: not confirmed
        sample.append({"mbid": m, "frame": "playlist-like", "side": "labs", "stratum": "playlist-like/labs-only", "round": 1})  # fmt: skip
    # a confirmed one and a round-2 one must not be re-fetched
    reg.upsert_recording("mbid-90", title="Song 90")
    reg.set_map("mbid-90", sid(90), "labs", "unverified")
    reg.set_map("mbid-90", sid(90), "labs", "confirmed-isrc", audit=True)
    sample.append({"mbid": "mbid-90", "frame": "stress", "side": "labs", "stratum": "stress/labs-only", "round": 1})  # fmt: skip
    sample.append({"mbid": "mbid-1", "frame": "stress", "side": "labs", "stratum": "stress/labs-only", "round": 2})  # fmt: skip
    (tmp_path / "audit").mkdir()
    (tmp_path / "audit" / "sample.json").write_text(json.dumps({"items": sample}))
    return s, store, reg


def test_only_the_round_one_cases_that_were_not_confirmed_are_fetched(tmp_path):
    s, store, reg = setup(tmp_path)
    todo = items(tmp_path, reg)
    assert [i["mbid"] for i in todo] == [f"mbid-{k}" for k in range(1, 5)]
    assert MAX_IDS == 50


def test_recheck_sends_one_request_prints_codes_only_and_labels_go_to_an_encrypted_file(tmp_path, capsys):  # fmt: skip
    s, store, reg = setup(tmp_path)
    spotify = FakeSpotify()
    sent = asyncio.run(recheck(items(tmp_path, reg), spotify, reg, FakeData(), store, s))
    out = capsys.readouterr().out
    assert sent == 1 and spotify.calls == [("GET", "/tracks", 4)]
    assert "confirmed-metadata" in out  # the alias is now known to be the same artist
    assert "same-song-edit" in out and "different-artist" in out
    assert "mbid-3 different-artist -> confirmed-metadata" in out  # old -> new, per case
    assert "mbid-4 different-version -> same-song-edit" in out
    for leak in (MARK, "Alias 3", "Artist 3", "Song 3"):
        assert leak not in out  # no label, title or artist name on stdout
    assert "ENCRYPTED" in out
    file = (tmp_path / "review" / "audit-recheck.enc").read_text()
    assert file.startswith("enc1:") and MARK not in file
    assert MARK in ReviewFiles(tmp_path, store.vault).show("audit-recheck")


def test_nothing_to_recheck_sends_nothing(tmp_path, capsys):
    s, store, reg = setup(tmp_path, n=0)
    spotify = FakeSpotify()
    assert asyncio.run(recheck(items(tmp_path, reg), spotify, reg, FakeData(), store, s)) == 0
    assert spotify.calls == []


def test_review_show_prints_a_banner_pages_the_text_and_refuses_off_a_terminal(tmp_path, monkeypatch, capsys):  # fmt: skip
    keys = tmp_path.parent / (tmp_path.name + "-keys")
    s = Settings(data_dir=tmp_path, key_file=keys / "secret.key")
    ReviewFiles(tmp_path, Vault(s.key_file)).write("audit-round-1", f"{MARK} labels")
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: s))
    assert review.main(["show", "audit"]) == 2  # not a terminal
    assert MARK not in capsys.readouterr().out
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    shown = []
    monkeypatch.setattr(review, "page", lambda text: shown.append(text) or True)
    assert review.main(["show", "audit"]) == 0
    out = capsys.readouterr().out
    assert "standalone terminal" in out.lower() and MARK not in out  # labels only in the pager
    assert shown == [f"{MARK} labels"]
    monkeypatch.setattr(review, "page", lambda text: False)  # no pager: refuse, never print
    assert review.main(["show", "audit"]) == 2
    assert MARK not in capsys.readouterr().out


def test_the_recheck_plan_counts_units_and_sends_nothing(tmp_path, monkeypatch, capsys):
    import httpx

    from playlist_garden.spotify_stage import main as stage_main

    s, store, reg = setup(tmp_path)
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: s))
    hits = []
    monkeypatch.setattr(httpx.AsyncClient, "request", lambda self, *a, **k: hits.append(a))
    assert stage_main(["audit-recheck", "--plan"]) == 0
    out = capsys.readouterr().out
    assert "4 round-1 ids" in out and "'tracks': 4" in out and not hits
    assert stage_main(["audit-recheck"]) == 2  # no login: refused before any request
    assert not hits
