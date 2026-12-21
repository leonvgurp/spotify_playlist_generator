"""Request -> path template, quota group and units. Pure functions; standard library only."""

import re
from urllib.parse import urlsplit

ID = re.compile(r"^[A-Za-z0-9]{22}$")
GROUPS = (
    "search",
    "tracks",
    "artists",
    "albums",
    "playlists-read",
    "playlists-write",
    "me",
    "auth",
    "other",
)
DEFAULTS = {
    "window_hours": 24.0,  # window type (rolling vs fixed reset) is unknown
    "margin": 0.20,  # applied to the ceiling when one is known
    "export_reserve": 10,  # units never spent on non-export calls
    "rate_per_s": 3.0,  # client-side pacing (assumption)
    "in_flight": 2,
    "tracks_per_id": True,  # documented: ID-list lookups count one unit per item
    "playlist_items": "per_request",  # ASSUMED; "per_item" is the alternative
    "search_units": 1,  # assumed
    "default_units": 1,  # assumed
}


def template(url_or_path):
    """'/v1/tracks/<22 chars>?ids=...' -> '/tracks/{id}'. Never keeps ids or query strings."""
    parts = urlsplit(url_or_path)
    path = parts.path or "/"
    if parts.netloc.endswith("accounts.spotify.com"):
        return path  # '/api/token'
    if path.startswith("/v1/"):
        path = path[3:]
    out = []
    for segment in path.split("/"):
        if ID.match(segment) or segment.startswith("spotify:"):
            out.append("{id}")
        else:
            out.append(segment)
    return "/".join(out) or "/"


def is_auth(url_or_path):
    return urlsplit(url_or_path).netloc.endswith("accounts.spotify.com")


def group_of(method, tpl, auth=False):
    if auth:
        return "auth"
    method = method.upper()
    first = tpl.strip("/").split("/")[0]
    if first == "search":
        return "search"
    if first in ("tracks", "artists", "albums"):
        return first
    if "playlists" in tpl.split("/"):
        return "playlists-read" if method == "GET" else "playlists-write"
    if first == "me":
        return "me"
    return "other"


def count_items(params=None, json_body=None):
    """How many catalogue items a request names (ids= list, or uris in a body)."""
    params = params or {}
    ids = params.get("ids")
    if isinstance(ids, str) and ids:
        return len([i for i in ids.split(",") if i])
    if isinstance(json_body, dict):
        for key in ("uris", "tracks", "ids"):
            if isinstance(json_body.get(key), list):
                return max(1, len(json_body[key]))
    return 1


def units_for(method, tpl, group, items, settings):
    """-> (units, rule, assumed). `assumed` is False only where Spotify documents the rule."""
    items = max(1, int(items))
    if group == "auth":
        return 0, "token endpoint: no units", False
    if method.upper() == "GET" and group in ("tracks", "artists", "albums"):
        if items > 1 and settings.get("tracks_per_id", True):
            return items, "per id (documented)", False
        return 1, "one item (documented)", False
    if group == "playlists-write" and tpl.rstrip("/").endswith(("/tracks", "/items")):
        if settings.get("playlist_items") == "per_item":
            return items, "per item (ASSUMED: playlist add)", True
        return 1, "per request (ASSUMED: playlist add)", True
    if group == "search":
        return settings.get("search_units", 1), "per request (ASSUMED: search)", True
    return settings.get("default_units", 1), "per request (ASSUMED: default)", True
