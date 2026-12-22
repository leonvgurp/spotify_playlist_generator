"""ID-mapping audit helpers (one-off; SAFE TO DELETE with scripts/spotify_id_audit.py after use).

Pure functions: stratify a sample, and judge one Spotify track against what MusicBrainz says.
There is no automatic pass or fail rule: the report is for a person to read.
"""

import random

from .matching import normalized, title_key
from .spotify_pick import TOLERANCE_MS, Candidate, Recording, gate, live_mismatch
from .versions import live_group

BANDS = ("head", "mid", "tail")  # rank 1-10, 11-100, 101+ in the artist's ListenBrainz listens
SOURCES = ("labs-only", "mb-only", "both-agree", "both-disagree", "none")
CATEGORIES = (
    "confirmed-isrc", "confirmed-metadata", "confirmed-credit-variant", "same-song-edit",
    "different-version", "different-artist", "different-song", "not-found", "unplayable", "relinked",
)  # fmt: skip
# Hard errors are the headline: the id is not the song (or cannot be used as it stands).
HARD = ("different-artist", "different-song", "not-found", "unplayable")
# Soft: the song is right but flagged (credit naming, an edit of another length, another version).
SOFT = ("confirmed-credit-variant", "same-song-edit", "different-version", "relinked")
PASSES = ("confirmed-isrc", "confirmed-metadata", "confirmed-credit-variant", "same-song-edit")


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
    """One Spotify id judged against MusicBrainz. -> a category from CATEGORIES.

    Artist equivalence includes MusicBrainz aliases, groups and members (rec.equivalents)."""
    if cand is None:
        return "not-found"
    if not cand.playable:
        return "unplayable"
    artist_ok = bool(rec.wanted() & {normalized(a) for a in cand.artists})
    same_title = title_key(cand.name) == title_key(rec.title)
    delta = (
        abs(cand.duration_ms - rec.length_ms) if rec.length_ms and cand.duration_ms else None
    )  # fmt: skip
    isrc = bool(cand.isrc and cand.isrc.upper() in {i.upper() for i in rec.isrcs})
    if artist_ok and isrc:
        found = "confirmed-isrc"
    elif isrc and same_title:
        found = "confirmed-credit-variant"  # same recording by ISRC, credited under another name
    elif not same_title:
        found = "different-song" if artist_ok else "different-artist"
    elif delta is None:
        found = "different-version" if artist_ok else "different-artist"  # length unknown
    elif live_group(cand.name, cand.album) != live_group(rec.title):
        found = "different-version" if artist_ok else "different-artist"
    elif delta <= TOLERANCE_MS:
        found = "confirmed-metadata" if artist_ok else "confirmed-credit-variant"
    else:
        found = "same-song-edit" if artist_ok else "different-artist"
    if linked and found in PASSES:
        return "relinked"
    return found


def legacy_classify(cand: Candidate | None, rec: Recording, linked=False):
    """The round-1 classifier (exact artist names, 3 s gate), kept so the recheck can say what a
    case was called then. Returns the old category names."""
    if cand is None:
        return "not-found"
    if not cand.playable:
        return "unplayable"
    plain = Recording(rec.title, rec.artists, rec.length_ms, rec.isrcs)
    level = gate(cand, plain, strict_length=True)
    if linked and level:
        return "relinked"
    if level:
        return level
    if not ({normalized(a) for a in rec.artists} & {normalized(a) for a in cand.artists}):
        return "different-artist"
    if title_key(cand.name) == title_key(rec.title):
        return "different-version"
    return "same-artist-different-song"


def export_decision(category, cand, rec, strict_length=False):
    """What the export does with a verified id: 'ok', 'edit-variant' (passes, counted) or 'fail'
    (substitute a reserve). Hard errors and live-versus-studio mismatches fail; edits pass unless
    strict_length."""
    if category in HARD:
        return "fail"
    if category == "different-version":
        return "fail" if cand is not None and live_mismatch(cand, rec) else "ok"
    if category == "same-song-edit":
        return "fail" if strict_length else "edit-variant"
    return "ok"


def wilson(k, n, z=1.96):
    """95% Wilson score interval for k of n (as fractions)."""
    if n == 0:
        return (0.0, 0.0)
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * ((p * (1 - p) / n + z * z / (4 * n * n)) ** 0.5) / d
    return (max(0.0, centre - half), min(1.0, centre + half))


def rates(categories):
    """categories: list of category names -> counts, hard and soft error rates with intervals."""
    n = len(categories)
    hard = sum(1 for c in categories if c in HARD)
    soft = sum(1 for c in categories if c in SOFT)
    return {
        "n": n,
        "hard": hard,
        "soft": soft,
        "hard_rate": hard / n if n else 0.0,
        "hard_ci": wilson(hard, n),
        "soft_rate": soft / n if n else 0.0,
        "soft_ci": wilson(soft, n),
    }


def deltas(cand, rec):
    """Numbers only (no titles) for a non-confirmed case."""
    if cand is None:
        return {"duration_delta_ms": None, "isrc_match": None, "title_key_equal": None, "artist_equivalent": None}  # fmt: skip
    return {
        "duration_delta_ms": (cand.duration_ms - rec.length_ms)
        if rec.length_ms and cand.duration_ms
        else None,  # fmt: skip
        "isrc_match": bool(cand.isrc and cand.isrc.upper() in {i.upper() for i in rec.isrcs}),
        "title_key_equal": title_key(cand.name) == title_key(rec.title),
        "artist_equivalent": bool(rec.wanted() & {normalized(a) for a in cand.artists}),
    }


def frame_split(round_size=100, playlist_share=0.6):
    """How many of a round's ids come from each frame."""
    playlist = round(round_size * playlist_share)
    return playlist, round_size - playlist
