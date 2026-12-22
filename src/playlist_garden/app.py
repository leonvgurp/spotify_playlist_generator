import asyncio
import copy
import csv
import io
import json
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from . import compliance
from .config import Settings
from .convert import NotAvailable
from .discovery import Discovery
from .export import Exporter
from .generate import generate as open_generate
from .generate import rescore as open_rescore
from .lbapi import LBApi
from .matching import recording_key
from .models import (
    ALGORITHM_VERSION,
    OPEN_ALGORITHM_VERSION,
    GenerationRequest,
    OpenRequest,
    Snapshot,
    Track,
)
from .open_data import DiskCache, OpenData, RateLimiter
from .popularity import ListenBrainzPopularity
from .providers import LastFM, ProviderError, Spotify, artist_from, track_from
from .quota import GROUPS
from .recipe import MAX_BYTES, RecipeError, app_info, build_recipe, clean_for_import, load_recipe
from .recommendations import ShortageError, document, select
from .registry import Registry
from .replay import compare as replay_compare
from .replay import offline as replay_offline
from .replay import rows_of as replay_rows
from .resolve_inputs import resolve_artist, resolve_song
from .review import ReviewFiles
from .secure import Vault
from .store import Store
from .walk import WalkData

ROOT = Path(__file__).parent
logger = logging.getLogger(__name__)


def create_app(settings=None):
    settings = settings or Settings.load()

    @asynccontextmanager
    async def lifespan(app):
        store = Store(settings.data_dir, Vault(settings.key_file))
        csrf = store.get("csrf") or secrets.token_urlsafe(32)
        store.put("csrf", csrf)
        app.state.store, app.state.csrf = store, csrf
        app.state.registry = Registry(store, settings.spotify_data_ttl_days)
        # Expired Spotify-derived rows and old review files go at startup; any compliance FAIL is
        # a warning in the server log (never in the UI).
        app.state.registry.purge_expired()
        ReviewFiles(settings.data_dir, store.vault, settings.review_file_ttl_hours).purge()
        try:
            results = compliance.check(settings, store, app.state.registry)
            for name, ok, detail, _ in results:
                if not ok:
                    logger.warning("compliance FAIL: %s %s", name, detail)
        except Exception:  # a broken check must never stop the app
            logger.exception("compliance check could not run")
        app.state.jobs, app.state.tasks = {}, set()
        app.state.mutation_lock = asyncio.Lock()
        app.state.mb_limiter = RateLimiter(1.05)
        app.state.disk_cache = DiskCache(settings.data_dir / "musicbrainz_cache.sqlite3")
        app.state.converter = NotAvailable()
        # Open data (MusicBrainz, ListenBrainz) gets its own client and connection pool, so a
        # slow or throttled open-data request never shares a pool or timeouts with Spotify.
        async with (
            httpx.AsyncClient(timeout=20, follow_redirects=False) as client,
            httpx.AsyncClient(timeout=30, follow_redirects=False) as open_client,
        ):
            app.state.open_client = open_client
            app.state.spotify = Spotify(settings, store, client)
            app.state.quota = app.state.spotify.quota  # one ledger, one block state
            app.state.lastfm = LastFM(settings, client)
            yield
            for task in app.state.tasks:
                task.cancel()
            await asyncio.gather(*app.state.tasks, return_exceptions=True)

    app = FastAPI(title="Playlist Garden", lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost", "[::1]"])
    app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
    templates = Jinja2Templates(directory=ROOT / "templates")

    @app.middleware("http")
    async def local_security(request, call_next):
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            token = request.headers.get("X-CSRF-Token", "")
            origin = request.headers.get("origin")
            if not secrets.compare_digest(token, getattr(app.state, "csrf", "missing")) or (
                origin and origin != str(request.base_url).rstrip("/")
            ):
                return JSONResponse({"detail": "Reload this local app before trying again."}, 403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @app.exception_handler(ProviderError)
    async def provider_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.exception_handler(ValueError)
    async def validation_error(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=422)

    def get_doc(generation_id):
        try:
            return app.state.store.generation(generation_id)
        except KeyError:
            raise HTTPException(404, "Generation not found.") from None

    def ensure_editable(doc):
        if doc["export"].get("status") not in {None, "not_created"}:
            raise ValueError(
                "This preview has an export in progress or completed. Reproduce it to edit a copy."
            )

    def spotify_block():
        """When Spotify will be reachable again, if a 429 blocked it: read from the quota ledger
        only. No credentials involved."""
        block = app.state.quota.block()
        if not block:
            return None
        return {"until": block["until"], "kind": block["kind"], "seconds": int(block["remaining"])}

    def open_data(interactive=False):
        """interactive: a person is waiting, so fail after two short tries with a clear message
        instead of retrying for minutes (generation jobs keep the long retry)."""
        return OpenData(
            app.state.open_client,
            cache=app.state.disk_cache,
            contact=settings.open_data_contact,
            mb_limiter=app.state.mb_limiter,
            **({"max_attempts": 2, "max_pause": 3} if interactive else {}),
        )

    def open_doc(generation_id):
        doc = get_doc(generation_id)
        if doc.get("algorithm_version") != OPEN_ALGORITHM_VERSION:
            raise HTTPException(
                409,
                "This generation was made with the earlier Last.fm/Spotify algorithm and cannot "
                "be re-scored or refreshed. Create a new one.",
            )
        return doc

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        return templates.TemplateResponse(
            request=request,
            name="index.html",
            context={
                "csrf": app.state.csrf,
            },
        )

    @app.get("/api/status")
    async def status():
        return {
            "spotify_configured": bool(settings.spotify_client_id),
            "lastfm_configured": bool(settings.lastfm_api_key),
            "connected": bool(app.state.store.get("token")),
            "algorithm_version": ALGORITHM_VERSION,
            "open_algorithm_version": OPEN_ALGORITHM_VERSION,
            "spotify_block": spotify_block(),
            # Whether listen-count popularity is switched on. The token itself is never exposed.
            "listenbrainz_popularity": bool(settings.listenbrainz_token),
        }

    @app.post("/api/connect")
    async def connect():
        url = app.state.spotify.authorization_url()
        pending = app.state.store.get("oauth")
        response = JSONResponse({"url": url})
        response.set_cookie(
            "oauth_state",
            pending["state"],
            httponly=True,
            samesite="lax",
            max_age=600,
            path="/auth/callback",
        )
        return response

    @app.get("/auth/callback")
    async def callback(request: Request, code: str = "", state: str = "", error: str = ""):
        cookie = request.cookies.get("oauth_state", "")
        if error or not code or not cookie or not secrets.compare_digest(cookie, state):
            raise HTTPException(
                400, "Spotify login was cancelled or invalid. Return to the app and reconnect."
            )
        await app.state.spotify.callback(code, state)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie("oauth_state", path="/auth/callback")
        return response

    @app.post("/api/disconnect")
    async def disconnect():
        app.state.store.delete("token")
        app.state.store.clear_account_exports(settings.data_dir / "exports")
        app.state.registry.purge_spotify_derived()  # nothing learned through the Spotify API stays
        return {"connected": False}

    @app.get("/api/search")
    async def search(q: str, kind: str = "artist", artist_id: str = "", artist_name: str = ""):
        if kind not in {"artist", "track"} or not 1 <= len(q.strip()) <= 300:
            raise HTTPException(422, "Enter an artist/song name or Spotify link.")
        query = q
        if kind == "track" and artist_name and not q.startswith(("https://", "spotify:")):
            query = f'artist:"{artist_name.replace(chr(34), "")}" track:"{q.replace(chr(34), "")}"'
        results = await app.state.spotify.search(query, kind)
        if kind == "track" and artist_id:
            results = [t for t in results if artist_id in {a.id for a in t.artists} and t.playable]
        return [r.model_dump() for r in results]

    async def confirm_inputs(request):
        # Never treat browser-supplied names, availability or IDs as catalogue truth.
        for band in request.bands:
            if not band.artist.id.isalnum() or len(band.artist.id) != 22:
                raise ValueError("Select a valid Spotify artist.")
            band.artist = artist_from(
                await app.state.spotify.call("GET", f"/artists/{band.artist.id}")
            )
            confirmed = []
            for track in band.tracks:
                if not track.id.isalnum() or len(track.id) != 22:
                    raise ValueError("Select a valid Spotify track.")
                confirmed.append(
                    track_from(await app.state.spotify.call("GET", f"/tracks/{track.id}"))
                )
            band.tracks = confirmed
        return GenerationRequest.model_validate(request.model_dump())

    async def build(job_id, spec):
        job = app.state.jobs[job_id]

        def progress(message):
            job["message"] = message

        try:
            progress("Confirming your input recordings…")
            spec = await confirm_inputs(spec)
            # Catch impossible mandatory counts before making discovery requests.
            if spec.include_inputs:
                keys = {recording_key(t) for b in spec.bands for t in b.tracks}
                if len(keys) > spec.count:
                    raise ValueError(
                        f"Choose at least {len(keys)} songs or turn input inclusion off."
                    )
            async with asyncio.timeout(600):
                snapshot = await Discovery(app.state.spotify, app.state.lastfm).collect(
                    spec, progress
                )
            doc = {
                "request": spec.model_dump(),
                "snapshot": snapshot.model_dump(),
                "algorithm_version": ALGORITHM_VERSION,
                "export": {},
                "excluded": [],
                "edited": False,
                "tracks": [],
                "status": "shortage",
            }
            try:
                doc["tracks"] = select(spec, snapshot)
                doc["status"] = "ready"
            except ShortageError as exc:
                doc["shortage"] = {"message": str(exc), "available": exc.available}
            app.state.store.save(doc)
            job.update(status="complete", generation_id=doc["id"], message="Preview ready")
        except TimeoutError:
            job.update(
                status="failed",
                message="Discovery exceeded ten minutes. Try fewer seeds or retry later.",
            )
        except (ProviderError, ValueError) as exc:
            job.update(status="failed", message=str(exc))
        except Exception:
            logger.exception("Generation failed")
            job.update(
                status="failed", message="Generation failed unexpectedly. Check the server log."
            )

    @app.post("/api/generations", status_code=202)
    async def generate(spec: GenerationRequest):
        if any(j["status"] == "running" for j in app.state.jobs.values()):
            raise HTTPException(409, "A generation is already running. Wait for it to finish.")
        job_id = uuid4().hex
        app.state.jobs[job_id] = {"status": "running", "message": "Starting…"}
        task = asyncio.create_task(build(job_id, spec))
        app.state.tasks.add(task)
        task.add_done_callback(app.state.tasks.discard)
        return {"job_id": job_id}

    @app.get("/api/jobs/{job_id}")
    async def job(job_id: str):
        if job_id not in app.state.jobs:
            raise HTTPException(
                404, "Job not found. A server restart cancels unfinished generations."
            )
        return app.state.jobs[job_id]

    async def read_limited(request):
        """The request body, refusing anything over the recipe size cap (20 MB)."""
        if int(request.headers.get("content-length", "0") or 0) > MAX_BYTES:
            raise HTTPException(413, "The file is larger than 20 MB.")
        raw = b""
        async for chunk in request.stream():
            raw += chunk
            if len(raw) > MAX_BYTES:
                raise HTTPException(413, "The file is larger than 20 MB.")
        return raw

    # ---- developer page: replay a recipe (exists only with PLAYLIST_DEV=1) -------------------
    def dev_only():
        if not settings.dev:
            raise HTTPException(404, "Not found.")

    @app.get("/dev/replay", response_class=HTMLResponse)
    async def dev_replay_page(request: Request):
        dev_only()
        return templates.TemplateResponse(
            request=request, name="dev_replay.html", context={"csrf": app.state.csrf}
        )

    @app.get("/api/dev/generations")
    async def dev_generations():
        dev_only()
        return [g for g in app.state.store.recent() if g.get("kind") == "open"]

    @app.post("/api/dev/replay/upload")
    async def dev_upload(request: Request, allow_checksum_mismatch: int = 0):
        dev_only()
        raw = await read_limited(request)
        try:
            recipe, warnings = load_recipe(raw, bool(allow_checksum_mismatch))
        except RecipeError as exc:
            raise HTTPException(422, str(exc)) from None
        replays = app.state.__dict__.setdefault("replays", {})
        if len(replays) >= 5:
            replays.pop(next(iter(replays)))
        token = secrets.token_urlsafe(12)
        replays[token] = recipe
        return {
            "token": token,
            "warnings": warnings,
            "schema_ok": True,
            "checksums_ok": not warnings,
            "summary": {
                "title": recipe.request.title,
                "mode": recipe.request.mode,
                "seeds": [s.name for s in recipe.request.seeds],
                "rows": len(recipe.result.rows),
                "created_at": recipe.created_at,
                "app_version": recipe.app.version,
                "git_commit": recipe.app.git_commit[:10],
            },
        }

    def stored_recipe(token):
        recipe = app.state.__dict__.get("replays", {}).get(token)
        if recipe is None:
            raise HTTPException(404, "Upload the recipe again.")
        return recipe

    @app.post("/api/dev/replay/{token}/offline")
    async def dev_offline(token: str):
        dev_only()
        recipe = stored_recipe(token)
        report = await replay_offline(recipe)
        doc = report.pop("document")
        doc["replay_of"] = recipe.generation_id
        app.state.store.save(doc)
        return {**report, "generation_id": doc["id"]}

    @app.post("/api/dev/replay/{token}/fresh", status_code=202)
    async def dev_fresh(token: str):
        dev_only()
        recipe = stored_recipe(token)
        return start_job(recipe.request, replay_of=recipe.generation_id)

    @app.get("/api/dev/replay/{token}/compare/{generation_id}")
    async def dev_compare(token: str, generation_id: str):
        dev_only()
        recipe = stored_recipe(token)
        doc = get_doc(generation_id)
        saved = [r.model_dump() for r in recipe.result.rows]
        return replay_compare(saved, replay_rows(doc))

    # ---- recipe import (main UI): untrusted file -> summary -> load offline, or re-run fresh ----
    def imports():
        return app.state.__dict__.setdefault("imports", {})

    def stored_import(token):
        item = imports().get(token)
        if item is None:
            raise HTTPException(404, "Choose the recipe file again.")
        return item

    def import_gates(item, payload):
        """Checksum mismatch needs an explicit tick; an existing generation id needs keep-both."""
        if item["warnings"] and payload.get("accept_mismatch") is not True:
            raise HTTPException(409, "The checksums do not match. Tick the box to continue anyway.")
        original = item["recipe"].generation_id
        if original:
            try:
                app.state.store.generation(original)
            except KeyError:
                return
            if payload.get("keep_both") is not True:
                raise HTTPException(409, "A generation with this id already exists here. Tick 'keep both' to import a separate copy.")  # fmt: skip

    @app.post("/api/open/import")
    async def import_upload(request: Request):
        raw = await read_limited(request)
        try:
            recipe, warnings = load_recipe(raw, True)  # a mismatch is reported, never silent
        except RecipeError as exc:
            raise HTTPException(422, str(exc)) from None
        had_export = bool(recipe.export)
        recipe = clean_for_import(recipe)  # no Spotify ids, no export section, no lineage
        store = imports()
        if len(store) >= 5:
            store.pop(next(iter(store)))
        token = secrets.token_urlsafe(12)
        store[token] = {"recipe": recipe, "warnings": warnings}
        rows = recipe.result.rows
        exists = False
        if recipe.generation_id:
            try:
                app.state.store.generation(recipe.generation_id)
                exists = True
            except KeyError:
                pass
        here = app_info()
        return {
            "token": token,
            "summary": {
                "title": recipe.request.title,
                "mode": recipe.request.mode,
                "seeds": [s.name for s in recipe.request.seeds],
                "created_at": recipe.created_at,
                "app_version": recipe.app.version,
                "git_commit": recipe.app.git_commit[:10],
                "same_version": recipe.app.version == here.version and recipe.app.git_commit == here.git_commit,  # fmt: skip
                "selected": sum(1 for r in rows if not r.reserve),
                "locked": sum(1 for r in rows if r.locked),
                "reserves": sum(1 for r in rows if r.reserve),
                "edits": len(recipe.edits),
                "checksums_ok": not warnings,
                "checksum_warnings": warnings,
                "export_section_ignored": had_export,
                "duplicate_exists": exists,
            },
        }

    @app.post("/api/open/import/{token}/load")
    async def import_load(token: str, payload: dict):
        """(a) Load as a saved generation: re-score from the snapshot, no network. A new id is
        always used, so nothing existing is overwritten; `imported_from` keeps the original id."""
        item = stored_import(token)
        import_gates(item, payload)
        recipe = item["recipe"]
        report = await replay_offline(recipe)
        doc = report.pop("document")
        doc["imported_from"] = recipe.generation_id or "unknown"
        doc["export"] = {}
        doc.pop("id", None)
        app.state.store.save(doc)
        here = app_info()
        same = recipe.app.version == here.version and recipe.app.git_commit == here.git_commit
        return {
            "generation_id": doc["id"],
            "identical": report["identical"],
            "same_version": same,
            "differences": len(report["differences"]),
            "changed_rows": [
                {"position": d["position"], "was": (d["saved"] or {}).get("title"), "now": (d["now"] or {}).get("title")}  # fmt: skip
                for d in report["differences"][:10]
            ],
            "manual_edits": report["manual_edits"],
        }

    @app.post("/api/open/import/{token}/fresh", status_code=202)
    async def import_fresh(token: str, payload: dict):
        """(b) Re-run with fresh MusicBrainz and ListenBrainz data (never Spotify)."""
        item = stored_import(token)
        import_gates(item, payload)
        recipe = item["recipe"]
        return start_job(recipe.request, imported_from=recipe.generation_id or "unknown")

    @app.get("/api/open/import/{token}/compare/{generation_id}")
    async def import_compare(token: str, generation_id: str):
        """A short comparison: overlap, rows added and removed. (The detailed report is on
        /dev/replay.)"""
        recipe = stored_import(token)["recipe"]
        doc = get_doc(generation_id)
        c = replay_compare([r.model_dump() for r in recipe.result.rows], replay_rows(doc))
        label = lambda r: f"{r['artist']} - {r['title']}"  # noqa: E731
        return {
            "n": c["n"],
            "overlap_at_n": c["overlap_at_n"],
            "added": len(c["added"]),
            "removed": len(c["removed"]),
            "added_labels": [label(r) for r in c["added"][:10]],
            "removed_labels": [label(r) for r in c["removed"][:10]],
        }

    # ---- Spotify quota meter (reads our own ledger; never calls Spotify) ------------------------
    @app.get("/quota", response_class=HTMLResponse)
    async def quota_page(request: Request):
        return templates.TemplateResponse(
            request=request, name="quota.html", context={"csrf": app.state.csrf}
        )

    @app.get("/api/quota/state")
    async def quota_state():
        return app.state.quota.state()

    @app.get("/api/quota/forecast")
    async def quota_forecast():
        return {"forecast": app.state.quota.forecast()}

    @app.post("/api/quota/project")
    async def quota_project(payload: dict):
        planned = {}
        for group, value in (payload.get("planned") or {}).items():
            if group not in GROUPS:
                raise ValueError("Unknown group.")
            planned[group] = max(0, int(value))
        return app.state.quota.project(planned)

    @app.post("/api/quota/settings")
    async def quota_settings(payload: dict):
        app.state.quota.set_settings(payload)
        return app.state.quota.state()

    @app.post("/api/quota/manual")
    async def quota_manual(payload: dict):
        stamp = float(payload.get("ts") or time.time())
        app.state.quota.add_manual(
            stamp, str(payload.get("group", "")), payload.get("units"), str(payload.get("note", ""))
        )
        return app.state.quota.state()

    @app.get("/api/quota/ledger.csv")
    async def quota_csv():
        return Response(
            app.state.quota.csv(),
            media_type="text/csv",
            headers={"Content-Disposition": 'attachment; filename="spotify-quota-ledger.csv"'},
        )

    # ---- Spotify-free generation (MusicBrainz + ListenBrainz labs only) -----------------------
    @app.post("/api/open/resolve")
    async def open_resolve(payload: dict):
        query = str(payload.get("query", ""))
        if not 1 <= len(query.strip()) <= 300:
            raise HTTPException(422, "Enter an artist name or a Spotify/MusicBrainz link.")
        return await resolve_artist(open_data(interactive=True), query)

    @app.post("/api/open/resolve-song")
    async def open_resolve_song(payload: dict):
        query = str(payload.get("query", ""))
        if not 1 <= len(query.strip()) <= 300:
            raise HTTPException(422, "Enter a song name or a Spotify track link.")
        return await resolve_song(
            open_data(interactive=True),
            str(payload.get("artist_name", "")),
            str(payload.get("artist_mbid", "")),
            query,
        )

    def popularity(pacer=None):
        """ListenBrainz listens, only when LISTENBRAINZ_TOKEN is set in .env."""
        if not settings.listenbrainz_token:
            return None
        return ListenBrainzPopularity(
            app.state.open_client,
            settings.listenbrainz_token,
            cache=app.state.disk_cache,
            blocked_until=app.state.store.get("listenbrainz_block", 0),
            pacer=pacer,
        )

    async def build_open(job_id, spec, have=None, picks=None, replay_of=None, parent_id=None, imported_from=None):  # fmt: skip
        job = app.state.jobs[job_id]
        lb = LBApi(app.state.open_client, contact=settings.open_data_contact)
        pop = popularity(lb)
        try:
            async with asyncio.timeout(900):
                doc = await open_generate(
                    open_data(),
                    spec,
                    have=have,
                    picks_cache=picks,
                    progress=lambda m: job.update(message=m),
                    popularity=pop,
                    lb=lb,
                    registry=app.state.registry,
                )
            if pop is not None and pop.blocked_until > time.time():
                app.state.store.put("listenbrainz_block", pop.blocked_until)  # honour Retry-After
            if replay_of:
                doc["replay_of"] = replay_of
            if parent_id:  # a branch: one parent, and the picks that seeded it
                doc["parent_id"] = parent_id
                doc["branch"] = {"parent_id": parent_id, "picks": picks_of(spec)}
            if imported_from:
                doc["imported_from"] = imported_from
            app.state.store.save(doc)
            app.state.registry.record_generation(doc)
            job.update(status="complete", generation_id=doc["id"], message="Preview ready")
        except TimeoutError:
            job.update(status="failed", message="Generation exceeded fifteen minutes. Retry later.")
        except (ProviderError, ValueError) as exc:
            job.update(status="failed", message=str(exc))
        except Exception:
            logger.exception("Generation failed")
            job.update(status="failed", message="Generation failed unexpectedly. Check the log.")

    def picks_of(spec):
        return [
            {"artist_mbid": seed.mbid, "recording_mbids": [t.mbid for t in seed.songs if t.mbid]}
            for seed in spec.seeds
            if seed.mbid
        ]

    def start_job(spec, have=None, picks=None, replay_of=None, parent_id=None, imported_from=None):
        if any(j["status"] == "running" for j in app.state.jobs.values()):
            raise HTTPException(409, "A generation is already running. Wait for it to finish.")
        job_id = uuid4().hex
        app.state.jobs[job_id] = {"status": "running", "message": "Starting…"}
        task = asyncio.create_task(build_open(job_id, spec, have, picks, replay_of, parent_id, imported_from))  # fmt: skip
        app.state.tasks.add(task)
        task.add_done_callback(app.state.tasks.discard)
        return {"job_id": job_id}

    @app.post("/api/open/generations", status_code=202)
    async def open_generate_route(spec: OpenRequest, parent_id: str = ""):
        if parent_id:
            open_doc(parent_id)  # the parent must exist; it is never modified
        return start_job(spec, parent_id=parent_id or None)

    @app.post("/api/open/generations/{generation_id}/refresh", status_code=202)
    async def open_refresh(generation_id: str, spec: OpenRequest | None = None):
        """Network path: reuse the snapshot and fetch only what the new settings are missing."""
        doc = open_doc(generation_id)
        spec = spec or OpenRequest.model_validate(doc["request"])
        return start_job(
            spec,
            have=WalkData.model_validate(doc["snapshot"]["walk"]),
            picks=doc["snapshot"]["picks"],
        )

    @app.post("/api/open/generations/{generation_id}/rescore")
    async def open_rescore_route(generation_id: str, payload: dict):
        """Re-rank from the saved snapshot with NO network calls."""
        doc = open_doc(generation_id)
        allowed = {
            "mode",
            "gamma",
            "lam",
            "song_weight",
            "count",
            "length_mode",
            "ordering",
            "reserve_percent",
            "include_inputs",
            "seed",
            "title",
            "own_songs",
            "discount",
            "candidate_source",
            "sources",
            "source_weights",
            "support_bonus",
        }
        spec = OpenRequest.model_validate(
            doc["request"] | {k: v for k, v in payload.items() if k in allowed}
        )
        if spec.seeds != OpenRequest.model_validate(doc["request"]).seeds:
            raise ValueError("Seeds cannot change when re-scoring. Generate a new playlist.")
        new = await open_rescore(spec, doc["snapshot"])
        if spec.candidate_source != doc["request"].get("candidate_source", "auto"):
            new["snapshot"]["notices"].append(
                "Candidate source changes take effect on Refresh; this re-score reused the saved "
                "recordings."
            )
        new["reproduced_from"] = generation_id
        return app.state.store.save(new)

    @app.post("/api/open/generations/{generation_id}/edit")
    async def open_edit(generation_id: str, payload: dict):
        """remove | replace (the next reserve) | {rank, reserve_recording_mbid}: swap that exact
        reserve into the row's position; the swapped-out row becomes a reserve at the END. Ranks
        are renumbered, `edited` is set and each edit is recorded in `edits` (the recipe carries it;
        an offline replay re-scores from the snapshot and does not repeat edits). An exported
        (frozen) generation refuses all edits."""
        async with app.state.mutation_lock:
            doc = open_doc(generation_id)
            ensure_editable(doc)
            rows = doc["tracks"]
            target = next((r for r in rows if r["rank"] == payload.get("rank")), None)
            if target is None or target["locked"] or target["reserve"]:
                raise ValueError("Choose an unlocked recommendation to edit.")
            chosen = payload.get("reserve_recording_mbid")
            action = "swap" if chosen else payload.get("action")
            record = {"action": action, "rank": target["rank"], "out": target.get("recording_mbid")}
            if action == "swap":
                spare = next((r for r in rows if r["reserve"] and r.get("recording_mbid") == chosen), None)  # fmt: skip
                if spare is None:
                    raise ValueError("That song is not one of this generation's reserves.")
                position = rows.index(target)
                rows.remove(spare)
                spare["reserve"] = False
                rows[position] = spare
                target["reserve"] = True
                rows.append(target)  # the swapped-out row becomes the last reserve
                record["in"] = chosen
            elif action == "replace":
                spare = next((r for r in rows if r["reserve"]), None)
                if spare is None:
                    raise ValueError("No reserves are left to swap in.")
                position = rows.index(target)
                rows.remove(spare)
                spare["reserve"] = False
                rows[position] = spare  # the next reserve takes the replaced row's place
                record["in"] = spare.get("recording_mbid")
            elif action == "remove":
                if sum(1 for r in rows if not r["reserve"]) == 1:
                    raise ValueError("Keep at least one song.")
                rows.remove(target)
                doc["request"]["count"] = max(1, doc["request"]["count"] - 1)
            else:
                raise ValueError("Choose remove or replace.")
            for rank, row in enumerate(rows, 1):
                row["rank"] = rank
            doc["edited"] = True
            doc.setdefault("edits", []).append(record)
            return app.state.store.save(doc)

    # ---- branching: a new generation seeded from picks in an existing one ------------------------
    @app.post("/api/open/generations/{generation_id}/branch/prefill")
    async def branch_prefill(generation_id: str, payload: dict):
        """The request form for a branch, prefilled from the parent's settings. Seeds carry artist
        MBIDs (no ambiguity picker) and the picked recordings with their MBIDs and any THIRD-PARTY
        Spotify id (from the row or the registry; never one learned through Spotify). Creates and
        changes nothing."""
        doc = open_doc(generation_id)
        picks = payload.get("picks")
        if not isinstance(picks, list) or not 1 <= len(picks) <= 10:
            raise ValueError("Pick between 1 and 10 artists.")
        by_artist: dict = {}
        for row in doc["tracks"]:
            if row.get("artist_mbid"):
                by_artist.setdefault(row["artist_mbid"], []).append(row)
        seeds = []
        for pick in picks:
            mbid = str((pick or {}).get("artist_mbid", ""))
            rows = by_artist.get(mbid)
            if not rows:
                raise ValueError("An artist you picked is not part of this generation.")
            if any(s["mbid"] == mbid for s in seeds):
                raise ValueError("Pick each artist only once.")
            wanted = list(dict.fromkeys(str(m) for m in (pick.get("recording_mbids") or [])))
            if len(wanted) > 10:
                raise ValueError("Pick at most 10 songs per artist.")
            songs = []
            for m in wanted:
                row = next((r for r in rows if r.get("recording_mbid") == m), None)
                if row is None:
                    raise ValueError("A song you picked is not by that artist in this generation.")
                known = app.state.registry.best_id(m, kinds=("third-party",))
                songs.append(
                    {"title": row["title"][:200], "mbid": m, "spotify_id": row.get("spotify_id") or (known or {}).get("spotify_id")}  # fmt: skip
                )
            seeds.append({"name": rows[0]["artist"][:200], "mbid": mbid, "spotify_id": None, "songs": songs})  # fmt: skip
        n = app.state.store.children(generation_id) + 1
        suffix = " (branch)" if n == 1 else f" (branch {n})"
        parent_title = doc["request"].get("title") or "Untitled playlist"
        title = parent_title[: 100 - len(suffix)] + suffix
        request = OpenRequest.model_validate(doc["request"] | {"seeds": seeds, "title": title})
        return {"parent_id": generation_id, "request": request.model_dump(mode="json")}

    @app.post("/api/open/generations/{generation_id}/convert")
    async def open_convert(generation_id: str):
        doc = open_doc(generation_id)
        block = spotify_block()
        try:
            return await app.state.converter.convert(doc, search_cap=settings.spotify_search_cap)
        except NotImplementedError as exc:
            suffix = (
                f" Spotify is also blocked until {block['until']:.0f} (epoch)." if block else ""
            )
            raise HTTPException(501, str(exc) + suffix) from None

    @app.get("/api/generations")
    async def history():
        docs = app.state.store.recent()
        titles = {d["id"]: (d["request"] or {}).get("title") for d in docs}
        for d in docs:  # lineage: the parent's title, even when the parent is older than the list
            parent = d.get("parent_id")
            if parent and parent not in titles:
                try:
                    titles[parent] = get_doc(parent)["request"].get("title")
                except HTTPException:
                    titles[parent] = None
            d["parent_title"] = titles.get(parent) if parent else None
        return docs

    @app.get("/api/generations/{generation_id}")
    async def generation(generation_id: str):
        return get_doc(generation_id)

    @app.post("/api/generations/{generation_id}/reproduce")
    async def reproduce(generation_id: str, spec: GenerationRequest | None = None):
        original = get_doc(generation_id)
        if original["algorithm_version"] != ALGORITHM_VERSION:
            raise HTTPException(409, "This snapshot requires an older algorithm version.")
        if spec is None:
            if original["status"] == "ready" and not original["edited"]:
                doc = document(
                    GenerationRequest.model_validate(original["request"]),
                    Snapshot.model_validate(original["snapshot"]),
                )
            else:
                doc = copy.deepcopy(original)
                for field in ("id", "created_at"):
                    doc.pop(field, None)
                doc["export"] = {}
        else:
            if spec.model_dump()["bands"] != original["request"]["bands"]:
                raise ValueError(
                    "Keep the same input bands and songs when reusing a snapshot. Refresh to change inputs."
                )
            doc = document(spec, Snapshot.model_validate(original["snapshot"]))
        doc["reproduced_from"] = generation_id
        return app.state.store.save(doc)

    @app.post("/api/generations/{generation_id}/edit")
    async def edit(generation_id: str, request: Request):
        payload = await request.json()
        async with app.state.mutation_lock:
            doc = get_doc(generation_id)
            ensure_editable(doc)
            target = next(
                (r for r in doc["tracks"] if r["track"]["id"] == payload.get("track_id")), None
            )
            if target is None or target["locked"]:
                raise ValueError("Choose an unlocked recommendation to edit.")
            action = payload.get("action")
            if action not in {"remove", "replace"}:
                raise ValueError("Choose remove or replace.")
            if action == "remove" and len(doc["tracks"]) == 1:
                raise ValueError("Keep at least one song.")
            excluded = list(dict.fromkeys([*doc["excluded"], target["track"]["id"]]))
            if action == "replace":
                spec = GenerationRequest.model_validate(doc["request"])
                snapshot = Snapshot.model_validate(doc["snapshot"])
                kept = {recording_key(Track.model_validate(r["track"])) for r in doc["tracks"]}
                bands = {b.artist.id for b in spec.bands}
                target_outside = not bands.intersection(a["id"] for a in target["track"]["artists"])
                snapshot.candidates = [
                    c
                    for c in snapshot.candidates
                    if recording_key(c.track) not in kept
                    and c.track.id not in excluded
                    and (
                        spec.discovery_mode == "relevance"
                        or target_outside == (not bands.intersection(a.id for a in c.track.artists))
                    )
                ]
                single = spec.model_copy(
                    update={"count": 1, "include_inputs": False, "discovery_mode": "relevance"}
                )
                replacement = select(single, snapshot, excluded)[0]
                doc["tracks"][doc["tracks"].index(target)] = replacement
            else:
                doc["tracks"].remove(target)
                doc["request"]["count"] -= 1
            doc.update(excluded=excluded, edited=True)
            # Preserve chosen membership, but reapply the specified display order.
            from .recommendations import ordered

            by_id = {r["track"]["id"]: r for r in doc["tracks"]}
            doc["tracks"] = [
                by_id[t.id]
                for t in ordered(
                    [Track.model_validate(r["track"]) for r in doc["tracks"]],
                    GenerationRequest.model_validate(doc["request"]),
                )
            ]
            return app.state.store.save(doc)

    @app.post("/api/generations/{generation_id}/export")
    async def export(generation_id: str):
        async with app.state.mutation_lock:
            return await Exporter(app.state.store, app.state.spotify).save(get_doc(generation_id))

    @app.post("/api/generations/{generation_id}/recover")
    async def recover(generation_id: str, request: Request):
        payload = await request.json()
        async with app.state.mutation_lock:
            await Exporter(app.state.store, app.state.spotify).recover(
                get_doc(generation_id), payload.get("reference", "")
            )
        return {"status": "attached"}

    @app.post("/api/generations/{generation_id}/reset-export")
    async def reset_export(generation_id: str, request: Request):
        payload = await request.json()
        async with app.state.mutation_lock:
            doc = get_doc(generation_id)
            if (
                doc["export"].get("playlist_id")
                or payload.get("confirm_no_playlist") is not True
                or doc["export"].get("status") not in {"creating", "uncertain"}
            ):
                raise ValueError("Confirm that no playlist was created before resetting.")
            doc["export"] = {}
            app.state.store.save(doc)
        return {"status": "reset"}

    @app.get("/api/generations/{generation_id}/download/{format}")
    async def download(generation_id: str, format: str, include_export: int = 0):
        doc = get_doc(generation_id)
        if format == "json" and doc.get("kind") == "open":
            # The recipe: request, snapshot and result in one versioned file. Account and
            # playlist identifiers are left out unless include_export=1, and even then no
            # account fields are kept.
            recipe = build_recipe(
                doc,
                include_export=bool(include_export),
                token_present=bool(settings.listenbrainz_token),
            )
            content, media_type = (
                json.dumps(recipe, indent=2, ensure_ascii=False),
                "application/json",
            )
            format = "recipe.json"
        elif format == "json":
            content, media_type = json.dumps(doc, indent=2), "application/json"
        elif format == "csv" and doc.get("kind") == "open":
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow(
                [
                    "rank",
                    "reserve",
                    "locked",
                    "artist",
                    "title",
                    "recording_mbid",
                    "artist_mbid",
                    "source",
                    "proxy",
                    "score",
                    "listens",
                    "spotify_id",
                    "supported_by_seeds",
                    "supported_by_sources",
                    "flags",
                ]
            )

            def safe(s):
                return "'" + s if s.startswith(("=", "+", "-", "@")) else s

            for r in doc["tracks"]:
                writer.writerow(
                    [
                        r["rank"],
                        r["reserve"],
                        r["locked"],
                        safe(r["artist"]),
                        safe(r["title"]),
                        r["recording_mbid"] or "",
                        r["artist_mbid"] or "",
                        r["source"],
                        safe(r["proxy"]),
                        r["score"] if r["score"] is not None else "",
                        r.get("listens") or "",
                        r["spotify_id"] or "",
                        safe("; ".join(r.get("supported_by_seeds", []))),
                        "; ".join(r.get("supported_by_sources", [])),
                        safe("; ".join(r["flags"])),
                    ]
                )
            content, media_type = stream.getvalue(), "text/csv"
        elif format == "csv":
            stream = io.StringIO()
            writer = csv.writer(stream)
            writer.writerow(["position", "band", "song", "spotify_uri", "input", "explanation"])
            for i, row in enumerate(doc["tracks"], 1):
                t = row["track"]

                # Prevent spreadsheet formula execution from catalogue names.
                def safe(s):
                    return "'" + s if s.startswith(("=", "+", "-", "@")) else s

                writer.writerow(
                    [
                        i,
                        safe(", ".join(a["name"] for a in t["artists"])),
                        safe(t["name"]),
                        f"spotify:track:{t['id']}",
                        row["input"],
                        safe(row["explanation"]),
                    ]
                )
            content, media_type = stream.getvalue(), "text/csv"
        else:
            raise HTTPException(404, "Choose json or csv.")
        return Response(
            content,
            media_type=media_type,
            headers={
                "Content-Disposition": f'attachment; filename="playlist-{generation_id}.{format}"',
            },
        )

    # The callback origin is documented and must remain loopback-only in this personal app.
    if urlparse(settings.redirect_uri).hostname not in {"127.0.0.1", "::1"}:
        raise ValueError("Use a loopback IP address in SPOTIFY_REDIRECT_URI.")
    return app


app = create_app()
