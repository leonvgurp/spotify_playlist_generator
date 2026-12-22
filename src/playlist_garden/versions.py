"""Classify a recording title / album as remaster, studio, live or other. Pure; no network."""

import re

LIVE = re.compile(r"\b(live|in concert|unplugged|bootleg|on stage|at the|session)\b", re.I)
OTHER = re.compile(
    r"\b(remix|mix|acoustic|karaoke|demo|instrumental|cover|edit|version|rework|"
    r"sped up|slowed|reverb|8d|tribute|medley|radio|extended|a cappella|piano)\b",
    re.I,
)
REMASTER = re.compile(r"\bremaster(?:ed)?\b", re.I)
RANK = {"remaster": 0, "studio": 1, "live": 2, "other": 3}

# A venue or a full date in a bracket or dash suffix marks a live recording even without the word
# "live" ("Song (Wembley Stadium, 1986-07-12)"). A bare year ("Remastered 2011") is not a date.
_VENUE = r"stadium|arena|hall|theat(?:re|er)|club|festival|ballroom|bowl|amphitheat(?:re|er)|auditorium|palladium|coliseum|forum|garden|gardens"  # fmt: skip
_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_DATE = re.compile(
    rf"\b\d{{4}}[-/.]\d{{1,2}}[-/.]\d{{1,2}}\b|\b\d{{1,2}}[-/.]\d{{1,2}}[-/.]\d{{2,4}}\b|"
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+{_MONTH}\s+\d{{4}}\b|\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+\d{{4}}\b",
    re.I,
)
_VENUE_WORD = re.compile(rf"\b(?:{_VENUE})\b", re.I)
_BRACKETS = re.compile(r"\(([^)]*)\)|\[([^\]]*)\]|\s[-–—]\s(.*)$")


def live_marker(title: str) -> bool:
    """True when a bracket or dash suffix names a venue or a full date, or says 'live at/in'."""
    for groups in _BRACKETS.findall(title):
        text = next((g for g in groups if g), "")
        if REMASTER.search(text):
            continue  # remaster markers stay remaster
        if re.search(r"\b(?:live|recorded)\s+(?:at|in|from)\b|^\s*@", text, re.I):
            return True
        if _DATE.search(text) or _VENUE_WORD.search(text):
            return True
    return False


def version_class(title: str, album: str = "") -> str:
    """remaster > studio > live > other. A remastered studio recording counts as remaster."""
    text = f"{title} {album}"
    if LIVE.search(title) or LIVE.search(album) or live_marker(title):
        return "live"
    if REMASTER.search(text) and not OTHER.search(title.replace("Remaster", "")):
        return "remaster"
    if OTHER.search(title):
        return "other"
    return "studio"


def live_group(title: str, album: str = "") -> str:
    """Coarse class for comparing two versions of one song: remaster counts as studio."""
    cls = version_class(title, album)
    return "studio" if cls == "remaster" else cls
