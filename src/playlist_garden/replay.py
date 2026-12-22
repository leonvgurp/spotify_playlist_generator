"""Replay a recipe. Offline: re-score from the saved snapshot and compare with the saved result
(identical with the same code). Fresh: re-run the request against live MusicBrainz and
ListenBrainz (never Spotify) and measure how much moved. Nothing in a recipe is executed."""

import argparse
import asyncio
import json
import sys
from itertools import combinations
from pathlib import Path

from .generate import generate, rescore
from .recipe import RecipeError, app_info, load_recipe

ROW_KEYS = ("rank", "reserve", "locked", "recording_mbid", "artist_mbid", "title", "source")


def rows_of(doc_or_result):
    rows = doc_or_result["tracks"] if "tracks" in doc_or_result else doc_or_result["rows"]
    return [{k: r.get(k) for k in ROW_KEYS} for r in rows]


def diff_rows(saved, new):
    """Row-by-row differences between two result lists (same positions)."""
    out = []
    for i in range(max(len(saved), len(new))):
        a = saved[i] if i < len(saved) else None
        b = new[i] if i < len(new) else None
        if a != b:
            out.append({"position": i + 1, "saved": a, "now": b})
    return out


def selected(rows):
    return [r for r in rows if not r["locked"] and not r["reserve"]]


def kendall_tau(order_a, order_b):
    """Kendall tau over the items both lists share (1 = same order, -1 = reversed)."""
    shared = [x for x in order_a if x in set(order_b)]
    if len(shared) < 2:
        return None
    pos = {x: i for i, x in enumerate(order_b)}
    conc = disc = 0
    for x, y in combinations(shared, 2):
        if pos[x] < pos[y]:
            conc += 1
        else:
            disc += 1
    return (conc - disc) / (conc + disc)


def compare(old_rows, new_rows):
    """How two selections differ: overlap, artists, order, who came and went, support."""
    a, b = selected(old_rows), selected(new_rows)
    ma = [r["recording_mbid"] for r in a]
    mb = [r["recording_mbid"] for r in b]
    n = max(1, min(len(ma), len(mb)))
    overlap = len(set(ma[:n]) & set(mb[:n])) / n
    art_a, art_b = {r["artist_mbid"] for r in a}, {r["artist_mbid"] for r in b}
    union = art_a | art_b
    by_old = {r["recording_mbid"]: r for r in a}
    by_new = {r["recording_mbid"]: r for r in b}
    changed = []
    for m in by_old.keys() & by_new.keys():
        o, w = by_old[m], by_new[m]
        if o.get("supported_by_seeds") != w.get("supported_by_seeds"):
            changed.append({"title": w["title"], "was": o.get("supported_by_seeds"), "now": w.get("supported_by_seeds")})  # fmt: skip
    return {
        "n": n,
        "overlap_at_n": overlap,
        "artist_overlap": len(art_a & art_b) / len(union) if union else 1.0,
        "kendall_tau": kendall_tau(ma, mb),
        "removed": [
            {"artist": r["artist"], "title": r["title"], "source": r["source"]}
            for m, r in by_old.items()
            if m not in by_new
        ],  # fmt: skip
        "added": [
            {"artist": r["artist"], "title": r["title"], "source": r["source"]}
            for m, r in by_new.items()
            if m not in by_old
        ],  # fmt: skip
        "support_changes": changed,
    }


async def offline(recipe):
    request = recipe.request
    doc = await rescore(request, {"walk": recipe.snapshot.walk.model_dump(mode="json"), "picks": recipe.snapshot.picks})  # fmt: skip
    saved = [r.model_dump() for r in recipe.result.rows]
    now = rows_of(doc)
    differences = diff_rows(rows_of({"rows": saved}), now)
    here = app_info()
    return {
        "mode": "offline",
        "identical": not differences,
        "differences": differences,
        "same_code": here.git_commit == recipe.app.git_commit
        and not here.git_dirty
        and not recipe.app.git_dirty,  # fmt: skip
        "manual_edits": len(recipe.edits),  # not replayed: the re-score starts from the snapshot
        "recipe_commit": recipe.app.git_commit,
        "this_commit": here.git_commit,
        "document": doc,
    }


async def fresh(recipe, data, popularity=None, lb=None, repeat=1):
    """Re-run live (no snapshot reuse). With repeat 2 the two runs separate data drift from
    sampling noise (lb-radio samples at random)."""
    saved = [r.model_dump() for r in recipe.result.rows]
    runs = []
    for _ in range(max(1, repeat)):
        runs.append(await generate(data, recipe.request, popularity=popularity, lb=lb))
    out = {"mode": "fresh", "repeat": len(runs), "documents": runs}
    out["vs_saved"] = [compare(saved, rows_of(d)) for d in runs]
    if len(runs) > 1:
        out["run_vs_run"] = compare(rows_of(runs[0]), rows_of(runs[1]))  # noise alone
    return out


def text_report(report):
    lines = []
    if report["mode"] == "offline":
        lines.append("OFFLINE replay: " + ("identical to the saved result." if report["identical"] else f"{len(report['differences'])} rows differ."))  # fmt: skip
        if report.get("manual_edits"):
            lines.append(f"Note: the saved result had {report['manual_edits']} manual edit(s); a replay re-scores from the snapshot and does not repeat them.")  # fmt: skip
        if not report["same_code"]:
            lines.append(f"Note: the code differs from the recipe's ({report['recipe_commit'][:8]} vs {report['this_commit'][:8]}, or uncommitted changes), so differences may be expected.")  # fmt: skip
        for d in report["differences"][:30]:
            a, b = d["saved"], d["now"]
            lines.append(
                f"  row {d['position']}: saved {a and a['title']!r} -> now {b and b['title']!r}"
            )
    else:
        for i, c in enumerate(report["vs_saved"], 1):
            lines.append(f"FRESH run {i} vs the saved result (first {c['n']} selected rows):")
            lines += compare_lines(c)
        if "run_vs_run" in report:
            lines.append("Run 1 vs run 2 (sampling noise alone, same data window):")
            lines += compare_lines(report["run_vs_run"])
    return "\n".join(lines)


def compare_lines(c):
    tau = "n/a" if c["kendall_tau"] is None else f"{c['kendall_tau']:.2f}"
    out = [f"  overlap@{c['n']} {c['overlap_at_n']:.0%}, artist overlap {c['artist_overlap']:.0%}, Kendall tau on shared rows {tau}"]  # fmt: skip
    out += [f"  removed: {r['artist']} - {r['title']} [{r['source']}]" for r in c["removed"][:15]]
    out += [f"  added:   {r['artist']} - {r['title']} [{r['source']}]" for r in c["added"][:15]]
    out += [
        f"  support changed: {s['title']}: {s['was']} -> {s['now']}"
        for s in c["support_changes"][:10]
    ]
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="replay")
    ap.add_argument("file")
    ap.add_argument("--mode", choices=["offline", "fresh"], default="offline")
    ap.add_argument("--repeat", type=int, default=1)
    ap.add_argument("--allow-checksum-mismatch", action="store_true")
    ap.add_argument("--json", help="also write the report as JSON to this path")
    args = ap.parse_args(argv)
    raw = Path(args.file).read_bytes()
    try:
        recipe, warnings = load_recipe(raw, args.allow_checksum_mismatch)
    except RecipeError as exc:
        print(f"Cannot replay: {exc}")
        return 2
    for w in warnings:
        print("WARNING:", w)
    if args.mode == "offline":
        report = asyncio.run(offline(recipe))
    else:
        report = asyncio.run(run_fresh(recipe, args.repeat))
    print(text_report(report))
    if args.json:
        slim = {k: v for k, v in report.items() if k not in ("document", "documents")}
        Path(args.json).write_text(json.dumps(slim, indent=1))
    return 0 if report["mode"] == "fresh" or report["identical"] else 1


async def run_fresh(recipe, repeat):
    import httpx

    from .config import Settings
    from .lbapi import LBApi
    from .open_data import DiskCache, Metrics, OpenData, RateLimiter
    from .popularity import ListenBrainzPopularity

    settings = Settings.load()
    metrics = Metrics()
    async with httpx.AsyncClient(timeout=30, follow_redirects=False) as client:
        cache = DiskCache(settings.data_dir / "musicbrainz_cache.sqlite3")
        data = OpenData(client, metrics, cache=cache, contact=settings.open_data_contact, mb_limiter=RateLimiter(1.05))  # fmt: skip
        lb = LBApi(client, metrics, settings.open_data_contact)
        token = settings.listenbrainz_token
        pop = ListenBrainzPopularity(client, token, cache=cache, metrics=metrics, pacer=lb) if token else None  # fmt: skip
        return await fresh(recipe, data, pop, lb, repeat)


if __name__ == "__main__":
    sys.exit(main())
