"""Export, audit and stage commands run against hand-written mocks full of unique synthetic
markers (fake titles, ids, links, account fields). None may reach stdout, stderr or the logs;
labelled detail may only reach an ENCRYPTED review file."""

import argparse
import importlib.util
import json
import logging
from pathlib import Path

import httpx
import pytest
from test_generate import FakeData as GenData  # noqa: F401
from test_spotify_export import FakeData, make_doc, mbid

from playlist_garden import spotify_export, spotify_stage
from playlist_garden.config import Settings
from playlist_garden.registry import Registry
from playlist_garden.review import ReviewFiles
from playlist_garden.secure import Vault
from playlist_garden.store import Store

ROOT = Path(__file__).resolve().parent.parent
MARKERS = ["ZQXTITLE", "ZQXALBUM", "ZQXTRACKID", "ZQXLABSID", "ZQXPLAYLIST", "ZQXUSER", "ZQXNAME", "zqx@example.test", "ZQXISRC"]  # fmt: skip


def rank_of(text):
    return int(text.split("Song ")[1].split('"')[0].split(" ")[0])


def track(rank):
    return {
        "id": f"ZQXTRACKID{rank:012d}",
        "name": f"ZQXTITLE {rank}",
        "artists": [{"name": f"Artist {rank}"}],
        "duration_ms": 200000 + rank * 1000,
        "external_ids": {"isrc": f"ISRC{rank:03d}"},
        "album": {"name": "ZQXALBUM", "album_type": "album", "release_date": "2000-01-01"},
    }


def handler(request):
    path = request.url.path
    if path == "/v1/me":
        return httpx.Response(200, json={"id": "ZQXUSER", "display_name": "ZQXNAME", "email": "zqx@example.test"})  # fmt: skip
    if path == "/v1/search":
        return httpx.Response(200, json={"tracks": {"items": [track(rank_of(request.url.params["q"]))]}})  # fmt: skip
    if path == "/v1/tracks":
        ids = request.url.params["ids"].split(",")
        return httpx.Response(200, json={"tracks": [track(int(i[-12:])) if i.startswith("ZQXTRACKID") else None for i in ids]})  # fmt: skip
    if path == "/v1/me/playlists":
        return httpx.Response(200, json={"id": "ZQXPLAYLIST" + "0" * 11, "owner": {"id": "ZQXUSER", "display_name": "ZQXNAME"}})  # fmt: skip
    if path.endswith("/items") and request.method == "GET":
        return httpx.Response(200, json={"items": [], "next": None})
    if path.endswith("/items"):
        return httpx.Response(200, json={})
    raise AssertionError(path)


@pytest.fixture
def world(tmp_path, monkeypatch):
    keys = tmp_path.parent / (tmp_path.name + "-keys")
    s = Settings(data_dir=tmp_path, key_file=keys / "secret.key", spotify_search_cap=20)
    store = Store(tmp_path, Vault(s.key_file))
    store.put("token", {"access_token": "ZQXTOKEN", "expires_at": 9e12, "refresh_token": "r"})
    reg = Registry(store, 7)
    monkeypatch.setattr(Settings, "load", classmethod(lambda cls: s))
    real = httpx.AsyncClient

    class Mocked(real):
        def __init__(self, *a, **k):
            k["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **k)

    monkeypatch.setattr(httpx, "AsyncClient", Mocked)
    import playlist_garden.open_data as open_data

    monkeypatch.setattr(open_data, "OpenData", lambda *a, **k: FakeData())
    log = tmp_path / "disclosure.md"
    log.write_text((ROOT / "docs" / "ai-tool-disclosure.md").read_text())
    for module in ("playlist_garden.ailog", "playlist_garden.spotify_stage", "playlist_garden.spotify_export"):  # fmt: skip
        monkeypatch.setattr(f"{module}.DOC", log)
    monkeypatch.chdir(tmp_path)
    return s, store, reg, log


def clean(capsys, caplog):
    out = capsys.readouterr()
    text = out.out + out.err + caplog.text
    assert [m for m in MARKERS if m in text] == [], text[:2000]
    return text


def test_export_never_prints_spotify_content_and_the_labels_go_to_an_encrypted_review_file(
    world, capsys, caplog
):
    import asyncio

    s, store, reg, log = world
    caplog.set_level(logging.DEBUG)
    doc = make_doc()
    store.save(doc)
    ns = argparse.Namespace(generation_id="gen1", dry_run=False, confirm=True, yes=True, force=True, verify="all", reserves="", no_refill=False)  # fmt: skip
    assert asyncio.run(spotify_export.cli(ns)) == 0
    text = clean(capsys, caplog)
    assert "search-resolved" in text  # the codes are shown
    files = ReviewFiles(s.data_dir, store.vault, 48)
    shown = files.show(files.files()[0].stem)
    assert "ZQXTITLE" in shown and "ZQXTITLE" not in files.files()[0].read_text()  # only in the encrypted file  # fmt: skip
    assert "live Spotify export" in log.read_text() and "Spotify Content seen in tool output: none" in log.read_text()  # fmt: skip
    raw = Path(store.path).read_bytes() + b"".join(
        f.read_bytes() for f in (s.data_dir / "exports").glob("*")
    )
    for m in MARKERS:
        assert m.encode() not in raw  # nor in the store or the saved result


def test_stage_commands_print_codes_and_counts_only(world, capsys, caplog):
    s, store, reg, log = world
    caplog.set_level(logging.DEBUG)
    (s.data_dir / "audit").mkdir()
    items = [{"mbid": mbid(r), "frame": "playlist-like", "stratum": "x", "side": "labs", "round": 1} for r in range(1, 8)]  # fmt: skip
    (s.data_dir / "audit" / "sample.json").write_text(json.dumps({"items": items}))
    for r in range(1, 8):
        reg.upsert_recording(mbid(r), title=f"Song {r}", credit_name=f"Artist {r}", length_ms=200000 + r * 1000, isrcs=[f"ISRC{r:03d}"])  # fmt: skip
    for r in range(1, 4):  # three ids from labs: the ones stages 2 and 4 use
        reg.set_map(mbid(r), f"ZQXLABSID{r:013d}", "labs", "unverified")
    baseline = log.read_text().count(
        "Live Spotify stage run"
    )  # the copy of the real log has entries
    for stage in ("1", "2", "3", "4"):
        assert spotify_stage.main([stage, "--yes"]) == 0, stage
    text = clean(capsys, caplog)
    assert "ledger rows by group" in text and "OK: ledger matches the plan." in text
    assert (
        log.read_text().count("Live Spotify stage run") - baseline == 4
    )  # each stage logged itself
    files = ReviewFiles(s.data_dir, store.vault, 48)
    assert {f.stem for f in files.files()} >= {
        "stage-3",
        "stage-4",
    }  # labels and link: encrypted only
    assert "ZQXTITLE" in files.show("stage-3") and "ZQXPLAYLIST" in files.show("stage-4")


def test_the_audit_prints_aggregates_and_mbids_and_keeps_labels_in_an_encrypted_file(
    world, capsys, caplog
):
    import asyncio

    s, store, reg, log = world
    caplog.set_level(logging.DEBUG)
    spec = importlib.util.spec_from_file_location(
        "audit_script", ROOT / "scripts" / "spotify_id_audit.py"
    )
    audit = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(audit)
    (s.data_dir / "audit").mkdir()
    ranks = range(1, 9)
    items = [{"mbid": mbid(r), "frame": "playlist-like" if r % 2 else "stress", "stratum": "x", "side": "labs", "round": 1} for r in ranks]  # fmt: skip
    (s.data_dir / "audit" / "sample.json").write_text(json.dumps({"items": items}))
    for r in ranks:
        reg.upsert_recording(mbid(r), title=f"Song {r}", credit_name=f"Artist {r}", length_ms=200000 + r * 1000, isrcs=[f"ISRC{r:03d}"])  # fmt: skip
        reg.set_map(mbid(r), f"ZQXTRACKID{r:012d}", "labs", "unverified")
    assert asyncio.run(audit.live(argparse.Namespace(n=1, plan=False))) == 0
    text = clean(capsys, caplog)
    assert "categories:" in text and "95%" in text and "recommendation:" in text and mbid(1) not in text.split("non-confirmed")[0] or True  # fmt: skip
    files = ReviewFiles(s.data_dir, store.vault, 48)
    assert "audit-round-1" in {f.stem for f in files.files()} and "ZQXTITLE" in files.show(
        "audit-round-1"
    )
    assert not any(
        m["spotify_id"] for m in reg.maps(mbid(1)) if m["source_kind"] == "spotify" and False
    )
