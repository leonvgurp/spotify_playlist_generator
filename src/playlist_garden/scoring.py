"""Spotify-free artist scoring over the fetched similarity subgraph. Pure functions, no network.

Everything is scale-free: neighbour scores are divided by that list's maximum (or turned into
ranks), so a popular seed with huge raw scores cannot dominate a niche one.
"""

import math
import random
from collections import defaultdict
from dataclasses import dataclass, field

RRF_K = 60
ARTIST_SOURCES = ("similarity", "lb-radio", "tag-radio", "mb-tags")  # names shown to the user
TAG_SOURCES = ("tag-radio", "mb-tags")
DISCOUNT_BETA = {"sqrt": 0.5, "inverse": 1.0}  # divide by in-degree ** beta
OUTSIDE_FLOOR = 0.15  # coherence gate: minimum tag cosine to the seed
WINDOW_SHARE = 0.75  # combined mode: standing is spread over the best 0.75 * (songs to add) artists
OUTSIDE_TOP_K = 60  # per-seed candidates whose tags are fetched so the gate can judge them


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


def rrf_weighted(rankings, weights=None, k=RRF_K):
    """Reciprocal rank fusion of {source: {id: score}} with per-source weights (default 1).

    Equal scores share a rank (the position of the first in their group), so an unranked set,
    such as lb-radio's random sample, adds no made-up order."""
    fused = defaultdict(float)
    for source, scores in rankings.items():
        weight = (weights or {}).get(source, 1.0)
        ordered = sorted(scores, key=lambda i: (-scores[i], i))
        first = {}
        for position, item in enumerate(ordered, 1):
            first.setdefault(scores[item], position)
            fused[item] += weight / (k + first[scores[item]])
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


# --- slot ranking: gamma (repeat penalty) and lambda (MMR diversity) --------------------------------
@dataclass(frozen=True)
class Preset:
    depth: int
    gamma: float  # multiplier per additional track from an already-used artist
    lam: float  # MMR diversity weight (0 = pure relevance)
    per_artist: int  # most tracks any one artist may supply
    exclude_near: bool  # exclude seeds and their direct neighbours (out of network)
    windowed: bool = False  # rank percentile over the artists competing for the slots only


MODES = {
    "within": Preset(depth=1, gamma=1.0, lam=0.0, per_artist=3, exclude_near=False),
    "combined": Preset(
        depth=2, gamma=0.6, lam=0.2, per_artist=3, exclude_near=False, windowed=True
    ),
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


def window_for(mode, add):
    """Size of the standing window for a mode (None = whole pool, as before)."""
    return max(5, math.ceil(WINDOW_SHARE * add)) if MODES[mode].windowed else None


def windowed_percentile(values, window):
    """Like `percentile`, but 1 -> 0 is spread over the best `window` artists only.

    A pool of hundreds of artists squeezes the top 40 into 0.9-1.0, so a repeat (penalised by
    gamma) could never beat a new artist. Over the window of artists that actually compete for
    the slots, gamma has the meaning it was given: a 2nd song of an artist at standing s competes
    with new artists at standing gamma * s. Artists beyond the window keep their order, below
    every windowed artist."""
    order = sorted(values, key=lambda i: (-values[i], i))
    n = len(order)
    out, first = {}, {}
    for k, i in enumerate(order):
        first.setdefault(values[i], k)
        rank = first[values[i]]
        out[i] = 1.0 - rank / max(1, window - 1) if rank < window else 0.001 * (1 - rank / n)
    return out


def rank_slots(
    relevance,
    tag_vecs,
    gamma,
    lam,
    per_artist,
    limit,
    seed=42,
    skip=None,
    already=None,
    bonus=None,
    group_cap=None,
    trace=None,
    window=None,
):
    """Greedy MMR ordering of (artist, k) track slots.

    effective(c) = (1 - lam) * rel(c) * gamma**k_c  -  lam * max cosine(tags(c), tags(chosen))
    where k_c is how many slots artist c already has. A repeat by an already-chosen artist counts
    as fully similar to itself (penalty lam), on top of gamma. Ties break by a seeded shuffle.
    """
    # Relevance has a steep long tail (one artist near 1, most near 0.1), which a tag-similarity
    # penalty of up to 1 would swamp. Trading off on rank percentile keeps gamma and lambda
    # meaningful whatever the raw scores' scale.
    relevance = windowed_percentile(relevance, window) if window else percentile(relevance)
    rng = random.Random(f"{seed}:slots")
    order = sorted(relevance)
    rng.shuffle(order)
    tiebreak = {a: i for i, a in enumerate(order)}
    bonus = bonus or {}
    group, cap = group_cap or (set(), None)  # e.g. the seed artists and their combined cap
    group_taken = 0
    taken = defaultdict(int, already or {})  # slots an artist already holds (second passes)
    chosen, slots = [a for a, k in (already or {}).items() if k], []
    skip = set(skip or ())
    while len(slots) < limit:
        best, best_score = None, None
        rep = new = None  # best repeat / best new artist this slot (diagnostics only)
        for a, rel in relevance.items():
            k = taken[a]
            if k >= per_artist or (a, k) in skip:
                continue
            if cap is not None and a in group and group_taken >= cap:
                continue
            score = (1 - lam) * rel * (gamma**k) + (bonus.get(a, 0.0) if k == 0 else 0.0)
            if k:
                score -= lam  # another track by a chosen artist is maximally "similar" to itself
            elif lam and chosen:
                mine = tag_vecs.get(a)
                # An artist with no tag data cannot be diversified; give it a neutral penalty
                # instead of "perfectly different", which would let tagless artists win.
                sim = 0.5 if not mine else max(cosine(mine, tag_vecs.get(c, {})) for c in chosen)
                score -= lam * sim
            if k and (rep is None or score > rep[1]):
                rep = (a, score, rel)
            if not k and (new is None or score > new[1]):
                new = (a, score, rel)
            if best is None or (score, -tiebreak[a]) > (best_score, -tiebreak[best]):
                best, best_score = a, score
        if best is None:
            break
        if trace is not None:
            trace.append({"slot": len(slots) + 1, "chosen": best, "chosen_k": taken[best],
                          "best_new": new, "best_repeat": rep})  # fmt: skip
        slots.append((best, taken[best], best_score))
        if cap is not None and best in group:
            group_taken += 1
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
    own_songs: str = "limited"
    beta: float = 0.5  # degree discount exponent: 0.5 = 1/sqrt(in-degree), 1.0 = 1/in-degree
    floor: float = 0.15  # coherence gate: tag cosine to the seed must reach this
    support_bonus: float = 0.0  # small relevance bonus for support from several seeds / sources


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
        own_songs=getattr(request, "own_songs", "limited"),
        beta=DISCOUNT_BETA[getattr(request, "discount", "sqrt")],
        floor=OUTSIDE_FLOOR,
        support_bonus=getattr(request, "support_bonus", 0.0),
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


def seed_parts(walk, info, params):
    """One seed's evidence: graph similarity, mean song distribution, mixed score, tag ranking."""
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
    return graph, mean, mixed, tag_scores


def seed_vector(walk, info, params):
    """One seed's fused, L2-normalised candidate vector.

    Graph mode mixes at score level: (1 - w) * sim(a, c) + w * mean(sim(s, c)), w = song_weight.
    With no usable songs the profile is the artist alone. Graph and tag rankings are then fused
    by reciprocal rank."""
    _, _, mixed, tag_scores = seed_parts(walk, info, params)
    return l2_normalize(rrf([mixed] + ([tag_scores] if tag_scores else [])))


def seed_artist_labels(walk, info):
    """The artist-level sources that have data for this seed (names shown to the user)."""
    lists = walk.sources.get(info.mbid)
    if lists:
        return [s for s in ARTIST_SOURCES if lists.get(s)]
    return ["tags" if info.fallback == "tags" else "similarity"]


def evidence_labels(walk, info, candidate, in_graph, in_songs):
    """Which data supports a candidate for this seed. A direct neighbour is credited to the
    source(s) whose list holds it; a farther hop to all of the seed's artist-level sources."""
    labels = []
    if in_graph:
        direct = [
            s
            for s, items in walk.sources.get(info.mbid, {}).items()
            if any(i.mbid == candidate for i in items)
        ]
        labels += direct or seed_artist_labels(walk, info)
    if in_songs:
        labels.append("recording-neighbours")
    return labels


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


@dataclass
class Relevance:
    rel: dict
    protected: set  # artists guaranteed a slot (per-seed minimum quota)
    shortlist: list  # artists whose tags are needed (per-seed shortlists, or the top overall)
    notes: list
    shares: dict = field(default_factory=dict)  # {artist: {seed MBID: share of its score}}
    evidence: dict = field(default_factory=dict)  # {artist: {seed MBID: [data labels]}}


def in_degree(neighbours):
    """How many fetched neighbour lists mention each artist: a cheap 'hub' measure."""
    deg = defaultdict(int)
    for lst in neighbours.values():
        for v, _ in lst:
            deg[v] += 1
    return deg


def seed_spread(walk):
    """Mean pairwise tag cosine between seeds (None when it cannot be measured)."""
    vecs = [tag_vector(walk.tags[i.mbid]) for i in usable_seeds(walk) if walk.tags.get(i.mbid)]
    pairs = [cosine(a, b) for n, a in enumerate(vecs) for b in vecs[n + 1 :]]
    return sum(pairs) / len(pairs) if pairs else None


def outside_per_seed(walk, params, add=0, top_k=None):
    """Mode c, one seed at a time, then merged.

    For each seed: random walk with restart from its own profile (artist plus songs), excluding
    all seeds and their direct neighbours; discount hubs by in-degree**beta; gate on tag cosine to
    THAT seed (untagged artists are kept with a neutral penalty, never dropped); fuse the
    discounted-walk ranking with the seed's own tag ranking by reciprocal rank. The per-seed
    lists are merged by reciprocal rank, and each seed is guaranteed ~add / (2k) slots."""
    top_k = top_k or OUTSIDE_TOP_K
    seeds = usable_seeds(walk)
    excluded = {i.mbid for i in seeds} | direct_neighbours(walk)
    deg = in_degree(walk.neighbours)
    per_seed, short, seed_labels = {}, [], {}
    for info in seeds:
        walked = ppr(walk.neighbours, restart_distribution(walk, info, params), params.alpha)
        disc = {
            c: v / max(1, deg[c]) ** params.beta
            for c, v in walked.items()
            if c not in excluded and v > 0
        }
        short += sorted(disc, key=lambda c: (-disc[c], c))[:top_k]
        mine = tag_vector(walk.tags.get(info.mbid, []))
        kept, tag_scores = {}, {}
        for c, v in disc.items():
            tags = walk.tags.get(c)
            cos = cosine(mine, tag_vector(tags)) if (tags and mine) else None
            if cos is not None and cos < params.floor:
                continue  # coherence gate
            kept[c] = v if cos is not None else v * 0.5  # untagged: neutral penalty, not dropped
            if cos is not None:
                tag_scores[c] = cos
        per_seed[info.mbid] = rrf([kept] + ([tag_scores] if tag_scores else [])) if kept else {}
        seed_labels[info.mbid] = seed_artist_labels(walk, info) + (
            ["recording-neighbours"] if seed_songs(walk, info) else []
        )
    live = {m: s for m, s in per_seed.items() if s}
    notes = []
    spread = seed_spread(walk)
    if len(seeds) > 1 and spread is not None and spread < 0.25:
        notes.append(
            f"Your seeds are far apart (average tag similarity {spread:.2f}). Out-of-network mode "
            "searches around each seed separately and merges the results, so expect variety."
        )
    notes += seed_notices(walk, seeds, {m for m in per_seed if m not in live})
    if not live:
        return Relevance({}, set(), list(dict.fromkeys(short)), notes)
    fused = rrf(list(live.values()))
    top = max(fused.values()) or 1.0
    quota = math.ceil(add / (2 * len(live))) if add else 0
    protected = set()
    for scores in live.values():
        protected.update(sorted(scores, key=lambda c: (-scores[c], c))[:quota])
    rel = {c: v / top for c, v in fused.items()}
    shares, evidence = {}, {}
    for c in fused:
        mine = {m: s[c] for m, s in live.items() if c in s}
        total = sum(mine.values())
        shares[c] = {m: v / total for m, v in mine.items()}
        evidence[c] = {m: seed_labels[m] for m in mine}
    rel = apply_support(rel, shares, evidence, len(seeds), params.support_bonus)
    return Relevance(rel, protected, list(dict.fromkeys(short)), notes, shares, evidence)


def seed_notices(walk, seeds, empty):
    """Visible notes for seeds that had no usable data, or only tags."""
    notes = []
    for info in seeds:
        if info.mbid in empty:
            notes.append(
                f"No similarity data for {info.name} in any ListenBrainz source, so it adds little; "
                "its share of the slots went to the other seeds."
            )
        elif info.fallback == "tags":
            notes.append(
                f"{info.name} has no similarity data in ListenBrainz; tags stand in "
                "(rows built on them are labelled data: tags)."
            )
    return notes


def apply_support(rel, shares, evidence, n_seeds, bonus):
    """A small multiplier for artists supported by several seeds and several sources (never a
    filter: nothing is removed, and with bonus 0 nothing changes)."""
    if not bonus:
        return rel
    out = {}
    for c, v in rel.items():
        by_seed = shares.get(c) or {}
        seed_part = (len(by_seed) - 1) / (n_seeds - 1) if n_seeds > 1 else 0.0
        names = {label for labels in (evidence.get(c) or {}).values() for label in labels}
        source_part = min(1.0, max(0, len(names) - 1) / 2)
        out[c] = v * (1 + bonus * (seed_part + source_part) / 2)
    return out


def in_network_attribution(walk, params, seeds):
    """{artist: {seed: share of that artist's score}} and the data behind each share.

    A seed's share is its normalised vector entry over the sum across seeds, so shares add to 1.
    A seed artist's own songs are attributed to that seed alone."""
    shares, evidence, raw, vectors = {}, {}, {}, {}
    for info in seeds:
        graph, mean, _, _ = seed_parts(walk, info, params)
        vectors[info.mbid] = seed_vector(walk, info, params)
        for c, v in vectors[info.mbid].items():
            raw.setdefault(c, {})[info.mbid] = v
            evidence.setdefault(c, {})[info.mbid] = evidence_labels(
                walk, info, c, c in graph, c in mean
            )
    for c, mine in raw.items():
        total = sum(mine.values()) or 1.0
        shares[c] = {m: v / total for m, v in mine.items()}
    for info in seeds:
        shares[info.mbid] = {info.mbid: 1.0}
        evidence[info.mbid] = {info.mbid: ["seed artist"]}
    return shares, evidence, vectors


def relevance_ex(walk, params, add=0):
    seeds = usable_seeds(walk)
    if not seeds:
        return Relevance({}, set(), [], [])
    if params.exclude_near:
        return outside_per_seed(walk, params, add)
    rel = relevance(walk, params)
    shares, evidence, vectors = in_network_attribution(walk, params, seeds)
    roots = {i.mbid for i in seeds}
    live = {m: v for m, v in vectors.items() if v}
    quota = math.ceil(add / (2 * len(live))) if add and len(live) > 1 else 0
    protected = set()
    for vec in live.values():  # every seed with data is guaranteed its share of slots
        ranked = sorted((c for c in vec if c not in roots), key=lambda c: (-vec[c], c))
        protected.update(ranked[:quota])
    rel = apply_support(rel, shares, evidence, len(seeds), params.support_bonus)
    notes = seed_notices(walk, seeds, {m for m, v in vectors.items() if not v})
    return Relevance(rel, protected, shortlist(rel, 60), notes, shares, evidence)


def relevance(walk, params):
    """{artist MBID: relevance in [0, 1]} for the mode, from the fetched data alone."""
    seeds = usable_seeds(walk)
    roots = {i.mbid for i in seeds}
    if not seeds:
        return {}
    if params.exclude_near:
        return outside_per_seed(walk, params).rel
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
