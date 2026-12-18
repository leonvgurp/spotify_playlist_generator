"""Turn what the user typed (a name, a Spotify link/URI, a MusicBrainz link) into MBIDs.

Spotify-free: a Spotify link is mapped through MusicBrainz URL relationships; names go to
MusicBrainz artist search (acr-lookup is unreliable without a song title, so it is used for songs).
Ambiguous matches come back as choices for the user, never silently picked."""

import re

from .matching import normalized, title_key
from .open_data import OpenData
from .providers import ProviderError

UUID = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
SPOTIFY = re.compile(
    r"(?:spotify:(artist|track):|https://open\.spotify\.com/(?:intl-[a-z]+/)?(artist|track)/)"
    r"([A-Za-z0-9]{22})"
)
MUSICBRAINZ = re.compile(rf"(?:https://musicbrainz\.org/(artist|recording)/)?({UUID})")


def card(a, how):
    return {
        "mbid": a["id"],
        "name": a["name"],
        "disambiguation": a.get("disambiguation", ""),
        "type": a.get("type", ""),
        "country": a.get("country", ""),
        "match": a.get("score", 100),
        "how": how,
    }


async def resolve_artist(data: OpenData, query: str):
    """-> {"choices": [...], "ambiguous": bool}. One exact, unique match is not ambiguous."""
    query = query.strip()
    link = SPOTIFY.fullmatch(query)
    if link and (link.group(1) or link.group(2)) == "artist":
        found = await data.mb(
            "url", resource=f"https://open.spotify.com/artist/{link.group(3)}", inc="artist-rels"
        )
        artists = [r["artist"] for r in found.get("relations", []) if r.get("artist")]
        return {
            "choices": [
                card(a, "musicbrainz-url") | {"spotify_id": link.group(3)} for a in artists
            ],
            "ambiguous": len(artists) > 1,
            "note": "" if artists else "MusicBrainz has no artist linked to that Spotify page.",
        }
    mb = MUSICBRAINZ.fullmatch(query)
    if mb:
        found = await data.mb(f"artist/{mb.group(2)}")
        return {"choices": [card(found, "given")] if found.get("id") else [], "ambiguous": False}
    try:
        found = await data.mb("artist", query=f'artist:"{query.replace(chr(34), "")}"', limit=8)
    except ProviderError as down:
        # MusicBrainz is overloaded: find the artist through ListenBrainz instead.
        try:
            return await artist_via_listenbrainz(data, query)
        except ProviderError:
            raise down from None
    choices = [card(a, "musicbrainz-search") for a in found.get("artists", [])]
    exact = [c for c in choices if normalized(c["name"]) == normalized(query)]
    # Only a single exact name match with no rival close behind it is safe to auto-confirm.
    ambiguous = not (len(exact) == 1 and all(c["match"] < 90 for c in choices if c not in exact))
    return {"choices": choices, "ambiguous": ambiguous}


async def artist_via_listenbrainz(data: OpenData, query: str):
    """Fallback when MusicBrainz is down: ListenBrainz's recording text search returns recordings
    whose credited artist name matches; their canonical MBIDs give the artist MBID.

    There is no disambiguation text here, so each choice shows sample songs. Never auto-trusted
    beyond a single exact name; two artists with the same name come back as choices."""
    rows = await data.labs_post("recording-search", [{"query": query}])
    same = [
        r
        for r in rows
        if isinstance(r, dict)
        and normalized(r.get("artist_credit_name", "")) == normalized(query)
        and r.get("recording_mbid")
    ][:10]
    note = (
        "MusicBrainz is overloaded right now, so this match came from ListenBrainz. Check the "
        "example songs to be sure it is the right artist."
    )
    if not same:
        return {"choices": [], "ambiguous": False, "note": note + " Nothing matched that name."}
    canon = await data.canonical_rows([r["recording_mbid"] for r in same])
    by = {c["recording_mbid"]: c for c in canon if c}
    artists: dict[str, dict] = {}
    for r in same:
        credit = (by.get(r["recording_mbid"]) or {}).get("artist_credit_mbids") or []
        if len(credit) == 1:  # a single-artist credit; collaborations are skipped
            found = artists.setdefault(credit[0], {"name": r["artist_credit_name"], "songs": []})
            found["songs"].append(r["recording_name"])
    choices = [
        {
            "mbid": mbid,
            "name": a["name"],
            "disambiguation": "e.g. " + ", ".join(a["songs"][:2]),
            "type": "",
            "country": "",
            "match": 100,
            "how": "listenbrainz-search",
        }
        for mbid, a in artists.items()
    ]
    return {"choices": choices, "ambiguous": len(choices) != 1, "note": note}


async def resolve_song(data: OpenData, artist_name: str, artist_mbid: str, query: str):
    """-> {"title", "mbid" (canonical, or None), "found"} for a song name or a Spotify track link."""
    query = query.strip()
    link = SPOTIFY.fullmatch(query)
    if link and (link.group(1) or link.group(2)) == "track":
        found = await data.mb(
            "url", resource=f"https://open.spotify.com/track/{link.group(3)}", inc="recording-rels"
        )
        recs = [r["recording"] for r in found.get("relations", []) if r.get("recording")]
        if recs:
            canon = (await data.canonical_rows([recs[0]["id"]]))[0]
            return {
                "title": recs[0]["title"],
                "mbid": canon["canonical_recording_mbid"],
                "spotify_id": link.group(3),
                "found": True,
            }
        return {"title": query, "mbid": None, "spotify_id": link.group(3), "found": False}
    (row,) = await data.acr_lookup([(artist_name, query)])
    ok = (
        row
        and artist_mbid in (row.get("artist_mbids") or [])
        and title_key(row.get("recording_name", "")) == title_key(query)
    )
    if ok:
        return {"title": row["recording_name"], "mbid": row["recording_mbid"], "found": True}
    return {"title": query, "mbid": None, "found": False}
