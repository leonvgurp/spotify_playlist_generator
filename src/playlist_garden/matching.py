import re
import unicodedata

from .models import Track


def _is_latin(char):
    try:
        return unicodedata.name(char).startswith("LATIN")
    except ValueError:
        return False


def normalized(value):
    """Case-fold, strip punctuation, and fold accents on LATIN letters only.

    Combining marks are meaningful in other scripts: dakuten (ガ vs カ), the Cyrillic breve
    (Й vs И) and Indic vowel signs change the letter or the word, so they are kept there."""
    value = unicodedata.normalize("NFKD", value.casefold())
    kept, base = [], ""
    for char in value:
        if unicodedata.combining(char):
            if _is_latin(base):
                continue  # Latin accent: fold it away
        else:
            base = char
        kept.append(char)
    folded = unicodedata.normalize("NFC", "".join(kept))
    # Letters, digits AND combining marks stay inside a word; \w alone would cut Indic vowel signs.
    spaced = "".join(
        c if c.isalnum() or unicodedata.category(c).startswith("M") else " " for c in folded
    )
    return " ".join(spaced.split())


def recording_key(track: Track):
    if track.isrc:
        return "isrc:" + track.isrc.upper()
    # Conservative name-based backup when the catalogue does not expose an ISRC.
    title = re.sub(r"\s*[-(]\s*(?:\d{4}\s+)?remaster(?:ed)?.*$", "", track.name, flags=re.I)
    return "name:" + normalized(title) + ":" + ",".join(sorted(a.id for a in track.artists))


def alternate_version(title):
    return bool(
        re.search(
            r"(?:\s[-–—]\s|\()[^()]*(?:\blive\b|\bremaster(?:ed)?\b|\bremix\b|"
            r"\bacoustic\b|\binstrumental\b|\bkaraoke\b|\bdemo\b|\bedit\b)",
            title,
            re.I,
        )
    )


def choose_match(artist, title, results):
    """Require exact normalized artist/title; do not guess between uncertain recordings."""
    valid = [
        t
        for t in results
        if t.playable
        and normalized(t.name) == normalized(title)
        and any(normalized(a.name) == normalized(artist) for a in t.artists)
        and not alternate_version(t.name)
    ]
    if not valid:
        return None
    keys = {recording_key(t) for t in valid}
    if len(keys) != 1:
        return None
    return min(valid, key=lambda t: t.id)


LIVE_ALBUM = re.compile(r"\b(live|in concert|unplugged|bootleg)\b", re.I)
DURATION_TOLERANCE_MS = 3000
# Remasters are not excluded: they are often the canonical Spotify release. A wrong edit is
# caught by the duration check instead.
_ALTERNATE = re.compile(
    r"(?:\s[-–—]\s|\()[^()]*(?:\blive\b|\bremix\b|\bacoustic\b|\binstrumental\b|"
    r"\bkaraoke\b|\bdemo\b|\bedit\b)",
    re.I,
)


def alternate_edit(title):
    return bool(_ALTERNATE.search(title))


DASH_MARKER = re.compile(
    r"\s[-–—]\s[^()]*\b(?:live|remaster(?:ed)?|remix|acoustic|instrumental|karaoke|demo|edit|"
    r"mono|stereo|version|mix)\b.*$",
    re.I,
)


def title_key(title):
    """Normalized title without parenthetical or dash-suffix markers.

    'Song (feat. X)' and 'Song - Remastered 2011' both become 'song'. Whether such a version is
    acceptable is decided separately by `alternate_version`."""
    title = DASH_MARKER.sub("", title)
    # Spaces are dropped so "Hyperballad" equals MusicBrainz's hyphenated "Hyper-Ballad".
    return normalized(re.sub(r"\([^)]*\)|\[[^\]]*\]", " ", title)).replace(" ", "")


def candidate_problem(track, artist):
    """Why a Spotify track must not be picked for `artist` without any MusicBrainz reference.

    Returns None when acceptable. Used for the Spotify-search-order proxy (C)."""
    if not track.playable:
        return "unplayable"
    if not any(normalized(a.name) == normalized(artist) for a in track.artists):
        return "artist_mismatch"
    if alternate_edit(track.name):
        return "alternate_title"
    if track.album_type == "compilation":
        return "compilation_album"
    if LIVE_ALBUM.search(track.album or ""):
        return "live_album"
    return None


def verify_track(track, artist, title, length_ms=None, isrc=None):
    """Check a Spotify track against what was intended. Returns 'ok' or a reason code.

    A matching ISRC is accepted outright. Otherwise the artist must be credited, the title must
    match once parenthetical markers are stripped, it must not be an alternate version unless the
    intended title is one, and the duration must be within ~3 s of `length_ms` when known."""
    if track is None:
        return "missing"
    if not track.playable:
        return "unplayable"
    if isrc and track.isrc and track.isrc.upper() == isrc.upper():
        return "ok"
    if not any(normalized(a.name) == normalized(artist) for a in track.artists):
        return "artist_mismatch"
    if title_key(track.name) != title_key(title):
        return "title_mismatch"
    if alternate_edit(track.name) and not alternate_edit(title):
        return "alternate_version"
    if length_ms and abs(track.duration_ms - length_ms) > DURATION_TOLERANCE_MS:
        return "duration_mismatch"
    return "ok"
