import asyncio
import time

import httpx

from playlist_garden.open_data import DiskCache, OpenData


def make(handler, cache):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenData(client, cache=cache), client


def test_only_musicbrainz_is_cached_on_disk_and_misses_are_cached(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.host)
        if "labs" in request.url.host:
            return httpx.Response(200, json=[{"artist_mbid": "N", "name": "n", "score": 5}])
        if request.url.params.get("query", "").startswith("artist:"):
            return httpx.Response(200, json={"artists": []})  # a miss
        return httpx.Response(200, json={"name": "Seed"})

    path = tmp_path / "cache.sqlite3"

    async def run():
        data, client = make(handler, DiskCache(path))
        data.mb_limiter.interval = 0
        await data.labs_get("similar-artists", artist_mbids="S", algorithm="a")
        await data.mb("artist/S", inc="tags")
        await data.mb("artist", query='artist:"Nobody"')
        await client.aclose()

    asyncio.run(run())
    assert sorted(calls) == ["labs.api.listenbrainz.org", "musicbrainz.org", "musicbrainz.org"]
    calls.clear()
    asyncio.run(run())  # new process: MB (incl. the miss) from disk, labs asked again
    assert calls == ["labs.api.listenbrainz.org"]
    assert oct((path.stat().st_mode) & 0o777) == "0o600"


def test_disk_cache_entries_expire(tmp_path):
    cache = DiskCache(tmp_path / "c.sqlite3", ttl=0.05)
    cache.put("k", {"v": 1})
    assert cache.get("k") == (True, {"v": 1})
    time.sleep(0.1)
    assert cache.get("k") == (False, None)


def test_artist_tags_use_one_batched_search_and_are_cached_per_artist(tmp_path):
    seen = []

    def handler(request):
        seen.append(request.url.params["query"])
        return httpx.Response(
            200,
            json={
                "artists": [
                    {
                        "id": "A",
                        "tags": [{"name": "rock", "count": 3}, {"name": "pop", "count": 9}],
                    },
                    {"id": "B", "tags": []},
                ]
            },
        )

    async def scenario():
        data, client = make(handler, DiskCache(tmp_path / "c.sqlite3"))
        data.mb_limiter.interval = 0
        got = await data.artist_tags(["A", "B"])
        assert got == {"A": ["pop", "rock"], "B": []}
        assert len(seen) == 1 and "A OR B" in seen[0]
        await data.artist_tags(["A"])  # served from memo/cache
        assert len(seen) == 1
        await client.aclose()

    asyncio.run(scenario())


def test_server_errors_are_retried_with_backoff(tmp_path, monkeypatch):
    import asyncio as aio

    sleeps = []

    async def no_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(aio, "sleep", no_sleep)
    state = {"n": 0}

    def handler(request):
        state["n"] += 1
        return httpx.Response(500) if state["n"] < 3 else httpx.Response(200, json={"ok": True})

    async def go():
        data, client = make(handler, None)
        data.mb_limiter.interval = 0
        got = await data.mb("artist/x")
        await client.aclose()
        return got

    assert asyncio.run(go()) == {"ok": True} and state["n"] == 3 and len(sleeps) == 2


def test_an_overloaded_musicbrainz_gives_a_clear_message_after_the_allowed_tries(monkeypatch):
    import asyncio

    import httpx

    from playlist_garden.open_data import OpenData
    from playlist_garden.providers import ProviderError

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(502, headers={"Retry-After": "1"})

    async def go(**kw):
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        data = OpenData(client, **kw)
        data.mb_limiter.interval = 0
        return await data.mb("artist", query="x")

    for kwargs, tries in (({"max_attempts": 2, "max_pause": 3}, 2), ({}, 9)):
        calls.clear()
        try:
            asyncio.run(go(**kwargs))
            raise AssertionError("expected a ProviderError")
        except ProviderError as exc:
            message = str(exc)
        assert len(calls) == tries
        assert "MusicBrainz is overloaded" in message and "HTTP 502" in message
        assert f"{tries} tries" in message and "not yours" in message
