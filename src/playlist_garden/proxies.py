"""Recording-popularity proxies for artist-only seeds (A, B, C). Labelled proxies, not plays.

The bake-off script prints all three; the walk uses whichever the caller names.
"""

from .matching import alternate_version, normalized
from .open_data import OpenData  # noqa: F401  (type context)

EXCLUDED = {"Live", "Remix", "DJ-mix", "Compilation"}


async def artist_mbid(data, name):
    row = (await data.acr_lookup([(name, "")]))[0]
    if (
        row
        and row.get("artist_mbids")
        and normalized(row["artist_credit_name"]) == normalized(name)
    ):
        return row["artist_mbids"][0], "via acr-lookup"
    # acr-lookup resolves credits for songs; with no song it can miss or fuzzy-match.
    found = await data.mb("artist", query=f'artist:"{name.replace(chr(34), "")}"', limit=5)
    exact = [a for a in found.get("artists", []) if normalized(a["name"]) == normalized(name)]
    if exact:
        return exact[0]["id"], "via MB artist search (acr-lookup had no exact match)"
    return None, "no exact match"


async def proxy_a(data, mbid, name, n):
    query = (
        f"arid:{mbid} AND status:official AND (primarytype:single OR primarytype:album) "
        "AND NOT secondarytype:live AND NOT secondarytype:remix AND NOT secondarytype:compilation "
        "AND NOT secondarytype:dj-mix"
    )
    found = await data.mb("recording", query=query, limit=100)
    seen, cands = set(), []
    for r in found.get("recordings", []):
        key = normalized(r["title"])
        if key in seen or alternate_version(r["title"]) or r.get("disambiguation"):
            continue
        seen.add(key)
        cands.append(r)
    scored = []
    for r in cands[: n * 2]:  # bounded: two lookups per wanted pick
        detail = await data.mb(f"recording/{r['id']}", inc="releases+release-groups")
        groups = {
            rel["release-group"]["id"]
            for rel in detail.get("releases", [])
            if rel.get("release-group")
            and not (set(rel["release-group"].get("secondary-types", [])) & EXCLUDED)
        }
        single = any(
            rel.get("release-group", {}).get("primary-type") == "Single"
            for rel in detail.get("releases", [])
        )
        scored.append((len(groups), single, r["title"], r["id"]))
    scored.sort(key=lambda t: (-t[0], not t[1], t[2]))
    canon = await data.canonical([s[3] for s in scored[:n]])
    return [
        (f"{t} [{g} rgs{' single' if s else ''}]", c) for (g, s, t, _), c in zip(scored, canon)
    ][:n], len(found.get("recordings", []))


async def single_candidates(data, mbid, n):
    """MB part of proxy B: singles ranked by rating votes, then earliest date. No labs calls."""
    groups, offset = [], 0
    while True:
        page = await data.mb(
            "release-group", artist=mbid, type="single", inc="ratings", limit=100, offset=offset
        )
        got = page.get("release-groups", [])
        groups += got
        offset += len(got)
        if not got or offset >= page.get("release-group-count", 0):
            break
    keep = [
        g
        for g in groups
        if not (set(g.get("secondary-types", [])) & EXCLUDED)
        and not alternate_version(g["title"])
        and not g.get("disambiguation")
    ]
    keep.sort(
        key=lambda g: (
            -(g.get("rating") or {}).get("votes-count", 0),
            g.get("first-release-date") or "9999",
            g["title"],
        )
    )
    return keep[: n * 3], len(groups), len(keep)


def accept_titles(mbid, window, rows, n):
    """Keep acr-lookup rows credited to this artist whose title matches the single's title."""
    picks, seen = [], set()
    for g, row in zip(window, rows):
        if not row or mbid not in (row.get("artist_mbids") or []):
            continue
        if normalized(row["recording_name"]) != normalized(g["title"]):
            continue
        if row["recording_mbid"] in seen:
            continue
        seen.add(row["recording_mbid"])
        votes = (g.get("rating") or {}).get("votes-count", 0)
        picks.append((f"{g['title']} [{votes} votes]", row["recording_mbid"]))
    return picks[:n]


async def proxy_b(data, mbid, name, n):
    window, total, kept = await single_candidates(data, mbid, n)
    rows = await data.acr_lookup([(name, g["title"]) for g in window])
    return accept_titles(mbid, window, rows, n), total, kept


async def proxy_c(spotify, name, n):
    query = 'artist:"' + name.replace('"', "") + '"'
    tracks = await spotify.search(query, "track")
    wanted = normalized(name)
    own = [t for t in tracks if any(normalized(a.name) == wanted for a in t.artists)]
    return [
        (f"{t.name} [{t.duration_ms / 1000:.0f}s {t.isrc or 'no-isrc'} {t.id}]", t.id) for t in own
    ][:n], len(tracks)
