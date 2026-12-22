import asyncio
import json
import sqlite3
import time
from pathlib import Path

import httpx
import pytest

from playlist_garden.config import Settings
from playlist_garden.open_data import DiskCache
from playlist_garden.picker import LB_LABEL, Funnel, PickRow, RecordingPicker
from playlist_garden.popularity import ListenBrainzPopularity

FAKE = "FAKE-TOKEN-0000-1111-2222-333344445555"
REAL_RESPONSE = json.loads(
    (Path(__file__).parent / "fixtures" / "lb_top_recordings_radiohead.json").read_text()
)
ARTIST = "a74b1b7f-71a5-4011-9441-d0b5e4122711"


def contains(blob, needle):
    """Compare without letting a failing assert print either side."""
    if isinstance(blob, str):
        blob = blob.encode()
    return needle.encode() in blob


def client_with(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def run(coro):
    return asyncio.run(coro)


def pop_for(handler, cache=None, token=FAKE):
    return ListenBrainzPopularity(client_with(handler), token, cache=cache)


def ok(request):
    return httpx.Response(200, json=REAL_RESPONSE, headers={"x-ratelimit-remaining": "20"})


# --- the real recorded response ------------------------------------------------------------------
def test_recorded_real_response_has_the_documented_shape_and_no_secret():
    assert not contains(json.dumps(REAL_RESPONSE), FAKE)
    row = REAL_RESPONSE[0]
    for field in (
        "recording_mbid",
        "recording_name",
        "total_listen_count",
        "total_user_count",
        "artist_mbids",
        "release_name",
    ):
        assert field in row
    assert row["recording_name"] == "Karma Police"
    assert [r["total_listen_count"] for r in REAL_RESPONSE] == sorted(
        (r["total_listen_count"] for r in REAL_RESPONSE), reverse=True
    )


def test_top_recordings_are_compacted_to_public_fields_and_cached_per_artist(tmp_path):
    seen = []

    def handler(request):
        seen.append(request)
        return ok(request)

    cache = DiskCache(tmp_path / "c.sqlite3")

    async def go():
        pop = pop_for(handler, cache)
        rows = await pop.top_recordings(ARTIST)
        again = await pop.top_recordings(ARTIST)  # served from the cache, no second request
        return pop, rows, again

    pop, rows, again = run(go())
    assert rows == again and rows[0]["title"] == "Karma Police" and rows[0]["listens"] > 3_000_000
    assert len(seen) == 1 and pop.calls == 1 and pop.hits == 1
    assert set(rows[0]) == {
        "recording_mbid",
        "title",
        "release",
        "artist_mbids",
        "length",
        "listens",
        "users",
    }
    request = seen[0]
    assert request.url.host == "api.listenbrainz.org"
    assert not contains(str(request.url), FAKE)  # never in a URL
    assert request.headers["authorization"] == f"Token {FAKE}"  # only in the header
    db = sqlite3.connect(tmp_path / "c.sqlite3").execute("select key, value from cache").fetchall()
    assert not contains(json.dumps(db), FAKE)  # not in any cache key or value
    assert db[0][0] == json.dumps(["lbpop", ARTIST])


def test_the_token_is_hidden_from_repr_and_disabled_without_one():
    pop = pop_for(ok)
    assert not contains(repr(pop), FAKE) and not contains(
        repr(Settings(listenbrainz_token=FAKE)), FAKE
    )
    calls = []
    off = pop_for(lambda r: calls.append(r) or ok(r), token="")
    assert not off.enabled and run(off.top_recordings(ARTIST)) is None and calls == []


# --- failure branches ------------------------------------------------------------------------------
@pytest.mark.parametrize("status", [401, 403])
def test_rejected_token_falls_back_stops_further_calls_and_notes_once(status):
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(status, json={"error": "nope"})

    async def go():
        pop = pop_for(handler)
        first = await pop.top_recordings("a")
        second = await pop.top_recordings("b")
        return pop, first, second

    pop, first, second = run(go())
    assert first is None and second is None and len(calls) == 1  # stopped after the first
    assert pop.notes == ["ListenBrainz token rejected; using the popularity proxy instead."]
    assert not contains(json.dumps(pop.notes), FAKE)


def test_rate_limit_stops_the_run_and_remembers_retry_after(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(429, headers={"Retry-After": "120"})

    async def go():
        pop = pop_for(handler)
        return pop, await pop.top_recordings("a"), await pop.top_recordings("b")

    pop, a, b = run(go())
    assert a is None and b is None and len(calls) == 2  # the one paced retry, then the run stops
    assert 100 < pop.blocked_until - time.time() <= 120 and not pop.enabled
    assert any("rate limit" in n for n in pop.notes)


def test_a_server_error_falls_back_for_that_artist_only():
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        return httpx.Response(503) if state["n"] == 1 else ok(request)

    async def go():
        pop = pop_for(handler)
        return pop, await pop.top_recordings("a"), await pop.top_recordings("b")

    pop, a, b = run(go())
    assert a is None and b and not pop.stopped and pop.fallbacks == 1


@pytest.mark.parametrize(
    "handler",
    [
        lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow")),
        lambda r: httpx.Response(200, content=b"<html>not json"),
        lambda r: httpx.Response(200, json={"unexpected": "shape"}),
        lambda r: httpx.Response(400, json={"error": "bad mbid"}),
    ],
)
def test_timeouts_bad_json_and_bad_requests_fall_back_without_stopping(handler):
    pop = pop_for(handler)
    assert run(pop.top_recordings("a")) is None and not pop.stopped and pop.fallbacks == 1


def test_a_persisted_block_is_honoured_by_a_new_run():
    pop = ListenBrainzPopularity(client_with(ok), FAKE, blocked_until=time.time() + 600)
    assert not pop.enabled and run(pop.top_recordings(ARTIST)) is None


# --- ranking: neighbour evidence, then listens, then single ratings/date ---------------------------
class FakeData:
    def __init__(self):
        self.canon_calls = 0

    async def canonical_rows(self, mbids):
        self.canon_calls += 1
        return [{"recording_mbid": m, "canonical_recording_mbid": "c-" + m} for m in mbids]

    async def spotify_ids(self, mbids):
        return [[f"sp-{m}"] for m in mbids]


def pick(title, source, **kw):
    return PickRow(
        artist="Band",
        artist_mbid="A",
        title=title,
        recording_mbid="c-" + title,
        source=source,
        **kw,
    )


def lb(title, listens, release="Album"):
    return {
        "recording_mbid": title,
        "title": title,
        "release": release,
        "artist_mbids": ["A"],
        "length": 1,
        "listens": listens,
        "users": 1,
    }


def test_ranking_is_neighbour_then_listens_then_ratings_and_labels_rows():
    picker = RecordingPicker(FakeData(), Funnel(), popularity=pop_for(ok))
    existing = [
        pick("Neighbour", "similar-recording", neighbour_score=9),
        pick("Rated Single", "single", votes=7, first_release="1990"),
    ]
    rows = [
        lb("Top Hit", 900),
        lb("Second", 100),
        lb("Rated Single", 50),
        lb("Hit (Live)", 5000),
        lb("Studio Song", 80, release="Live at Wembley"),
    ]
    options = run(picker.merge_listens("Band", "A", rows, existing))
    order = [(r.title, r.source) for r in options]
    assert order[0] == ("Neighbour", "similar-recording")  # neighbour evidence first
    assert [t for t, _ in order[1:4]] == ["Top Hit", "Second", "Rated Single"]  # then listens
    assert options[1].proxy == LB_LABEL and options[1].source == "listenbrainz-popularity"
    assert "Hit (Live)" not in [t for t, _ in order]  # live title excluded
    assert "Studio Song" not in [t for t, _ in order]  # live release excluded
    assert (
        next(r for r in options if r.title == "Rated Single").listens == 50
    )  # merged, not doubled
    assert [t for t, _ in order].count("Rated Single") == 1


def test_refine_asks_listenbrainz_only_for_the_final_artists_and_keeps_failures_on_the_proxy():
    served, funnel = [], Funnel()

    def handler(request):
        mbid = request.url.path.rsplit("/", 1)[-1]
        served.append(mbid)
        return (
            httpx.Response(500)
            if mbid == "B"
            else httpx.Response(
                200,
                json=[
                    {
                        "recording_mbid": "r",
                        "recording_name": "Big Hit",
                        "release_name": "X",
                        "artist_mbids": [mbid],
                        "total_listen_count": 1000,
                        "total_user_count": 5,
                    }
                ],
            )
        )

    picker = RecordingPicker(FakeData(), funnel, popularity=pop_for(handler))
    picker.cache = {
        "A": [pick("Small Single", "single")],
        "B": [pick("B Single", "single")],
        "NEVER-SELECTED": [pick("Other", "single")],
    }
    chosen = [
        (pick("Small Single", "single"), 1.0),
        (
            PickRow(
                artist="B",
                artist_mbid="B",
                title="B Single",
                recording_mbid="c-B Single",
                source="single",
            ),
            0.9,
        ),
    ]
    out = run(picker.refine(chosen))
    assert sorted(served) == ["A", "B"]  # never asked about the unselected artist
    assert out[0][0].title == "Big Hit" and out[0][0].proxy == LB_LABEL
    assert out[1][0].title == "B Single" and out[1][0].proxy != LB_LABEL  # 5xx -> labelled proxy
    assert funnel.counts["listenbrainz_artists"] == 1
    assert funnel.counts["listenbrainz_fallback_artists"] == 1


# --- nothing secret is produced anywhere ----------------------------------------------------------
def test_end_to_end_outputs_never_contain_the_token(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from test_open_app import ResolveData

    import playlist_garden.app as app_module

    monkeypatch.setattr(app_module, "OpenData", lambda *a, **k: ResolveData())
    real = app_module.ListenBrainzPopularity
    monkeypatch.setattr(
        app_module,
        "ListenBrainzPopularity",
        lambda client, token, **kw: real(client_with(ok), token, **kw),
    )
    settings = Settings(data_dir=tmp_path, listenbrainz_token=FAKE)
    app = app_module.create_app(settings)
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        c.headers["X-CSRF-Token"] = app.state.csrf
        status = c.get("/api/status").json()
        assert status["listenbrainz_popularity"] is True
        spec = {
            "seeds": [{"name": "Seed Band", "songs": [{"title": "Locked Song"}]}],
            "mode": "combined",
            "count": 8,
        }
        job = c.post("/api/open/generations", json=spec).json()["job_id"]
        for _ in range(100):
            state = c.get(f"/api/jobs/{job}").json()
            if state["status"] != "running":
                break
            time.sleep(0.05)
        assert state["status"] == "complete", state
        gid = state["generation_id"]
        outputs = [
            json.dumps(status),
            c.get(f"/api/generations/{gid}").text,
            c.get(f"/api/generations/{gid}/download/csv").text,
            c.get(f"/api/generations/{gid}/download/json").text,
            json.dumps(state),
        ]
    outputs += [p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()]  # databases, caches
    assert not any(contains(o, FAKE) for o in outputs)


def test_merging_many_artists_uses_one_batched_lookup_per_kind():
    class Counting(FakeData):
        def __init__(self):
            super().__init__()
            self.spotify_calls = 0

        async def spotify_ids(self, mbids):
            self.spotify_calls += 1
            return await super().spotify_ids(mbids)

    data = Counting()
    picker = RecordingPicker(data, Funnel(), popularity=pop_for(ok))
    items = [
        (f"Band {i}", f"A{i}", [lb(f"Song {i}-{j}", 100 - j) for j in range(4)], [])
        for i in range(10)
    ]
    merged = run(picker.merge_many(items))
    assert len(merged) == 10 and all(len(v) == 4 for v in merged.values())
    assert data.canon_calls == 1 and data.spotify_calls == 1  # 40 recordings, one call each


def test_candidate_source_auto_follows_the_token_and_is_recorded_in_the_snapshot():
    from test_generate import FakeData as World

    from playlist_garden.generate import generate, resolve_candidate_source
    from playlist_garden.models import OpenRequest, SeedInput

    on, off = pop_for(ok), pop_for(ok, token="")
    assert OpenRequest(seeds=[SeedInput(name="x")]).candidate_source == "auto"
    assert resolve_candidate_source("auto", on) == "listenbrainz"
    assert resolve_candidate_source("auto", off) == "musicbrainz"
    assert resolve_candidate_source("auto", None) == "musicbrainz"
    assert resolve_candidate_source("musicbrainz", on) == "musicbrainz"
    assert resolve_candidate_source("listenbrainz", off) == "musicbrainz"  # cannot, so it says so

    request = OpenRequest(seeds=[SeedInput(name="Seed Band")], mode="within", count=4)
    doc = run(generate(World(), request, popularity=None))
    assert doc["snapshot"]["candidate_source"] == "musicbrainz"
    forced = request.model_copy(update={"candidate_source": "listenbrainz"})
    doc = run(generate(World(), forced, popularity=off))
    assert any("unavailable" in n for n in doc["snapshot"]["notices"])


# --- diagnostics: the reason for every fallback, and one notice above 25% -------------------------
def test_fallback_reasons_are_recorded_and_a_notice_names_the_dominant_one():
    def handler(request):
        if request.url.path.endswith("good"):
            return httpx.Response(200, json=REAL_RESPONSE)
        return httpx.Response(503, headers={"Retry-After": "7"})

    pop = pop_for(handler)
    picker = RecordingPicker(FakeData(), Funnel(), popularity=pop)
    chosen = [
        (pick(f"T{i}", "single").model_copy(update={"artist_mbid": m}), 1.0)
        for i, m in enumerate(["good", "x", "y", "z"])
    ]
    run(picker.refine(chosen))
    assert pop.reasons["http_503"] == 3
    event = pop.events[0]
    assert event["status"] == 503 and event["retry_after"] == "7" and event["attempt"] == 1
    assert not contains(json.dumps(pop.events), FAKE)  # nothing secret in the diagnostics
    assert any("3 of 4 artists" in n and "http 503" in n for n in pop.notes)


def test_no_notice_when_few_lookups_fall_back():
    def handler(request):
        if request.url.path.endswith("bad"):
            return httpx.Response(502)
        return httpx.Response(200, json=REAL_RESPONSE)

    pop = pop_for(handler)
    picker = RecordingPicker(FakeData(), Funnel(), popularity=pop)
    chosen = [
        (pick(f"T{i}", "single").model_copy(update={"artist_mbid": m}), 1.0)
        for i, m in enumerate(["a", "b", "c", "d", "e", "f", "g", "h", "i", "j", "k", "bad"])
    ]
    run(picker.refine(chosen))
    assert pop.reasons["http_502"] == 1 and not pop.notes  # 1 of 12 is under 10%


def test_popularity_and_the_other_listenbrainz_calls_share_one_pace():
    from playlist_garden.lbapi import LBApi

    api = LBApi(client_with(ok))
    pop = ListenBrainzPopularity(client_with(ok), FAKE, pacer=api)
    run(pop.top_recordings(ARTIST))
    run(pop.top_recordings("b"))
    assert api.wait_s > 0.2  # the second call waited for the shared interval


def test_a_200_that_is_not_json_is_recorded_with_its_shape_and_never_the_token():
    def handler(request):
        return httpx.Response(
            200, text=f"<html>busy {FAKE}</html>", headers={"content-type": "text/html"}
        )

    pop = pop_for(handler)
    assert run(pop.top_recordings("a")) is None and pop.fallbacks == 1
    event = pop.events[0]
    assert event["reason"] == "bad_response" and event["status"] == 200
    assert (
        event["content_type"] == "text/html"
        and event["shape"] == "not JSON"
        and event["bytes"] > 10
    )
    assert "busy" in event["body_head"] and not contains(json.dumps(pop.events), FAKE)


async def no_sleep(_):
    return None


def test_a_429_pauses_the_shared_pace_and_the_one_retry_can_succeed(monkeypatch):
    from playlist_garden.lbapi import LBApi

    slept = []

    async def record(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        if state["n"] == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "9, 2", "content-type": "text/html"},
                text="<html>slow down</html>",
            )
        return httpx.Response(200, json=REAL_RESPONSE)

    api = LBApi(client_with(ok))
    pop = ListenBrainzPopularity(client_with(handler), FAKE, pacer=api)
    rows = run(pop.top_recordings(ARTIST))
    assert rows and state["n"] == 2 and not pop.stopped and pop.enabled
    assert any(abs(s - 9) < 1 for s in slept)  # the first Retry-After value, within 5-15 s
    kinds = [e["reason"] for e in pop.events]
    assert kinds == ["http_429", "retry_ok"] and pop.events[0]["retry_after"] == "9, 2"
    assert pop.events[1]["retried_after_s"] == 9.0
    assert api._pause_until > 0  # the shared pace was held for the other ListenBrainz calls
    assert not contains(json.dumps(pop.events), FAKE)


def test_pause_is_at_least_five_and_at_most_fifteen_seconds(monkeypatch):
    slept = []

    async def record(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record)
    for header, low, high in (("1", 4.5, 5.5), ("120", 14.5, 15.5)):
        slept.clear()
        state = {"n": 0}

        def handler(request, state=state, header=header):
            state["n"] += 1
            return (
                httpx.Response(429, headers={"Retry-After": header})
                if state["n"] == 1
                else ok(request)
            )

        run(pop_for(handler).top_recordings(ARTIST))
        assert any(low <= s <= high for s in slept), (header, slept)


def test_a_200_with_a_page_instead_of_json_is_retried_once_then_falls_back(monkeypatch):
    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        return httpx.Response(200, text="<html>busy</html>", headers={"content-type": "text/html"})

    pop = pop_for(handler)
    assert run(pop.top_recordings(ARTIST)) is None
    assert state["n"] == 2 and pop.fallbacks == 1 and pop.enabled  # no run-wide stop for a page
    ev = pop.events
    assert [e["reason"] for e in ev] == ["bad_response", "bad_response"]
    assert ev[0]["content_type"] == "text/html" and ev[0]["bytes"] > 0 and ev[1]["is_retry"]


def test_three_fallbacks_trigger_the_notice_even_in_a_big_run(monkeypatch):
    def handler(request):
        return httpx.Response(502) if request.url.path.split("/")[-1] in ("x1", "x2", "x3") else httpx.Response(200, json=REAL_RESPONSE)  # fmt: skip

    pop = pop_for(handler)
    picker = RecordingPicker(FakeData(), Funnel(), popularity=pop)
    ids = [f"ok{i}" for i in range(40)] + ["x1", "x2", "x3"]
    chosen = [
        (pick(f"T{i}", "single").model_copy(update={"artist_mbid": m}), 1.0)
        for i, m in enumerate(ids)
    ]
    run(picker.refine(chosen))
    assert any("3 of 43" in n for n in pop.notes)  # 7%, but three artists fell back
