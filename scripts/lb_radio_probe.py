"""Step 3.1/3.3: how lb-radio behaves (order, repeatability, token need, rate headers), and tag
radio. Prints public catalogue data only; the token goes only to api.listenbrainz.org."""

import asyncio
import itertools

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import OpenData
from playlist_garden.walk import ALGORITHM

LB = "https://api.listenbrainz.org"
SOMBR = "502cf908-9921-48bc-bf0e-265c881c0156"
OLIVIA = "6925db17-f35e-42f3-a4eb-84ee6bf5d4b0"
UA = "playlist-garden/0.1"


def rate(r):
    return {k.lower()[12:]: v for k, v in r.headers.items() if k.lower().startswith("x-ratelimit")}


async def radio(client, headers, mbid, mode, n, per=5, label=""):
    r = await client.get(
        f"{LB}/1/lb-radio/artist/{mbid}",
        headers=headers,
        params={
            "mode": mode,
            "max_similar_artists": n,
            "max_recordings_per_artist": per,
            "pop_begin": 0,
            "pop_end": 100,
        },
    )
    return r, (r.json() if r.status_code == 200 else {})


async def main():
    s = Settings.load()
    anon = {"User-Agent": UA}
    auth = {**anon, "Authorization": f"Token {s.listenbrainz_token}"}
    async with httpx.AsyncClient(timeout=30) as client:
        data = OpenData(client, contact=s.open_data_contact)
        print("## token needed?")
        r, body = await radio(client, anon, SOMBR, "easy", 10)
        print(f"  no token: HTTP {r.status_code}, {len(body)} artists, rate headers {rate(r)}")
        r, body = await radio(client, auth, SOMBR, "easy", 10)
        print(f"  token:    HTTP {r.status_code}, {len(body)} artists, rate headers {rate(r)}")

        print("\n## repeatability and order (sombr, easy, max_similar_artists=50; 4 calls)")
        runs = []
        for _ in range(4):
            r, body = await radio(client, auth, SOMBR, "easy", 50)
            runs.append(list(body))
            print(f"  call: {len(body)} artists, remaining={rate(r).get('remaining')}")
        for (i, a), (j, b) in itertools.combinations(enumerate(runs), 2):
            print(
                f"  overlap run{i} vs run{j}: {len(set(a) & set(b))} common, same order of common: "
                f"{[x for x in a if x in b] == [x for x in b if x in a]}"
            )
        union = list(dict.fromkeys(x for run in runs for x in run))
        print(f"  union of 4 calls: {len(union)} artists")

        print(
            "\n## modes: how deep into the neighbour list (Olivia Rodrigo, which has labs similarity)"
        )
        labs = await data.labs_get("similar-artists", artist_mbids=OLIVIA, algorithm=ALGORITHM)
        pos = {r["artist_mbid"]: i for i, r in enumerate(labs)}
        print(f"  labs pinned similarity: {len(labs)} neighbours")
        for mode in ("easy", "medium", "hard"):
            ranks = []
            for _ in range(3):
                _, body = await radio(client, auth, OLIVIA, mode, 10)
                ranks += [pos.get(a, -1) for a in body if a != OLIVIA]
            known = sorted(x for x in ranks if x >= 0)
            print(
                f"  {mode:6}: {len(ranks)} artists over 3 calls; {len(known)} in labs list; "
                f"labs rank min/median/max = {known[0] if known else '-'}/"
                f"{known[len(known) // 2] if known else '-'}/{known[-1] if known else '-'}; "
                f"not in labs list: {len(ranks) - len(known)}"
            )

        print(
            "\n## sombr radio vs labs recording-neighbour artists ('back to friends', 7500 top_n)"
        )
        r, body = await radio(client, auth, SOMBR, "easy", 50)
        names = {a: (v[0]["similar_artist_name"] if v else "") for a, v in body.items()}
        print("  radio easy N=50 artists:", sorted(names.values(), key=str.casefold))
        print(
            "  recordings per artist (max):",
            max((len(v) for v in body.values()), default=0),
            "keys:",
            sorted(next(iter(body.values()))[0]) if body else "-",
        )

        print("\n## tag radio")
        for tag in ("indie pop", "alternative rock", "pop rock", "no-such-tag-xyz"):
            r = await client.get(
                f"{LB}/1/lb-radio/tags",
                headers=auth,
                params={"tag": tag, "operator": "or", "pop_begin": 0, "pop_end": 100, "count": 50},
            )
            body = r.json() if r.status_code == 200 and r.content else None
            if isinstance(body, list):
                print(
                    f"  {tag!r}: HTTP 200, list of {len(body)}; keys {sorted(body[0]) if body else '-'}"
                )
            else:
                shape = type(body).__name__ if body is not None else r.text[:100]
                print(
                    f"  {tag!r}: HTTP {r.status_code} {shape} "
                    f"{list(body)[:3] if isinstance(body, dict) else ''}"
                )
        r = await client.get(
            f"{LB}/1/lb-radio/tags",
            headers=auth,
            params={
                "tag": "indie pop",
                "operator": "or",
                "pop_begin": 0,
                "pop_end": 100,
                "count": 50,
            },
        )
        body = r.json()
        items = body if isinstance(body, list) else next(iter(body.values()))
        print("  first item:", items[0])


asyncio.run(main())
