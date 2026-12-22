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
    recipe = client.get(path + "/download/json").json()  # the recipe, not the raw document
    assert recipe["schema"] == "playlist-garden/generation" and recipe["generation_id"] == doc["id"]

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
    # seeds are not a re-score setting: the field is ignored and the seeds stay as they were
    ignored = client.post(f"/api/open/generations/{doc['id']}/rescore", json={"seeds": []})
    assert ignored.status_code == 200
    assert ignored.json()["request"]["seeds"] == doc["request"]["seeds"]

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


def test_open_data_uses_its_own_http_client(client):
    assert client.app.state.open_client is not client.app.state.spotify.client


def test_edit_replace_remove_and_their_limits(client):
    doc = make(client, mode="within", count=8, reserve_percent=50)
    selected = [r for r in doc["tracks"] if not r["reserve"]]
    reserves = [r for r in doc["tracks"] if r["reserve"]]
    free = [r for r in selected if not r["locked"]]
    assert len(reserves) >= 2 and len(free) >= 3

    def edit(generation_id, **payload):
        return client.post(f"/api/open/generations/{generation_id}/edit", json=payload)

    # replace: the next reserve takes the row's place, and that reserve is consumed
    swapped = edit(doc["id"], rank=free[0]["rank"], action="replace").json()
    assert swapped["tracks"][free[0]["rank"] - 1]["title"] == reserves[0]["title"]
    assert not swapped["tracks"][free[0]["rank"] - 1]["reserve"]
    assert len([r for r in swapped["tracks"] if r["reserve"]]) == len(reserves) - 1

    # remove (on the edited copy): one fewer song, a lower target count, consecutive ranks
    removed = edit(swapped["id"], rank=free[1]["rank"], action="remove").json()
    assert removed["request"]["count"] == swapped["request"]["count"] - 1
    assert [r["rank"] for r in removed["tracks"]] == list(range(1, len(removed["tracks"]) + 1))
    assert free[1]["title"] not in [r["title"] for r in removed["tracks"]]

    # refused: locked rows, reserve rows, unknown actions, unknown ranks
    for payload in (
        {"rank": 1, "action": "remove"},
        {"rank": reserves[-1]["rank"], "action": "remove"},
        {"rank": free[2]["rank"], "action": "explode"},
        {"rank": 999, "action": "remove"},
    ):
        assert edit(doc["id"], **payload).status_code == 422


def test_replace_without_reserves_is_refused(client):
    doc = make(client, mode="within", count=3, reserve_percent=0)
    assert not [r for r in doc["tracks"] if r["reserve"]]
    free = [r for r in doc["tracks"] if not r["locked"]]
    refused = client.post(
        f"/api/open/generations/{doc['id']}/edit",
        json={"rank": free[0]["rank"], "action": "replace"},
    )
    assert refused.status_code == 422 and "reserves" in refused.json()["detail"]


def test_the_last_remaining_song_cannot_be_removed(client):
    doc = make(
        client, mode="within", count=2, length_mode="add", include_inputs=False, reserve_percent=0
    )
    rows = [r for r in doc["tracks"] if not r["reserve"]]
    assert len(rows) == 2 and not any(r["locked"] for r in rows)
    first = client.post(
        f"/api/open/generations/{doc['id']}/edit", json={"rank": 1, "action": "remove"}
    )
    assert first.status_code == 200
    left = first.json()
    assert len(left["tracks"]) == 1
    last = client.post(
        f"/api/open/generations/{left['id']}/edit", json={"rank": 1, "action": "remove"}
    )
    assert last.status_code == 422 and "at least one song" in last.json()["detail"]


def test_discount_and_own_songs_are_rescore_settings(client, monkeypatch):
    doc = make(client, mode="outside", count=6)
    assert doc["request"]["discount"] == "sqrt" and doc["request"]["own_songs"] == "limited"

    def forbidden(*a, **k):
        raise AssertionError("network used")

    monkeypatch.setattr(app_module, "OpenData", forbidden)
    new = client.post(
        f"/api/open/generations/{doc['id']}/rescore",
        json={"discount": "inverse", "own_songs": "off"},
    )
    assert new.status_code == 200
    assert (
        new.json()["request"]["discount"] == "inverse"
        and new.json()["request"]["own_songs"] == "off"
    )
    bad = client.post(f"/api/open/generations/{doc['id']}/rescore", json={"discount": "cube"})
    assert bad.status_code == 422


def test_candidate_source_csv_listens_column_and_rescore_notice(client):
    doc = make(client, mode="within", count=6)
    assert doc["request"]["candidate_source"] == "auto"
    assert doc["snapshot"]["candidate_source"] == "musicbrainz"  # no token in this test app
    header = client.get(f"/api/generations/{doc['id']}/download/csv").text.splitlines()[0]
    assert "listens" in header.split(",") and "source" in header.split(",")

    new = client.post(
        f"/api/open/generations/{doc['id']}/rescore", json={"candidate_source": "musicbrainz"}
    ).json()
    assert new["request"]["candidate_source"] == "musicbrainz"
    assert any("take effect on Refresh" in n for n in new["snapshot"]["notices"])
    same = client.post(f"/api/open/generations/{doc['id']}/rescore", json={}).json()
    assert not any("take effect on Refresh" in n for n in same["snapshot"]["notices"])
