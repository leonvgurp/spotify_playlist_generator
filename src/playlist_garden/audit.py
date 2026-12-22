"""ID-mapping audit helpers (one-off; SAFE TO DELETE with scripts/spotify_id_audit.py after use).

Pure functions: stratify a sample, and judge one Spotify track against what MusicBrainz says.
There is no automatic pass or fail rule: the report is for a person to read.
"""

import random

from .matching import title_key
from .spotify_pick import Candidate, Recording, gate

BANDS = ("head", "mid", "tail")  # rank 1-10, 11-100, 101+ in the artist's ListenBrainz listens
SOURCES = ("labs-only", "mb-only", "both-agree", "both-disagree", "none")
CATEGORIES = ("confirmed-isrc", "confirmed-metadata", "different-version", "same-artist-different-song", "different-artist", "not-found", "unplayable", "relinked")  # fmt: skip


def band_of(rank):
    return "head" if rank <= 10 else "mid" if rank <= 100 else "tail"


def id_source(labs_id, mb_ids):
    mb = set(mb_ids)
    if labs_id and mb:
        return "both-agree" if labs_id in mb else "both-disagree"
    return "labs-only" if labs_id else "mb-only" if mb else "none"


def select(candidates, seed=42, per_stratum=30, disagreement_cap=30):
    """Stratified, reproducible choice. candidates: dicts with `band` and `id_source`.
    Every stratum gets up to `per_stratum`; every disagreement up to `disagreement_cap`."""
    rng = random.Random(seed)
    pool = sorted(candidates, key=lambda c: c["mbid"])  # fixed order, then a seeded shuffle
    rng.shuffle(pool)
    chosen, taken = [], {}
    for c in pool:
        key = (c["band"], c["id_source"])
        cap = disagreement_cap if c["id_source"] == "both-disagree" else per_stratum
        if taken.get(key, 0) < cap:
            taken[key] = taken.get(key, 0) + 1
            chosen.append(c)
    return chosen


def classify(cand: Candidate | None, rec: Recording, linked=False):
    """One Spotify id judged against MusicBrainz. -> a category from CATEGORIES."""
    if cand is None:
        return "not-found"
    if not cand.playable:
        return "unplayable"
    level = gate(cand, rec)
    if linked and level:
        return "relinked"
    if level:
        return level
    from .matching import normalized

    same_artist = bool({normalized(a) for a in rec.artists} & {normalized(a) for a in cand.artists})
    if not same_artist:
        return "different-artist"
    if title_key(cand.name) == title_key(rec.title):
        return "different-version"  # the right song under another length, ISRC or version
    return "same-artist-different-song"
