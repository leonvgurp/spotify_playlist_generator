"""Artist-name equivalence from MusicBrainz (no Spotify involved).

A Spotify credit names the same artist as MusicBrainz when it equals (after normalising) any of:
the credited names of the recording, the artist's name, its aliases, or the names of its groups and
members (MusicBrainz "member of band" relations). Superset credits (featured artists) still match
because one shared name is enough. Lookups use `inc=aliases+artist-rels` through OpenData.mb, which
is rate-limited (1/s) and cached for 30 days.
"""

from .matching import normalized

GROUP_RELATIONS = {"member of band"}


def names_in(artist: dict) -> set[str]:
    """Normalised names from one MusicBrainz artist document (its own, aliases, group/members)."""
    names = {artist.get("name", "")}
    names |= {a.get("name", "") for a in artist.get("aliases") or [] if isinstance(a, dict)}
    for rel in artist.get("relations") or []:
        if isinstance(rel, dict) and rel.get("type") in GROUP_RELATIONS:
            names.add((rel.get("artist") or {}).get("name", ""))
    return {n for n in (normalized(x) for x in names if isinstance(x, str)) if n}


def credit_artist_mbids(recording: dict) -> list[str]:
    return [
        c["artist"]["id"]
        for c in recording.get("artist-credit", [])
        if isinstance(c, dict) and isinstance(c.get("artist"), dict) and c["artist"].get("id")
    ]


async def equivalent_names(data, artist_mbids) -> set[str]:
    """Normalised equivalent names for these artists. A failed lookup contributes nothing."""
    from .providers import ProviderError

    out: set[str] = set()
    for mbid in dict.fromkeys(artist_mbids):
        try:
            out |= names_in(await data.mb(f"artist/{mbid}", inc="aliases+artist-rels"))
        except ProviderError:
            continue
    return out


async def recording_with_equivalents(data, mbid):
    """The canonical recording as the audit and export judge it: title, credited names, length,
    ISRCs and equivalent names, all from MusicBrainz."""
    from .spotify_pick import Recording

    found = await data.mb(f"recording/{mbid}", inc="isrcs+artist-credits")
    names = [
        c.get("name") or c["artist"]["name"]
        for c in found.get("artist-credit", [])
        if isinstance(c, dict) and (c.get("name") or isinstance(c.get("artist"), dict))
    ]
    rec = Recording(found.get("title", ""), names, found.get("length"), found.get("isrcs") or [])
    rec.equivalents = await equivalent_names(data, credit_artist_mbids(found))
    return rec
