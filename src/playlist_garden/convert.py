"""Spotify conversion: an interface only for now. Generation never needs Spotify.

When implemented, `convert` takes a generated document, maps each selected row to a Spotify
track (the labs Spotify id first, then a capped search with title/duration/ISRC checks via
`matching.verify_track` and one batched `GET /tracks?ids=`), replaces unresolvable rows with the
next reserve, and respects `Settings.spotify_search_cap` and the stored Spotify block.
"""

from typing import Protocol


class ConvertPlaylist(Protocol):
    async def convert(self, doc: dict, *, search_cap: int) -> dict: ...


class NotAvailable:
    """Placeholder bound in the app until conversion is built."""

    async def convert(self, doc: dict, *, search_cap: int) -> dict:
        raise NotImplementedError(
            "Converting to a Spotify playlist is not available yet. "
            "Download the CSV or JSON, which already include labs Spotify IDs where known."
        )
