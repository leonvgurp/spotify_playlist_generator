from playlist_garden.ingest import build
from playlist_garden.ingest.mbdump import COLUMNS


def write(dump, table, records):
    """records: list of dicts keyed by column name; other positions are \\N."""
    width = max(COLUMNS[table].values()) + 1
    lines = []
    for rec in records:
        cells = ["\\N"] * width
        for name, value in rec.items():
            cells[COLUMNS[table][name]] = str(value)
        lines.append("\t".join(cells))
    (dump / "mbdump" / table).write_text("\n".join(lines) + "\n")


def make_dump(tmp_path):
    dump = tmp_path / "dump"
    (dump / "mbdump").mkdir(parents=True)
    (dump / "SCHEMA_SEQUENCE").write_text("31\n")
    write(
        dump,
        "artist",
        [
            {"id": 1, "gid": "A1", "name": "Alpha", "type": 2, "comment": ""},
            {"id": 2, "gid": "A2", "name": "Béta", "type": 2, "comment": "UK band"},
        ],
    )
    write(dump, "tag", [{"id": 1, "name": "rock"}, {"id": 2, "name": "pop"}])
    write(
        dump,
        "artist_tag",
        [
            {"artist": 1, "tag": 1, "count": 5},
            {"artist": 1, "tag": 2, "count": 9},
        ],
    )
    write(
        dump,
        "url",
        [
            {"id": 1, "url": "https://open.spotify.com/artist/" + "a" * 22},
            {"id": 2, "url": "https://open.spotify.com/track/" + "t" * 22},
            {"id": 3, "url": "https://example.com/x"},
        ],
    )
    write(
        dump,
        "l_artist_url",
        [{"link": 1, "entity0": 1, "entity1": 1}, {"link": 1, "entity0": 2, "entity1": 3}],
    )
    write(
        dump,
        "recording",
        [
            {"id": 10, "gid": "R-hit", "name": "Hit", "artist_credit": 100, "length": 200000},
            {
                "id": 11,
                "gid": "R-live",
                "name": "Hit (live)",
                "artist_credit": 100,
                "length": 250000,
                "comment": "live",
            },
            {"id": 12, "gid": "R-remix", "name": "Hit (remix)", "artist_credit": 100},
            {"id": 13, "gid": "R-deep", "name": "Deep cut", "artist_credit": 100},
            {"id": 14, "gid": "R-other", "name": "Elsewhere", "artist_credit": 200},
        ],
    )
    write(dump, "isrc", [{"recording": 10, "isrc": "usabc1234567"}])
    write(dump, "l_recording_url", [{"link": 1, "entity0": 10, "entity1": 2}])
    write(
        dump,
        "artist_credit_name",
        [
            {"artist_credit": 100, "position": 0, "artist": 1},
            {"artist_credit": 200, "position": 0, "artist": 2},
        ],
    )
    write(
        dump,
        "release_group_primary_type",
        [{"id": 1, "name": "Album"}, {"id": 2, "name": "Single"}],
    )
    write(dump, "release_group_secondary_type", [{"id": 1, "name": "Live"}])
    write(
        dump,
        "release_group",
        [
            {"id": 1, "gid": "G1", "type": 1},
            {"id": 2, "gid": "G2", "type": 2},
            {"id": 3, "gid": "G3", "type": 1},
            {"id": 4, "gid": "G4", "type": 1},
        ],
    )
    write(dump, "release_group_secondary_type_join", [{"release_group": 4, "secondary_type": 1}])
    write(dump, "release", [{"id": i, "release_group": i} for i in (1, 2, 3, 4)])
    write(dump, "medium", [{"id": i, "release": i} for i in (1, 2, 3, 4)])
    write(
        dump,
        "track",
        [
            {"recording": 10, "medium": 1},
            {"recording": 10, "medium": 2},
            {"recording": 10, "medium": 3},
            {"recording": 11, "medium": 4},  # only on a Live release group
            {"recording": 12, "medium": 1},
            {"recording": 13, "medium": 1},
        ],
    )
    write(
        dump,
        "link_type",
        [
            {
                "id": 1,
                "entity_type0": "recording",
                "entity_type1": "recording",
                "name": "remix",
                "link_phrase": "remix of",
            }
        ],
    )
    write(dump, "link", [{"id": 5, "link_type": 1}])
    write(dump, "l_recording_recording", [{"link": 5, "entity0": 12, "entity1": 10}])
    write(dump, "l_recording_work", [{"link": 1, "entity0": 10, "entity1": 77}])
    return dump


def test_build_indexes_recordings_and_coverage(tmp_path):
    dump = make_dump(tmp_path)
    db = build.connect(tmp_path / "g.sqlite3")
    assert build.build_artists(db, dump)["spotify_artist_links"] == 1
    assert db.execute("SELECT artist_mbid FROM artist_spotify").fetchone()[0] == "A1"
    assert db.execute("SELECT tags FROM artist WHERE mbid='A1'").fetchone()[0] == '["pop", "rock"]'
    # Seeds outside any crawl are still resolvable by normalized name.
    assert db.execute("SELECT mbid FROM artist WHERE name_norm='beta'").fetchone()[0] == "A2"

    stats = build.build_recording_indexes(db, dump)
    assert stats["isrcs"] == 1 and stats["spotify_recording_links"] == 1
    assert (
        db.execute(
            "SELECT recording_mbid FROM recording_isrc WHERE isrc='USABC1234567'"
        ).fetchone()[0]
        == "R-hit"
    )

    build.build_recordings(db, dump, {"A1"})
    got = {
        r[0]: r[1:]
        for r in db.execute(
            "SELECT mbid, flags, rg_count, on_single, on_album, work_id FROM recording"
        )
    }
    assert set(got) == {"R-hit", "R-live", "R-remix", "R-deep"}  # other artist's excluded
    assert got["R-hit"] == (0, 3, 1, 1, "77")  # 3 distinct release groups
    assert got["R-live"][0] & build.FLAG_ALTERNATE  # comment says live
    assert got["R-live"][0] & build.FLAG_ONLY_EXCLUDED  # only on a Live RG
    assert got["R-remix"][0] & build.FLAG_REMIX_OF
    assert not got["R-hit"][0] & build.FLAG_REMIX_OF  # the original is not flagged

    report = build.coverage_report(db, top_per_artist=1)
    assert report["with_spotify_link"] == 1
    assert report["top_recordings"] == 1 and report["top_share"] == 1.0
