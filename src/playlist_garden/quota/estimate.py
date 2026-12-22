"""The estimator: bounds from our own ledger, never guesses. Pure functions on rows.

U(t) = counted units in (t - W, t]. Spotify documents no quota size or window, so:
  high_water    highest U(t) reached while every request was accepted (proven safe)
  ceiling       the lowest trip lower bound (the quota lies in [U(t*), U(t*) + u))
  working_limit (ceiling or high_water) * (1 - margin); margin 0 when only high_water is known
"""

from bisect import bisect_right
from datetime import UTC, datetime, timedelta

HOUR = 3600.0


class Series:
    """Prefix sums over counted rows for fast U(t), total or for one group."""

    def __init__(self, rows, key="units", group=None):
        picked = sorted(
            (r["ts"], r[key] or 0.0)
            for r in rows
            if r["counted"] and (group is None or r["grp"] == group)
        )
        self.t = [t for t, _ in picked]
        self.cum = [0.0]
        for _, u in picked:
            self.cum.append(self.cum[-1] + u)

    def upto(self, t):
        return self.cum[bisect_right(self.t, t)]

    def u(self, t, window):
        return self.upto(t) - self.upto(t - window)


def accepted(row):
    """Spotify answered it with something other than 429 (a timeout proves nothing)."""
    return row["counted"] and not row["uncertain"] and row["status"] not in (0, 429)


def high_water(rows, window, key="units"):
    """-> (value, at, depends_on_approximate_rows)."""
    series = Series(rows, key)
    best, at = 0.0, None
    for r in rows:
        if not accepted(r) and r["source"] != "manual":
            continue
        value = series.u(r["ts"], window)
        if value > best:
            best, at = value, r["ts"]
    approx = False
    if at is not None:
        approx = any(r["approx"] and at - window < r["ts"] <= at for r in rows if r["counted"])
    return best, at, approx


def ceiling(trips):
    """The lowest trip lower bound, with its interval and confidence."""
    if not trips:
        return None
    t = min(trips, key=lambda t: t["lower"])
    return {
        "lower": t["lower"],
        "upper": t["upper"],
        "confidence": t["confidence"],
        "trip_ts": t["ts"],
        "group": t["grp"],
    }


def limits(hw, ceil, settings):
    margin = settings["margin"] if ceil else 0.0
    base = ceil["lower"] if ceil else hw
    working = base * (1 - margin)
    # What was proven safe stays plannable, so the limit never drops below it (unless the
    # proof itself exceeds the ceiling, which only approximate data can cause).
    working = max(working, min(hw, ceil["lower"] if ceil else hw))
    return working, margin


def verdict(projected, hw, ceil, working, blocked=False):
    if blocked:
        return "blocked"
    if projected <= hw:
        return "known safe"
    if ceil and projected >= ceil["lower"]:
        return "likely exceeds"
    if ceil and projected <= working:
        return "probably fits"
    return "uncertain"


def project(rows, trips, settings, planned, now):
    """Would a planned run (units by group) fit? projected = U(now) + planned + the unspent
    export reserve, because the reserve may only be spent on playlist writes."""
    window = settings["window_hours"] * HOUR
    series = Series(rows)
    used = series.u(now, window)
    total = float(sum(planned.values()))
    writes = float(planned.get("playlists-write", 0))
    reserve_held = max(0.0, settings["export_reserve"] - writes)
    projected = used + total + reserve_held
    hw, _, hw_approx = high_water(rows, window)
    ceil = ceiling(trips)
    working, _ = limits(hw, ceil, settings)
    threshold = working if ceil else hw
    out = {
        "now_units": used,
        "planned_units": total,
        "reserve_held": reserve_held,
        "projected": projected,
        "verdict": verdict(projected, hw, ceil, working),
        "high_water": hw,
        "working_limit": working,
        "earliest_fit": None,
        "approximate": bool(hw_approx or (ceil and ceil["confidence"] == "approximate")),
    }
    if out["verdict"] in ("known safe", "probably fits"):
        out["earliest_fit"] = now
    else:
        need = threshold - total - reserve_held  # usage must fall to this level
        if need >= 0:
            leave = sorted(
                {r["ts"] + window for r in rows if r["counted"] and r["ts"] + window > now}
            )
            for t in [now, *leave]:  # U(t) only falls at the moments a unit leaves the window
                if series.u(t, window) <= need + 1e-9:
                    out["earliest_fit"] = t
                    break
    return out


def forecast(rows, settings, now, step=900):
    """U(t) for the next W hours if no new request is sent."""
    window = settings["window_hours"] * HOUR
    series = Series(rows)
    t, out = now, []
    while t <= now + window:
        out.append([t, series.u(t, window)])
        t += step
    return out


def history(rows, settings, now, hours=48, step=300, key="units"):
    window = settings["window_hours"] * HOUR
    series = Series(rows, key)
    per = {g: Series(rows, group=g) for g in sorted({r["grp"] for r in rows})}
    t, out = now - hours * HOUR, []
    while t <= now:
        out.append([t, series.u(t, window)])
        t += step
    return out, {g: s.u(now, window) for g, s in per.items()}


def hypothesis(rows, trips, settings):
    """Compare each trip's stored unblock time with rolling-W and clock-boundary explanations."""
    window = settings["window_hours"] * HOUR
    series = Series(rows)
    checks = []
    tol = 1800  # half an hour
    for t in trips:
        if not t["unblock_ts"]:
            continue
        moments = sorted(
            {r["ts"] + window for r in rows if r["counted"] and r["ts"] + window > t["ts"]}
        )
        rolling = next((m for m in [t["ts"], *moments] if series.u(m, window) < t["lower"]), None)
        day = datetime.fromtimestamp(t["ts"], UTC) + timedelta(days=1)
        utc_mid = day.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        local = datetime.fromtimestamp(t["ts"]).astimezone() + timedelta(days=1)
        local_mid = local.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        checks.append(
            {
                "trip_ts": t["ts"],
                "unblock_ts": t["unblock_ts"],
                "rolling_ts": rolling,
                "rolling_consistent": rolling is not None and abs(rolling - t["unblock_ts"]) <= tol,
                "utc_midnight_ts": utc_mid,
                "utc_consistent": abs(utc_mid - t["unblock_ts"]) <= tol,
                "local_midnight_ts": local_mid,
                "local_consistent": abs(local_mid - t["unblock_ts"]) <= tol,
            }
        )
    if len(checks) < 2:
        text = "not enough data (needs at least two quota trips)"
    else:
        names = {
            "rolling_consistent": "a rolling window",
            "utc_consistent": "00:00 UTC",
            "local_consistent": "local midnight",
        }
        hit = [n for k, n in names.items() if all(c[k] for c in checks)]
        text = (
            "consistent with " + " and ".join(hit) if hit else "consistent with none of the three"
        )
    return {"verdict": text, "trips": checks}


def project_groups(rows, trips, settings, planned, now):
    """A verdict per planned group, from that group's own usage, proof and quota errors.

    Buckets are unknown, so the whole-account verdict (`project`) is returned too; a request
    plan is gated by the worst of the two. A group that has never been used has proven nothing:
    its first use is `uncertain`, never `known safe`."""
    window = settings["window_hours"] * HOUR
    out = {}
    for group, units in planned.items():
        mine = [r for r in rows if r["grp"] == group]
        mine_trips = [t for t in trips if t["grp"] == group]
        used = Series(mine).u(now, window)
        hw, _, approx = high_water(mine, window)
        ceil = ceiling(mine_trips)
        working, _ = limits(hw, ceil, settings)
        reserve = (
            max(0.0, settings["export_reserve"] - units) if group == "playlists-write" else 0.0
        )
        projected = used + units + reserve
        out[group] = {
            "planned": units,
            "used": used,
            "projected": projected,
            "high_water": hw,
            "ceiling": ceil["lower"] if ceil else None,
            "verdict": verdict(projected, hw, ceil, working),
            "approximate": approx,
        }
    return out


ORDER = ["known safe", "probably fits", "uncertain", "likely exceeds", "blocked"]


def worst(verdicts):
    return max(verdicts, key=ORDER.index) if verdicts else "known safe"
