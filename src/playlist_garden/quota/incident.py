"""Reconstruct the 17 Dec 2026 incident from the benchmark logs. Approximate, an UNDERCOUNT.

Sources: data/benchmark/*.jsonl (per-run Spotify call counts by endpoint; `verified` counts the
tracks looked up in batches) and the stored block (`block_until`, with Retry-After about 83,406 s).
Unlogged calls (prepare runs, bake-offs, interactive use) are missing, so the counted usage is a
LOWER bound on what Spotify saw. If the window is about 24 h this makes the trip's lower bound
(and so the ceiling) too low: the safe direction.
"""

import glob
import json
import os
import sqlite3
from datetime import datetime, timedelta

LABEL = "incident-2026-12-17"
RETRY_AFTER = 83406.0
PER_CALL_CAP = 50  # most ids one GET /tracks takes


def stored_block_until(store_path):
    """`until` of the old spotify_block record, read straight from the store file."""
    if not os.path.exists(store_path):
        return None
    db = sqlite3.connect(f"file:{store_path}?mode=ro", uri=True)
    try:
        row = db.execute("SELECT value FROM kv WHERE key='spotify_block'").fetchone()
    except sqlite3.Error:
        return None
    finally:
        db.close()
    return json.loads(row[0]).get("until") if row else None


def dated_lines(path):
    """(timestamp, record) for every logged run in a file, dated from its time-of-day sequence.

    Each record carries only `at` (HH:MM:SS). A time earlier than the one before it means a new
    day. The file's modification date is the LAST day, and earlier days count back from it."""
    records = []
    for line in open(path):
        try:
            d = json.loads(line)
        except ValueError:
            continue
        if d.get("at"):
            records.append(d)
    index, previous, days = 0, None, []
    for d in records:
        clock = datetime.strptime(d["at"], "%H:%M:%S").time()
        if previous is not None and clock < previous:
            index += 1
        previous = clock
        days.append(index)
    last = datetime.fromtimestamp(os.path.getmtime(path)).date()
    out = []
    for d, n in zip(records, days):
        day = last - timedelta(days=index - n)
        out.append((datetime.combine(day, datetime.strptime(d["at"], "%H:%M:%S").time()).timestamp(), d))  # fmt: skip
    return out


def log_rows(bench_dir):
    """Yield dicts: file, ts, group, path, calls, min, max, note."""
    for path in sorted(glob.glob(os.path.join(bench_dir, "*.jsonl"))):
        for ts, d in dated_lines(path):
            spot = {k: v.get("calls", 0) for k, v in d.get("sources", {}).items() if k.startswith("spotify")}  # fmt: skip
            if not spot:
                continue
            counts = d.get("funnel", {}).get("counts", {})
            for source, calls in spot.items():
                if source in ("spotify", "spotify:search"):
                    yield {"file": os.path.basename(path), "ts": ts, "group": "search", "path": "/search",
                           "calls": calls, "min": calls, "max": calls, "note": "search calls from the run log"}  # fmt: skip
                elif source == "spotify:tracks":
                    verified = counts.get("verified", calls)
                    yield {"file": os.path.basename(path), "ts": ts, "group": "tracks", "path": "/tracks",
                           "calls": calls, "min": max(calls, verified), "max": calls * PER_CALL_CAP,
                           "note": f"{calls} batched lookups; {verified} tracks verified (min), 50 ids per call (max)"}  # fmt: skip


def import_log(
    quota, bench_dir="data/benchmark", store_path="data/playlist.sqlite3", block_until=None
):
    """Idempotent. Returns a report dict (rows, per-group min/max, trip)."""
    block_until = block_until or stored_block_until(store_path)
    if not block_until:
        raise ValueError("No block time known: pass --block-until (epoch seconds).")
    if quota._get("incident_dating") != 2:
        # Rows imported before the dating fix used the file date for every run: drop and redo.
        quota.db.execute("DELETE FROM ledger WHERE key LIKE ?", (LABEL + ":%",))
        quota.db.execute("DELETE FROM trips WHERE key=?", (LABEL,))
        quota._put("incident_dating", 2)
    rows = list(log_rows(bench_dir))
    # block_until - Retry-After is only good to a few minutes (the block time was entered by
    # hand), and no request can have been accepted after the trip, so never place it earlier
    # than the last logged request.
    trip_ts = max(block_until - RETRY_AFTER, max((r["ts"] for r in rows), default=0) + 1)
    window = quota.settings()["window_hours"] * 3600
    per = {}
    count = 0
    for r in rows:
        key = f"{LABEL}:{r['file']}:{r['ts']:.0f}:{r['group']}"
        exists = quota.db.execute("SELECT 1 FROM ledger WHERE key=?", (key,)).fetchone()
        if not exists:
            quota.record("GET", r["path"], items=r["calls"], status=200, source="log-import", now=r["ts"], units_max=float(r["max"]), approx=True, note="approximate: " + r["note"], key=key)  # fmt: skip
            quota.db.execute(
                "UPDATE ledger SET units=?, units_max=? WHERE key=?",
                (float(r["min"]), float(r["max"]), key),
            )
            count += 1
        if trip_ts - window < r["ts"] <= trip_ts:
            lo, hi = per.get(r["group"], (0.0, 0.0))
            per[r["group"]] = (lo + r["min"], hi + r["max"])
    lo_total = sum(v[0] for v in per.values())
    hi_total = sum(v[1] for v in per.values())
    if not quota.db.execute("SELECT 1 FROM trips WHERE key=?", (LABEL,)).fetchone():
        quota.db.execute(
            "INSERT INTO trips (ts, grp, lower, upper, retry_after, unblock_ts, confidence, source,"
            " label, note, key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (trip_ts, "unknown", lo_total, hi_total + 1, block_until - trip_ts, block_until, "approximate",
             "log-import", LABEL + " (probable quota)",
             "Reason unknown (429 body not logged). Counted usage is an UNDERCOUNT.", LABEL),
        )  # fmt: skip
        quota.db.execute(
            "INSERT OR IGNORE INTO ledger (ts, method, path, grp, items, units, units_max, status, reason,"
            " retry_after, counted, uncertain, rule, assumed, source, approx, note, key)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (trip_ts, "GET", "(first 429, endpoint unknown)", "unknown", 1, 0, 0, 429, "(unknown: probable quota)",
             RETRY_AFTER, 0, 0, "not counted", 1, "log-import", 1, "approximate: reconstructed time", LABEL + ":429"),
        )  # fmt: skip
    quota.db.commit()
    return {"rows_added": count, "trip_ts": trip_ts, "block_until": block_until, "per_group": per,
            "lower": lo_total, "upper": hi_total + 1}  # fmt: skip
