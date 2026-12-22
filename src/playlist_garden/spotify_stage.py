"""Staged live checks against Spotify. NEVER run on their own initiative: one authorisation
("go stage N") is one stage, and each prints only ok/status and ledger counts.

  pixi run spotify-stage 1 --plan     show what would be called and the planned units (no HTTP)
  pixi run spotify-stage 1            run it (needs: login token, no block, meter not 'likely exceeds')

Stages: 1 GET /me (1 unit, prints ok/status only) · 2 GET /tracks with 3 ids from the audit sample
(3 units) · 3 three searches that need a canonical-form pick (3 units) · 4 create a private
3-track test playlist (about 2-4 units) · 5 the full export of a generation you name (after its
dry run) · audit (see scripts/spotify_id_audit.py).

Output rule: no tokens, no account identifiers, no response bodies. Spotify titles are printed
only with --show-labels, which you run yourself (Spotify's Terms do not allow feeding Spotify
Content to AI development tools).
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from pathlib import Path

from .providers import ProviderError, ProviderQuotaExceeded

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


def sample(data_dir):
    path = Path(data_dir) / "audit" / "sample.json"
    if not path.exists():
        raise ProviderError("No audit sample yet: run scripts/spotify_id_audit.py first (it needs no Spotify).")  # fmt: skip
    return json.loads(path.read_text())["items"]


async def main_async(args):
    import httpx

    from .config import Settings
    from .providers import Spotify
    from .quota import Quota
    from .store import Store

    settings = Settings.load()
    store = Store(settings.data_dir)
    quota = Quota.open(settings.data_dir)
    stage = args.stage
    if stage == "5":
        return await stage_five(args)
    name, units = PLANS[stage]
    info = quota.project_by_group(units)
    print(f"Stage {stage}: {name}")
    print("planned units:", units, "| verdicts:", {g: v["verdict"] for g, v in info["groups"].items()}, "| gate:", info["gate"])  # fmt: skip
    if args.plan:
        return 0
    if not store.get("token"):
        print("Not connected: use Connect Spotify in the app first. Nothing was sent.")
        return 2
    if quota.block() or info["gate"] in ("likely exceeds", "blocked"):
        print(f"Refused: the meter says '{info['gate']}'. Nothing was sent.")
        return 3
    started = datetime.now().timestamp()
    os.environ["ALLOW_LIVE_SPOTIFY"] = "1"  # this run only
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
            spotify = Spotify(settings, store, client, quota=quota, live_only=True)
            expected = await run_stage(stage, args, spotify, settings)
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
    ns = argparse.Namespace(generation_id=args.generation, dry_run=args.plan, confirm=not args.plan, yes=args.yes, force=args.force, verify="all", reserves="", no_refill=False, show_labels=args.show_labels)  # fmt: skip
    return await spotify_export.cli(ns)


async def run_stage(stage, args, spotify, settings):
    from .export import Exporter
    from .spotify_pick import Recording, candidate_from, pick

    items = [] if stage == "1" else sample(settings.data_dir)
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
        needing = [i for i in items if not i.get("spotify_id") and i.get("title")][:3]
        for n, i in enumerate(needing, 1):
            rec = Recording(i["title"], i["artists"], i.get("length_ms"), i.get("isrcs") or [])
            q = f'artist:"{rec.artists[0]}" track:"{rec.title}"'.replace("\n", " ")
            res = await spotify.call("GET", "/search", params={"q": q, "type": "track", "limit": 10})  # fmt: skip
            cands = [c for d in res.get("tracks", {}).get("items", []) if (c := candidate_from(d))]
            chosen = pick(cands, rec)
            line = f"search {n}: {len(cands)} candidates; " + (f"pick {chosen.chosen_by} / {chosen.level} / {chosen.passed} passed {chosen.flags}" if chosen else "nothing passed (would drop)")  # fmt: skip
            if args.show_labels and chosen:
                by = {c.id: c for c in cands}[chosen.id]
                line += f"  MB: {', '.join(rec.artists)} - {rec.title} | Spotify: {', '.join(by.artists)} - {by.name} ({by.duration_ms // 1000}s)"  # fmt: skip
            print(line)
        return len(needing)
    if stage == "4":
        ids = [i["spotify_id"] for i in items if i.get("spotify_id")][:3]
        doc = {"id": "stage4", "export": {}, "request": {"title": TEST_NAME}}
        state = await Exporter(NullStore(), spotify).write(doc, TEST_NAME, [f"spotify:track:{i}" for i in ids])  # fmt: skip
        print("test playlist created (private):", state.get("url"))
        return 3
    raise ProviderError("Unknown stage.")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="spotify-stage")
    ap.add_argument("stage", choices=["1", "2", "3", "4", "5", "audit"])
    ap.add_argument("--plan", action="store_true", help="show the plan and units; no HTTP")
    ap.add_argument("--generation", default="", help="stage 5: the generation id")
    ap.add_argument("--show-labels", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--force", action="store_true")
    args = ap.parse_args(argv)
    if args.stage == "audit":
        print("Run: pixi run python scripts/spotify_id_audit.py live  (after your 'go audit')")
        return 0
    return asyncio.run(main_async(args))


if __name__ == "__main__":
    sys.exit(main())
