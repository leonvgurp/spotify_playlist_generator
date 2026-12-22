"""Staged live checks against Spotify. NEVER run on their own initiative: one authorisation
("go stage N") is one stage, and each prints only ok/status and ledger counts.

  pixi run spotify-stage 1 --plan     show what would be called and the planned units (no HTTP)
  pixi run spotify-stage 1            run it (needs: login token, no block, meter not 'likely exceeds')

Stages: 1 GET /me (1 unit, prints ok/status only) · 2 GET /tracks with 3 ids from the audit sample
(3 units) · 3 three searches that need a canonical-form pick (3 units) · 4 create a private
3-track test playlist (about 2-4 units) · 5 the full export of a generation you name (after its
dry run) · audit (see scripts/spotify_id_audit.py).

Output rule: only counts, statuses, units, outcome codes and MusicBrainz MBIDs: no tokens, account
identifiers, Spotify titles, artist names, durations, ISRCs, ids, links or response bodies. Anything
labelled goes to an encrypted review file for the owner (pixi run review show). Every run first
checks compliance-check (critical FAIL = refuse) and afterwards appends its own log entry to
docs/ai-tool-disclosure.md.
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import compliance
from .ailog import DOC, Refused, append_entry, stage_units
from .providers import ProviderError, ProviderQuotaExceeded
from .review import ReviewFiles
from .secure import Vault

TEST_NAME = "Playlist Garden test (safe to delete)"
PLANS = {
    "1": ("GET /me", {"me": 1}),
    "2": ("GET /tracks?ids=<3 ids from the audit sample>", {"tracks": 3}),
    "3": ("3 x GET /search (recordings needing a canonical-form pick)", {"search": 3}),
    "4": (
        f"POST /me/playlists + POST /playlists/<id>/items + GET /playlists/<id>/items ('{TEST_NAME}', private, 3 tracks)",
        {"playlists-write": 2, "playlists-read": 1},
    ),  # fmt: skip
}


class NullStore:
    """Stage 4 writes no generation: the exporter's save() goes nowhere."""

    def save(self, doc):
        return doc


def sample(data_dir, registry=None):
    """Audit-sample items as dicts. The file holds MBIDs and strata only; the ids (third-party:
    from labs or MusicBrainz) are looked up in the registry in memory."""
    path = Path(data_dir) / "audit" / "sample.json"
    if not path.exists():
        raise ProviderError("No audit sample yet: run scripts/spotify_id_audit.py sample first (it needs no Spotify).")  # fmt: skip
    out = []
    for item in json.loads(path.read_text())["items"]:
        row = dict(item)
        if registry is not None:
            maps = [m for m in registry.maps(item["mbid"]) if m["source_kind"] == "third-party" and m["spotify_id"]]  # fmt: skip
            row["spotify_id"] = maps[0]["spotify_id"] if maps else None
            known = registry.recording(item["mbid"]) or {}
            row.update(title=known.get("title"), artists=[known.get("credit_name")] if known.get("credit_name") else [], length_ms=known.get("length_ms") or None, isrcs=known.get("isrcs") or [])  # fmt: skip
        out.append(row)
    return out


async def main_async(args):
    import httpx

    from .config import Settings
    from .providers import Spotify
    from .quota import Quota
    from .registry import Registry
    from .store import Store

    settings = Settings.load()
    store = Store(settings.data_dir, Vault(settings.key_file))
    registry = Registry(store, settings.spotify_data_ttl_days)
    quota = Quota.open(settings.data_dir)
    stage = args.stage
    if stage == "5":
        return await stage_five(args)
    if stage == "audit-recheck":
        from . import audit_recheck

        todo = audit_recheck.items(settings.data_dir, registry)
        name = f"GET /tracks?ids=<{len(todo)} round-1 ids that were not confirmed> (one request)"
        units = {"tracks": len(todo)}
        if len(todo) > audit_recheck.MAX_IDS:
            print(f"Refused: {len(todo)} ids is more than one request. Nothing was sent.")
            return 3
    else:
        name, units = PLANS[stage]
    info = quota.project_by_group(units)
    print(f"Stage {stage}: {name}")
    print("planned units:", units, "| verdicts:", {g: v["verdict"] for g, v in info["groups"].items()}, "| gate:", info["gate"])  # fmt: skip
    if args.plan:
        return 0
    results = compliance.check(settings, store, registry, quota, DOC)
    if compliance.critical_failures(results):
        print(compliance.report(settings, results))
        print("Refused: compliance-check has a critical FAIL. Nothing was sent.")
        return 3
    if not store.get("token"):
        print("Not connected: use Connect Spotify in the app first. Nothing was sent.")
        return 2
    if quota.block() or info["gate"] in ("likely exceeds", "blocked"):
        print(f"Refused: the meter says '{info['gate']}'. Nothing was sent.")
        return 3
    if info["gate"] == "uncertain" and not (args.yes or args.force):
        print("Refused: the meter is uncertain about this plan (nothing proven for the planned group). Run again with --yes. Nothing was sent.")  # fmt: skip
        return 3
    quota.default_source = f"stage-{stage}"
    started = datetime.now().timestamp()
    os.environ["ALLOW_LIVE_SPOTIFY"] = "1"  # this run only
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            spotify = Spotify(settings, store, client, quota=quota, live_only=True)
            expected = await run_stage(stage, args, spotify, settings, registry, store, todo if stage == "audit-recheck" else None)
    except ProviderQuotaExceeded as exc:
        print(f"Stopped: quota reached. Do not retry; unblock about {datetime.fromtimestamp(datetime.now().timestamp() + exc.retry_after):%Y-%m-%d %H:%M}.")  # fmt: skip
        return 4
    except ProviderError as exc:
        print(f"Stopped on an error: {exc}")
        return 4
    finally:
        os.environ.pop("ALLOW_LIVE_SPOTIFY", None)
    rows = quota.rows(since=started)
    actual = {}
    for r in rows:
        actual[r["grp"]] = actual.get(r["grp"], 0) + 1
    bad = [r for r in rows if r["status"] in (0, 401, 403, 429) or r["status"] >= 500]
    print("ledger rows by group:", actual, "| expected requests:", expected)
    try:
        append_entry(f"live Spotify stage {stage}", "automatic entry by spotify-stage", stage, stage_units(quota, stage, datetime.now(UTC).strftime("%Y-%m-%d")))  # fmt: skip
    except Refused as exc:
        print("log entry refused:", exc)
    if bad or sum(actual.values()) != expected:
        print("STOP: the ledger does not match, or a request failed:", [(r["method"], r["path"], r["status"]) for r in bad])  # fmt: skip
        return 5
    print("OK: ledger matches the plan.")
    return 0


async def stage_five(args):
    """The full export of one named generation: the dry run first, then the export itself."""
    from . import spotify_export

    if not args.generation:
        print("Name the generation: pixi run spotify-stage 5 --generation <id> [--plan]")
        return 2
    ns = argparse.Namespace(generation_id=args.generation, dry_run=args.plan, confirm=not args.plan, yes=args.yes, force=args.force, verify="all", reserves="", no_refill=False, strict_length=False)  # fmt: skip
    return await spotify_export.cli(ns)


async def run_stage(stage, args, spotify, settings, registry, store, todo=None):
    from .export import Exporter
    from .spotify_pick import Recording, candidate_from, pick

    if stage == "audit-recheck":
        import httpx

        from . import audit_recheck
        from .open_data import DiskCache, Metrics, OpenData, RateLimiter

        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as mb_client:
            cache = DiskCache(settings.data_dir / "musicbrainz_cache.sqlite3")
            data = OpenData(mb_client, Metrics(), cache=cache, contact=settings.open_data_contact, mb_limiter=RateLimiter(1.05))  # fmt: skip
            return await audit_recheck.recheck(todo, spotify, registry, data, store, settings)
    items = [] if stage == "1" else sample(settings.data_dir, registry)
    if stage == "1":
        await spotify.call("GET", "/me")  # body never read or printed
        print("GET /me: ok")
        return 1
    if stage == "2":
        ids = [i["spotify_id"] for i in items if i.get("spotify_id")][:3]
        got = await spotify.call("GET", "/tracks", params={"ids": ",".join(ids)})
        tracks = got.get("tracks", [])
        print(f"GET /tracks: {len(tracks)} of {len(ids)} returned; null entries {sum(1 for t in tracks if not t)}")  # fmt: skip
        return 1
    if stage == "3":
        needing = [
            i for i in items if not i.get("spotify_id") and i.get("title") and i.get("artists")
        ][:3]
        labels = []
        for n, i in enumerate(needing, 1):
            rec = Recording(i["title"], i["artists"], i.get("length_ms"), i.get("isrcs") or [])
            q = f'artist:"{rec.artists[0]}" track:"{rec.title}"'.replace("\n", " ")
            res = await spotify.call("GET", "/search", params={"q": q, "type": "track", "limit": 10})  # fmt: skip
            cands = [c for d in res.get("tracks", {}).get("items", []) if (c := candidate_from(d))]
            chosen = pick(cands, rec)
            line = f"search {n}: {len(cands)} candidates; " + (f"pick {chosen.chosen_by} / {chosen.level} / {chosen.passed} passed {chosen.flags}" if chosen else "nothing passed (would drop)")  # fmt: skip
            if chosen:  # the labels go to an encrypted review file for the owner, never to stdout
                by = {c.id: c for c in cands}[chosen.id]
                labels.append(f"search {n}: MB: {', '.join(rec.artists)} - {rec.title} | Spotify: {', '.join(by.artists)} - {by.name} ({by.duration_ms // 1000}s)")  # fmt: skip
            print(line)
        if labels:
            ReviewFiles(settings.data_dir, store.vault, settings.review_file_ttl_hours).write("stage-3", "\n".join(labels))  # fmt: skip
            print("labelled detail saved ENCRYPTED: pixi run review show stage-3 (interactive terminal only)")  # fmt: skip
        return len(needing)
    if stage == "4":
        ids = [i["spotify_id"] for i in items if i.get("spotify_id")][:3]
        doc = {"id": "stage4", "export": {}, "request": {"title": TEST_NAME}}
        state = await Exporter(NullStore(), spotify).write(doc, TEST_NAME, [f"spotify:track:{i}" for i in ids])  # fmt: skip
        ReviewFiles(settings.data_dir, store.vault, settings.review_file_ttl_hours).write("stage-4", f"test playlist: {state.get('url')}")  # fmt: skip
        print("test playlist created (private); its link is in the ENCRYPTED review file: pixi run review show stage-4")  # fmt: skip
        return 3
    raise ProviderError("Unknown stage.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="spotify-stage")
    ap.add_argument("stage", choices=["1", "2", "3", "4", "5", "audit", "audit-recheck"])
    ap.add_argument("--plan", action="store_true", help="show the plan and units; no HTTP")
    ap.add_argument("--generation", default="", help="stage 5: the generation id")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    if args.stage == "audit":
        print("Run: pixi run python scripts/spotify_id_audit.py live  (after your 'go audit')")
        return 0
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
