import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from test_generate import FakeData, request

from playlist_garden.generate import generate
from playlist_garden.registry import Registry
from playlist_garden.store import Store
from playlist_garden.versions import version_class


def reg(tmp_path):
    return Registry(Store(tmp_path))


def test_registry_reads_and_writes_without_any_network(tmp_path):
    r = reg(tmp_path)
    r.upsert_recording("m1", credit_name="A", title="Song (Live)", length_ms=200000, isrcs=["X1"])
    r.upsert_recording("m1", first_release_year=1999)  # later fields do not erase earlier ones
    got = r.recording("m1")
    assert (
        got["title"] == "Song (Live)" and got["version_class"] == "live" and got["isrcs"] == ["X1"]
    )
    assert got["first_release_year"] == 1999 and got["length_ms"] == 200000
    r.set_map("m1", "sp1", "labs", "unverified")
    r.set_map("m1", "sp2", "search", "confirmed-isrc", chosen_by="remaster", passed=3)
    assert r.best_id("m1")["spotify_id"] == "sp2"  # the confirmed id beats the unverified one
    r.set_map("m1", "sp2", "search", "mismatch")
    assert r.best_id("m1")["spotify_id"] == "sp1"
    with pytest.raises(ValueError):
        r.set_map("m1", "x", "guess", "unverified")


def test_missing_markers_expire_with_the_spotify_data_ttl(tmp_path):
    r = reg(tmp_path)
    r.mark_missing("m1")
    assert r.is_missing("m1") and r.best_id("m1") is None
    past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    with r.store.connect() as db:
        db.execute("UPDATE spotify_map SET expires_at=? WHERE recording_mbid='m1'", (past,))
    assert not r.is_missing("m1")  # an expired row is treated as absent...
    assert r.purge_expired() == 1 and not r.maps("m1")  # ...and the purge deletes it


def test_populate_from_generations_needs_no_spotify_and_fills_later_rows(tmp_path):
    store = Store(tmp_path)
    r = Registry(store)
    doc = asyncio.run(generate(FakeData(), request(mode="within", count=6, length_mode="add")))
    for row in doc["tracks"]:
        if not row["locked"]:
            row["spotify_id"] = "L" * 22  # an id labs supplied
    store.save(doc)
    got = r.populate_from_store()
    assert got["generations"] == 1 and got["recordings"] > 0 and got["ids"] > 0
    mbid = next(x["recording_mbid"] for x in doc["tracks"] if not x["locked"])
    assert r.best_id(mbid)["status"] == "unverified" and r.best_id(mbid)["how"] == "labs"
    again = asyncio.run(
        generate(FakeData(), request(mode="within", count=6, length_mode="add"), registry=r)
    )
    assert "registry_ids_filled" in again["snapshot"]
    for x in again["tracks"]:
        x["spotify_id"] = None  # a later generation whose rows came without ids
    assert r.fill_rows(again["tracks"]) > 0
    assert any(x["spotify_id"] == "L" * 22 for x in again["tracks"])
    assert r.populate_from_store()["ids"] == 0  # idempotent


def test_version_classes():
    assert version_class("Song") == "studio"
    assert version_class("Song - 2011 Remaster") == "remaster"
    assert version_class("Song (Live at Wembley)") == "live"
    assert version_class("Song", "Live in Paris") == "live"
    assert (
        version_class("Song (Acoustic)") == "other"
        and version_class("Song - Radio Edit") == "other"
    )
    assert version_class("Song (Remastered 2009) - Live") == "live"


def test_third_party_ids_persist_and_spotify_derived_rows_expire_and_are_encrypted(tmp_path):
    store = Store(tmp_path)
    r = Registry(store, ttl_days=7)
    r.set_map("m1", "LABSID" + "a" * 16, "labs", "unverified")  # third-party: plain, no expiry
    r.set_map(
        "m1", "SEARCHID" + "b" * 14, "search", "confirmed-isrc", "version-class", 3
    )  # Spotify
    kinds = {m["source_kind"]: m for m in r.maps("m1")}
    assert kinds["third-party"]["expires_at"] is None and kinds["spotify"]["expires_at"]
    raw = store.path.read_bytes()
    assert (
        b"LABSID" in raw and b"SEARCHID" not in raw
    )  # the Spotify-derived id is encrypted at rest
    assert r.best_id("m1")["spotify_id"].startswith("SEARCHID")  # confirmed beats unverified
    assert r.best_id("m1", kinds=("third-party",))["spotify_id"].startswith("LABSID")
    assert r.fill_rows([{"recording_mbid": "m1", "spotify_id": None}]) == 1
    row = {"recording_mbid": "m1", "spotify_id": None}
    r.fill_rows([row])
    assert row["spotify_id"].startswith("LABSID")  # never the Spotify-derived one
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    with store.connect() as db:
        db.execute("UPDATE spotify_map SET expires_at=? WHERE source_kind='spotify'", (past,))
    assert r.best_id("m1")["spotify_id"].startswith("LABSID")  # expired rows count as absent
    assert r.purge_expired() == 1
    assert [m["source_kind"] for m in r.maps("m1")] == ["third-party"]
    assert r.purge_spotify_derived() == 0 and r.counts() == [("third-party", "unverified", 1)]


def test_a_verification_outcome_lives_only_as_long_as_its_ttl(tmp_path):
    r = reg(tmp_path)
    r.set_map("m1", "LABSID" + "a" * 16, "labs", "unverified")
    r.set_map("m1", "LABSID" + "a" * 16, "labs", "mismatch")  # Spotify said no
    assert r.best_id("m1") is None  # not usable while the outcome stands
    assert r.best_id("m1", kinds=("third-party",)) is not None  # the supplied id itself remains
    r.purge_spotify_derived()
    assert r.best_id("m1")["status"] == "unverified"  # forgotten: back to an unverified id
