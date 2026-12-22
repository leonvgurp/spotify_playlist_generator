import json
import os
import re
import sqlite3
import stat
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from playlist_garden import compliance, purge, review
from playlist_garden.ailog import Refused, append_entry, check_text, stage_units
from playlist_garden.config import Settings
from playlist_garden.quota import Quota
from playlist_garden.registry import Registry
from playlist_garden.review import ReviewFiles
from playlist_garden.secure import KeyLocation, KeyMissing, Tampered, Vault
from playlist_garden.store import Store

ROOT = Path(__file__).resolve().parent.parent
TOKEN_MARKER = "PLAINTEXT-TOKEN-MARKER-0123456789"


def vault(tmp_path, name="key/secret.key"):
    return Vault(tmp_path / name)


# --- encryption --------------------------------------------------------------------------------
def test_round_trip_tamper_detection_and_permissions(tmp_path):
    v = vault(tmp_path)
    token = v.encrypt("hello")
    assert token.startswith("enc1:") and "hello" not in token and v.decrypt(token) == "hello"
    assert stat.S_IMODE(v.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(v.path.parent.stat().st_mode) == 0o700
    flipped = token[:-6] + ("A" if token[-6] != "A" else "B") + token[-5:]
    with pytest.raises(Tampered):
        v.decrypt(flipped)
    stranger = Vault(tmp_path / "other.key")
    stranger.encrypt("make a different key")
    with pytest.raises(Tampered):
        stranger.decrypt(token)  # a different key cannot read it


def test_an_existing_key_is_never_overwritten_and_a_missing_one_never_regenerated(tmp_path):
    v = vault(tmp_path)
    token = v.encrypt("x")
    before = (v.path.read_bytes(), v.path.stat().st_mtime_ns)
    again = Vault(v.path)
    assert again.decrypt(token) == "x" and again.encrypt("y")
    assert (v.path.read_bytes(), v.path.stat().st_mtime_ns) == before  # untouched
    v.path.unlink()
    with pytest.raises(KeyMissing, match="Reconnect Spotify"):
        Vault(v.path).decrypt(token)
    assert not v.path.exists()  # decrypting never creates a key


def test_the_key_file_cannot_live_inside_the_repository():
    with pytest.raises(KeyLocation):
        Vault(ROOT / "data" / "secret.key")


def test_plaintext_token_is_encrypted_on_start_and_leaves_no_plaintext_in_the_file(tmp_path):
    db = sqlite3.connect(tmp_path / "playlist.sqlite3")
    db.executescript("CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL); CREATE TABLE generations (id TEXT PRIMARY KEY, document TEXT NOT NULL);")  # fmt: skip
    db.execute("INSERT INTO kv VALUES ('token', ?)", (json.dumps({"access_token": TOKEN_MARKER, "refresh_token": TOKEN_MARKER + "R"}),))  # fmt: skip
    db.commit()
    db.close()
    assert TOKEN_MARKER.encode() in (tmp_path / "playlist.sqlite3").read_bytes()
    store = Store(tmp_path, vault(tmp_path))
    assert store.get("token")["access_token"] == TOKEN_MARKER  # still readable by the app
    raw = (tmp_path / "playlist.sqlite3").read_bytes()
    assert TOKEN_MARKER.encode() not in raw and b"enc1:" in raw
    for wal in tmp_path.glob("playlist.sqlite3-*"):
        assert TOKEN_MARKER.encode() not in wal.read_bytes()
    store.put("token", {"access_token": TOKEN_MARKER + "2"})  # a refresh stays encrypted too
    assert TOKEN_MARKER.encode() not in (tmp_path / "playlist.sqlite3").read_bytes()


def test_an_encrypted_store_without_its_key_fails_clearly(tmp_path):
    store = Store(tmp_path, vault(tmp_path))
    store.put("token", {"access_token": "x"})
    store.vault.path.unlink()
    with pytest.raises(KeyMissing):
        Store(tmp_path, Vault(store.vault.path)).get("token")


# --- review files ---------------------------------------------------------------------------------
def test_review_files_are_encrypted_ttl_purged_and_shown_only_on_a_terminal(
    tmp_path, monkeypatch, capsys
):
    v = vault(tmp_path)
    files = ReviewFiles(tmp_path, v, ttl_hours=48)
    path = files.write("audit-round-1", "MB: Artist - Song | Spotify: SECRETLABEL")
    assert "SECRETLABEL" not in path.read_text() and path.read_text().startswith("enc1:")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and files.show("audit-round-1").endswith("SECRETLABEL")  # fmt: skip
    assert files.listing()[0][0] == "audit-round-1" and not files.problems()
    old = time.time() - 49 * 3600
    os.utime(path, (old, old))
    assert files.problems() and files.purge() == 1 and not files.files()
    with pytest.raises(ValueError):
        files.write("../escape", "x")
    files.write("keep", "TOPSECRETLABEL")
    s = Settings(data_dir=tmp_path, key_file=v.path)
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: s))
    assert review.main(["show", "keep"]) == 2  # pytest's stdout is not an interactive terminal
    out = capsys.readouterr()
    assert "TOPSECRETLABEL" not in out.out + out.err and "interactive terminal" in out.err
    assert review.main(["list"]) == 0 and "keep" in capsys.readouterr().out
    assert review.main(["purge", "--all"]) == 0 and not files.files()


# --- compliance-check ------------------------------------------------------------------------------
def setup(tmp_path):
    keys = tmp_path.parent / (tmp_path.name + "-keys")  # outside data_dir, as required
    s = Settings(data_dir=tmp_path, key_file=keys / "secret.key")
    store = Store(tmp_path, Vault(s.key_file))
    return s, store, Registry(store, 7), Quota.open(tmp_path)


def failures(results):
    return {name for name, ok, _, crit in results if not ok and crit}


def test_a_clean_setup_passes_and_each_rule_can_fail(tmp_path):
    s, store, reg, quota = setup(tmp_path)
    store.put("token", {"access_token": "x"})
    now = compliance.check(s, store, reg, quota)
    assert not failures(now), compliance.report(s, now)
    reg.set_map("m1", "S" * 22, "search", "confirmed-isrc")  # an expired Spotify-derived row
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with store.connect() as db:
        db.execute("UPDATE spotify_map SET expires_at=?", (past,))
    assert "Spotify-derived registry rows past their expiry" in failures(compliance.check(s, store, reg, quota))  # fmt: skip
    reg.purge_expired()
    with store.connect() as db:  # a plaintext token
        db.execute("UPDATE kv SET value=? WHERE key='token'", (json.dumps({"access_token": "x"}),))
    assert "Token stored encrypted" in failures(compliance.check(s, store, reg, quota))
    store.put("token", {"access_token": "x"})
    (tmp_path / "review").mkdir()  # an unencrypted review file
    (tmp_path / "review" / "bad.enc").write_text("plain text")
    assert "Review files fresh and encrypted" in failures(compliance.check(s, store, reg, quota))
    (tmp_path / "review" / "bad.enc").unlink()
    os.chmod(s.key_file, 0o644)  # key file permissions
    assert "Key file present with mode 0600" in failures(compliance.check(s, store, reg, quota))
    os.chmod(s.key_file, 0o600)
    inside = Settings(data_dir=tmp_path, key_file=ROOT / "oops.key")  # a key inside the repository
    assert "Key file outside the repository and data/" in failures(compliance.check(inside, store, reg, quota))  # fmt: skip


def test_the_effective_settings_are_printed_without_the_key(tmp_path):
    s, store, reg, quota = setup(tmp_path)
    store.put("token", {"access_token": "x"})
    text = compliance.report(s, compliance.check(s, store, reg, quota))
    assert "SPOTIFY_DATA_TTL_DAYS = 7" in text and "REVIEW_FILE_TTL_HOURS = 48" in text and "PLAYLIST_KEY_FILE" in text  # fmt: skip
    assert s.key_file.read_text() not in text


def test_every_spotify_url_in_the_code_is_https_and_tls_is_never_disabled():
    hits = []
    for folder in ("src", "scripts"):
        for f in (ROOT / folder).rglob("*.py"):
            text = f.read_text()
            if f.name != "compliance.py" and (re.search(r"http://[^\s\"']*spotify\.com", text) or re.search(r"verify\s*=\s*False", text)):  # fmt: skip
                hits.append(f.name)
    assert not hits, hits


def test_the_live_stage_refuses_on_a_critical_fail_and_never_sends(tmp_path, monkeypatch, capsys):
    import httpx

    from playlist_garden.spotify_stage import main as stage_main

    s, store, reg, quota = setup(tmp_path)
    store.put("token", {"access_token": "x", "expires_at": 9e12, "refresh_token": "r"})
    reg.set_map("m1", "S" * 22, "search", "confirmed-isrc")
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with store.connect() as db:
        db.execute("UPDATE spotify_map SET expires_at=?", (past,))
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: s))
    sent = []
    real = httpx.AsyncClient.request

    async def spy(self, *a, **k):
        sent.append(a)
        return await real(self, *a, **k)

    monkeypatch.setattr(httpx.AsyncClient, "request", spy)
    assert stage_main(["1"]) == 3
    assert "critical FAIL" in capsys.readouterr().out and not sent


# --- the disclosure log ------------------------------------------------------------------------------
def doc_copy(tmp_path):
    path = tmp_path / "disclosure.md"
    path.write_text((ROOT / "docs" / "ai-tool-disclosure.md").read_text())
    return path


def test_ai_log_appends_aggregates_only_and_refuses_secretish_text(tmp_path):
    path = doc_copy(tmp_path)
    before = path.read_text()
    entry = append_entry("a task", "wrote tests", path=path, commit="abc1234")
    after = path.read_text()
    assert after.startswith(before) and entry in after  # append-only
    assert "Spotify Content seen in tool output: none" in entry and "abc1234" in entry
    for bad in (
        "token " + "A" * 40,
        "see https://open.spotify.com/track/abc",
        "uri spotify:track:abc",
        "id 4uLU6hMCjMI75M1A2tKUQC",
        "https://api.spotify.com/v1/me",
    ):
        with pytest.raises(Refused):
            check_text(bad)
    check_text("an ordinary sentence about the export pipeline")
    incident = append_entry("an incident", "exposure in words", incident="titles were printed", path=path)  # fmt: skip
    assert "INCIDENT" in incident and "titles were printed" in incident


def test_stage_units_come_from_the_ledger_as_aggregates(tmp_path):
    q = Quota.open(tmp_path)
    q.default_source = "stage-2"
    q.record("GET", "/v1/tracks", status=200, params={"ids": "a,b,c"})
    day = datetime.now(UTC).strftime("%Y-%m-%d")
    assert stage_units(q, "2", day) == {"tracks": 3} and stage_units(q, "3", day) == {}


def test_the_disclosure_log_keeps_owner_placeholders_unfilled():
    text = (ROOT / "docs" / "ai-tool-disclosure.md").read_text()
    assert text.count("OWNER: fill in") >= 4 and "OWNER: enter the date" in text
    assert "## Entries" in text and "Claude (chat assistant)" in text


# --- inventory and purge (all inside a temporary folder; the real /tmp is never touched) ---------------------
def test_inventory_lists_counts_and_metadata_without_opening_files_and_purge_deletes(tmp_path):
    s, store, reg, quota = setup(tmp_path)
    fake_tmp = tmp_path / "fake_tmp"
    fake_tmp.mkdir()
    (fake_tmp / "bakeoff_spotify_out.txt").write_text("SPOTIFY-CONTENT-MARKER")
    (fake_tmp / "unrelated.txt").write_text("keep me")
    (tmp_path / "benchmark").mkdir()
    (tmp_path / "benchmark" / "smoke.jsonl").write_text("SPOTIFY-CONTENT-MARKER")
    (tmp_path / "benchmark" / "inputs.json").write_text("SPOTIFY-CONTENT-MARKER")
    (tmp_path / "benchmark" / "eval").mkdir()
    (tmp_path / "benchmark" / "eval" / "keep.json").write_text(
        "{}"
    )  # open-data output: not touched
    (tmp_path / "audit").mkdir()
    (tmp_path / "audit" / "report-labels.txt").write_text("SPOTIFY-CONTENT-MARKER")
    store.save({"id": "legacy1", "kind": "x", "algorithm_version": "old", "tracks": []})
    store.save({"id": "open1", "kind": "open", "algorithm_version": "open-data-v1", "tracks": []})
    roots = (str(fake_tmp),)
    inv = purge.inventory(s, store, reg, tmp_roots=roots)
    assert [m["name"] for m in inv["benchmark_files"]] == ["inputs.json", "smoke.jsonl"]
    assert [m["name"] for m in inv["tmp_files"]] == ["bakeoff_spotify_out.txt"]
    assert inv["audit_files"][0]["name"] == "report-labels.txt" and inv["legacy_generations"] == 1
    assert "SPOTIFY-CONTENT-MARKER" not in json.dumps(inv)
    nothing = purge.purge(s, store, reg, select=(), legacy="keep", tmp_roots=roots)
    assert (
        nothing["files_deleted"] == 0 and (tmp_path / "benchmark" / "smoke.jsonl").exists()
    )  # only what is approved
    done = purge.purge(s, store, reg, select=("inputs.json", "bakeoff_spotify_out.txt", "report-labels.txt", "ghost.txt"), legacy="keep", tmp_roots=roots)  # fmt: skip
    assert done["files_deleted"] == 3 and done["not_found"] == ["ghost.txt"] and done["vacuumed"]
    assert (tmp_path / "benchmark" / "smoke.jsonl").exists() and (
        fake_tmp / "unrelated.txt"
    ).exists()
    assert (tmp_path / "benchmark" / "eval" / "keep.json").exists() and purge.legacy_count(
        store
    ) == 1
    purge.purge(s, store, reg, select=(), legacy="delete", tmp_roots=roots)
    assert purge.legacy_count(store) == 0 and store.generation("open1")


# --- expiry scope and where Spotify ids may live ---------------------------------------------------------------
def test_expiry_removes_registry_rows_but_leaves_generations_and_recipes_byte_identical(tmp_path):
    import asyncio

    from test_generate import FakeData, request

    from playlist_garden.generate import generate
    from playlist_garden.recipe import build_recipe

    s, store, reg, quota = setup(tmp_path)
    doc = asyncio.run(generate(FakeData(), request(mode="combined", count=6)))
    store.save(doc)
    reg.set_map("m-x", "SEARCHPICK" + "z" * 12, "search", "confirmed-isrc", "version-class", 2)
    before_doc = json.dumps(store.generation(doc["id"]), sort_keys=True)
    before_recipe = json.dumps(build_recipe(store.generation(doc["id"])), sort_keys=True)
    past = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    with store.connect() as db:
        db.execute("UPDATE spotify_map SET expires_at=?", (past,))
    assert reg.purge_expired() == 1 and not reg.maps("m-x")
    assert json.dumps(store.generation(doc["id"]), sort_keys=True) == before_doc
    assert json.dumps(build_recipe(store.generation(doc["id"])), sort_keys=True) == before_recipe


def test_a_search_resolved_id_never_appears_in_a_generation_or_its_recipe(tmp_path):
    import asyncio

    from test_spotify_export import FakeData as MbData
    from test_spotify_export import FakeSpotify, make_doc, sid

    from playlist_garden.spotify_export import SpotifyExport

    s, store, reg, quota = setup(tmp_path)
    doc = make_doc()
    store.save(doc)
    svc = SpotifyExport(store, reg, MbData(), FakeSpotify(), Settings(spotify_search_cap=20), quota)
    asyncio.run(svc.run(doc, verify="off", yes=True))
    saved = store.generation("gen1")
    saved.setdefault("snapshot", {"walk": {}, "picks": {}})
    blob = json.dumps(saved)
    for r in range(1, 11):
        assert sid(r) not in blob  # the saved generation holds codes, never a Spotify-derived id
    assert saved["export"]["status"] == "complete" and "playlist_id" not in saved["export"]
    assert "url" not in saved["export"] and "playlist_url" not in json.dumps(saved["export"])
    assert store.export_record("gen1")["rows"][0]["spotify_id"] == sid(
        1
    )  # the encrypted record has them


def test_show_accepts_a_unique_prefix_and_explains_a_wrong_name(tmp_path, monkeypatch, capsys):
    v = vault(tmp_path)
    files = ReviewFiles(tmp_path, v, 48)
    files.write("audit-round-1", "LABELS")
    files.write("stage-3", "MORE")
    assert files.resolve("audit") == "audit-round-1" and files.show("audit") == "LABELS"
    files.write("audit-round-2", "LABELS2")
    with pytest.raises(FileNotFoundError, match="several start with it"):
        files.resolve("audit")
    with pytest.raises(FileNotFoundError, match="Available: audit-round-1, audit-round-2, stage-3"):
        files.resolve("nope")
    s = Settings(data_dir=tmp_path, key_file=v.path)
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: s))
    monkeypatch.setattr("sys.stdout.isatty", lambda: True, raising=False)
    assert review.main(["show", "nope"]) == 1  # a message, not a traceback
    assert "Available:" in capsys.readouterr().err
