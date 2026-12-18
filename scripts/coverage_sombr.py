"""Step 1.1: why does sombr have no similarity data? Prints only public catalogue facts.

Checks MusicBrainz entries for the name, labs artist/recording similarity under every algorithm
string, and (token, api.listenbrainz.org only) lb-radio. The token is never printed."""

import asyncio
import re

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import LABS, USER_AGENT, OpenData

LB = "https://api.listenbrainz.org"
RESOLVED = "502cf908-9921-48bc-bf0e-265c881c0156"
SONGS = ["homewrecker", "my body isnt ready", "back to friends", "undressed"]


async def algos(client):
    out = {}
    for ep, param in (
        ("similar-artists", "artist_mbids"),
        ("similar-recordings", "recording_mbids"),
    ):
        r = await client.get(
            f"{LABS}/{ep}/json",
            headers={"User-Agent": USER_AGENT},
            params={param: "00000000-0000-0000-0000-000000000000", "algorithm": "x"},
        )
        out[ep] = re.findall(r"&#39;([^&]+)&#39;", r.text.split("permitted:")[1].split("(type=")[0])
    return out


def short(a):
    return re.sub(r"_threshold_\d+_limit_\d+_skip_\d+", "", a)


async def main():
    s = Settings.load()
    async with httpx.AsyncClient(timeout=30) as client:
        data = OpenData(client, contact=s.open_data_contact)
        search = await data.mb("artist", query='artist:"sombr"', limit=10)
        print("## MusicBrainz artists matching 'sombr'")
        for a in search["artists"]:
            print(
                f"  {a['id']} score={a.get('score')} {a['name']!r} type={a.get('type')} "
                f"country={a.get('country')} disamb={a.get('disambiguation')!r}"
                f"{'  <-- resolved' if a['id'] == RESOLVED else ''}"
            )
        full = await data.mb(f"artist/{RESOLVED}", inc="tags+genres+url-rels+aliases")
        print("tags:", [(t["name"], t["count"]) for t in full.get("tags", [])])
        print("genres:", [(t["name"], t["count"]) for t in full.get("genres", [])])
        print("aliases:", [a["name"] for a in full.get("aliases", [])])
        print("life-span:", full.get("life-span"))
        urls = [r["url"]["resource"] for r in full.get("relations", []) if "url" in r]
        print("url-rels:", [u.split("/")[2] for u in urls])

        al = await algos(client)
        print(f"\n## artist similarity, {len(al['similar-artists'])} algorithm strings")
        for a in al["similar-artists"]:
            try:
                rows = await data.labs_get("similar-artists", artist_mbids=RESOLVED, algorithm=a)
            except Exception as e:
                print(f"  {short(a)}: ERROR {type(e).__name__}")
                continue
            print(
                f"  {short(a)}: n={len(rows)}  first={[r.get('name') for r in rows[:4] if 'name' in r]}"
            )

        print(
            "\n## sombr's four songs: acr-lookup -> canonical MBID -> similar-recordings per algorithm"
        )
        rows = await data.acr_lookup([("sombr", t) for t in SONGS])
        for t, r in zip(SONGS, rows):
            if not r:
                print(f"  {t}: acr-lookup found nothing")
                continue
            canon = (await data.canonical([r["recording_mbid"]]))[0]
            counts = {}
            for a in al["similar-recordings"]:
                try:
                    res = await data.labs_get(
                        "similar-recordings", recording_mbids=canon, algorithm=a
                    )
                    counts[short(a)] = len(res)
                except Exception as e:
                    counts[short(a)] = type(e).__name__
            print(f"  {t}: recording={r['recording_mbid']} canonical={canon}")
            for k, v in counts.items():
                print(f"      {k}: {v}")

        print("\n## lb-radio (api.listenbrainz.org)")
        headers = {"User-Agent": USER_AGENT}
        if s.listenbrainz_token:
            headers["Authorization"] = f"Token {s.listenbrainz_token}"
        for mode in ("easy", "medium", "hard"):
            r = await client.get(
                f"{LB}/1/lb-radio/artist/{RESOLVED}",
                headers=headers,
                params={
                    "mode": mode,
                    "max_similar_artists": 10,
                    "max_recordings_per_artist": 3,
                    "pop_begin": 0,
                    "pop_end": 100,
                },
            )
            body = r.json() if r.content and r.status_code == 200 else {}
            print(
                f"  artist radio {mode}: HTTP {r.status_code} type={type(body).__name__} "
                f"keys={list(body)[:5] if isinstance(body, dict) else len(body)}"
            )
            if r.status_code != 200:
                print("   body:", r.text[:200].replace(s.listenbrainz_token or "\0", "<token>"))
            elif isinstance(body, dict):
                n = sum(len(v) for v in body.values() if isinstance(v, list))
                print(f"   artists in result: {len(body)}, recordings: {n}")
                for k, v in list(body.items())[:3]:
                    print(
                        "   ",
                        k,
                        [x.get("recording_mbid", "")[:8] for x in v[:3]]
                        if isinstance(v, list)
                        else v,
                    )
        for tag in ("indie pop", "alt-pop"):
            r = await client.get(
                f"{LB}/1/lb-radio/tags",
                headers=headers,
                params={"tag": tag, "operator": "or", "pop_begin": 0, "pop_end": 100, "count": 10},
            )
            print(
                f"  tag radio {tag!r}: HTTP {r.status_code} n={len(r.json()) if r.status_code == 200 and r.content else '-'}"
            )


asyncio.run(main())
