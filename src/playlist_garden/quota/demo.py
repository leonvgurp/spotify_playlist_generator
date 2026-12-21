"""A synthetic ledger for inspecting the quota page before any real call. Written ONLY to the
directory it is given (the demo launcher passes a fresh temporary one); never the real ledger."""

import random

from .ledger import Quota

HOUR = 3600.0


def populate(data_dir, now=None):
    q = Quota.open(data_dir)
    now = q.clock() if now is None else now
    q.default_source = "script"
    rng = random.Random(7)

    def calls(start, hours, per_hour, group="search", tracks=False):
        t, end = start, start + hours * HOUR
        while t < end:
            if tracks and rng.random() < 0.25:
                q.record(
                    "GET",
                    "/tracks",
                    status=200,
                    now=t,
                    params={"ids": ",".join("x" * 22 for _ in range(rng.randint(3, 8)))},
                )
            else:
                q.record("GET", "/search", status=200, now=t)
            t += HOUR / per_hour * rng.uniform(0.6, 1.4)

    # An approximate imported trip, about three days ago (like the real 17 Dec incident).
    trip = now - 40 * HOUR
    for i in range(24):
        ts = trip - 4.5 * HOUR + i * 700
        q.db.execute(
            "INSERT INTO ledger (ts, method, path, grp, items, units, units_max, status, reason, counted,"
            " uncertain, rule, assumed, source, approx, note, key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (ts, "GET", "/search", "search", 1, 17, 23, 200, "", 1, 0, "per request (ASSUMED: search)", 1, "log-import", 1, "approximate", f"demo:{i}"),
        )  # fmt: skip
    q.db.execute(
        "INSERT INTO trips (ts, grp, lower, upper, retry_after, unblock_ts, confidence, source, label, note, key)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (trip, "unknown", 420, 590, 83400, trip + 83400, "approximate", "log-import", "incident (demo, probable quota)", "", "demo-trip"),
    )  # fmt: skip
    q.db.execute(
        "INSERT INTO ledger (ts, method, path, grp, items, units, units_max, status, reason, retry_after, counted,"
        " uncertain, rule, assumed, source, approx, note, key) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (trip, "GET", "(first 429)", "unknown", 1, 0, 0, 429, "(unknown: probable quota)", 83400, 0, 0, "not counted", 1, "log-import", 1, "approximate", "demo-429"),
    )  # fmt: skip
    q.db.commit()
    # steady use, then one big session that trips a quota error, then light use again
    calls(now - 38 * HOUR, 11, 3, tracks=True)
    calls(now - 22 * HOUR, 19.5, 3, tracks=True)
    # (the ledger is written in time order, as the real one is)
    # a plain rate limit after a burst of 20 requests in 10 seconds
    burst = now - 5 * HOUR
    for i in range(20):
        q.record("GET", "/search", status=200, now=burst + i * 0.5)
    q.record("GET", "/search", status=429, reason="", retry_after=2, now=burst + 10.5)
    q.add_manual(now - 30 * HOUR, "search", 25, "demo: used from another app")
    t = now - 1.9 * HOUR
    for _ in range(260):
        q.record("GET", "/search", status=200, now=t)
        t += 9
    q.record("GET", "/search", status=429, reason="QUOTA_EXCEEDED", retry_after=4 * HOUR, now=t + 1)
    return q
