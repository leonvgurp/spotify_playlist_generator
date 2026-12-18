"""Input-song coverage audit (per song, not aggregates). MusicBrainz + ListenBrainz only.

For each input song: the recording MBIDs MusicBrainz knows (title + credited artist, and via
`arid:` so feature credits count), their canonical MBIDs, ListenBrainz listens/listeners
(POST /1/popularity/recording), and similar-recordings neighbour counts under every string.
Same for the artists. Prints public catalogue data only. The token goes only to
api.listenbrainz.org."""

import asyncio
import json
import re
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.matching import title_key
from playlist_garden.open_data import LABS, USER_AGENT, OpenData
from playlist_garden.walk import ALGORITHM

LB = "https://api.listenbrainz.org"
SEEDS = {
    "Olivia Rodrigo": ["the cure", "drivers license", "bad idea right?", "get him back!"],
    "Chappell Roan": ["expectations", "pink pony club", "hot to go!"],
    "sombr": ["homewrecker", "my body isnt ready", "back to friends", "undressed"],
    "Sabrina Carpenter": ["manchild", "please please please"],
}


async def permitted(client, endpoint, param):
    r = await client.get(
        f"{LABS}/{endpoint}/json",
        params={param: "0" * 8 + "-0000-0000-0000-" + "0" * 12, "algorithm": "x"},
    )
    return re.findall(r"&#39;([^&]+)&#39;", r.text.split("permitted:")[1].split("(type=")[0])


def short(a):
    m = re.search(r"days_(\d+)|listens", a)
    tail = "top_n" if "top_n" in a else ("sqrt" if "sqrt" in a else "")
    return (m.group(0) if m else a[:12]) + (f"/{tail}" if tail else "")


async def lb_post(client, headers, path, key, mbids):
    await asyncio.sleep(0.4)
    r = await client.post(f"{LB}/1/popularity/{path}", headers=headers, json={key: mbids})
    if r.status_code != 200:
        return {m: {"error": f"HTTP {r.status_code}"} for m in mbids}
    return {
        row[key[:-1]]: {"listens": row["total_listen_count"], "listeners": row["total_user_count"]}
        for row in r.json()
    }


def credit(rec):
    return ", ".join(c.get("name") or c["artist"]["name"] for c in rec.get("artist-credit", []))


async def main():
    s = Settings.load()
    headers = {"User-Agent": USER_AGENT, "Authorization": f"Token {s.listenbrainz_token}"}
    out = {"songs": [], "artists": []}
    async with httpx.AsyncClient(timeout=60) as client:
        data = OpenData(client, contact=s.open_data_contact)
        algos = await permitted(client, "similar-recordings", "recording_mbids")
        art_algos = await permitted(client, "similar-artists", "artist_mbids")
        shown = await lb_post(
            client,
            headers,
            "recording",
            "recording_mbids",
            ["0" * 8 + "-0000-0000-0000-" + "0" * 12],
        )
        print("popularity/recording response shape for an unknown MBID:", shown)
        for seed, songs in SEEDS.items():
            res = await data.mb("artist", query=f'artist:"{seed}"', limit=1)
            artist = res["artists"][0]["id"]
            for title in songs:
                entry = {"seed": seed, "title": title, "artist_mbid": artist}
                acr = (await data.acr_lookup([(seed, title)]))[0]
                entry["acr"] = acr and {
                    "recording": acr["recording_mbid"],
                    "credit": acr["artist_credit_name"],
                    "title": acr["recording_name"],
                    "artist_mbids": acr["artist_mbids"],
                }
                found = {}
                for label, query in (
                    ("credited", f'recording:"{title}" AND artist:"{seed}"'),
                    ("arid", f'recording:"{title}" AND arid:{artist}'),
                ):
                    r = await data.mb("recording", query=query, limit=10)
                    for rec in r.get("recordings", []):
                        keep = title_key(rec["title"]) == title_key(title) or title_key(
                            title
                        ) in title_key(rec["title"])
                        if keep:
                            found.setdefault(
                                rec["id"],
                                {
                                    "title": rec["title"],
                                    "credit": credit(rec),
                                    "via": [],
                                    "length": rec.get("length"),
                                },
                            )["via"].append(label)
                entry["mb_recordings"] = found
                if acr:
                    found.setdefault(
                        acr["recording_mbid"],
                        {
                            "title": acr["recording_name"],
                            "credit": acr["artist_credit_name"],
                            "via": [],
                            "length": None,
                        },
                    )["via"].append("acr")
                rows = await data.canonical_rows(list(found)) if found else []
                canon = {r["recording_mbid"]: r["canonical_recording_mbid"] for r in rows if r}
                for m, info in found.items():
                    info["canonical"] = canon.get(m, m)
                distinct = sorted(set(info["canonical"] for info in found.values()))
                pop = (
                    await lb_post(
                        client,
                        headers,
                        "recording",
                        "recording_mbids",
                        sorted(set(found) | set(distinct)),
                    )
                    if found
                    else {}
                )
                entry["canonical"] = {}
                for c in distinct:
                    per = {}
                    for a in algos:
                        per[short(a)] = len(
                            await data.labs_get(
                                "similar-recordings", recording_mbids=c, algorithm=a
                            )
                        )
                    pinned = len(
                        await data.labs_get(
                            "similar-recordings", recording_mbids=c, algorithm=ALGORITHM
                        )
                    )
                    entry["canonical"][c] = {
                        "pinned": pinned,
                        "per_string": per,
                        "popularity": pop.get(c),
                        "members": [m for m, i in found.items() if i["canonical"] == c],
                    }
                entry["recording_popularity"] = {m: pop.get(m) for m in found}
                out["songs"].append(entry)
                print(f"\n### {seed} / {title}")
                print(f"  acr-lookup: {entry['acr']}")
                print(
                    f"  MusicBrainz recordings matching title: {len(found)} distinct recording MBIDs, {len(distinct)} canonical"
                )
                for m, info in list(found.items())[:10]:
                    p = pop.get(m) or {}
                    print(
                        f"    {m} '{info['title']}' by {info['credit']} via {info['via']} canonical={info['canonical'][:8]} listens={p.get('listens')} listeners={p.get('listeners')}"
                    )
                for c, v in entry["canonical"].items():
                    p = v["popularity"] or {}
                    print(
                        f"  canonical {c[:8]}: LB listens={p.get('listens')} listeners={p.get('listeners')} | neighbours pinned={v['pinned']} | "
                        + ", ".join(f"{k}={n}" for k, n in v["per_string"].items())
                    )
        print("\n## artists")
        for seed in SEEDS:
            res = await data.mb("artist", query=f'artist:"{seed}"', limit=1)
            a = res["artists"][0]["id"]
            pop = (await lb_post(client, headers, "artist", "artist_mbids", [a])).get(a)
            counts = {
                short(x): len(await data.labs_get("similar-artists", artist_mbids=a, algorithm=x))
                for x in art_algos
            }
            pinned = len(
                await data.labs_get("similar-artists", artist_mbids=a, algorithm=ALGORITHM)
            )
            r = await client.get(
                f"{LB}/1/lb-radio/artist/{a}",
                headers=headers,
                params={
                    "mode": "easy",
                    "max_similar_artists": 10,
                    "max_recordings_per_artist": 3,
                    "pop_begin": 0,
                    "pop_end": 100,
                },
            )
            radio = len(r.json()) - 1 if r.status_code == 200 else f"HTTP {r.status_code}"
            out["artists"].append(
                {
                    "seed": seed,
                    "mbid": a,
                    "popularity": pop,
                    "pinned": pinned,
                    "per_string": counts,
                    "radio_artists": radio,
                }
            )
            print(
                f"  {seed:18} {a} LB listens={pop and pop['listens']} listeners={pop and pop['listeners']} | similarity pinned={pinned} per string {counts} | lb-radio artists={radio}"
            )
    Path("data/benchmark/eval/song_audit.json").write_text(
        json.dumps(out, indent=1, ensure_ascii=False)
    )


asyncio.run(main())
