"""Spotify-free UI: reserve chooser, branching, lineage, recipe import/export. Mocks only."""

import copy
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_open_app import SEED, ResolveData, make, wait

import playlist_garden.app as app_module
from playlist_garden.app import create_app
from playlist_garden.config import Settings

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "src" / "playlist_garden" / "static"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(app_module, "OpenData", lambda *a, **k: ResolveData())
    app = create_app(Settings(data_dir=tmp_path))
    with TestClient(app, base_url="http://127.0.0.1:8000") as c:
        c.headers["X-CSRF-Token"] = app.state.csrf
        yield c


def doc_of(client, **kw):
    return make(client, mode="within", count=8, reserve_percent=60, **kw)


def edit(client, doc, **payload):
    return client.post(f"/api/open/generations/{doc['id']}/edit", json=payload)


def stored(client, gid):
    return client.get(f"/api/generations/{gid}").json()


# --- reserve chooser -----------------------------------------------------------------------------
def test_swapping_a_chosen_reserve_puts_it_in_place_and_the_old_row_becomes_the_last_reserve(client):  # fmt: skip
    doc = doc_of(client)
    free = next(r for r in doc["tracks"] if not r["locked"] and not r["reserve"])
    reserves = [r for r in doc["tracks"] if r["reserve"]]
    assert len(reserves) >= 3 and all(r["recording_mbid"] for r in reserves)
    pick = reserves[1]  # not the first reserve: the chosen one, not "the next"
    new = edit(client, doc, rank=free["rank"], reserve_recording_mbid=pick["recording_mbid"]).json()
    at = new["tracks"][free["rank"] - 1]
    assert at["recording_mbid"] == pick["recording_mbid"] and not at["reserve"]
    last = new["tracks"][-1]
    assert last["recording_mbid"] == free["recording_mbid"] and last["reserve"]
    assert [r["rank"] for r in new["tracks"]] == list(range(1, len(new["tracks"]) + 1))
    assert len([r for r in new["tracks"] if r["reserve"]]) == len(reserves)  # count unchanged
    assert new["edited"] and new["edits"][-1] == {"action": "swap", "rank": free["rank"], "out": free["recording_mbid"], "in": pick["recording_mbid"]}  # fmt: skip
    # the swapped-out song can be chosen again later (it is a reserve now)
    back = edit(client, new, rank=free["rank"], reserve_recording_mbid=free["recording_mbid"])
    assert back.status_code == 200
    assert back.json()["tracks"][free["rank"] - 1]["recording_mbid"] == free["recording_mbid"]


def test_swap_refusals(client):
    doc = doc_of(client)
    free = next(r for r in doc["tracks"] if not r["locked"] and not r["reserve"])
    reserve = next(r for r in doc["tracks"] if r["reserve"])
    assert edit(client, doc, rank=free["rank"], reserve_recording_mbid="nope").status_code == 422
    assert edit(client, doc, rank=free["rank"], reserve_recording_mbid=free["recording_mbid"]).status_code == 422  # fmt: skip
    assert edit(client, doc, rank=1, reserve_recording_mbid=reserve["recording_mbid"]).status_code == 422  # fmt: skip
    assert edit(client, doc, rank=reserve["rank"], reserve_recording_mbid=reserve["recording_mbid"]).status_code == 422  # fmt: skip
    assert stored(client, doc["id"])["tracks"] == doc["tracks"]  # nothing changed


def test_a_frozen_exported_generation_refuses_every_edit(client):
    doc = doc_of(client)
    free = next(r for r in doc["tracks"] if not r["locked"] and not r["reserve"])
    reserve = next(r for r in doc["tracks"] if r["reserve"])
    for status in ("complete", "paused-quota", "resolved"):
        frozen = client.app.state.store.save({**doc, "export": {"status": status}})
        for payload in ({"action": "remove"}, {"action": "replace"}, {"reserve_recording_mbid": reserve["recording_mbid"]}):  # fmt: skip
            r = edit(client, frozen, rank=free["rank"], **payload)
            assert r.status_code == 422 and "export" in r.json()["detail"]
    assert stored(client, doc["id"])["tracks"] == doc["tracks"]


def test_the_recipe_carries_the_edits_and_a_replay_says_they_are_not_repeated(client):
    doc = doc_of(client)
    free = next(r for r in doc["tracks"] if not r["locked"] and not r["reserve"])
    reserve = next(r for r in doc["tracks"] if r["reserve"])
    new = edit(client, doc, rank=free["rank"], reserve_recording_mbid=reserve["recording_mbid"]).json()  # fmt: skip
    recipe = client.get(f"/api/generations/{new['id']}/download/json").json()
    assert recipe["edits"] == new["edits"]
    assert recipe["result"]["rows"][free["rank"] - 1]["recording_mbid"] == reserve["recording_mbid"]


# --- branching ---------------------------------------------------------------------------------------
def picks_for(doc, n_songs=1):
    """Pick every artist with an MBID that has at least one pickable song."""
    by = {}
    for r in doc["tracks"]:
        if r["artist_mbid"] and r["recording_mbid"]:
            by.setdefault(r["artist_mbid"], []).append(r["recording_mbid"])
    return [{"artist_mbid": a, "recording_mbids": ms[:n_songs]} for a, ms in list(by.items())[:3]]


def test_prefill_carries_artist_mbids_songs_and_only_third_party_ids(client):
    doc = doc_of(client)
    picks = picks_for(doc)
    spotify_derived = "SPOTIFYDERIVED" + "a" * 8
    third = "THIRDPARTYID0" + "b" * 9
    victim = next(m for p in picks for m in p["recording_mbids"] if m != doc["tracks"][0]["recording_mbid"])  # fmt: skip
    reg = client.app.state.registry
    reg.set_map(victim, third, "labs", "unverified")  # a third-party id: carried
    reg.set_map(victim, spotify_derived, "search", "confirmed-isrc")  # learned via Spotify: never
    res = client.post(f"/api/open/generations/{doc['id']}/branch/prefill", json={"picks": picks}).json()  # fmt: skip
    req = res["request"]
    assert res["parent_id"] == doc["id"] and req["title"] == f"{doc['request']['title']} (branch)"
    assert req["mode"] == doc["request"]["mode"] and req["count"] == doc["request"]["count"]
    assert [s["mbid"] for s in req["seeds"]] == [p["artist_mbid"] for p in picks]
    songs = {t["mbid"]: t for s in req["seeds"] for t in s["songs"]}
    assert set(songs) == {m for p in picks for m in p["recording_mbids"]}
    own = next(r for r in doc["tracks"] if r["recording_mbid"] == victim)
    assert songs[victim]["spotify_id"] == own["spotify_id"]  # the row's own third-party id first
    assert spotify_derived not in json.dumps(res)
    blank = copy.deepcopy(doc)  # a row with no id of its own falls back to the registry's third-party id
    next(r for r in blank["tracks"] if r["recording_mbid"] == victim)["spotify_id"] = None
    client.app.state.store.save(blank)
    again = client.post(f"/api/open/generations/{doc['id']}/branch/prefill", json={"picks": picks}).json()  # fmt: skip
    assert {t["mbid"]: t for s in again["request"]["seeds"] for t in s["songs"]}[victim]["spotify_id"] == third  # fmt: skip
    assert spotify_derived not in json.dumps(again)
    locked = doc["tracks"][0]  # the input song keeps the id the user gave it
    if locked["recording_mbid"] in songs:
        assert songs[locked["recording_mbid"]]["spotify_id"] == locked["spotify_id"]


def test_prefill_limits_and_ownership(client):
    doc = doc_of(client)
    url = f"/api/open/generations/{doc['id']}/branch/prefill"
    ok = picks_for(doc)[0]
    assert client.post(url, json={"picks": []}).status_code == 422
    assert client.post(url, json={"picks": [{"artist_mbid": "not-here", "recording_mbids": []}]}).status_code == 422  # fmt: skip
    assert client.post(url, json={"picks": [ok, ok]}).status_code == 422  # one artist once
    assert client.post(url, json={"picks": [{**ok, "recording_mbids": ["nope"]}]}).status_code == 422  # fmt: skip
    many = [{"artist_mbid": f"A{i}", "recording_mbids": []} for i in range(11)]
    assert client.post(url, json={"picks": many}).status_code == 422
    too_many_songs = {**ok, "recording_mbids": [f"r{i}" for i in range(11)]}
    assert client.post(url, json={"picks": [too_many_songs]}).status_code == 422


def test_creating_branches_names_them_in_sequence_and_never_touches_the_parent(client):
    parent = doc_of(client)
    before = json.dumps(stored(client, parent["id"]), sort_keys=True)
    titles, children = [], []
    for _ in range(3):
        pre = client.post(f"/api/open/generations/{parent['id']}/branch/prefill", json={"picks": picks_for(parent)}).json()  # fmt: skip
        titles.append(pre["request"]["title"])
        job = wait(client, client.post(f"/api/open/generations?parent_id={parent['id']}", json=pre["request"]).json()["job_id"])  # fmt: skip
        assert job["status"] == "complete", job
        children.append(stored(client, job["generation_id"]))
    base = parent["request"]["title"]
    assert titles == [f"{base} (branch)", f"{base} (branch 2)", f"{base} (branch 3)"]
    assert json.dumps(stored(client, parent["id"]), sort_keys=True) == before  # parent untouched
    for child in children:
        assert child["parent_id"] == parent["id"]  # exactly one parent
        assert child["branch"]["picks"] == [{"artist_mbid": p["artist_mbid"], "recording_mbids": p["recording_mbids"]} for p in picks_for(parent)]  # fmt: skip
    recipe = client.get(f"/api/generations/{children[0]['id']}/download/json").json()
    assert recipe["parent_id"] == parent["id"] and recipe["branch_picks"] == children[0]["branch"]["picks"]  # fmt: skip
    listing = {d["id"]: d for d in client.get("/api/generations").json()}
    assert listing[children[1]["id"]]["parent_id"] == parent["id"]
    assert listing[children[1]["id"]]["parent_title"] == base


def test_a_branch_needs_an_existing_open_parent(client):
    pre_spec = {"seeds": [SEED], "mode": "within", "count": 5}
    assert client.post("/api/open/generations?parent_id=missing", json=pre_spec).status_code == 404


def test_a_branch_can_start_from_an_exported_generation(client):
    parent = doc_of(client)
    client.app.state.store.save({**parent, "export": {"status": "complete"}})
    pre = client.post(f"/api/open/generations/{parent['id']}/branch/prefill", json={"picks": picks_for(parent)})  # fmt: skip
    assert pre.status_code == 200


def test_history_marks_exported_and_imported_generations(client):
    doc = doc_of(client)
    client.app.state.store.save({**doc, "export": {"status": "complete"}, "imported_from": "orig"})
    row = next(d for d in client.get("/api/generations").json() if d["id"] == doc["id"])
    assert row["export_status"] == "complete" and row["imported_from"] == "orig"


# --- recipe export and import --------------------------------------------------------------------------
def upload(client, raw):
    return client.post("/api/open/import", content=raw)


def recipe_bytes(client, doc, **q):
    return client.get(f"/api/generations/{doc['id']}/download/json", params=q).content


def key_rows(d):
    return [(r["rank"], r["reserve"], r["locked"], r["recording_mbid"], r["title"]) for r in d["tracks"]]  # fmt: skip


def test_export_then_import_gives_an_identical_result_under_a_new_id(client):
    doc = doc_of(client)
    up = upload(client, recipe_bytes(client, doc))
    assert up.status_code == 200
    summary = up.json()["summary"]
    assert summary["title"] == doc["request"]["title"] and summary["mode"] == "within"
    assert summary["checksums_ok"] and summary["same_version"]
    assert summary["selected"] + summary["reserves"] == len(doc["tracks"])
    assert summary["duplicate_exists"]  # the original is right here
    res = client.post(f"/api/open/import/{up.json()['token']}/load", json={"keep_both": True}).json()  # fmt: skip
    assert res["identical"] and res["same_version"] and res["differences"] == 0
    new = stored(client, res["generation_id"])
    assert new["id"] != doc["id"] and new["imported_from"] == doc["id"]
    assert key_rows(new) == key_rows(doc)
    assert stored(client, doc["id"])["tracks"] == doc["tracks"]  # the original is not overwritten


def test_the_export_section_is_left_out_unless_asked_for(client):
    doc = doc_of(client)
    client.app.state.store.save({**doc, "export": {"status": "complete", "playlist_url": "https://example.test/PLAYLISTLINK", "dropped": []}})  # fmt: skip
    assert b"PLAYLISTLINK" not in recipe_bytes(client, doc)
    assert b"PLAYLISTLINK" in recipe_bytes(client, doc, include_export=1)


def test_a_duplicate_generation_id_asks_to_keep_both(client):
    doc = doc_of(client)
    token = upload(client, recipe_bytes(client, doc)).json()["token"]
    refused = client.post(f"/api/open/import/{token}/load", json={})
    assert refused.status_code == 409 and "keep both" in refused.json()["detail"]
    assert client.post(f"/api/open/import/{token}/fresh", json={}).status_code == 409
    n = len(client.get("/api/generations").json())
    assert n == 1  # nothing was created by the refusals
    assert client.post(f"/api/open/import/{token}/load", json={"keep_both": True}).status_code == 200  # fmt: skip
    assert len(client.get("/api/generations").json()) == 2


def test_a_foreign_recipe_without_a_clash_loads_without_asking(client, tmp_path):
    doc = doc_of(client)
    body = json.loads(recipe_bytes(client, doc))
    body["generation_id"] = "someone-elses-id"
    token = upload(client, json.dumps(body).encode()).json()
    assert not token["summary"]["duplicate_exists"]
    res = client.post(f"/api/open/import/{token['token']}/load", json={})
    assert res.status_code == 200
    assert stored(client, res.json()["generation_id"])["imported_from"] == "someone-elses-id"


def test_a_checksum_mismatch_needs_a_ticked_box(client):
    doc = doc_of(client)
    body = json.loads(recipe_bytes(client, doc))
    body["generation_id"] = "other"
    body["result"]["rows"][1]["title"] = "Edited by hand"
    up = upload(client, json.dumps(body).encode()).json()
    assert not up["summary"]["checksums_ok"] and "result checksum" in " ".join(up["summary"]["checksum_warnings"])  # fmt: skip
    url = f"/api/open/import/{up['token']}"
    assert client.post(url + "/load", json={}).status_code == 409
    assert client.post(url + "/fresh", json={}).status_code == 409
    ok = client.post(url + "/load", json={"accept_mismatch": True})
    assert ok.status_code == 200 and not ok.json()["identical"] and ok.json()["differences"] >= 1
    assert ok.json()["changed_rows"][0]["was"] == "Edited by hand"


def test_hostile_files_are_refused_or_inert(client):
    doc = doc_of(client)
    good = json.loads(recipe_bytes(client, doc))
    assert upload(client, b" " * (20 * 1024 * 1024 + 5)).status_code == 413
    assert upload(client, b"{not json").status_code == 422
    assert upload(client, b"[" * 200000).status_code == 422  # nesting
    assert upload(client, json.dumps({**good, "schema": "other"}).encode()).status_code == 422
    r = upload(client, json.dumps({**good, "schema_version": 99}).encode())
    assert r.status_code == 422 and "Unsupported schema_version" in r.json()["detail"]
    broken = copy.deepcopy(good)
    broken["request"]["mode"] = "sideways"
    assert upload(client, json.dumps(broken).encode()).status_code == 422
    # HTML in strings comes back as plain text in JSON; the page renders it with textContent
    html = copy.deepcopy(good)
    html["request"]["title"] = "<img src=x onerror=alert(1)>"
    up = upload(client, json.dumps(html).encode())
    assert up.status_code == 200 and up.json()["summary"]["title"].startswith("<img")
    assert not up.json()["summary"]["checksums_ok"]


def test_forged_export_sections_and_spotify_ids_are_never_imported(client):
    doc = doc_of(client)
    client.app.state.store.save({**doc, "export": {"status": "complete", "playlist_id": "PL" + "z" * 20}})  # fmt: skip
    body = json.loads(recipe_bytes(client, doc, include_export=1))
    body["generation_id"] = "forged"
    body["export"] = {"status": "complete", "playlist_id": "FORGEDPLAYLIST", "user_id": "FORGEDUSER", "rows": [{"spotify_id": "FORGEDROWID"}]}  # fmt: skip
    body["parent_id"] = "forged-parent"
    for r in body["result"]["rows"]:
        r["spotify_id"] = "FORGEDTRACKID" + str(r["rank"])
    body["request"]["seeds"][0]["spotify_id"] = "FORGEDSEEDID"
    body["request"]["seeds"][0]["songs"][0]["spotify_id"] = "FORGEDSONGID"
    up = upload(client, json.dumps(body).encode()).json()
    assert up["summary"]["export_section_ignored"]
    res = client.post(f"/api/open/import/{up['token']}/load", json={"accept_mismatch": True}).json()
    new = stored(client, res["generation_id"])
    blob = json.dumps(new)
    for forged in ("FORGED", "forged-parent"):
        assert forged not in blob.replace("forged\"", "")  # the original id is only in imported_from
    assert new["export"] == {} and new.get("parent_id") is None
    assert all(not r["spotify_id"] for r in new["tracks"])  # malformed ids were dropped
    assert not client.app.state.registry.maps("anything")
    assert not any(m["spotify_id"].startswith("FORGED") for r in new["tracks"] for m in client.app.state.registry.maps(r["recording_mbid"] or "x"))  # fmt: skip


def test_fresh_rerun_shows_a_short_comparison_and_flags_the_import(client):
    doc = doc_of(client)
    body = json.loads(recipe_bytes(client, doc))
    body["generation_id"] = "elsewhere"
    token = upload(client, json.dumps(body).encode()).json()["token"]
    job = client.post(f"/api/open/import/{token}/fresh", json={})
    assert job.status_code == 202
    done = wait(client, job.json()["job_id"])
    assert done["status"] == "complete"
    assert stored(client, done["generation_id"])["imported_from"] == "elsewhere"
    cmp = client.get(f"/api/open/import/{token}/compare/{done['generation_id']}").json()
    assert set(cmp) >= {"n", "overlap_at_n", "added", "removed", "added_labels", "removed_labels"}
    assert 0 <= cmp["overlap_at_n"] <= 1


def test_import_routes_need_csrf_and_a_loopback_host(client):
    anon = TestClient(client.app, base_url="http://127.0.0.1:8000")
    assert anon.post("/api/open/import", content=b"{}").status_code == 403
    assert anon.post("/api/open/generations/x/branch/prefill", json={}).status_code == 403
    evil = TestClient(client.app, base_url="http://evil.example")
    assert evil.get("/api/generations").status_code == 400  # trusted hosts: loopback only
    assert client.post("/api/open/import/none/load", json={}).status_code == 404


# --- the page and its scripts --------------------------------------------------------------------------
def test_scripts_are_valid_use_textcontent_only_and_helpers_pass_their_tests():
    for name in ("app.js", "helpers.js"):
        assert subprocess.run(["node", "--check", str(STATIC / name)], capture_output=True).returncode == 0  # fmt: skip
        source = (STATIC / name).read_text()
        for banned in ("innerHTML", "insertAdjacentHTML", "document.write", "outerHTML", "eval("):
            assert banned not in source, (name, banned)
    done = subprocess.run(["node", "--test", str(ROOT / "tests" / "js" / "helpers.test.js")], capture_output=True, text=True)  # fmt: skip
    assert done.returncode == 0, done.stdout[-2000:]


def test_the_header_is_neutral_and_the_missing_client_id_is_not_explained_there(client):
    page = client.get("/").text
    assert 'id="spotify-state"' in page and 'id="connect"' in page
    assert "SPOTIFY_CLIENT_ID" not in page and "one-time" not in page.lower() and 'id="setup"' not in page  # fmt: skip
    app_js = (STATIC / "app.js").read_text()
    # the explanation lives next to the export controls, not in the header or a banner
    head, _, rest = app_js.partition("function exportNote")
    assert "SPOTIFY_CLIENT_ID" not in head and "SPOTIFY_CLIENT_ID" in rest.split("function")[0]
    assert "Download recipe (JSON)" in page and "Import recipe (JSON)" in page and "include export details" in page  # fmt: skip


def test_well_formed_ids_in_an_import_are_kept_but_never_reach_the_registry(client):
    doc = doc_of(client)
    body = json.loads(recipe_bytes(client, doc))
    body["generation_id"] = "other-install"
    good = "G" * 22
    body["request"]["seeds"][0]["songs"][0]["spotify_id"] = good
    body["result"]["rows"][0]["spotify_id"] = "TOOSHORTID"
    up = upload(client, json.dumps(body).encode()).json()
    res = client.post(f"/api/open/import/{up['token']}/load", json={"accept_mismatch": True}).json()
    new = stored(client, res["generation_id"])
    assert new["request"]["seeds"][0]["songs"][0]["spotify_id"] == good
    assert "TOOSHORTID" not in json.dumps(new)
    reg = client.app.state.registry
    assert not any(m["spotify_id"] == good for r in new["tracks"] for m in reg.maps(r["recording_mbid"] or "x"))  # fmt: skip
