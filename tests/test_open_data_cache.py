import asyncio
import time

import httpx

from playlist_garden.open_data import DiskCache, OpenData


def make(handler, cache):
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return OpenData(client, cache=cache), client


def test_disk_cache_serves_a_new_process_without_network_and_caches_misses(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        if "acr-lookup" in request.url.path:
            return httpx.Response(
                200,
                json=[
                    {
                        "index": 0,
                        "artist_mbids": ["A"],
                        "artist_credit_name": "X",
                        "recording_mbid": "R",
                    }
                ],
            )
        if "spotify-id-from-mbid" in request.url.path:
            return httpx.Response(200, json=[])  # a miss
        return httpx.Response(200, json=[{"artist_mbid": "N", "name": "n", "score": 5}])

    path = tmp_path / "cache.sqlite3"

    async def first():
        data, client = make(handler, DiskCache(path))
        await data.labs_get("similar-artists", artist_mbids="S", algorithm="a")
        await data.acr_lookup([("X", "song")])
        assert await data.spotify_ids(["R"]) == [[]]
        await client.aclose()

    asyncio.run(first())
    assert len(calls) == 3

    async def second():  # a brand-new OpenData: empty memo, same disk cache
        data, client = make(handler, DiskCache(path))
        assert (await data.labs_get("similar-artists", artist_mbids="S", algorithm="a"))[0][
            "artist_mbid"
        ] == "N"
        assert (await data.acr_lookup([("X", "song")]))[0]["recording_mbid"] == "R"
        assert await data.spotify_ids(["R"]) == [[]]  # the miss is cached, not re-asked
        await client.aclose()

    asyncio.run(second())
    assert len(calls) == 3  # no new network calls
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
