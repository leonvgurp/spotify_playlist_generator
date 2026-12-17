"""Spotify-free artist scoring over the fetched similarity subgraph. Pure functions, no network.

Everything is scale-free: neighbour scores are divided by that list's maximum (or turned into
ranks), so a popular seed with huge raw scores cannot dominate a niche one.
"""

import math
import random
from collections import defaultdict
from dataclasses import dataclass

RRF_K = 60


# --- generic helpers -----------------------------------------------------------------------------
def scale_free(edges):
    """[(id, raw score)] -> {id: score / max} in [0, 1]."""
    top = max((s for _, s in edges), default=0) or 1
    return {i: s / top for i, s in edges if s > 0}


def l2_normalize(vec):
    norm = math.sqrt(sum(v * v for v in vec.values()))
    return {k: v / norm for k, v in vec.items()} if norm else dict(vec)


def rrf(rankings, k=RRF_K):
    """Reciprocal rank fusion of several {id: score} dicts (higher = better), equally weighted."""
    fused = defaultdict(float)
    for scores in rankings:
        ordered = sorted(scores, key=lambda i: (-scores[i], i))
        for rank, item in enumerate(ordered, 1):
            fused[item] += 1.0 / (k + rank)
    return dict(fused)


def tag_vector(tags):
    """Rank-weighted bag of tags: the first (most voted) tag counts most."""
    return {t.casefold(): 1.0 / (1 + i) for i, t in enumerate(tags)}


def cosine(a, b):
    dot = sum(v * b.get(k, 0.0) for k, v in a.items())
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb) if na and nb else 0.0


# --- personalized PageRank (random walk with restart) ----------------------------------------------
def ppr(edges, restart, alpha=0.3, iterations=50):
    """Personalized PageRank over {node: [(neighbour, raw score)]}.

    `restart` is a probability distribution over nodes (the seed profile). Edge weights out of a
    node are its neighbour scores normalised to sum to one, so the walk is scale-free. Nodes whose
    neighbours were not fetched are dead ends; their mass goes back to the restart distribution.
    """
    total = sum(restart.values()) or 1.0
    r = {k: v / total for k, v in restart.items()}
    out = {}
    for node, nbrs in edges.items():
        s = sum(w for _, w in nbrs if w > 0)
        if s:
            out[node] = [(n, w / s) for n, w in nbrs if w > 0]
    p = dict(r)
    for _ in range(iterations):
        nxt = defaultdict(float)
        dangling = 0.0
        for node, mass in p.items():
            if node in out:
                for n, w in out[node]:
                    nxt[n] += (1 - alpha) * mass * w
            else:
                dangling += (1 - alpha) * mass
        for node, mass in r.items():
            nxt[node] += alpha * mass + dangling * mass
        p = dict(nxt)
    return p


def outside_scores(edges, seeds, restart_by_seed, excluded, alpha=0.3):
    """Mode c relevance: closeness to the seed centroid minus closeness to any single seed.

    Linear PageRank means the centroid walk is the mean of the per-seed walks, so the centroid
    term alone would favour candidates near one dominant seed. Subtracting the best single-seed
    closeness (each normalised by its own maximum) keeps "bridge" artists that are reasonably
    close to the group but not to any one member. With one seed the two terms coincide, so the
    subtraction is skipped and the score is plain closeness to that seed.
    """
    centroid_restart = defaultdict(float)
    for seed in seeds:
        for node, mass in restart_by_seed[seed].items():
            centroid_restart[node] += mass / len(seeds)
    centroid = ppr(edges, centroid_restart, alpha)
    candidates = [n for n in centroid if n not in excluded]
    if not candidates:
        return {}
    top = max(centroid[n] for n in candidates) or 1.0
    scores = {n: centroid[n] / top for n in candidates}
    if len(seeds) > 1:
        best_single = defaultdict(float)
        for seed in seeds:
            single = ppr(edges, restart_by_seed[seed], alpha)
            peak = max((single.get(n, 0.0) for n in candidates), default=0.0) or 1.0
            for n in candidates:
                best_single[n] = max(best_single[n], single.get(n, 0.0) / peak)
        scores = {n: scores[n] - best_single[n] for n in candidates}
    return scores


# --- slot ranking: gamma (repeat penalty) and lambda (MMR diversity) --------------------------------
@dataclass(frozen=True)
class Preset:
    depth: int
    gamma: float  # multiplier per additional track from an already-used artist
    lam: float  # MMR diversity weight (0 = pure relevance)
    per_artist: int  # most tracks any one artist may supply
    exclude_near: bool  # exclude seeds and their direct neighbours (out of network)


MODES = {
    "within": Preset(depth=1, gamma=1.0, lam=0.0, per_artist=3, exclude_near=False),
    "combined": Preset(depth=2, gamma=0.6, lam=0.3, per_artist=3, exclude_near=False),
    "outside": Preset(depth=3, gamma=0.0, lam=0.6, per_artist=1, exclude_near=True),
}


def rank_slots(relevance, tag_vecs, gamma, lam, per_artist, limit, seed=42, skip=None):
    """Greedy MMR ordering of (artist, k) track slots.

    effective(c) = (1 - lam) * rel(c) * gamma**k_c  -  lam * max cosine(tags(c), tags(chosen))
    where k_c is how many slots artist c already has. The diversity term only applies to an
    artist's first slot (later slots are governed by gamma). Ties break by a seeded shuffle.
    """
    rng = random.Random(f"{seed}:slots")
    order = sorted(relevance)
    rng.shuffle(order)
    tiebreak = {a: i for i, a in enumerate(order)}
    taken = defaultdict(int)
    chosen, slots = [], []
    skip = set(skip or ())
    while len(slots) < limit:
        best, best_score = None, None
        for a, rel in relevance.items():
            k = taken[a]
            if k >= per_artist or (a, k) in skip:
                continue
            score = (1 - lam) * rel * (gamma**k)
            if k == 0 and lam and chosen:
                score -= lam * max(cosine(tag_vecs.get(a, {}), tag_vecs.get(c, {})) for c in chosen)
            if best is None or (score, -tiebreak[a]) > (best_score, -tiebreak[best]):
                best, best_score = a, score
        if best is None:
            break
        slots.append((best, taken[best], best_score))
        if taken[best] == 0:
            chosen.append(best)
        taken[best] += 1
    return slots
