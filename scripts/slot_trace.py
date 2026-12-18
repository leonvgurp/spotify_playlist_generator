"""Why does 'combined' pick one song per artist? Replays the slot ranking offline from a saved
generation and prints, at chosen slots, the score of the best repeat versus the best new artist.

  pixi run python scripts/slot_trace.py data/benchmark/eval/ui-playlist-combined.json
"""

import json
import math
import sys

from playlist_garden.models import OpenRequest
from playlist_garden.scoring import params_for, rank_slots, relevance_ex, tag_vector, window_for
from playlist_garden.walk import WalkData, fuse_seed_lists


def main(path, slots=(10, 20, 30, 40)):
    doc = json.load(open(path))
    request = OpenRequest.model_validate(doc["request"])
    walk = WalkData.model_validate(doc["snapshot"]["walk"])
    fuse_seed_lists(walk, request.sources, request.source_weights)
    params = params_for(request)
    locked = sum(1 for r in doc["tracks"] if r["locked"])
    add = request.count - locked if request.length_mode == "total" else request.count
    total = add + math.ceil(add * request.reserve_percent / 100)
    res = relevance_ex(walk, params, add)
    allowed = set(doc["snapshot"]["picks"])  # artists the saved snapshot can offer
    full = "--rescore-pool" not in sys.argv  # default: the whole scored pool, as in a live run
    rel = {a: v for a, v in res.rel.items() if (full or a in allowed) and walk.names.get(a)}
    roots = {i.mbid for i in walk.seeds.values() if i.mbid}
    cap = (
        (roots, math.ceil(add / 3))
        if not params.exclude_near and params.own_songs == "limited"
        else None
    )
    tags = {a: tag_vector(t) for a, t in walk.tags.items() if t}
    trace = []
    got = rank_slots(rel, tags, params.gamma, params.lam, params.per_artist, total * 2, params.seed,
                     bonus={a: 1.0 for a in res.protected}, group_cap=cap, trace=trace,
                     window=window_for(request.mode, add))  # fmt: skip
    print(f"{path}: mode {params.mode}, gamma {params.gamma}, lam {params.lam}, "
          f"per_artist {params.per_artist}, pool {len(rel)} artists, {add} to add")  # fmt: skip
    repeats = sum(1 for _, k, _ in got[:total] if k)
    print(f"  slots 1..{total}: {repeats} are a 2nd/3rd song by an artist already chosen")
    for n in slots:
        if n > len(trace):
            continue
        t = trace[n - 1]
        nm = lambda a: (walk.names.get(a) or a)[:22]  # noqa: E731
        new, rep = t["best_new"], t["best_repeat"]
        print(
            f"  slot {n:>2}: chose {nm(t['chosen'])} (song #{t['chosen_k'] + 1}) | best NEW "
            + (f"{nm(new[0])} score {new[1]:.3f} (rel pct {new[2]:.2f})" if new else "none")
            + " | best REPEAT "
            + (f"{nm(rep[0])} score {rep[1]:.3f} (rel pct {rep[2]:.2f})" if rep else "none")
        )


if __name__ == "__main__":
    main(sys.argv[1])
