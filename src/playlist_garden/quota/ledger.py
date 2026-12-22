"""The quota ledger: one SQLite file (data/quota.sqlite3), one row per Spotify request.

Standard library only. Holds no URLs with ids, no tokens, no request or response bodies: just
method, path template, group, counts, status, the 429 reason and Retry-After.
"""

import asyncio
import csv
import io
import json
import os
import sqlite3
import time
from contextlib import asynccontextmanager

from . import estimate
from .units import DEFAULTS, GROUPS, count_items, group_of, is_auth, template, units_for

HOUR = 3600.0
SCHEMA = """
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, method TEXT, path TEXT, grp TEXT, items INTEGER,
  units REAL, units_max REAL, status INTEGER, reason TEXT, retry_after REAL, counted INTEGER,
  uncertain INTEGER, rule TEXT, assumed INTEGER, source TEXT, approx INTEGER,
  rate10 INTEGER, rate60 INTEGER, note TEXT, key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ledger_ts ON ledger(ts);
CREATE TABLE IF NOT EXISTS trips (
  id INTEGER PRIMARY KEY, ts REAL, grp TEXT, lower REAL, upper REAL, retry_after REAL,
  unblock_ts REAL, confidence TEXT, source TEXT, label TEXT, note TEXT, key TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS kv (name TEXT PRIMARY KEY, value TEXT);
"""
COLUMNS = [
    "ts", "method", "path", "grp", "items", "units", "units_max", "status", "reason",
    "retry_after", "counted", "uncertain", "rule", "assumed", "source", "approx", "rate10",
    "rate60", "note", "key",
]  # fmt: skip
SOURCES = ("app", "script", "manual", "log-import")


class Blocked(Exception):
    """Spotify said stop: nothing may be sent until `until` (epoch seconds)."""

    def __init__(self, until, kind, reason=""):
        self.until, self.kind, self.reason = until, kind, reason
        super().__init__(f"Spotify is blocked ({kind}) until {until:.0f}")


class Pacer:
    """Client-side pacing: at most `rate` request starts per second and `n` in flight."""

    def __init__(self, rate, n):
        self.rate, self.n = max(0.1, rate), max(1, int(n))
        self._sem = asyncio.Semaphore(self.n)
        self._lock = asyncio.Lock()
        self._next = 0.0

    @asynccontextmanager
    async def slot(self):
        async with self._sem:
            async with self._lock:
                wait = self._next - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                self._next = time.monotonic() + 1.0 / self.rate
            yield


class Quota:
    def __init__(self, path, clock=time.time):
        self.path, self.clock = path, clock
        self.db = sqlite3.connect(path, timeout=10, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()
        os.chmod(path, 0o600)
        self.default_source = "app"
        self._pacer = None

    @classmethod
    def open(cls, data_dir, **kw):
        os.makedirs(data_dir, mode=0o700, exist_ok=True)
        return cls(os.path.join(str(data_dir), "quota.sqlite3"), **kw)

    # --- key/value, settings, block ---------------------------------------------------------
    def _get(self, name, default=None):
        row = self.db.execute("SELECT value FROM kv WHERE name=?", (name,)).fetchone()
        return json.loads(row["value"]) if row else default

    def _put(self, name, value):
        self.db.execute("INSERT OR REPLACE INTO kv VALUES (?, ?)", (name, json.dumps(value)))
        self.db.commit()

    def settings(self):
        return {**DEFAULTS, **self._get("settings", {})}

    def set_settings(self, changes):
        current = self.settings()
        for key, value in changes.items():
            if key not in DEFAULTS:
                raise ValueError(f"Unknown setting: {key}")
            kind = type(DEFAULTS[key])
            if kind is bool:
                value = bool(value)
            elif key == "playlist_items":
                if value not in ("per_request", "per_item"):
                    raise ValueError("playlist_items must be per_request or per_item.")
            else:
                value = kind(value)
            current[key] = value
        if not 0.1 <= current["window_hours"] <= 24 * 30:
            raise ValueError("The window must be between 0.1 hours and 30 days.")
        if not 0 <= current["margin"] < 1:
            raise ValueError("The margin must be from 0 to below 1.")
        if current["export_reserve"] < 0 or current["rate_per_s"] <= 0 or current["in_flight"] < 1:
            raise ValueError("Reserve, pacing and in-flight limits must be positive.")
        self._put("settings", {k: current[k] for k in DEFAULTS})
        self._pacer = None
        return current

    def block(self, now=None):
        b = self._get("block")
        now = self.clock() if now is None else now
        if b and b["until"] > now:
            return {**b, "remaining": b["until"] - now}
        return None

    def set_block(self, until, kind, reason=""):
        old = self._get("block") or {}
        if until > old.get("until", 0):
            self._put("block", {"until": until, "kind": kind, "reason": reason})

    def import_legacy_block(self, record):
        """Adopt the old `spotify_block` store record once; later calls do nothing."""
        if self._get("legacy_block_imported"):
            return False
        self._put("legacy_block_imported", True)
        if record and record.get("until", 0) > self.clock():
            self.set_block(record["until"], record.get("kind", "quota"), record.get("reason", ""))
            return True
        return False

    # --- guard, pacing, record --------------------------------------------------------------
    def guard(self, method="GET", path="/", items=1, now=None):
        """Refuse while blocked. Over-budget requests are NOT refused: see `project`."""
        b = self.block(now)
        if b:
            raise Blocked(b["until"], b["kind"], b.get("reason", ""))

    def slot(self):
        if self._pacer is None:
            s = self.settings()
            self._pacer = Pacer(s["rate_per_s"], s["in_flight"])
        return self._pacer.slot()

    def record(
        self, method, path, items=1, status=0, reason="", retry_after=None, uncertain=False,
        source=None, now=None, params=None, json_body=None, units_max=None, approx=False,
        note="", key=None,
    ):  # fmt: skip
        """Add one row. `path` may be a full URL; ids and queries are stripped. A timeout is
        status 0: counted, flagged uncertain. A 429 is never counted."""
        now = self.clock() if now is None else now
        auth = is_auth(path)
        tpl = template(path)
        group = group_of(method, tpl, auth)
        if params is not None or json_body is not None:
            items = count_items(params, json_body)
        settings = self.settings()
        units, rule, assumed = units_for(method, tpl, group, items, settings)
        counted = status != 429
        uncertain = bool(uncertain or status == 0)
        rate10 = rate60 = None
        if status == 429:
            rate10, rate60 = (
                self.db.execute(
                    "SELECT COUNT(*) FROM ledger WHERE ts>=? AND ts<=?", (now - w, now)
                ).fetchone()[0]
                for w in (10, 60)
            )
        before = self._u(now, settings["window_hours"] * HOUR)
        row = (
            now, method.upper(), tpl, group, items, units, units_max if units_max is not None else units,
            status, reason or "", retry_after, int(counted), int(uncertain), rule, int(assumed),
            source or self.default_source, int(approx), rate10, rate60, note, key,
        )  # fmt: skip
        self.db.execute(
            f"INSERT INTO ledger ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})", row
        )
        if status == 429 and reason == "QUOTA_EXCEEDED":
            unblock = now + (retry_after or 0)
            self.db.execute(
                "INSERT INTO trips (ts, grp, lower, upper, retry_after, unblock_ts, confidence,"
                " source, label, note) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (now, group, before, before + units, retry_after, unblock, "measured",
                 source or self.default_source, "quota trip", ""),
            )  # fmt: skip
            self.set_block(unblock, "quota", reason)
        self.db.commit()
        return dict(zip(COLUMNS, row))

    def add_manual(self, ts, group, units, note=""):
        if group not in GROUPS:
            raise ValueError("Choose one of the known groups.")
        units = float(units)
        if not 0 < units <= 100000:
            raise ValueError("Units must be above 0.")
        self.db.execute(
            f"INSERT INTO ledger ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
            (ts, "MANUAL", "(outside this app)", group, int(units), units, units, 200, "", None,
             1, 0, "entered by hand", 0, "manual", 0, None, None, note[:200], None),
        )  # fmt: skip
        self.db.commit()

    # --- reading ----------------------------------------------------------------------------
    def rows(self, since=None):
        sql = "SELECT * FROM ledger" + (" WHERE ts>=?" if since else "") + " ORDER BY ts, id"
        return [dict(r) for r in self.db.execute(sql, (since,) if since else ())]

    def trips(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM trips ORDER BY ts")]

    def _u(self, t, window):
        row = self.db.execute(
            "SELECT COALESCE(SUM(units),0) FROM ledger WHERE counted=1 AND ts>? AND ts<=?",
            (t - window, t),
        ).fetchone()
        return row[0]

    def _all(self):
        return self.rows(), self.trips(), self.settings()

    def state(self, now=None):
        now = self.clock() if now is None else now
        rows, trips, s = self._all()
        window = s["window_hours"] * HOUR
        hw, hw_at, hw_approx = estimate.high_water(rows, window)
        ceil = estimate.ceiling(trips)
        working, margin = estimate.limits(hw, ceil, s)
        series, _ = estimate.history(rows, s, now)
        series_calls, _ = estimate.history([dict(r, one=1.0) for r in rows], s, now, key="one")
        groups = []
        for g in GROUPS:
            mine = [r for r in rows if r["grp"] == g]
            in_window = [r for r in mine if r["counted"] and now - window < r["ts"] <= now]
            last = max(mine, key=lambda r: r["ts"], default=None)
            groups.append(
                {
                    "group": g,
                    "units": sum(r["units"] for r in in_window),
                    "calls": len(in_window),
                    "last_status": last["status"] if last else None,
                    "last_ts": last["ts"] if last else None,
                    "peak_rate": peak_rate(mine),
                }
            )
        events = [r for r in rows if r["status"] == 429 and r["ts"] >= now - 48 * HOUR]
        recent = sorted(trips, key=lambda t: -t["ts"])[:20]
        plain = [r for r in rows if r["status"] == 429 and r["reason"] != "QUOTA_EXCEEDED"]
        total_units = estimate.Series(rows).u(now, window)
        return {
            "now": now,
            "block": self.block(now),
            "settings": s,
            "window_hours": s["window_hours"],
            "units_in_window": total_units,
            "calls_in_window": sum(
                1 for r in rows if r["counted"] and now - window < r["ts"] <= now
            ),
            "high_water": {"value": hw, "at": hw_at, "approximate": hw_approx},
            "ceiling": ceil,
            "margin": margin,
            "working_limit": working,
            "export_reserve": s["export_reserve"],
            "groups": groups,
            "history": series,
            "history_calls": series_calls,
            "events": [
                {
                    "ts": r["ts"],
                    "kind": "quota" if r["reason"] == "QUOTA_EXCEEDED" else "rate",
                    "reason": r["reason"],
                    "retry_after": r["retry_after"],
                    "approx": bool(r["approx"]),
                }
                for r in events
            ],  # fmt: skip
            "trips": [
                {
                    k: t[k]
                    for k in (
                        "ts",
                        "grp",
                        "lower",
                        "upper",
                        "retry_after",
                        "unblock_ts",
                        "confidence",
                        "label",
                    )
                }
                for t in recent
            ],  # fmt: skip
            "rates": {
                "peak_per_s": peak_rate(rows),
                "before_plain_429": [
                    {
                        "ts": r["ts"],
                        "last_10s": r["rate10"],
                        "last_60s": r["rate60"],
                        "retry_after": r["retry_after"],
                    }
                    for r in plain[-10:]
                ],  # fmt: skip
                "pacing_assumption": f"{s['rate_per_s']:g} requests/s, {s['in_flight']} in flight (assumed)",
            },
            "hypothesis": estimate.hypothesis(rows, trips, s),
            "unit_rules": sorted({(r["rule"], bool(r["assumed"])) for r in rows if r["rule"]}),
            "summary": summary(total_units, hw, hw_approx, ceil, working, margin, self.block(now)),
        }

    def project(self, units_by_group, now=None):
        now = self.clock() if now is None else now
        rows, trips, s = self._all()
        out = estimate.project(rows, trips, s, units_by_group, now)
        b = self.block(now)
        if b:
            out["verdict"] = "blocked"
            out["blocked_until"] = b["until"]
        return out

    def project_by_group(self, units_by_group, now=None):
        """Per-group verdicts plus the whole-account one; `gate` is the worst of them."""
        now = self.clock() if now is None else now
        rows, trips, s = self._all()
        planned = {g: float(u) for g, u in units_by_group.items() if u}
        groups = estimate.project_groups(rows, trips, s, planned, now)
        total = self.project(planned, now)
        gate = estimate.worst([g["verdict"] for g in groups.values()] + [total["verdict"]])
        return {"groups": groups, "total": total, "gate": gate}

    def forecast(self, now=None):
        now = self.clock() if now is None else now
        rows, _, s = self._all()
        return estimate.forecast(rows, s, now)

    def csv(self):
        out = io.StringIO()
        w = csv.writer(out)
        w.writerow(COLUMNS)
        for r in self.rows():
            w.writerow(["'" + str(r[c]) if str(r[c]).startswith(("=", "+", "-", "@")) and c == "note" else ("" if r[c] is None else r[c]) for c in COLUMNS])  # fmt: skip
        return out.getvalue()


def peak_rate(rows):
    """Most requests started within any one second."""
    times = sorted(r["ts"] for r in rows)
    best, lo = 0, 0
    for hi, t in enumerate(times):
        while t - times[lo] >= 1.0:
            lo += 1
        best = max(best, hi - lo + 1)
    return best


def summary(units, hw, hw_approx, ceil, working, margin, block):
    parts = [f"Counted units in the (assumed) window now: {units:g}."]
    parts.append(
        f"Highest reached with every request accepted: {hw:g}"
        + (" (depends on approximate imported rows)." if hw_approx else ".")
    )
    if ceil:
        parts.append(
            f"Ceiling: between {ceil['lower']:g} and {ceil['upper']:g} units"
            f" ({ceil['confidence']})."
        )
        parts.append(f"Working limit: {working:g} (margin {margin:.0%}).")
        if hw > ceil["lower"]:
            parts.append(
                "Note: more was reached without error than the ceiling's lower bound, so the "
                "window length or an approximate row is wrong; treat the markers as unreliable."
            )
    else:
        parts.append(f"No quota error recorded yet, so the working limit is {working:g}: never plan beyond what was proven.")  # fmt: skip
    if block:
        parts.append(f"Blocked ({block['kind']}) for another {int(block['remaining'])} seconds.")
    return " ".join(parts)
