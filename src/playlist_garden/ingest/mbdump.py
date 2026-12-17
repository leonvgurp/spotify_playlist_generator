"""Reader for MusicBrainz `mbdump` tables (PostgreSQL COPY text format, no header row).

Column positions come from the public CreateTables.sql of schema sequence 31
(musicbrainz-server `ACTIVE_SCHEMA_SEQUENCE`). They are asserted against the dump's own
SCHEMA_SEQUENCE file by `check_schema_sequence`, so a schema change fails loudly.
"""

from collections.abc import Iterator
from pathlib import Path

SCHEMA_SEQUENCE = 31

# table -> {column name: position}; only columns we use.
COLUMNS = {
    "artist": {"id": 0, "gid": 1, "name": 2, "type": 10, "comment": 13},
    "artist_tag": {"artist": 0, "tag": 1, "count": 2},
    "tag": {"id": 0, "name": 1},
    "recording": {"id": 0, "gid": 1, "name": 2, "artist_credit": 3, "length": 4, "comment": 5},
    "isrc": {"recording": 1, "isrc": 2},
    "release_group": {"id": 0, "gid": 1, "type": 4},
    "release_group_primary_type": {"id": 0, "name": 1},
    "release_group_secondary_type": {"id": 0, "name": 1},
    "release_group_secondary_type_join": {"release_group": 0, "secondary_type": 1},
    "release": {"id": 0, "release_group": 4},
    "medium": {"id": 0, "release": 1},
    "track": {"recording": 2, "medium": 3},
    "url": {"id": 0, "url": 2},
    "link": {"id": 0, "link_type": 1},
    "link_type": {
        "id": 0,
        "entity_type0": 4,
        "entity_type1": 5,
        "name": 6,
        "link_phrase": 8,
        "reverse_link_phrase": 9,
    },
    "l_artist_url": {"link": 1, "entity0": 2, "entity1": 3},
    "l_recording_url": {"link": 1, "entity0": 2, "entity1": 3},
    "l_recording_recording": {"link": 1, "entity0": 2, "entity1": 3},
    "l_recording_work": {"link": 1, "entity0": 2, "entity1": 3},
    "artist_credit_name": {"artist_credit": 0, "position": 1, "artist": 2},
}

NEEDED_TABLES = tuple(COLUMNS)

_ESCAPES = {"t": "\t", "n": "\n", "r": "\r", "\\": "\\", "b": "\b", "f": "\f", "v": "\v"}


def unescape(value: str) -> str | None:
    if value == "\\N":
        return None
    if "\\" not in value:
        return value
    out, i = [], 0
    while i < len(value):
        c = value[i]
        if c == "\\" and i + 1 < len(value):
            i += 1
            out.append(_ESCAPES.get(value[i], value[i]))
        else:
            out.append(c)
        i += 1
    return "".join(out)


def rows(path: Path, table: str) -> Iterator[dict[str, str | None]]:
    cols = COLUMNS[table]
    width = max(cols.values()) + 1
    with open(path, encoding="utf-8", errors="replace", newline="\n") as handle:
        for line in handle:
            parts = line.rstrip("\n").split("\t")
            if len(parts) < width:
                continue
            yield {name: unescape(parts[pos]) for name, pos in cols.items()}


def check_schema_sequence(dump_dir: Path) -> int:
    marker = dump_dir / "SCHEMA_SEQUENCE"
    found = int(marker.read_text().strip())
    if found != SCHEMA_SEQUENCE:
        raise SystemExit(
            f"Dump schema sequence is {found}; this ingester was written for {SCHEMA_SEQUENCE}. "
            "Re-check the column positions in ingest/mbdump.py before continuing."
        )
    return found
