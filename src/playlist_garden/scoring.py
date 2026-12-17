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
    "combined": Preset(depth=2, gamma=0.6, lam=0.2, per_artist=3, exclude_near=False),
    "outside": Preset(depth=3, gamma=0.0, lam=0.4, per_artist=1, exclude_near=True),
}


def percentile(values):
    """{id: score} -> {id: 1 for the best .. 0 for the worst}. Scale-free, unlike raw scores.

    Equal scores share one percentile, so ties are still decided by the seeded tie-break."""
    order = sorted(values, key=lambda i: (-values[i], i))
    n = len(order)
    out, first = {}, {}
    for k, i in enumerate(order):
        first.setdefault(values[i], k)
        out[i] = 1.0 - first[values[i]] / max(1, n - 1)
    return out


def rank_slots(
    relevance, tag_vecs, gamma, lam, per_artist, limit, seed=42, skip=None, already=None
):
    """Greedy MMR ordering of (artist, k) track slots.

    effective(c) = (1 - lam) * rel(c) * gamma**k_c  -  lam * max cosine(tags(c), tags(chosen))
    where k_c is how many slots artist c already has. A repeat by an already-chosen artist counts
    as fully similar to itself (penalty lam), on top of gamma. Ties break by a seeded shuffle.
    """
    # Relevance has a steep long tail (one artist near 1, most near 0.1), which a tag-similarity
    # penalty of up to 1 would swamp. Trading off on rank percentile keeps gamma and lambda
    # meaningful whatever the raw scores' scale.
    relevance = percentile(relevance)
    rng = random.Random(f"{seed}:slots")
    order = sorted(relevance)
    rng.shuffle(order)
    tiebreak = {a: i for i, a in enumerate(order)}
    taken = defaultdict(int, already or {})  # slots an artist already holds (second passes)
    chosen, slots = [a for a, k in (already or {}).items() if k], []
    skip = set(skip or ())
    while len(slots) < limit:
        best, best_score = None, None
        for a, rel in relevance.items():
            k = taken[a]
            if k >= per_artist or (a, k) in skip:
                continue
            score = (1 - lam) * rel * (gamma**k)
            if k:
                score -= lam  # another track by a chosen artist is maximally "similar" to itself
            elif lam and chosen:
                mine = tag_vecs.get(a)
                # An artist with no tag data cannot be diversified; give it a neutral penalty
                # instead of "perfectly different", which would let tagless artists win.
                sim = 0.5 if not mine else max(cosine(mine, tag_vecs.get(c, {})) for c in chosen)
                score -= lam * sim
            if best is None or (score, -tiebreak[a]) > (best_score, -tiebreak[best]):
                best, best_score = a, score
        if best is None:
            break
        slots.append((best, taken[best], best_score))
        if taken[best] == 0:
            chosen.append(best)
        taken[best] += 1
    return slots


# --- seed profiles and relevance ---------------------------------------------------------------------
@dataclass(frozen=True)
class Params:
    mode: str
    gamma: float
    lam: float
    song_weight: float
    depth: int
    per_artist: int
    exclude_near: bool
    seed: int = 42
    alpha: float = 0.3


def params_for(request) -> Params:
    """Mode preset, overridden by any gamma / lambda the user set. `song_weight` defaults to 0.5."""
    preset = MODES[request.mode]
    return Params(
        mode=request.mode,
        gamma=preset.gamma if request.gamma is None else request.gamma,
        lam=preset.lam if request.lam is None else request.lam,
        song_weight=request.song_weight,
        depth=preset.depth,
        per_artist=preset.per_artist,
        exclude_near=preset.exclude_near,
        seed=request.seed,
    )


def path_similarity(neighbours, root, depth):
    """Scale-free similarity from `root` over fetched neighbour lists (best product along a path).

    One hop is score / that list's maximum; two hops multiply the two. First arrival wins, so an
    artist keeps its shortest-hop value."""
    best, frontier = {root: 1.0}, [root]
    for _ in range(depth):
        nxt = {}
        for u in frontier:
            for v, s in scale_free(neighbours.get(u, [])).items():
                value = best[u] * s
                if v not in best and value > nxt.get(v, 0.0):
                    nxt[v] = value
        best.update(nxt)
        frontier = list(nxt)
    best.pop(root)
    return best


def song_distribution(song):
    """{artist MBID: closeness of that artist's recordings to this seed song}, divided by max."""
    best = {}
    for n in song.neighbours:
        for artist in n.artist_mbids:
            best[artist] = max(best.get(artist, 0.0), n.score)
    return scale_free(list(best.items()))


def seed_songs(walk, info):
    """Distributions for this seed's songs that have data. Songs without data are dropped."""
    return [
        song_distribution(s) for s in walk.songs.values() if s.seed_key == info.key and s.neighbours
    ]


def mean_distribution(dists):
    """Songs are AVERAGED, never summed: 1 song and 10 songs carry the same total weight."""
    keys = {k for d in dists for k in d}
    return {k: sum(d.get(k, 0.0) for d in dists) / len(dists) for k in keys}


def seed_vector(walk, info, params):
    """One seed's fused, L2-normalised candidate vector.

    Graph mode mixes at score level: (1 - w) * sim(a, c) + w * mean(sim(s, c)), w = song_weight.
    With no usable songs the profile is the artist alone. Graph and tag rankings are then fused
    by reciprocal rank."""
    graph = path_similarity(walk.neighbours, info.mbid, params.depth)
    dists = seed_songs(walk, info)
    w = params.song_weight if dists else 0.0
    mean = mean_distribution(dists) if dists else {}
    mixed = {c: (1 - w) * graph.get(c, 0.0) + w * mean.get(c, 0.0) for c in set(graph) | set(mean)}
    mixed.pop(info.mbid, None)
    mine = tag_vector(walk.tags.get(info.mbid, []))
    tag_scores = {
        c: s for c in mixed if c in walk.tags and (s := cosine(mine, tag_vector(walk.tags[c]))) > 0
    }
    return l2_normalize(rrf([mixed] + ([tag_scores] if tag_scores else [])))


def restart_distribution(walk, info, params):
    """Mode c's seed profile as a random-walk restart: artist mass (1 - w) plus song mass w."""
    dists = seed_songs(walk, info)
    if not dists:
        return {info.mbid: 1.0}
    w = params.song_weight
    song_mass = mean_distribution(dists)
    total = sum(song_mass.values()) or 1.0
    out = {info.mbid: 1.0 - w}
    for k, v in song_mass.items():
        out[k] = out.get(k, 0.0) + w * v / total
    return out


def usable_seeds(walk):
    return [i for i in walk.seeds.values() if i.mbid]


def direct_neighbours(walk):
    near = set()
    for info in usable_seeds(walk):
        near.update(n for n, _ in walk.neighbours.get(info.mbid, []))
    return near


def relevance(walk, params):
    """{artist MBID: relevance in [0, 1]} for the mode, from the fetched data alone."""
    seeds = usable_seeds(walk)
    roots = {i.mbid for i in seeds}
    if not seeds:
        return {}
    if params.exclude_near:
        excluded = roots | direct_neighbours(walk)
        restarts = {i.mbid: restart_distribution(walk, i, params) for i in seeds}
        raw = outside_scores(
            walk.neighbours, [i.mbid for i in seeds], restarts, excluded, params.alpha
        )
        if not raw:
            return {}
        low, high = min(raw.values()), max(raw.values())
        return {k: (v - low) / (high - low) if high > low else 1.0 for k, v in raw.items()}
    total = defaultdict(float)
    for info in seeds:  # every profile weighs the same: w_a = 1
        for c, v in seed_vector(walk, info, params).items():
            total[c] += v / len(seeds)
    top = max(total.values(), default=0.0) or 1.0
    rel = {c: v / top for c, v in total.items() if c not in roots}
    rel.update({m: 1.0 for m in roots})  # in-network modes include the seeds themselves
    return rel


def shortlist(rel, size=60):
    return [a for a, _ in sorted(rel.items(), key=lambda kv: (-kv[1], kv[0]))[:size]]
