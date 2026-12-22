"""The generation recipe: one versioned JSON file that says exactly how a playlist was made.

It holds the request (with every setting and the random seed), what was fetched (the snapshot:
enough for an offline re-score), and the result. Never a token, never an account identifier:
`export` is left out unless asked for, and even then holds no account fields.
"""

import hashlib
import json
import platform
import re
import subprocess
import sys
from datetime import UTC, datetime
from importlib import metadata
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .models import OPEN_ALGORITHM_VERSION, OpenRequest
from .walk import WalkData

SCHEMA = "playlist-garden/generation"
SCHEMA_VERSION = 1
MAX_BYTES = 20 * 1024 * 1024
SCHEMA_FILE = Path(__file__).resolve().parents[2] / "schema" / "generation.schema.json"
ACCOUNT_FIELDS = {
    "user_id",
    "display_name",
    "email",
    "owner",
    "account",
    "country",
    "product",
}  # never kept
PLAYLIST_FIELDS = {
    "playlist_id",
    "playlist_url",
    "url",
    "snapshot_id",
}  # kept only with include_export


class RecipeError(ValueError):
    """The file is unusable; the message is safe to show."""


class AppInfo(BaseModel):
    version: str
    git_commit: str = ""
    git_dirty: bool = False
    python: str = ""
    packages: dict[str, str] = Field(default_factory=dict)


class DataInfo(BaseModel):
    algorithm_similar_artists: str
    algorithm_similar_recordings: str
    algorithm_strings_seen: list[str] = Field(default_factory=list)
    sources: dict[str, list[str]] = Field(default_factory=dict)  # seed MBID -> sources with data
    candidate_source: str = ""
    fetched_at: str = ""
    listenbrainz_token_present: bool = False  # never the token itself


class RecipeSnapshot(BaseModel):
    walk: WalkData
    picks: dict[str, list[dict]] = Field(default_factory=dict)
    funnel: dict = Field(default_factory=dict)
    data_version: dict = Field(default_factory=dict)
    candidate_source: str = ""
    proxy: str = ""
    contributions: list = Field(default_factory=list)
    listenbrainz_events: list = Field(default_factory=list)


class Row(BaseModel):
    model_config = ConfigDict(extra="ignore")
    rank: int
    reserve: bool = False
    locked: bool = False
    artist: str
    artist_mbid: str | None = None
    title: str
    recording_mbid: str | None = None
    source: str = ""
    proxy: str = ""
    score: float | None = None
    supported_by_seeds: list[str] = Field(default_factory=list)
    supported_by_sources: list[str] = Field(default_factory=list)
    flags: list[str] = Field(default_factory=list)
    listens: int = 0
    spotify_id: str | None = None


class Result(BaseModel):
    status: str
    rows: list[Row]
    funnel: dict = Field(default_factory=dict)
    notices: list[str] = Field(default_factory=list)
    shortage: dict | None = None


class Checksums(BaseModel):
    request: str
    snapshot: str
    result: str


class Recipe(BaseModel):
    schema_: str = Field(alias="schema")
    schema_version: int
    created_at: str
    generation_id: str
    parent_id: str | None = None
    algorithm_version: str = OPEN_ALGORITHM_VERSION
    app: AppInfo
    request: OpenRequest
    data: DataInfo
    snapshot: RecipeSnapshot
    result: Result
    export: dict | None = None
    # Branching: the picks (artist MBIDs and the recording MBIDs chosen from the parent), and
    # manual edits made after generation (rows in `result` already reflect them; an offline replay
    # re-scores from the snapshot and does NOT replay them).
    branch_picks: list[dict] | None = None
    edits: list[dict] = Field(default_factory=list)
    checksums: Checksums
    model_config = ConfigDict(populate_by_name=True)


def canonical(value) -> str:
    """Canonical JSON: sorted keys, no spaces, so one checksum means one content."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def app_info() -> AppInfo:
    root = Path(__file__).resolve().parents[2]

    def git(*args):
        try:
            return subprocess.run(
                ["git", *args], cwd=root, capture_output=True, text=True, timeout=5
            ).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""

    packages = {}
    for name in ("fastapi", "pydantic", "httpx", "uvicorn"):
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            pass
    try:
        version = metadata.version("playlist-garden")
    except metadata.PackageNotFoundError:
        version = "0"
    return AppInfo(
        version=version,
        git_commit=git("rev-parse", "HEAD"),
        git_dirty=bool(git("status", "--porcelain")),
        python=platform.python_version(),
        packages=packages,
    )


def redact_export(export: dict | None, include_playlist_ids: bool):
    """The export section: dropped rows and reason codes stay; account fields never do; playlist
    ids and links only when asked for."""
    if not export:
        return None
    drop = ACCOUNT_FIELDS | (set() if include_playlist_ids else PLAYLIST_FIELDS)

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items() if k not in drop}
        if isinstance(value, list):
            return [clean(v) for v in value]
        return value

    return clean(export)


def build_recipe(doc: dict, include_export=False, token_present=None) -> dict:
    """A stored open-data generation -> recipe (a plain dict, ready to dump)."""
    snap = doc["snapshot"]
    walk = snap["walk"]
    sources = {m: [s for s, items in lists.items() if items] for m, lists in walk.get("sources", {}).items()}  # fmt: skip
    seen = sorted(
        {
            v
            for s in walk.get("songs", {}).values()
            for n in s.get("neighbours", [])
            for v in n.get("via", [])
        }
        | {
            i["via"][0]
            for ls in walk.get("sources", {}).values()
            for it in ls.values()
            for i in it
            if i.get("via")
        }  # fmt: skip
    )
    cand = snap.get("candidate_source", "")
    result_rows = [
        {k: r.get(k) for k in Row.model_fields if k in r or k in ("flags",)} for r in doc["tracks"]
    ]
    result = {
        "status": doc.get("status", ""),
        "rows": result_rows,
        "funnel": snap.get("funnel", {}),
        "notices": snap.get("notices", []),
        "shortage": doc.get("shortage"),
    }
    snapshot = {
        "walk": walk,
        "picks": snap.get("picks", {}),
        "funnel": snap.get("funnel", {}),
        "data_version": snap.get("data_version", {}),
        "candidate_source": cand,
        "proxy": snap.get("proxy", ""),
        "contributions": snap.get("contributions", []),
        "listenbrainz_events": snap.get("listenbrainz_events", []),
    }
    request = OpenRequest.model_validate(doc["request"]).model_dump(mode="json")
    recipe = {
        "schema": SCHEMA,
        "schema_version": SCHEMA_VERSION,
        "created_at": doc.get("created_at") or datetime.now(UTC).isoformat(),
        "generation_id": doc.get("id", ""),
        "parent_id": doc.get("parent_id"),
        "algorithm_version": doc.get("algorithm_version", OPEN_ALGORITHM_VERSION),
        "app": app_info().model_dump(),
        "request": request,
        "data": DataInfo(
            algorithm_similar_artists=walk.get("algorithm", ""),
            algorithm_similar_recordings=walk.get("algorithm", ""),
            algorithm_strings_seen=seen,
            sources=sources,
            candidate_source=cand,
            fetched_at=walk.get("captured_at", ""),
            listenbrainz_token_present=(cand == "listenbrainz")
            if token_present is None
            else token_present,
        ).model_dump(),
        "snapshot": snapshot,
        "result": result,
        "export": redact_export(doc.get("export"), include_export),
        "branch_picks": (doc.get("branch") or {}).get("picks"),
        "edits": doc.get("edits", []),
    }
    # Round-trip through the models so the file always matches the schema, then checksum.
    model = Recipe.model_validate(
        {**recipe, "checksums": {"request": "", "snapshot": "", "result": ""}}
    )
    body = model.model_dump(mode="json", by_alias=True)
    body["checksums"] = {
        "request": digest(body["request"]),
        "snapshot": digest(body["snapshot"]),
        "result": digest(body["result"]),
    }
    return body


def load_recipe(raw: bytes, allow_checksum_mismatch=False):
    """Parse and validate an untrusted file. -> (Recipe, warnings). Nothing in it is executed
    or used as a path."""
    if len(raw) > MAX_BYTES:
        raise RecipeError(f"The file is larger than {MAX_BYTES // (1024 * 1024)} MB.")
    try:
        data = json.loads(raw)
    except RecursionError:
        raise RecipeError("The file is nested too deeply to be a recipe.") from None
    except (ValueError, UnicodeDecodeError):
        raise RecipeError("The file is not valid JSON.") from None
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise RecipeError(f"This is not a Playlist Garden recipe (schema must be '{SCHEMA}').")
    if data.get("schema_version") != SCHEMA_VERSION:
        raise RecipeError(
            f"Unsupported schema_version {data.get('schema_version')!r}; this app reads {SCHEMA_VERSION}."
        )
    try:
        recipe = Recipe.model_validate(data)
    except ValidationError as exc:
        first = exc.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise RecipeError(f"The recipe is malformed at '{where}': {first['msg']}.") from None
    body = recipe.model_dump(mode="json", by_alias=True)
    warnings = []
    for part in ("request", "snapshot", "result"):
        if digest(body[part]) != getattr(recipe.checksums, part):
            warnings.append(f"The {part} checksum does not match: the file was edited or damaged.")
    if warnings and not allow_checksum_mismatch:
        raise RecipeError(" ".join(warnings) + " Use --allow-checksum-mismatch to go on anyway.")
    return recipe, warnings


def schema_json() -> str:
    return json.dumps(Recipe.model_json_schema(by_alias=True), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":  # python -m playlist_garden.recipe > schema/generation.schema.json
    sys.stdout.write(schema_json())


_ID_SHAPE = re.compile(r"[A-Za-z0-9]{22}")


def scrub_spotify_ids(value):
    """A copy that keeps a `spotify_id` / `spotify_ids` value only when it LOOKS like a Spotify id
    (22 letters and digits); anything else is dropped. A file cannot prove an id is third-party, so
    ids are never written to the registry or an export record by an import."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k == "spotify_id":
                if isinstance(v, str) and _ID_SHAPE.fullmatch(v):
                    out[k] = v
            elif k == "spotify_ids":
                out[k] = [i for i in v if isinstance(i, str) and _ID_SHAPE.fullmatch(i)] if isinstance(v, list) else []  # fmt: skip
            else:
                out[k] = scrub_spotify_ids(v)
        return out
    if isinstance(value, list):
        return [scrub_spotify_ids(v) for v in value]
    return value


def clean_for_import(recipe: "Recipe") -> "Recipe":
    """The recipe as imported: no Spotify ids, no export section, no lineage from another install."""
    body = scrub_spotify_ids(recipe.model_dump(mode="json", by_alias=True))
    body["export"] = None
    body["parent_id"] = None
    return Recipe.model_validate(body)
