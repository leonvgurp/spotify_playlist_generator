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


def version_class(title: str, album: str = "") -> str:
    """remaster > studio > live > other. A remastered studio recording counts as remaster."""
    text = f"{title} {album}"
    if LIVE.search(title) or LIVE.search(album):
        return "live"
    if REMASTER.search(text) and not OTHER.search(title.replace("Remaster", "")):
        return "remaster"
    if OTHER.search(title):
        return "other"
    return "studio"
