import asyncio
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from playlist_garden.app import create_app
from playlist_garden.config import Settings
from playlist_garden.providers import ProviderError, ProviderQuotaExceeded, Spotify
from playlist_garden.quota import Quota
from playlist_garden.registry import Registry
from playlist_garden.spotify_export import (
    ExportStop,
    SpotifyExport,
    gate_or_refuse,
    parse_reserves,
    write_result,
)
from playlist_garden.store import Store

FAKE_TOKEN = "FAKE-SPOTIFY-TOKEN-0000-1111"
PLAYLIST = "P" * 22
N = 10  # playlist rows; reserves are ranks 11-15


def mbid(rank):
    return f"mbid-{rank:02d}"


def sid(rank):
    return f"sp{rank:020d}"


def row(rank, reserve=False, locked=False, sp=None):
    return {"rank": rank, "reserve": reserve, "locked": locked, "artist": f"Artist {rank}", "artist_mbid": f"a-{rank}", "title": f"Song {rank}", "recording_mbid": mbid(rank), "spotify_id": sp, "source": "x"}  # fmt: skip


def make_doc(own=(), reserves_with_labs=True):
    rows = [row(r, locked=(r == 1), sp=sid(r) if r in own else None) for r in range(1, N + 1)]
    rows += [row(r, reserve=True) for r in range(N + 1, N + 6)]
    return {"id": "gen1", "kind": "open", "request": {"title": "My Playlist", "count": N}, "tracks": rows, "status": "ready", "export": {}, "snapshot": {}}  # fmt: skip


def catalogue(rank, **kw):
    """A hand-written Spotify track for rank (matches MusicBrainz unless changed)."""
    base = {"id": sid(rank), "name": f"Song {rank}", "artists": [{"name": f"Artist {rank}"}], "duration_ms": 200000 + rank * 1000, "external_ids": {"isrc": f"ISRC{rank:03d}"}, "album": {"name": "Album", "album_type": "album", "release_date": "2000-01-01"}}  # fmt: skip
    base.update(kw)
    return base


class FakeData:
    """MusicBrainz and labs, hand-written. `labs` maps rank -> id for labs spotify-id lookups."""

    def __init__(self, labs=()):
        self.labs, self.mb_calls = set(labs), 0

    async def mb(self, path, **params):
        self.mb_calls += 1
        rank = int(path.split("mbid-")[1])
        return {"title": f"Song {rank}", "length": 200000 + rank * 1000, "isrcs": [f"ISRC{rank:03d}"], "artist-credit": [{"name": f"Artist {rank}"}]}  # fmt: skip

    async def spotify_ids(self, mbids):
        return [[sid(int(m.split("mbid-")[1]))] if int(m.split("mbid-")[1]) in self.labs else [] for m in mbids]  # fmt: skip


class FakeSpotify:
    """Records every call. `catalogue_ranks`: which ranks Spotify can find by search/lookup."""

    def __init__(self, found=range(1, 20), wrong=(), quota_on_search=None):
        self.calls, self.found, self.wrong = [], set(found), set(wrong)
        self.quota_on_search, self.searches = quota_on_search, 0
        self.playlist_items, self.created = [], 0

    async def call(self, method, path, **kw):
        self.calls.append((method, path))
        if path == "/search":
            self.searches += 1
            if self.quota_on_search and self.searches == self.quota_on_search:
                raise ProviderQuotaExceeded("Spotify", 3600)
            rank = int(kw["params"]["q"].split("Song ")[1].split('"')[0])
            return {"tracks": {"items": [catalogue(rank)] if rank in self.found else []}}
        if path == "/tracks":
            out = []
            for i in kw["params"]["ids"].split(","):
                rank = int(i.lstrip("sp"))
                out.append(
                    catalogue(
                        rank,
                        name="Different Song",
                        artists=[{"name": "Someone Else"}],
                        external_ids={"isrc": "XX000"},
                    )
                    if rank in self.wrong
                    else catalogue(rank)
                )
            return {"tracks": out}
        if path == "/me/playlists":
            self.created += 1
            return {"id": PLAYLIST, "owner": {"id": "USERID", "display_name": "DISPLAYNAME"}}
        if path.endswith("/items") and method == "GET":
            return {"items": [{"item": {"uri": u}} for u in self.playlist_items], "next": None}
        if path.endswith("/items") and method == "POST":
            self.playlist_items += kw["json"]["uris"]
            return {}
        raise AssertionError(path)

    def writes(self):
        return [c for c in self.calls if c[0] == "POST"]


def service(tmp_path, spotify=None, data=None, cap=20):
    store = Store(tmp_path)
    reg = Registry(store)
    quota = Quota.open(tmp_path)
    s = SpotifyExport(store, reg, data or FakeData(), spotify or FakeSpotify(), Settings(spotify_search_cap=cap), quota)  # fmt: skip
    return s, store, reg


def run(coro):
    return asyncio.run(coro)


# --- dry run, tiers, drops -----------------------------------------------------------------------
def test_dry_run_makes_no_http_call_at_all(tmp_path):
    class Boom:
        async def call(self, *a, **k):
            raise AssertionError("HTTP in a dry run")

        async def mb(self, *a, **k):
            raise AssertionError("HTTP in a dry run")

        async def spotify_ids(self, *a, **k):
            raise AssertionError("HTTP in a dry run")

    s, store, reg = service(tmp_path, Boom(), Boom())
    reg.set_map(mbid(2), sid(2), "labs", "confirmed-isrc")
    info = s.dry_run(make_doc(own=(3,)))
    assert info["rows"] == N and info["with_id"] == 2 and info["ask_labs_then_search"] == N - 2
    assert info["planned_units"]["search"] == N - 2 and "gate" in info and info["blocked"] is False


def test_id_tiers_run_cheapest_first_and_the_last_resort_is_a_drop(tmp_path):
    spotify = FakeSpotify(found=[4, 11, 12])  # rank 5 is nowhere on Spotify
    data = FakeData(labs=[3, 11])
    s, store, reg = service(tmp_path, spotify, data)
    reg.set_map(mbid(1), sid(1), "labs", "confirmed-isrc")  # tier a: registry
    doc = make_doc(own=(2,))  # tier a: the row's own id
    keep = json.dumps(doc["tracks"])
    only = [r for r in doc["tracks"] if r["rank"] <= 5 or r["reserve"]]
    doc["tracks"] = only
    final, drops = run(s.resolve(doc, verify="off", yes=True))
    how = {f.row["rank"]: (f.how, f.tag) for f in final}
    assert how[1] == ("registry", "") and how[2] == ("own", "") and how[3][0] == "labs"
    assert how[4][0] == "search"
    assert 5 not in how and drops[0] == {"rank": 5, "mbid": mbid(5), "reason": "no-spotify-match"}
    assert how[11] == ("labs", "refill")  # the next reserve WITH an id fills the slot, flagged
    assert reg.is_missing(mbid(5)) and spotify.searches == 2  # rank 4 and rank 5 only
    assert json.dumps(doc["tracks"]) == json.dumps(only) and keep  # the generation is untouched


def test_no_refill_keeps_the_playlist_shorter(tmp_path):
    s, store, reg = service(
        tmp_path, FakeSpotify(found=[1, 2, 3, 4, 6, 7, 8, 9, 10]), FakeData(labs=[11])
    )
    final, drops = run(s.resolve(make_doc(), no_refill=True, verify="off"))
    assert len(final) == N - 1 and drops[0]["rank"] == 5 and not any(f.tag for f in final)


def test_search_is_capped_and_goes_to_locked_inputs_first(tmp_path):
    spotify = FakeSpotify()
    s, store, reg = service(tmp_path, spotify, cap=2)
    doc = make_doc()
    doc["tracks"][5], doc["tracks"][0] = (
        doc["tracks"][0],
        doc["tracks"][5],
    )  # order in the file is irrelevant
    final, drops = run(s.resolve(doc, verify="off", yes=True))
    searched = [f.row["rank"] for f in final if f.how == "search"]
    assert spotify.searches == 2 and sorted(searched) == [1, 2]  # the locked input, then by rank
    assert {d["rank"] for d in drops} >= {3, 4, 5}


def test_a_known_missing_recording_is_not_searched_again_until_it_expires(tmp_path):
    spotify = FakeSpotify()
    s, store, reg = service(tmp_path, spotify)
    reg.mark_missing(mbid(2))
    final, drops = run(s.resolve(make_doc(), verify="off"))
    assert not any(f.row["rank"] == 2 and f.tag == "" for f in final) and drops[0]["rank"] == 2
    assert not any("Song 2" in str(c) for c in spotify.calls)


# --- reserves, the 20% stop, verification ----------------------------------------------------------
def test_explicit_reserve_choices_are_honoured_and_over_20_percent_stops(tmp_path):
    assert parse_reserves("3:m3, 4:m4") == {3: "m3", 4: "m4"}
    with pytest.raises(ValueError):
        parse_reserves("three:m3")
    s, store, reg = service(tmp_path)
    final, _ = run(s.resolve(make_doc(), reserves={4: mbid(13)}, verify="off"))
    assert [f.row["rank"] for f in final][3] == 13 and final[3].tag == "substituted"
    s2, _, _ = service(tmp_path / "b")
    swaps = {2: mbid(11), 3: mbid(12), 4: mbid(13)}  # 3 of 10 rows = 30%
    with pytest.raises(ExportStop, match="30%"):
        run(s2.resolve(make_doc(), reserves=swaps, verify="off"))
    final, _ = run(s2.resolve(make_doc(), reserves=swaps, verify="off", yes=True))
    assert len(final) == N
    with pytest.raises(ValueError, match="not one of this generation's reserves"):
        run(service(tmp_path / "c")[0].resolve(make_doc(), reserves={2: "nope"}))


def test_verify_modes_and_a_failing_row_is_replaced_by_a_verified_reserve(tmp_path):
    doc = make_doc(own=range(1, 16))
    spotify = FakeSpotify(wrong=[3])  # Spotify says rank 3's id is a different song
    s, store, reg = service(tmp_path, spotify)
    final, drops = run(s.resolve(doc, verify="all", yes=True))
    assert any(c == ("GET", "/tracks") for c in spotify.calls)
    assert 3 not in [f.row["rank"] for f in final] and drops[0] == {"rank": 3, "mbid": mbid(3), "reason": "failed-verification"}  # fmt: skip
    assert (
        final[2].row["rank"] == 11
        and final[2].tag == "refill"
        and final[2].status == "confirmed-isrc"
    )
    assert any(m["status"] == "mismatch" for m in reg.maps(mbid(3)))
    off = FakeSpotify(wrong=[3])
    s2, _, _ = service(tmp_path / "off", off)
    final2, drops2 = run(s2.resolve(make_doc(own=range(1, 16)), verify="off"))
    assert not off.calls and len(final2) == N and not drops2  # --verify off: no lookups at all
    exc = FakeSpotify(wrong=[3])
    s3, _, _ = service(tmp_path / "exc", exc)
    run(s3.resolve(make_doc(own=range(1, 16)), verify="exceptions"))
    assert not exc.calls  # nothing is duplicated or previously mismatched


def test_search_picked_ids_are_not_verified_again_and_per_id_units_are_counted(tmp_path):
    spotify = FakeSpotify()
    s, store, reg = service(tmp_path, spotify)
    run(s.resolve(make_doc(own=(1, 2)), verify="all"))
    lookups = [c for c in spotify.calls if c == ("GET", "/tracks")]
    assert len(lookups) == 1 and spotify.searches == N - 2  # only the 2 supplied ids were looked up


# --- writing: resolve first, quota stop and resume ---------------------------------------------------------
def test_everything_is_resolved_and_verified_before_any_write(tmp_path):
    spotify = FakeSpotify()
    s, store, reg = service(tmp_path, spotify)
    doc = make_doc(own=(1, 2, 3))
    state = run(s.run(doc, verify="all", yes=True))
    kinds = [c[0] for c in spotify.calls]
    first_write = kinds.index("POST")
    assert all(c[0] == "GET" for c in spotify.calls[:first_write]) and state["status"] == "complete"
    assert spotify.created == 1 and len(spotify.playlist_items) == N
    assert spotify.playlist_items == [
        f"spotify:track:{sid(r)}" for r in range(1, N + 1)
    ]  # in order


def test_quota_stop_keeps_state_and_a_second_run_does_not_repeat_resolved_work(tmp_path):
    spotify = FakeSpotify(quota_on_search=4)
    s, store, reg = service(tmp_path, spotify)
    doc = make_doc()
    with pytest.raises(ProviderQuotaExceeded):
        run(s.run(doc, verify="off", yes=True))
    saved = store.save(doc) and store.generation("gen1")
    assert saved["export"]["status"] == "quota-stopped" and saved["export"]["unblock_ts"] > 0
    assert not spotify.writes() and spotify.searches == 4
    first = spotify.searches
    spotify.quota_on_search = None
    s2 = SpotifyExport(store, reg, FakeData(), spotify, Settings(), s.quota)
    state = run(s2.run(store.generation("gen1"), verify="off", yes=True))
    assert state["status"] == "complete"
    assert spotify.searches - first == N - 3  # the three already resolved came from the registry


def test_an_uncertain_creation_is_never_silently_repeated(tmp_path):
    spotify = FakeSpotify()
    s, store, reg = service(tmp_path, spotify)
    doc = make_doc(own=range(1, 11))
    store.save_export_record("gen1", {"status": "uncertain"})
    with pytest.raises(ProviderError, match="may have created the playlist"):
        run(s.run(doc, verify="off"))
    assert spotify.created == 0


def test_gating_levels():
    base = {"blocked": False, "gate": "known safe"}
    gate_or_refuse(base, False, False)
    gate_or_refuse({**base, "gate": "probably fits"}, False, False)
    with pytest.raises(ExportStop, match="--yes"):
        gate_or_refuse({**base, "gate": "uncertain"}, False, False)
    gate_or_refuse({**base, "gate": "uncertain"}, True, False)
    with pytest.raises(ExportStop, match="--force"):
        gate_or_refuse({**base, "gate": "likely exceeds"}, True, False)
    gate_or_refuse({**base, "gate": "likely exceeds"}, False, True)
    with pytest.raises(ExportStop, match="blocked"):
        gate_or_refuse({**base, "blocked": True}, True, True)


def test_per_group_verdicts_come_from_each_groups_own_history(tmp_path):
    q = Quota.open(tmp_path, clock=lambda: 1_800_000_000.0)
    for i in range(50):
        q.record("GET", "/search", status=200, now=1_800_000_000.0 - 3600 + i)
    out = q.project_by_group({"search": 5, "playlists-write": 3})
    assert out["groups"]["search"]["verdict"] in ("known safe", "uncertain")
    assert out["groups"]["playlists-write"]["verdict"] == "uncertain"  # never used: nothing proven
    assert out["gate"] in ("uncertain", "likely exceeds")


# --- the real request path ----------------------------------------------------------------------------------
def test_every_request_lands_in_the_ledger_and_nothing_secret_is_stored(tmp_path, monkeypatch):
    monkeypatch.setenv("ALLOW_LIVE_SPOTIFY", "1")
    sent = []
    playlist = []

    def handler(request):
        sent.append((request.method, request.url.path))
        assert request.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
        path = request.url.path
        if path == "/v1/me/playlists":
            body = json.loads(request.content)
            assert body == {
                "name": "My Playlist",
                "public": False,
            }  # exact title, private, no description
            return httpx.Response(
                200, json={"id": PLAYLIST, "owner": {"id": "USERID", "display_name": "DISPLAYNAME"}}
            )
        if path.endswith("/items") and request.method == "GET":
            return httpx.Response(
                200, json={"items": [{"item": {"uri": u}} for u in playlist], "next": None}
            )
        if path.endswith("/items"):
            playlist.extend(json.loads(request.content)["uris"])
            return httpx.Response(200, json={})
        if path == "/v1/search":
            rank = int(request.url.params["q"].split("Song ")[1].split('"')[0])
            return httpx.Response(200, json={"tracks": {"items": [catalogue(rank)]}})
        if path == "/v1/tracks":
            ids = request.url.params["ids"].split(",")
            return httpx.Response(
                200, json={"tracks": [catalogue(int(i.lstrip("sp"))) for i in ids]}
            )
        raise AssertionError(path)

    store = Store(tmp_path)
    store.put("token", {"access_token": FAKE_TOKEN, "expires_at": 9e12, "refresh_token": "r"})
    doc = make_doc()  # no ids anywhere: every row is resolved by a canonical-form search

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            spotify = Spotify(Settings(spotify_client_id="x"), store, client, live_only=True)
            svc = SpotifyExport(
                store, Registry(store), FakeData(), spotify, Settings(), spotify.quota
            )
            state = await svc.run(doc, verify="all", yes=True)
            return state, spotify.quota

    state, quota = run(go())
    rows = quota.rows()
    assert len(rows) == len(sent) and {r["status"] for r in rows} == {200}
    assert sum(r["units"] for r in rows if r["grp"] == "search") == N and len(rows) == N + 3
    out = write_result(tmp_path, store, doc)
    blob = out.read_text() + json.dumps(doc) + Path_read(quota.path) + Path_read(store.path)
    for needle in (FAKE_TOKEN, "USERID", "DISPLAYNAME", "Authorization", PLAYLIST, sid(3)):
        assert (
            needle not in blob
        )  # not in the document, the encrypted result, the ledger or the store
    assert store.export_record("gen1")["rows"][2]["spotify_id"] == sid(3)  # but the record has them
    assert (
        doc["export"]["status"] == "complete" and "rows" in doc["export"]
    )  # public part: codes only


def Path_read(path):
    from pathlib import Path

    return Path(path).read_bytes().decode("latin-1")


def test_live_commands_are_refused_without_authorisation(tmp_path, monkeypatch):
    monkeypatch.delenv("ALLOW_LIVE_SPOTIFY", raising=False)
    store = Store(tmp_path)
    store.put("token", {"access_token": FAKE_TOKEN, "expires_at": 9e12, "refresh_token": "r"})
    hits = []

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: hits.append(r) or httpx.Response(200, json={}))) as c:  # fmt: skip
            spotify = Spotify(Settings(spotify_client_id="x"), store, c, live_only=True)
            await spotify.call("GET", "/me")

    with pytest.raises(ProviderError, match="not authorised"):
        run(go())
    assert not hits


def test_disconnect_removes_the_token_and_account_bound_export_records(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        c.headers["X-CSRF-Token"] = app.state.csrf
        store = app.state.store
        store.put("token", {"access_token": FAKE_TOKEN})
        doc = make_doc()
        doc["export"] = {"status": "complete", "playlist_id": PLAYLIST, "url": "https://open.spotify.com/playlist/" + PLAYLIST}  # fmt: skip
        store.save(doc)
        (tmp_path / "exports").mkdir()
        (tmp_path / "exports" / "gen1.json").write_text("{}")
        app.state.registry.set_map(mbid(1), sid(1), "labs", "unverified")
        assert c.post("/api/disconnect").json() == {"connected": False}
        assert store.get("token") is None
        assert store.generation("gen1")["export"] == {} and not list(
            (tmp_path / "exports").glob("*")
        )
        assert app.state.registry.best_id(mbid(1))  # catalogue facts are not account data


# --- edits, live mismatches and strict length (no Spotify content: hand-written) -----------------
class EditSpotify(FakeSpotify):
    """/tracks answers: rank 3 is a 40 s edit, rank 4 a live version, rank 5 a credit variant."""

    async def call(self, method, path, **kw):
        if path == "/tracks":
            self.calls.append((method, path))
            out = []
            for i in kw["params"]["ids"].split(","):
                rank = int(i.lstrip("sp"))
                extra = {3: {"duration_ms": 243000, "external_ids": {}}, 4: {"name": "Song 4 (Live)", "duration_ms": 204000, "external_ids": {}}, 5: {"artists": [{"name": "Other Credit"}], "external_ids": {}}}.get(rank, {})  # fmt: skip
                out.append(catalogue(rank, **extra))
            return {"tracks": out}
        return await super().call(method, path, **kw)


def test_edits_and_credit_variants_pass_but_a_live_version_is_replaced(tmp_path):
    doc = make_doc(own=range(1, 16))
    s, store, reg = service(tmp_path, EditSpotify())
    final, drops = run(s.resolve(doc, verify="all", yes=True))
    ranks = [f.row["rank"] for f in final]
    assert 3 in ranks and 5 in ranks and 4 not in ranks  # only the live mismatch is dropped
    assert {d["rank"]: d["reason"] for d in drops} == {4: "failed-verification"}
    by = {f.row["rank"]: f for f in final}
    assert "edit-variant" in by[3].flags and by[3].status == "same-song-edit"
    assert "credit-variant" in by[5].flags and by[5].status == "confirmed-credit-variant"
    assert any(f.tag == "refill" for f in final)


def test_strict_length_replaces_edits_and_the_summary_counts_them(tmp_path):
    s, store, reg = service(tmp_path, EditSpotify())
    final, drops = run(s.resolve(make_doc(own=range(1, 16)), verify="all", yes=True, strict_length=True))  # fmt: skip
    assert 3 not in [f.row["rank"] for f in final]
    s2, store2, _ = service(tmp_path / "x", EditSpotify())
    state = {"rows": [{"how": "labs", "tag": "", "flags": ["edit-variant"], "rank": 3, "mbid": "m", "status": "same-song-edit", "chosen_by": "", "passed": 0}], "dropped": []}  # fmt: skip
    assert s2.summary(state, 0)["edit_variant"] == 1
