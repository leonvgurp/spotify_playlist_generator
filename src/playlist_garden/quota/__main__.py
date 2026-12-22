"""python -m playlist_garden.quota status | project | import-log | export"""

import argparse
import sys
from datetime import datetime

from . import incident
from .ledger import Quota


def when(ts):
    return datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M %Z") if ts else "never"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="quota")
    ap.add_argument("--data-dir", default="data")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    pr = sub.add_parser("project")
    for g in (
        "search",
        "tracks",
        "artists",
        "albums",
        "playlists-write",
        "playlists-read",
        "me",
        "other",
    ):
        pr.add_argument(f"--{g}", type=int, default=0)
    il = sub.add_parser("import-log")
    il.add_argument("--bench-dir", default="data/benchmark")
    il.add_argument("--store", default="data/playlist.sqlite3")
    il.add_argument("--block-until", type=float, default=None)
    sub.add_parser("export")
    args = ap.parse_args(argv)
    q = Quota.open(args.data_dir)
    if args.cmd == "status":
        s = q.state()
        b = s["block"]
        print("Spotify:", f"BLOCKED ({b['kind']}) until {when(b['until'])}" if b else "not blocked")
        print(
            f"window {s['window_hours']:g} h (ASSUMED window, type unknown); units now {s['units_in_window']:g}"
        )
        for g in s["groups"]:
            if g["calls"] or g["last_ts"]:
                print(
                    f"  {g['group']:16} {g['units']:8g} units {g['calls']:5d} calls  last status {g['last_status']}"
                )
        print("highest reached without error:", f"{s['high_water']['value']:g}", "(approximate)" if s["high_water"]["approximate"] else "")  # fmt: skip
        c = s["ceiling"]
        print(
            "ceiling:",
            f"{c['lower']:g} to {c['upper']:g} ({c['confidence']})" if c else "none known yet",
        )
        print(f"working limit: {s['working_limit']:g} (margin {s['margin']:.0%})")
        print(s["hypothesis"]["verdict"])
    elif args.cmd == "project":
        names = (
            "search",
            "tracks",
            "artists",
            "albums",
            "playlists-write",
            "playlists-read",
            "me",
            "other",
        )
        planned = {g: getattr(args, g.replace("-", "_")) for g in names}
        planned = {g: n for g, n in planned.items() if n}
        out = q.project(planned)
        print(
            f"verdict: {out['verdict']}"
            + (" (rests on approximate imported data)" if out["approximate"] else "")
        )
        print(f"now {out['now_units']:g} + planned {out['planned_units']:g} + export reserve held {out['reserve_held']:g} = {out['projected']:g}")  # fmt: skip
        print(f"highest reached {out['high_water']:g}; working limit {out['working_limit']:g}")
        print("earliest it fits:", when(out["earliest_fit"]) if out["earliest_fit"] else "not until usage ages out further")  # fmt: skip
    elif args.cmd == "import-log":
        r = incident.import_log(q, args.bench_dir, args.store, args.block_until)
        print(f"added {r['rows_added']} rows (idempotent); trip at {when(r['trip_ts'])}, block until {when(r['block_until'])}")  # fmt: skip
        for g, (lo, hi) in r["per_group"].items():
            print(f"  {g}: {lo:g} to {hi:g} units (approximate, an undercount)")
        print(f"  trip interval: {r['lower']:g} to {r['upper']:g}")
    elif args.cmd == "export":
        sys.stdout.write(q.csv())


if __name__ == "__main__":
    main()
