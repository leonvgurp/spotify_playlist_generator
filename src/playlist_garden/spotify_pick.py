"""Choose a Spotify track for a recording MusicBrainz and ListenBrainz already chose.

Spotify identifies; it never selects. Nothing here looks at Spotify's search order, popularity,
followers or play counts: candidates are first sorted into a canonical order, and every tie is
broken by a fixed rule ending in the Spotify id, so shuffling the candidates cannot change the
pick. Pure functions, no network.

A candidate PASSES when its artist credit contains the recording's artist (or an alias, group or
member MusicBrainz lists for it) AND (its ISRC is one of the recording's MusicBrainz ISRCs OR the
title keys match, with the length within 3 s or, as a `same-song-edit` unless strict, outside it and
not a live-versus-studio mismatch). Version class and nearest length order the passing candidates;
they are tie-breaks, not gates.
"""

from dataclasses import dataclass, field

from .matching import normalized, title_key
from .versions import RANK, version_class

TOLERANCE_MS = 3000
RULES = ("not-an-edit", "version-class", "isrc-confirmed", "duration", "non-compilation", "release-date", "spotify-id")  # fmt: skip


@dataclass
class Candidate:
    """What we read from a Spotify search result. Not persisted (titles stay out of the store)."""

    id: str
    name: str
    artists: list[str]
    isrc: str = ""
    duration_ms: int = 0
    album: str = ""
    album_type: str = ""
    release_date: str = ""
    playable: bool = True


@dataclass
class Recording:
    """What MusicBrainz says about the canonical recording."""

    title: str
    artists: list[str]
    length_ms: int | None = None
    isrcs: list[str] = field(default_factory=list)
    # normalised alias / group / member names from MusicBrainz (see artists.py); may be empty
    equivalents: set[str] = field(default_factory=set)

    def wanted(self) -> set[str]:
        return {normalized(a) for a in self.artists if a} | self.equivalents


@dataclass
class Pick:
    id: str
    chosen_by: str
    passed: int
    level: str  # confirmed-isrc | confirmed-metadata | same-song-edit
    version: str
    flags: list[str]


def candidate_from(item: dict) -> Candidate | None:
    """A raw search/track item -> Candidate (None when it is not a usable track)."""
    if not isinstance(item, dict) or not item.get("id"):
        return None
    album = item.get("album") or {}
    return Candidate(
        id=item["id"],
        name=item.get("name", ""),
        artists=[a.get("name", "") for a in item.get("artists", []) if isinstance(a, dict)],
        isrc=((item.get("external_ids") or {}).get("isrc") or "").upper(),
        duration_ms=int(item.get("duration_ms") or 0),
        album=album.get("name", ""),
        album_type=album.get("album_type", ""),
        release_date=album.get("release_date", ""),
        playable=item.get("is_playable", True)
        and not item.get("is_local")
        and not item.get("restrictions"),  # fmt: skip
    )


def gate(c: Candidate, rec: Recording, strict_length=False):
    """-> 'confirmed-isrc' | 'confirmed-metadata' | 'same-song-edit' | None (does not pass).

    The artist must match (credit, alias, group or member). 'same-song-edit': the title key is equal
    but the length differs by more than 3 s (a shorter or longer edit); it passes unless
    `strict_length`, and a live-versus-studio mismatch never passes this way."""
    wanted = rec.wanted()
    if not wanted or not (wanted & {normalized(a) for a in c.artists}):
        return None
    if c.isrc and c.isrc.upper() in {i.upper() for i in rec.isrcs}:
        return "confirmed-isrc"
    if rec.length_ms and c.duration_ms and title_key(c.name) == title_key(rec.title):
        if abs(c.duration_ms - rec.length_ms) <= TOLERANCE_MS:
            return "confirmed-metadata"
        if not strict_length and not live_mismatch(c, rec):
            return "same-song-edit"
    return None


def live_mismatch(c: Candidate, rec: Recording) -> bool:
    """Live versus studio: one side is a live recording and the other is not."""
    return (version_class(c.name, c.album) == "live") != (version_class(rec.title) == "live")


def sort_key(c: Candidate, rec: Recording, level: str, intended: str):
    order = dict(RANK)
    if intended != "studio" and intended != "remaster":
        order = {intended: -1, **{k: v for k, v in RANK.items() if k != intended}}
    diff = abs(c.duration_ms - rec.length_ms) if rec.length_ms and c.duration_ms else 10**9
    return (
        1 if level == "same-song-edit" else 0,  # a confirmed length beats an edit of the song
        order[version_class(c.name, c.album)],
        0 if level == "confirmed-isrc" else 1,
        diff,
        1 if c.album_type == "compilation" else 0,
        c.release_date or "9999",
        c.id,
    )


def pick(candidates, rec: Recording, strict_length=False) -> Pick | None:
    """The canonical-form pick, or None when nothing passes (the song is then dropped)."""
    intended = version_class(rec.title)
    passing = []
    for c in candidates:
        if not c.playable:
            continue
        level = gate(c, rec, strict_length)
        if level:
            passing.append((sort_key(c, rec, level, intended), c, level))
    if not passing:
        return None
    passing.sort(key=lambda x: x[0])  # a total order: input order never matters
    best_key, best, level = passing[0]
    if len(passing) == 1:
        by = "only-candidate"
    else:
        second = passing[1][0]
        by = next((RULES[i] for i, (a, b) in enumerate(zip(best_key, second)) if a != b), "spotify-id")  # fmt: skip
    chosen_class = version_class(best.name, best.album)
    flags = []
    if chosen_class in ("live", "other") and chosen_class != intended:
        flags.append(f"version:{chosen_class}")
    return Pick(best.id, by, len(passing), level, chosen_class, flags)
