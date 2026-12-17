import time

import pytest
from fastapi.testclient import TestClient
from test_generate import FakeData

import playlist_garden.app as app_module
from playlist_garden.app import create_app
from playlist_garden.config import Settings


class ResolveData(FakeData):
    async def mb(self, path, **params):
        if path == "artist" and "Air" in params.get("query", ""):
            return {
                "artists": [
                    {"id": "A-1", "name": "Air", "score": 100, "disambiguation": "French duo"},
                    {"id": "A-2", "name": "Air", "score": 100, "disambiguation": "US band"},
                ]
            }
        if path == "artist":
            return {"artists": [{"id": "S", "name": "Seed Band", "score": 100}]}
        if path == "url":
            return {"relations": [{"artist": {"id": "S", "name": "Seed Band"}}]}
        return await super().mb(path, **params)


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "OpenData", lambda *a, **k: ResolveData())
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        c.headers["X-CSRF-Token"] = app.state.csrf
        yield c


def wait(client, job_id):
    for _ in range(100):
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] != "running":
            return job
        time.sleep(0.05)
    raise AssertionError("job did not finish")


SEED = {"name": "Seed Band", "songs": [{"title": "Locked Song", "spotify_id": "x" * 22}]}


def make(client, **kw):
    spec = {"seeds": [SEED], "mode": "combined", "count": 10, **kw}
    job = wait(client, client.post("/api/open/generations", json=spec).json()["job_id"])
    assert job["status"] == "complete", job
    return client.get(f"/api/generations/{job['generation_id']}").json()


def test_open_routes_need_csrf_and_resolve_ambiguity(client):
    anon = TestClient(client.app, base_url="http://127.0.0.1:8000")
    assert anon.post("/api/open/resolve", json={"query": "Air"}).status_code == 403
    air = client.post("/api/open/resolve", json={"query": "Air"}).json()
    assert air["ambiguous"] and len(air["choices"]) == 2  # shown to the user, not guessed
    seed = client.post("/api/open/resolve", json={"query": "Seed Band"}).json()
    assert not seed["ambiguous"] and seed["choices"][0]["mbid"] == "S"
    link = client.post(
        "/api/open/resolve", json={"query": "https://open.spotify.com/artist/" + "a" * 22}
    ).json()
    assert link["choices"][0]["mbid"] == "S" and link["choices"][0]["how"] == "musicbrainz-url"


def test_generate_rescore_edit_download_and_convert(client, monkeypatch):
    doc = make(client)
    assert doc["kind"] == "open" and doc["status"] == "ready"
    assert doc["tracks"][0]["locked"] and doc["tracks"][0]["title"] == "Locked Song"
    path = f"/api/generations/{doc['id']}"

    csv = client.get(path + "/download/csv").text.splitlines()
    assert csv[0].startswith("rank,reserve,locked,artist,title,recording_mbid")
    assert len(csv) == len(doc["tracks"]) + 1
    assert client.get(path + "/download/json").json()["id"] == doc["id"]

    # re-score from the snapshot: the data object is replaced with one that fails on any use
    def forbidden(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(app_module, "OpenData", forbidden)
    new = client.post(
        f"/api/open/generations/{doc['id']}/rescore",
        json={"gamma": 0.2, "lam": 0.5, "song_weight": 0.8, "count": 6},
    ).json()
    assert new["reproduced_from"] == doc["id"] and new["request"]["song_weight"] == 0.8
    assert len([r for r in new["tracks"] if not r["reserve"]]) == 6
    assert client.post(
        f"/api/open/generations/{doc['id']}/rescore", json={"seeds": []}
    ).status_code in (200, 422)

    first = next(r for r in doc["tracks"] if not r["locked"] and not r["reserve"])
    reserve = next(r for r in doc["tracks"] if r["reserve"])
    swapped = client.post(
        f"/api/open/generations/{doc['id']}/edit", json={"rank": first["rank"], "action": "replace"}
    ).json()
    assert swapped["edited"] and swapped["tracks"][first["rank"] - 1]["title"] == reserve["title"]
    assert not swapped["tracks"][first["rank"] - 1]["reserve"]
    locked = client.post(
        f"/api/open/generations/{doc['id']}/edit", json={"rank": 1, "action": "remove"}
    )
    assert locked.status_code == 422

    convert = client.post(f"/api/open/generations/{doc['id']}/convert")
    assert convert.status_code == 501 and "not available yet" in convert.json()["detail"]


def test_old_generations_are_rejected_with_a_clear_message(client):
    old = client.app.state.store.save(
        {
            "request": {"count": 1, "title": "t", "seed": 1},
            "status": "ready",
            "tracks": [],
            "algorithm_version": "equal-band-v1",
            "snapshot": {},
            "export": {},
        }
    )
    r = client.post(f"/api/open/generations/{old['id']}/rescore", json={})
    assert r.status_code == 409 and "earlier Last.fm/Spotify algorithm" in r.json()["detail"]


def test_status_reports_an_active_spotify_block_without_secrets(client):
    client.app.state.store.put(
        "spotify_block", {"until": time.time() + 3600, "kind": "quota", "reason": "x"}
    )
    status = client.get("/api/status").json()
    assert (
        status["spotify_block"]["kind"] == "quota"
        and 3500 < status["spotify_block"]["seconds"] <= 3600
    )
    assert "token" not in str(status)
