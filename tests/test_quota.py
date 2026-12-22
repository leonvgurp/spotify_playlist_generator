import ast
import asyncio
import hashlib
import re
import subprocess
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from playlist_garden.app import create_app
from playlist_garden.config import Settings
from playlist_garden.providers import ProviderQuotaExceeded, ProviderRateLimited, Spotify
from playlist_garden.quota import Blocked, Quota, incident
from playlist_garden.quota.demo import populate
from playlist_garden.quota.units import count_items, group_of, template, units_for
from playlist_garden.store import Store

H = 3600.0
NOW = 1_800_000_000.0
ROOT = Path(__file__).resolve().parent.parent
FAKE_TOKEN = "FAKE-SPOTIFY-TOKEN-AAAA-BBBB-CCCC"


def quota(tmp_path):
    return Quota.open(tmp_path / "q", clock=lambda: NOW)


def ok(q, at, path="/search", **kw):
    return q.record("GET", path, status=200, now=at, **kw)


# --- units, templates, groups --------------------------------------------------------------
def test_templates_strip_ids_and_queries_and_groups_follow_the_path():
    assert (
        template("https://api.spotify.com/v1/playlists/" + "a" * 22 + "/tracks?x=1")
        == "/playlists/{id}/tracks"
    )
    assert template("https://api.spotify.com/v1/tracks") == "/tracks"
    assert template("https://accounts.spotify.com/api/token") == "/api/token"
    assert group_of("GET", "/search") == "search"
    assert group_of("POST", "/playlists/{id}/tracks") == "playlists-write"
    assert group_of("GET", "/playlists/{id}") == "playlists-read"
    assert group_of("POST", "/api/token", auth=True) == "auth"
    assert group_of("GET", "/me/playlists") == "playlists-read"


def test_catalogue_id_lists_count_one_unit_per_id_and_other_rules_are_labelled_assumed():
    s = {
        "tracks_per_id": True,
        "playlist_items": "per_request",
        "search_units": 1,
        "default_units": 1,
    }
    assert count_items({"ids": "a,b,c"}) == 3
    assert units_for("GET", "/tracks", "tracks", 3, s) == (3, "per id (documented)", False)
    u, rule, assumed = units_for("POST", "/playlists/{id}/tracks", "playlists-write", 80, s)
    assert (u, assumed) == (1, True) and "ASSUMED" in rule
    s["playlist_items"] = "per_item"
    assert units_for("POST", "/playlists/{id}/tracks", "playlists-write", 80, s)[0] == 80
    assert units_for("GET", "/search", "search", 1, s)[2] is True
    assert units_for("POST", "/api/token", "auth", 1, s)[0] == 0


# --- the window ----------------------------------------------------------------------------
def test_rolling_window_sums_and_expiry_at_the_boundary(tmp_path):
    q = quota(tmp_path)
    ok(q, NOW - 24 * H)  # exactly W old: out of (t - W, t]
    ok(q, NOW - 24 * H + 1)  # one second inside
    ok(q, NOW - 10)
    assert q.state()["units_in_window"] == 2
    assert q.state(now=NOW + 1)["units_in_window"] == 1  # the (t - W, t] boundary is open
    assert q.state(now=NOW + 24 * H - 20)["units_in_window"] == 1  # only the newest row is left
    assert q.state(now=NOW + 25 * H)["units_in_window"] == 0


def test_per_item_units_land_in_the_ledger_and_manual_entries_count(tmp_path):
    q = quota(tmp_path)
    q.record(
        "GET",
        "/v1/tracks",
        status=200,
        now=NOW - 5,
        params={"ids": ",".join("x" * 22 for _ in range(7))},
    )
    q.add_manual(NOW - 100, "search", 12, "other app")
    s = q.state()
    assert s["units_in_window"] == 19
    by = {g["group"]: g["units"] for g in s["groups"]}
    assert by["tracks"] == 7 and by["search"] == 12
    with pytest.raises(ValueError):
        q.add_manual(NOW, "nonsense", 1)


# --- estimator -------------------------------------------------------------------------------
def test_high_water_only_grows_from_accepted_requests(tmp_path):
    q = quota(tmp_path)
    for i in range(5):
        ok(q, NOW - 1000 + i)
    q.record("GET", "/search", status=0, now=NOW - 900)  # a timeout: counted but not proof
    q.record("GET", "/search", status=429, reason="", retry_after=1, now=NOW - 800)  # never counted
    hw = q.state()["high_water"]["value"]
    assert hw == 5  # the timeout counts toward usage (6) but not toward the proof
    assert q.state()["units_in_window"] == 6
    ok(q, NOW - 10)
    assert q.state()["high_water"]["value"] == 7


def test_a_timeout_is_counted_and_flagged_uncertain_and_a_429_is_never_counted(tmp_path):
    q = quota(tmp_path)
    t = q.record("GET", "/search", status=0, now=NOW - 5)
    r = q.record("GET", "/search", status=429, reason="", retry_after=2, now=NOW - 4)
    assert (t["counted"], t["uncertain"]) == (1, 1) and r["counted"] == 0


def test_quota_429_stores_a_trip_with_the_right_interval_and_blocks(tmp_path):
    q = quota(tmp_path)
    for i in range(40):
        ok(q, NOW - 3000 + i)
    q.record(
        "GET",
        "/v1/tracks",
        status=429,
        reason="QUOTA_EXCEEDED",
        retry_after=7200,
        now=NOW - 10,
        params={"ids": "a,b,c"},
    )
    (trip,) = q.trips()
    assert (trip["lower"], trip["upper"]) == (40, 43)  # U(t*) and U(t*) + the request's 3 units
    assert trip["unblock_ts"] == NOW - 10 + 7200 and trip["confidence"] == "measured"
    assert q.block()["kind"] == "quota"
    with pytest.raises(Blocked):
        q.guard("GET", "/search")
    s = q.state()
    assert (
        s["ceiling"]["lower"] == 40
        and s["working_limit"] == pytest.approx(40 * 0.8)
        or s["working_limit"] >= 40 * 0.8
    )
    assert q.state(now=NOW + 7200)["block"] is None


def test_projection_verdicts_and_the_earliest_fit(tmp_path):
    q = quota(tmp_path)
    for i in range(100):
        ok(q, NOW - 30 * H + i)  # a proven peak of 100 units, long aged out
    assert q.project({"search": 10}, NOW)["verdict"] == "known safe"  # 0 + 10 + reserve 10 <= 100
    big = q.project({"search": 95}, NOW)  # 105 > everything proven, and no ceiling is known
    assert big["verdict"] == "uncertain" and big["earliest_fit"] is None
    q2 = Quota.open(tmp_path / "q2", clock=lambda: NOW)
    for i in range(100):
        ok(q2, NOW - 20 * H + i)  # the same peak, but still inside the window
    out = q2.project({"search": 1}, NOW)
    assert out["verdict"] == "uncertain" and out["projected"] == 100 + 1 + 10
    assert out["earliest_fit"] is not None and out["earliest_fit"] > NOW  # after old units age out
    q2.record("GET", "/search", status=429, reason="QUOTA_EXCEEDED", retry_after=60, now=NOW + 5)
    assert q2.project({"search": 1000}, NOW + 10)["verdict"] == "blocked"
    after = NOW + 5 + 3600  # unblocked again: now the ceiling (about 100) decides
    assert q2.project({"search": 1000}, after)["verdict"] == "likely exceeds"
    assert q2.project({"search": 1}, after)["verdict"] == "likely exceeds"  # 100 + 1 + reserve
    assert q2.project({"search": 1}, NOW + 5 * H)["verdict"] == "known safe"  # units aged out


def test_export_reserve_is_credited_only_to_playlist_writes(tmp_path):
    q = quota(tmp_path)
    ok(q, NOW - 5)
    base = q.project({"search": 5}, NOW)
    exp = q.project({"search": 5, "playlists-write": 10}, NOW)
    assert base["reserve_held"] == 10 and exp["reserve_held"] == 0


def test_forecast_decays_as_units_age_out(tmp_path):
    q = quota(tmp_path)
    for i in range(10):
        ok(q, NOW - 23 * H + i * 60)
    f = q.forecast()
    assert f[0][1] == 10 and f[-1][1] == 0
    assert [v for _, v in f] == sorted((v for _, v in f), reverse=True)


def test_window_hypothesis_needs_two_trips(tmp_path):
    q = quota(tmp_path)
    q.record(
        "GET", "/search", status=429, reason="QUOTA_EXCEEDED", retry_after=3600, now=NOW - 7200
    )
    assert "not enough data" in q.state()["hypothesis"]["verdict"]


# --- import of the incident ------------------------------------------------------------------
def test_import_log_is_idempotent_and_flagged_approximate(tmp_path):
    q = quota(tmp_path)
    bench = ROOT / "data" / "benchmark"
    if not list(bench.glob("*.jsonl")):
        pytest.skip("benchmark logs are not in this checkout (they are git-ignored)")
    first = incident.import_log(q, str(bench), store_path="/nonexistent", block_until=1797582000.0)
    again = incident.import_log(q, str(bench), store_path="/nonexistent", block_until=1797582000.0)
    assert first["rows_added"] > 0 and again["rows_added"] == 0
    assert all(r["approx"] for r in q.rows() if r["source"] == "log-import")
    (trip,) = q.trips()
    assert trip["confidence"] == "approximate" and trip["upper"] > trip["lower"] > 0


# --- the single choke point --------------------------------------------------------------------
def spotify_with(tmp_path, handler, monkeypatch=None):
    store = Store(tmp_path)
    store.put("token", {"access_token": FAKE_TOKEN, "expires_at": 9e12, "refresh_token": "r"})

    async def build():
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        return Spotify(Settings(spotify_client_id="x"), store, client), client

    return store, build


def test_every_spotify_request_lands_in_the_ledger_and_nothing_secret_does(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path.endswith("/boom"):
            raise httpx.ConnectTimeout("t")
        return httpx.Response(200, json={"items": []})

    store, build = spotify_with(tmp_path, handler)

    async def go():
        s, client = await build()
        async with client:
            await s.call("GET", "/search", params={"q": "secret artist name"})
            await s.call("GET", "/tracks", params={"ids": "a,b,c,d"})
            await s.call("POST", "/playlists/" + "p" * 22 + "/tracks", json={"uris": ["u1", "u2"]})
            await s.call("GET", "/me/playlists")
        return s

    s = asyncio.run(go())
    rows = s.quota.rows()
    assert len(rows) == len(seen) == 4
    assert [r["grp"] for r in rows] == ["search", "tracks", "playlists-write", "playlists-read"]
    assert rows[1]["units"] == 4 and rows[2]["items"] == 2 and rows[2]["assumed"] == 1
    blob = Path(s.quota.path).read_bytes() + s.quota.csv().encode() + str(s.quota.state()).encode()
    for needle in (FAKE_TOKEN.encode(), b"secret artist name", b"p" * 22):
        assert needle not in blob


def test_a_timeout_is_recorded_as_one_uncertain_row_per_attempt(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)

    def handler(request):
        raise httpx.ConnectTimeout("t")

    store, build = spotify_with(tmp_path, handler)

    async def go():
        s, client = await build()
        async with client:
            with pytest.raises(Exception, match="could not be reached"):
                await s.call("GET", "/search")
        return s

    rows = asyncio.run(go()).quota.rows()
    assert len(rows) == 3 and all(r["uncertain"] and r["counted"] for r in rows)  # 1 + 2 retries


def test_quota_429_is_not_retried_is_recorded_and_the_next_call_never_leaves(tmp_path):
    hits = []

    def handler(request):
        hits.append(1)
        return httpx.Response(
            429, headers={"Retry-After": "83000"}, json={"error": {"reason": "QUOTA_EXCEEDED"}}
        )

    store, build = spotify_with(tmp_path, handler)

    async def go():
        s, client = await build()
        async with client:
            for _ in range(3):
                with pytest.raises(ProviderQuotaExceeded):
                    await s.call("GET", "/search")
        return s

    s = asyncio.run(go())
    assert len(hits) == 1 and len(s.quota.rows()) == 1 and len(s.quota.trips()) == 1
    assert s.quota.block()["kind"] == "quota" and store.get("spotify_block") is None


def test_plain_429_keeps_its_retries_and_records_the_request_rate_before_it(tmp_path, monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    count = []

    def handler(request):
        count.append(1)
        if len(count) <= 3:
            return httpx.Response(200, json={})
        return httpx.Response(429, headers={"Retry-After": "7"})

    store, build = spotify_with(tmp_path, handler)

    async def go():
        s, client = await build()
        async with client:
            for _ in range(3):
                await s.call("GET", "/search")
            with pytest.raises(ProviderRateLimited):
                await s.call("GET", "/search")
        return s

    s = asyncio.run(go())
    rows = s.quota.rows()
    limited = [r for r in rows if r["status"] == 429]
    assert len(limited) == 5 and len(count) == 8  # 1 + 4 retries, as before
    assert limited[0]["rate10"] >= 3 and limited[0]["rate60"] >= 3
    assert not s.quota.trips() and s.quota.block()["kind"] == "rate"


def test_an_old_spotify_block_in_the_store_is_adopted_once(tmp_path):
    store = Store(tmp_path)
    import time

    store.put("spotify_block", {"until": time.time() + 3600, "kind": "quota", "reason": "x"})
    s = Spotify(Settings(spotify_client_id="x"), store, httpx.AsyncClient())
    assert s.quota.block()["kind"] == "quota"
    s.quota.db.execute("DELETE FROM kv WHERE name='block'")
    s.quota.db.commit()
    assert Quota.open(tmp_path).import_legacy_block(store.get("spotify_block")) is False  # once


def test_no_spotify_url_exists_outside_the_wrapper_and_the_package_is_standalone():
    hits = []
    for folder in ("src", "scripts"):
        for path in (ROOT / folder).rglob("*.py"):
            text = path.read_text()
            if re.search(r"api\.spotify\.com|accounts\.spotify\.com/api", text):
                hits.append(path.name)
    assert set(hits) <= {"providers.py"}, hits
    for path in (ROOT / "src" / "playlist_garden" / "quota").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [("." * node.level) + (node.module or "")]
            elif isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            for name in names:
                assert not name.startswith("playlist_garden"), (path.name, name)
                assert not name.startswith(".."), (path.name, name)  # nothing above the package


# --- the page and its API -----------------------------------------------------------------------
@pytest.fixture
def client(tmp_path):
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        c.headers["X-CSRF-Token"] = app.state.csrf
        yield c


def test_page_and_state_need_no_secrets_and_posts_need_csrf(client):
    page = client.get("/quota")
    assert (
        page.status_code == 200 and "/static/quota.js" in page.text and "Spotify quota" in page.text
    )
    state = client.get("/api/quota/state").json()
    assert state["block"] is None and "history" in state and "hypothesis" in state
    blob = page.text + str(state) + client.get("/api/quota/ledger.csv").text
    assert "token" not in blob.lower().replace("token endpoint", "")
    anon = TestClient(client.app, base_url="http://127.0.0.1:8000")
    for path, body in (
        ("/api/quota/settings", {"margin": 0.3}),
        ("/api/quota/manual", {"group": "search", "units": 3}),
    ):
        assert anon.post(path, json=body).status_code == 403
    assert client.post("/api/quota/settings", json={"margin": 0.3}).status_code == 200
    assert client.post("/api/quota/settings", json={"margin": 5}).status_code == 422
    r = client.post("/api/quota/manual", json={"group": "search", "units": 3, "note": "=cmd"})
    assert r.status_code == 200 and r.json()["units_in_window"] == 3
    assert "'=cmd" in client.get("/api/quota/ledger.csv").text  # formulas are defused
    foreign = TestClient(client.app, base_url="http://evil.example")
    assert foreign.get("/api/quota/state").status_code == 400  # loopback hosts only


def test_main_page_gets_exactly_one_new_link_that_opens_a_new_tab(client):
    html = client.get("/").text
    assert html.count('href="/quota"') == 1
    assert 'target="_blank" rel="noopener"' in html.split('href="/quota"')[1][:80]


def test_quota_page_script_has_valid_syntax():
    path = ROOT / "src" / "playlist_garden" / "static" / "quota.js"
    result = subprocess.run(["node", "--check", str(path)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# --- the demo ------------------------------------------------------------------------------------
def test_demo_data_lands_only_in_the_directory_it_is_given(tmp_path):
    real = ROOT / "data" / "quota.sqlite3"
    before = (real.exists(), real.stat().st_mtime if real.exists() else None)
    q = populate(tmp_path / "demo", now=NOW)
    state = q.state(now=NOW)
    assert state["trips"] and state["block"] and state["events"]
    after = (real.exists(), real.stat().st_mtime if real.exists() else None)
    assert before == after
    assert Path(q.path).parent == tmp_path / "demo"
    digest = hashlib.sha256(Path(q.path).read_bytes()).hexdigest()
    assert digest  # written, and nowhere else


def test_an_expired_block_shows_ok_and_does_not_refuse_and_the_incident_stays_a_trip(tmp_path):
    q = Quota.open(tmp_path / "e", clock=lambda: NOW)
    q.record("GET", "/search", status=200, now=NOW - 5 * H)
    q.record(
        "GET", "/search", status=429, reason="QUOTA_EXCEEDED", retry_after=3600, now=NOW - 4 * H
    )
    assert q.block(now=NOW - 3.5 * H) is not None  # blocked while it lasts
    assert q.block(now=NOW) is None  # an hour later it is over
    q.guard("GET", "/search", now=NOW)  # does not refuse
    state = q.state(now=NOW)
    assert state["block"] is None and len(state["trips"]) == 1 and state["ceiling"]["lower"] == 1
    # an expired legacy record is not adopted as a block either
    assert (
        q.import_legacy_block({"until": NOW - 10, "kind": "quota"}) is False and q.block() is None
    )


def test_legacy_spotify_block_is_adopted_once_and_removed_from_the_store(tmp_path):
    import time

    store = Store(tmp_path)
    store.put("spotify_block", {"until": time.time() + 600, "kind": "quota", "reason": "x"})
    s = Spotify(Settings(spotify_client_id="x"), store, httpx.AsyncClient())
    assert s.quota.block()["kind"] == "quota" and store.get("spotify_block") is None
