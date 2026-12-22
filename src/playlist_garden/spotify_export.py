"""Export a generation to a private Spotify playlist (phase 1: service and CLI, no UI).

Spotify identifies tracks MusicBrainz and ListenBrainz already chose, and receives the playlist.
It never decides which songs are in a playlist or how they rank. Order of work:

  1. dry run (no HTTP at all)             what has an id, what needs a search, units, verdict
  2. assign ids, cheapest first           registry / the row's own id -> labs -> search -> drop
  3. verify ids against MusicBrainz       before ANY write
  4. create the playlist and fill it      private, named exactly as the title, no description

Only ids and outcome codes are saved. Spotify titles and durations are held in memory for the
run (so a person can judge search-resolved rows) and are never written to the registry, the
generation or the export file.
"""

import argparse
import asyncio
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime
from math import ceil
from pathlib import Path

from . import compliance
from .ailog import DOC, Refused, append_entry, stage_units
from .artists import credit_artist_mbids, equivalent_names
from .audit import classify, export_decision
from .export import Exporter
from .providers import ProviderError, ProviderQuotaExceeded
from .review import ReviewFiles
from .spotify_pick import Recording, candidate_from, pick

VERIFY = ("all", "exceptions", "off")
STOP_SHARE = 0.20  # more than this share of rows needing a substitute: stop and ask


class ExportStop(Exception):
    """The run needs a person's decision (the message says which)."""


@dataclass
class Item:
    row: dict
    id: str = ""
    how: str = ""  # registry | own | labs | search | user-link
    status: str = "unverified"
    chosen_by: str = ""
    passed: int = 0
    flags: list = field(default_factory=list)
    tag: str = ""  # '' | substituted | refill
    labels: dict = field(default_factory=dict)  # in memory only: Spotify labels for judging


def uri(spotify_id):
    return f"spotify:track:{spotify_id}"


def split_rows(doc):
    main = [r for r in doc["tracks"] if not r["reserve"]]
    reserves = [r for r in doc["tracks"] if r["reserve"]]
    return main, reserves


def parse_reserves(text):
    """'12:mbid,15:mbid' -> {12: 'mbid', 15: 'mbid'}"""
    out = {}
    for part in filter(None, (text or "").split(",")):
        rank, _, mbid = part.partition(":")
        if not rank.strip().isdigit() or not mbid.strip():
            raise ValueError(f"Use rank:recording-mbid pairs, got {part!r}.")
        out[int(rank)] = mbid.strip()
    return out


class SpotifyExport:
    def __init__(self, store, registry, data, spotify, settings, quota):
        self.store, self.registry, self.data = store, registry, data
        self.spotify, self.settings, self.quota = spotify, settings, quota
        self.meta_cache: dict = {}
        self.searches = 0
        self.strict_length = False  # --strict-length: an edit of another length is not accepted

    # --- 1. dry run: no HTTP at all ------------------------------------------------------------
    def dry_run(self, doc, reserves=None, no_refill=False, verify="all"):
        main, pool = split_rows(doc)
        reserves = reserves or {}
        known, need_labs, missing, no_mbid = [], [], [], []
        for r in main:
            mbid = r.get("recording_mbid")
            best = self.registry.best_id(mbid) if mbid else None
            if best or r.get("spotify_id"):
                known.append(r)
            elif not mbid:
                no_mbid.append(r)
            elif self.registry.is_missing(mbid):
                missing.append(r)
            else:
                need_labs.append(r)  # asks labs; the rest need a search
        to_verify = 0
        if verify != "off":
            for r in known:
                best = (
                    self.registry.best_id(r["recording_mbid"]) if r.get("recording_mbid") else None
                )
                if not best or best["status"] == "unverified":
                    to_verify += 1
        search = min(self.settings.spotify_search_cap, len(need_labs))
        writes = 1 + ceil(len(main) / 100)
        planned = {
            "search": search,
            "tracks": to_verify,
            "playlists-write": writes,
            "playlists-read": 1,
        }
        gate_info = self.quota.project_by_group(planned)
        return {
            "rows": len(main),
            "with_id": len(known),
            "ask_labs_then_search": len(need_labs),
            "known_missing": [self.label(r) for r in missing],
            "no_musicbrainz_id": [self.label(r) for r in no_mbid],
            "explicit_substitutions": {
                rank: mbid
                for rank, mbid in reserves.items()
                if any(r["rank"] == rank for r in main)
            },
            "reserves_with_id": sum(
                1
                for r in pool
                if r.get("recording_mbid")
                and (self.registry.best_id(r["recording_mbid"]) or r.get("spotify_id"))  # fmt: skip
            ),
            "refill": not no_refill,
            "planned_units": planned,
            "verdicts": {g: v["verdict"] for g, v in gate_info["groups"].items()},
            "total_verdict": gate_info["total"]["verdict"],
            "gate": gate_info["gate"],
            "blocked": bool(self.quota.block()),
        }

    @staticmethod
    def label(r):
        return {"rank": r["rank"], "artist": r["artist"], "title": r["title"], "mbid": r.get("recording_mbid")}  # fmt: skip

    # --- MusicBrainz facts about a recording ------------------------------------------------------
    async def meta(self, row):
        """-> Recording (title, artists, length, ISRCs) from MusicBrainz, cached in the registry."""
        mbid = row["recording_mbid"]
        if mbid in self.meta_cache:
            return self.meta_cache[mbid]
        known = self.registry.recording(mbid)
        if known and known["isrcs"] is not None and known["length_ms"] is not None:
            artists = [known["credit_name"]] if known["credit_name"] else [row["artist"]]
            rec = Recording(known["title"] or row["title"], artists, known["length_ms"] or None, known["isrcs"])  # fmt: skip
            rec.equivalents = await equivalent_names(self.data, known.get("artist_mbids") or [])
        else:
            found = await self.data.mb(f"recording/{mbid}", inc="isrcs+artist-credits")
            names = [c.get("name") or c["artist"]["name"] for c in found.get("artist-credit", []) if isinstance(c, dict)]  # fmt: skip
            rec = Recording(found.get("title") or row["title"], names or [row["artist"]], found.get("length"), found.get("isrcs") or [])  # fmt: skip
            amb = credit_artist_mbids(found)
            rec.equivalents = await equivalent_names(self.data, amb)
            self.registry.upsert_recording(mbid, title=rec.title, credit_name=names[0] if names else row["artist"], length_ms=rec.length_ms or 0, isrcs=rec.isrcs, artist_mbids=amb or None)  # fmt: skip
        self.meta_cache[mbid] = rec
        return rec

    # --- 2. id assignment -----------------------------------------------------------------------------
    def tier_a(self, item):
        r = item.row
        mbid = r.get("recording_mbid")
        best = self.registry.best_id(mbid) if mbid else None
        if best:
            item.id, item.how, item.status, item.chosen_by = best["spotify_id"], "registry", best["status"], best["chosen_by"]  # fmt: skip
        elif r.get("spotify_id"):
            item.id, item.how, item.status = r["spotify_id"], "own", "unverified"
        return bool(item.id)

    async def labs_fill(self, items):
        need = [i for i in items if not i.id and i.row.get("recording_mbid") and not self.registry.is_missing(i.row["recording_mbid"])]  # fmt: skip
        mbids = list(dict.fromkeys(i.row["recording_mbid"] for i in need))
        if not mbids:
            return
        found = dict(zip(mbids, await self.data.spotify_ids(mbids)))
        for i in need:
            ids = found.get(i.row["recording_mbid"]) or []
            if ids:
                i.id, i.how, i.status = sorted(ids)[0], "labs", "unverified"
                self.registry.set_map(i.row["recording_mbid"], i.id, "labs", "unverified")

    async def search(self, item):
        """Spotify search for the canonical recording; accept only a canonical-form pick."""
        if self.searches >= self.settings.spotify_search_cap:
            return False
        self.searches += 1
        rec = await self.meta(item.row)
        query = f'artist:"{rec.artists[0].replace(chr(34), "")}" track:"{rec.title.replace(chr(34), "")}"'
        result = await self.spotify.call("GET", "/search", params={"q": query, "type": "track", "limit": 10})  # fmt: skip
        cands = [c for d in result.get("tracks", {}).get("items", []) if (c := candidate_from(d))]
        chosen = pick(cands, rec, self.strict_length)
        mbid = item.row["recording_mbid"]
        if not chosen:
            self.registry.mark_missing(mbid)
            return False
        item.id, item.how, item.status = chosen.id, "search", chosen.level
        item.chosen_by, item.passed, item.flags = chosen.chosen_by, chosen.passed, list(chosen.flags)  # fmt: skip
        if chosen.level == "same-song-edit":
            item.flags.append("edit-variant")
        by_id = {c.id: c for c in cands}[chosen.id]
        item.labels = {"spotify": f"{', '.join(by_id.artists)} - {by_id.name} ({by_id.duration_ms // 1000}s)", "musicbrainz": f"{', '.join(rec.artists)} - {rec.title}"}  # fmt: skip
        self.registry.set_map(
            mbid, chosen.id, "search", chosen.level, chosen.chosen_by, chosen.passed
        )
        return True

    # --- 3. verification ---------------------------------------------------------------------------------
    async def verify(self, items, mode):
        """GET /tracks?ids= in batches of 50 (1 unit per id) for ids that were SUPPLIED (registry
        unverified, own, labs). Search-picked ids were already checked against MusicBrainz.
        -> items that failed (mismatch or unplayable)."""
        if mode == "off":
            return []
        todo = [i for i in items if i.id and i.how != "search" and i.status == "unverified"]
        if mode == "exceptions":
            seen, dup = set(), set()
            for i in items:
                (dup if i.id in seen else seen).add(i.id)
            todo = [i for i in todo if i.id in dup or any(m["status"] == "mismatch" for m in self.registry.maps(i.row["recording_mbid"]))]  # fmt: skip
        failed = []
        for start in range(0, len(todo), 50):
            batch = todo[start : start + 50]
            got = await self.spotify.call("GET", "/tracks", params={"ids": ",".join(i.id for i in batch)})  # fmt: skip
            by_id = {}
            for d in got.get("tracks", []):
                c = candidate_from(d or {})
                if c:
                    by_id[c.id] = c
                    if (d.get("linked_from") or {}).get("id"):
                        by_id[d["linked_from"]["id"]] = c  # relinked: judged by what it resolves to
            for i in batch:
                c, mbid = by_id.get(i.id), i.row["recording_mbid"]
                how = {"own": "labs", "registry": "labs"}.get(i.how, i.how)
                if c is None:
                    self.registry.set_map(mbid, i.id, how if how in ("labs", "search") else "labs", "mismatch")  # fmt: skip
                    failed.append(i)
                    continue
                rec = await self.meta(i.row)
                category = classify(c, rec, linked=c.id != i.id)
                decision = export_decision(category, c, rec, self.strict_length)
                if category == "unplayable":
                    self.registry.set_map(mbid, i.id, "labs", "unplayable")
                    failed.append(i)
                elif decision == "fail":
                    self.registry.set_map(mbid, i.id, "labs", "mismatch")
                    failed.append(i)
                else:
                    i.status = category if category in ("confirmed-isrc", "confirmed-metadata", "confirmed-credit-variant") else "same-song-edit"  # fmt: skip
                    if decision == "edit-variant" or category == "different-version":
                        i.flags = [*i.flags, "edit-variant"]
                    elif category == "confirmed-credit-variant":
                        i.flags = [*i.flags, "credit-variant"]
                    self.registry.set_map(mbid, i.id, how, i.status)
        return failed

    # --- resolve, substitute, refill ------------------------------------------------------------------
    async def resolve(self, doc, reserves=None, no_refill=False, verify="all", yes=False, strict_length=False):  # fmt: skip
        self.strict_length = strict_length
        main, pool = split_rows(doc)
        reserves = reserves or {}
        items = [Item(r) for r in main]
        spare = [Item(r) for r in pool if r.get("recording_mbid")]
        by_mbid = {s.row["recording_mbid"]: s for s in spare}
        for it in items + spare:
            self.tier_a(it)
        # explicit reserve choices replace the named rows
        for rank, mbid in reserves.items():
            if mbid not in by_mbid:
                raise ValueError(f"Reserve {mbid} is not one of this generation's reserves.")
            pos = next((k for k, it in enumerate(items) if it.row["rank"] == rank), None)
            if pos is None:
                raise ValueError(f"Rank {rank} is not one of the playlist rows.")
            chosen = by_mbid.pop(mbid)
            chosen.tag = "substituted"
            items[pos] = chosen
            spare = [s for s in spare if s is not chosen]
        await self.labs_fill([it for it in items + spare])
        drops = []

        async def next_spare():
            """The next reserve with an id; one without is searched only when none has an id."""
            for s in spare:
                if s.id and not self.registry.is_missing(s.row["recording_mbid"]):
                    spare.remove(s)
                    return s
            for s in list(spare):
                if not s.id and self.searches < self.settings.spotify_search_cap:
                    if await self.search(s):
                        spare.remove(s)
                        return s
                    spare.remove(s)
            return None

        order = sorted(range(len(items)), key=lambda k: (not items[k].row["locked"], items[k].row["rank"]))  # fmt: skip
        for k in order:  # locked inputs first, then by rank, while the search cap lasts
            it = items[k]
            if it.id:
                continue
            if it.row.get("recording_mbid") and not self.registry.is_missing(it.row["recording_mbid"]):  # fmt: skip
                if await self.search(it):
                    continue
            drops.append({"rank": it.row["rank"], "mbid": it.row.get("recording_mbid"), "reason": "no-spotify-match" if it.row.get("recording_mbid") else "no-musicbrainz-id"})  # fmt: skip
            items[k] = None
        final = []
        for k, it in enumerate(items):
            if it is None:
                sub = None if no_refill else await next_spare()
                if sub:
                    sub.tag = "refill"
                    final.append(sub)
                continue
            final.append(it)
        verified_failed = await self.verify(final, verify)
        for bad in verified_failed:
            pos = final.index(bad)
            drops.append({"rank": bad.row["rank"], "mbid": bad.row["recording_mbid"], "reason": "failed-verification"})  # fmt: skip
            sub = None if no_refill else await next_spare()
            while sub and (await self.verify([sub], verify)):
                drops.append({"rank": sub.row["rank"], "mbid": sub.row["recording_mbid"], "reason": "failed-verification"})  # fmt: skip
                sub = await next_spare()
            if sub:
                sub.tag = "refill"
                final[pos] = sub
            else:
                final[pos] = None
        final = [f for f in final if f]
        main_ranks = {r["rank"] for r in main}
        affected = sum(1 for d in drops if d["rank"] in main_ranks) + sum(1 for f in final if f.tag == "substituted")  # fmt: skip
        share = affected / max(1, len(main))
        if share > STOP_SHARE and not yes:
            raise ExportStop(f"{share:.0%} of the rows need a substitute or were dropped (more than {STOP_SHARE:.0%}). Review the plan, then run again with --yes.")  # fmt: skip
        self.registry.touch([f.row["recording_mbid"] for f in final if f.row.get("recording_mbid")])
        return final, drops

    # --- 4. create and fill ------------------------------------------------------------------------------
    async def run(self, doc, reserves=None, no_refill=False, verify="all", yes=False, strict_length=False):  # fmt: skip
        """Resolve, verify, then write. Spotify-derived ids and the playlist link are kept ONLY in
        the encrypted export record (and the registry); the generation document gets status and
        codes, never an id or link."""
        gid = doc["id"]
        private = self.store.export_record(gid)
        public = doc.setdefault("export", {})
        title = doc["request"]["title"]
        if not title.strip():
            raise ValueError("Enter a playlist title first.")
        started = datetime.now().timestamp()
        if private.get("status") in {"creating", "uncertain"} and not private.get("playlist_id"):
            raise ProviderError("Spotify may have created the playlist before the connection failed. Check Spotify, attach its link (recover), or reset the attempt.")  # fmt: skip

        def persist():
            self.store.save_export_record(gid, private)
            public.update(status=private.get("status"), unblock_ts=private.get("unblock_ts"))
            self.store.save(doc)

        try:
            if private.get("status") not in ("resolved", "writing", "paused-quota") or "rows" not in private:  # fmt: skip
                final, drops = await self.resolve(doc, reserves, no_refill, verify, yes, strict_length)
                private.update(
                    status="resolved",
                    rows=[
                        {
                            "rank": f.row["rank"],
                            "mbid": f.row.get("recording_mbid"),
                            "spotify_id": f.id,
                            "how": f.how,
                            "status": f.status,
                            "chosen_by": f.chosen_by,
                            "passed": f.passed,
                            "flags": f.flags,
                            "tag": f.tag,
                        }
                        for f in final
                    ],  # fmt: skip
                    dropped=drops,
                )
                public["dropped"] = drops  # reason codes and MBIDs only
                public["rows"] = [{k: r[k] for k in ("rank", "mbid", "how", "status", "chosen_by", "passed", "flags", "tag")} for r in private["rows"]]  # fmt: skip
                self.labels = {f.row.get("recording_mbid"): f.labels for f in final if f.labels}
                persist()
            uris = [uri(r["spotify_id"]) for r in private["rows"]]
            await Exporter(self.store, self.spotify).write(doc, title, uris, state=private, persist=persist)  # fmt: skip
        except ProviderQuotaExceeded as exc:
            private["status"] = "paused-quota" if "rows" in private else "quota-stopped"
            private["unblock_ts"] = datetime.now().timestamp() + exc.retry_after
            persist()
            raise
        private["status"] = "complete"
        private["summary"] = self.summary(private, started)
        public["summary"] = {k: v for k, v in private["summary"].items() if k not in ("playlist_url", "search_resolved")}  # fmt: skip
        persist()
        return private

    def summary(self, state, started):
        rows = state["rows"]
        by_how = {}
        for r in rows:
            by_how[r["how"]] = by_how.get(r["how"], 0) + 1
        units = {}
        for r in self.quota.rows(since=started):
            if r["counted"]:
                units[r["grp"]] = units.get(r["grp"], 0) + r["units"]
        return {
            "playlist_url": state.get("url"),
            "rows": len(rows),
            "resolved_by": by_how,
            "searched": self.searches,
            "dropped": len(state.get("dropped", [])),
            "refilled": sum(1 for r in rows if r["tag"] == "refill"),
            "substituted": sum(1 for r in rows if r["tag"] == "substituted"),
            "edit_variant": sum(1 for r in rows if "edit-variant" in (r.get("flags") or [])),
            "units_by_group": units,
            "search_resolved": [
                {k: r[k] for k in ("rank", "mbid", "chosen_by", "status", "passed", "flags")}
                for r in rows
                if r["how"] == "search"
            ],  # fmt: skip
        }


def write_result(data_dir, store, doc):
    """The per-row result (with Spotify ids) is kept ENCRYPTED: it is Spotify-derived."""
    path = Path(data_dir) / "exports"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    out = path / f"{doc['id']}.enc"
    out.write_text(store.vault.encrypt(json.dumps({"generation_id": doc["id"], "export": store.export_record(doc["id"])})))  # fmt: skip
    os.chmod(out, 0o600)
    return out


def gate_or_refuse(info, yes, force):
    """The quota gate: known safe / probably fits go; uncertain needs --yes; likely exceeds needs
    --force; an active block is always refused."""
    if info["blocked"]:
        raise ExportStop("Spotify is blocked right now. Nothing was sent.")
    verdict = info["gate"]
    if verdict == "likely exceeds" and not force:
        raise ExportStop(
            "The meter says this likely exceeds the quota. Use --force to go on anyway."
        )
    if verdict == "uncertain" and not (yes or force):
        raise ExportStop("The meter is uncertain about this plan (nothing proven for the planned groups). Use --yes to go on.")  # fmt: skip


async def cli(args):
    import httpx

    from .config import Settings
    from .open_data import DiskCache, Metrics, OpenData, RateLimiter
    from .providers import Spotify
    from .quota import Quota
    from .registry import Registry
    from .secure import Vault
    from .store import Store

    settings = Settings.load()
    store = Store(settings.data_dir, Vault(settings.key_file))
    doc = store.generation(args.generation_id)
    if doc.get("kind") != "open":
        print("Only open-data generations can be exported.")
        return 2
    registry = Registry(store, settings.spotify_data_ttl_days)
    quota = Quota.open(settings.data_dir)
    reserves = parse_reserves(args.reserves)
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        cache = DiskCache(settings.data_dir / "musicbrainz_cache.sqlite3")
        data = OpenData(client, Metrics(), cache=cache, contact=settings.open_data_contact, mb_limiter=RateLimiter(1.05))  # fmt: skip
        spotify = Spotify(settings, store, client, quota=quota, live_only=True)
        service = SpotifyExport(store, registry, data, spotify, settings, quota)
        info = service.dry_run(doc, reserves, args.no_refill, args.verify)
        print(json.dumps(info, indent=1, default=str))
        if args.dry_run:
            return 0
        results = compliance.check(settings, store, registry, quota, DOC)
        if compliance.critical_failures(results):
            print(compliance.report(settings, results))
            print("Refused: compliance-check has a critical FAIL. Nothing was sent.")
            return 2
        if not store.get("token"):
            print("Not connected: use Connect Spotify in the app first. Nothing was sent.")
            return 2
        quota.default_source = "stage-5"
        try:
            gate_or_refuse(info, args.yes, args.force)
            os.environ["ALLOW_LIVE_SPOTIFY"] = "1"  # for this run only
            state = await service.run(doc, reserves, args.no_refill, args.verify, args.yes, getattr(args, "strict_length", False))  # fmt: skip
        except ExportStop as exc:
            print(f"Stopped: {exc}")
            return 3
        except ProviderQuotaExceeded as exc:
            print(f"Spotify quota reached. State kept; try again after {datetime.fromtimestamp(datetime.now().timestamp() + exc.retry_after):%Y-%m-%d %H:%M}.")  # fmt: skip
            return 4
        finally:
            os.environ.pop("ALLOW_LIVE_SPOTIFY", None)
        print_summary(state, service)
        labels = [f"rank {r['rank']}: MB: {service.labels.get(r['mbid'], {}).get('musicbrainz', '')} | Spotify: {service.labels.get(r['mbid'], {}).get('spotify', '')}" for r in state['summary']['search_resolved']]  # fmt: skip
        ReviewFiles(settings.data_dir, store.vault, settings.review_file_ttl_hours).write(f"export-{doc['id'][:8]}", f"playlist: {state.get('url')}\n" + "\n".join(labels))  # fmt: skip
        try:
            append_entry("live Spotify export (stage 5)", "automatic entry by export --confirm", "5", stage_units(quota, "5", datetime.now(UTC).strftime("%Y-%m-%d")))  # fmt: skip
        except Refused as exc:
            print("log entry refused:", exc)
        print(
            "Encrypted result saved (view with: pixi run review show):",
            write_result(settings.data_dir, store, doc).name,
        )
    return 0


def print_summary(state, service):
    s = state["summary"]
    print("\nPlaylist created (private). The link is in the ENCRYPTED export record: pixi run review show export-<id>")  # fmt: skip
    print(f"rows {s['rows']}; resolved by {s['resolved_by']}; searched {s['searched']}; dropped {s['dropped']}; refilled {s['refilled']}; substituted {s['substituted']}; edit-variant {s.get('edit_variant', 0)}")  # fmt: skip
    print("units by group:", s["units_by_group"])
    for r in s["search_resolved"]:  # codes and MBIDs only; labels go to the encrypted review file
        print(f"  search-resolved rank {r['rank']} ({r['mbid']}): {r['chosen_by']} / {r['status']} / {r['passed']} passed {r['flags']}")  # fmt: skip
    for d in state.get("dropped", []):
        print(f"  dropped rank {d['rank']}: {d['reason']}")


def main(argv=None):
    ap = argparse.ArgumentParser(prog="export")
    ap.add_argument("generation_id")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--confirm", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--verify", choices=VERIFY, default="all")
    ap.add_argument("--reserves", default="")
    ap.add_argument("--no-refill", action="store_true")
    ap.add_argument("--strict-length", action="store_true", help="do not accept an edit of another length (default: accepted and counted as edit-variant)")  # fmt: skip
    return asyncio.run(cli(ap.parse_args(argv)))


if __name__ == "__main__":
    sys.exit(main())
