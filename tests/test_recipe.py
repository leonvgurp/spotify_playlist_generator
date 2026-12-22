import asyncio
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_generate import FakeData, request

from playlist_garden.app import create_app
from playlist_garden.config import Settings
from playlist_garden.generate import generate
from playlist_garden.recipe import (
    ACCOUNT_FIELDS,
    SCHEMA_FILE,
    RecipeError,
    build_recipe,
    load_recipe,
    schema_json,
)
from playlist_garden.replay import compare, kendall_tau, offline

ROOT = Path(__file__).resolve().parent.parent


def made(mode="combined", **kw):
    doc = asyncio.run(generate(FakeData(), request(mode=mode, count=8, **kw)))
    doc["id"] = "gen-1"
    doc["created_at"] = "2026-12-22T10:00:00+00:00"
    return doc


def file_of(doc, **kw):
    return json.dumps(build_recipe(doc, **kw)).encode()


def test_schema_file_is_in_sync_with_the_models():
    assert SCHEMA_FILE.read_text() == schema_json(), "run: pixi run python -m playlist_garden.recipe > schema/generation.schema.json"  # fmt: skip


def test_round_trip_and_checksums():
    doc = made()
    raw = file_of(doc)
    recipe, warnings = load_recipe(raw)
    assert warnings == [] and recipe.generation_id == "gen-1" and recipe.parent_id is None
    assert recipe.result.rows[0].locked and recipe.request.seeds[0].name == "Seed Band"
    again = build_recipe(doc)
    body = json.loads(raw)
    assert again["checksums"] == body["checksums"]  # same content, same checksums
    assert set(body["checksums"]) == {"request", "snapshot", "result"}
    assert body["app"]["git_commit"] != "" and isinstance(body["data"]["listenbrainz_token_present"], bool)  # fmt: skip


@pytest.mark.parametrize("mode", ["within", "combined", "outside"])
def test_offline_replay_reproduces_the_saved_result_exactly(mode):
    recipe, _ = load_recipe(file_of(made(mode)))
    report = asyncio.run(offline(recipe))
    assert report["identical"], report["differences"][:3]


def test_offline_replay_is_identical_across_hash_seeds(tmp_path):
    path = tmp_path / "r.json"
    path.write_bytes(file_of(made("combined")))
    script = (
        "import asyncio,hashlib,json,sys;from playlist_garden.recipe import load_recipe;"
        "from playlist_garden.replay import offline;r,_=load_recipe(open(sys.argv[1],'rb').read());"
        "d=asyncio.run(offline(r))['document'];"
        "print(hashlib.sha256(json.dumps(d['tracks'],sort_keys=True).encode()).hexdigest())"
    )
    out = set()
    for seed in ("0", "1", "12345", "random"):
        done = subprocess.run([sys.executable, "-c", script, str(path)], capture_output=True, text=True, env={"PYTHONHASHSEED": seed, "PATH": "/usr/bin:/bin"}, cwd=ROOT)  # fmt: skip
        assert done.returncode == 0, done.stderr[-300:]
        out.add(done.stdout.strip())
    assert len(out) == 1


def test_a_changed_result_is_reported_as_a_difference():
    doc = made()
    doc["tracks"][2]["recording_mbid"] = "someone-else"
    recipe, _ = load_recipe(file_of(doc))
    report = asyncio.run(offline(recipe))
    assert not report["identical"] and report["differences"][0]["position"] == 3


def row(mbid, artist="A", reserve=False, locked=False, seeds=("s",), source="single"):
    return {"recording_mbid": mbid, "artist_mbid": artist, "artist": artist, "title": mbid, "reserve": reserve, "locked": locked, "source": source, "supported_by_seeds": list(seeds)}  # fmt: skip


def test_comparison_math():
    old = [row("a", "A1"), row("b", "A2"), row("c", "A3"), row("d", "A4")]
    new = [row("b", "A2"), row("a", "A1", seeds=("s", "t")), row("e", "A5"), row("d", "A4")]
    c = compare(old, new)
    assert c["n"] == 4 and c["overlap_at_n"] == 0.75
    assert c["artist_overlap"] == 3 / 5
    assert [r["title"] for r in c["removed"]] == ["c"] and [r["title"] for r in c["added"]] == ["e"]
    assert c["support_changes"][0]["title"] == "a"
    # shared in old order: a, b, d; in new order: b, a, d -> one swapped pair of three
    assert kendall_tau(["a", "b", "c", "d"], ["b", "a", "e", "d"]) == pytest.approx(1 / 3)
    assert kendall_tau(["a", "b"], ["b", "a"]) == -1 and kendall_tau(["a"], ["a"]) is None
    assert compare(old, old)["kendall_tau"] == 1 and compare(old, old)["overlap_at_n"] == 1


# --- untrusted files ---------------------------------------------------------------------------
def test_hostile_files_are_rejected_with_clear_messages():
    good = json.loads(file_of(made()))
    with pytest.raises(RecipeError, match="larger than 20 MB"):
        load_recipe(b" " * (20 * 1024 * 1024 + 1))
    with pytest.raises(RecipeError, match="not valid JSON"):
        load_recipe(b"{nope")
    with pytest.raises(RecipeError, match="nested too deeply"):
        load_recipe(b"[" * 200000)
    with pytest.raises(RecipeError, match="not a Playlist Garden recipe"):
        load_recipe(json.dumps({**good, "schema": "other"}).encode())
    with pytest.raises(RecipeError, match="Unsupported schema_version"):
        load_recipe(json.dumps({**good, "schema_version": 99}).encode())
    broken = {**good, "request": {**good["request"], "mode": "sideways"}}
    with pytest.raises(RecipeError, match="malformed at 'request.mode'"):
        load_recipe(json.dumps(broken).encode())
    edited = json.loads(json.dumps(good))
    edited["result"]["rows"][0]["title"] = "Edited"
    with pytest.raises(RecipeError, match="result checksum does not match"):
        load_recipe(json.dumps(edited).encode())
    recipe, warnings = load_recipe(json.dumps(edited).encode(), allow_checksum_mismatch=True)
    assert warnings and recipe.result.rows[0].title == "Edited"


def test_html_in_strings_and_forged_export_ids_have_no_effect():
    doc = made()
    doc["export"] = {"status": "created", "playlist_id": "PL" + "x" * 20, "user_id": "someone", "dropped": [{"recording_mbid": "m", "reason": "no-id"}]}  # fmt: skip
    body = json.loads(file_of(doc, include_export=True))
    body["request"]["title"] = "<img src=x onerror=alert(1)>"
    body["export"] = {
        "playlist_id": "FORGED",
        "user_id": "FORGED",
        "rows": [{"spotify_id": "FORGED"}],
    }
    recipe, warnings = load_recipe(json.dumps(body).encode(), allow_checksum_mismatch=True)
    assert recipe.request.title.startswith("<img")  # kept as text; pages render via textContent
    report = asyncio.run(offline(recipe))  # the export section is never used by a replay
    assert "FORGED" not in json.dumps(report, default=str)


def test_account_and_playlist_identifiers_are_redacted():
    doc = made()
    doc["export"] = {"status": "created", "playlist_id": "PLAYLISTID", "playlist_url": "u", "url": "https://x/PLAYLISTID", "user_id": "USERID", "display_name": "DISPLAY", "email": "e@x", "dropped": [{"recording_mbid": "m", "reason": "no-id", "chosen_by": "x"}]}  # fmt: skip
    default = build_recipe(doc)["export"]
    assert default["dropped"][0]["reason"] == "no-id"  # the drops and their codes are in the recipe
    for needle in ("PLAYLISTID", "USERID", "DISPLAY", "e@x"):
        assert needle not in json.dumps(default)
    kept = build_recipe(doc, include_export=True)["export"]
    assert "PLAYLISTID" in json.dumps(kept)  # playlist ids only on request
    for needle in ("USERID", "DISPLAY", "e@x"):
        assert needle not in json.dumps(kept)  # account identifiers: never
    assert not (set(kept) & ACCOUNT_FIELDS)
    assert build_recipe(made())["export"] in (None, {})  # nothing exported, nothing to say


def test_a_recipe_contains_no_token_or_secret_fields():
    blob = file_of(made()).decode().lower()
    for word in (
        "access_token",
        "refresh_token",
        "authorization",
        "bearer",
        'listenbrainz_token":',
    ):
        assert word not in blob


# --- the developer page --------------------------------------------------------------------------
def dev_client(tmp_path, dev):
    app = create_app(Settings(data_dir=tmp_path, dev=dev))
    c = TestClient(app, base_url="http://127.0.0.1:8000")
    c.__enter__()
    c.headers["X-CSRF-Token"] = app.state.csrf
    return c


def test_dev_page_is_off_without_the_flag_and_not_linked(tmp_path):
    c = dev_client(tmp_path, dev=False)
    assert c.get("/dev/replay").status_code == 404
    assert c.post("/api/dev/replay/upload", content=b"{}").status_code == 404
    assert "/dev/replay" not in c.get("/").text and "dev/replay" not in c.get("/quota").text


def test_dev_page_upload_offline_replay_and_limits(tmp_path):
    c = dev_client(tmp_path, dev=True)
    assert c.get("/dev/replay").status_code == 200
    anon = TestClient(c.app, base_url="http://127.0.0.1:8000")
    assert anon.post("/api/dev/replay/upload", content=b"{}").status_code == 403  # CSRF
    assert c.post("/api/dev/replay/upload", content=b"{not json").status_code == 422
    assert (
        c.post("/api/dev/replay/upload", content=b" " * (20 * 1024 * 1024 + 5)).status_code == 413
    )
    up = c.post("/api/dev/replay/upload", content=file_of(made()))
    assert up.status_code == 200 and up.json()["checksums_ok"] and up.json()["summary"]["rows"] > 0
    res = c.post(f"/api/dev/replay/{up.json()['token']}/offline").json()
    assert res["identical"] and res["generation_id"]
    saved = c.get(f"/api/generations/{res['generation_id']}").json()
    assert saved["replay_of"] == "gen-1"
    assert c.get("/api/dev/generations").status_code == 200


def test_dev_script_has_valid_syntax_and_renders_with_textcontent():
    path = ROOT / "src" / "playlist_garden" / "static" / "dev_replay.js"
    assert subprocess.run(["node", "--check", str(path)], capture_output=True).returncode == 0
    source = path.read_text()
    assert "innerHTML" not in source and "insertAdjacentHTML" not in source


def test_digest_is_canonical():
    from playlist_garden.recipe import digest

    assert digest({"b": 1, "a": [1, 2]}) == hashlib.sha256(b'{"a":[1,2],"b":1}').hexdigest()
