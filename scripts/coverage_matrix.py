"""Step 1.2: seed x source coverage matrix (ListenBrainz, Deezer, Last.fm). Print only; no quality
comment. Responses are held in memory only (no persistent cache). The Last.fm key travels in the
query string, so every error text is redacted and nothing logs URLs."""

import asyncio
import json
import re
import time
from pathlib import Path

import httpx

from playlist_garden.config import Settings
from playlist_garden.open_data import USER_AGENT, OpenData
from playlist_garden.walk import ALGORITHM

SEEDS = ["sombr", "Olivia Rodrigo", "Chappell Roan", "Sabrina Carpenter", "Benson Boone",
         "Gracie Abrams", "Role Model", "Portishead", "Slipknot", "Nightwish"]
SONGS = {  # taste1's songs
    "Olivia Rodrigo": ["the cure", "drivers license", "bad idea right?", "get him back!"],
    "Chappell Roan": ["expectations", "pink pony club", "hot to go!"],
    "sombr": ["homewrecker", "my body isnt ready", "back to friends", "undressed"],
    "Sabrina Carpenter": ["manchild", "please please please"],
}
DEEZER = "https://api.deezer.com"
LASTFM = "https://ws.audioscrobbler.com/2.0/"
KEY = ""


def redact(text):
    return str(text).replace(KEY, "<key>") if KEY else str(text)


class Paced:
    """Per-source pacing; a 429 stops the source for the run."""

    def __init__(self, name, interval):
        self.name, self.interval, self.last, self.stopped = name, interval, 0.0, ""
        self.calls = 0
        self.waited = 0.0
        self.seconds = 0.0
        self.errors = {}

    async def get(self, client, url, **params):
        if self.stopped:
            return None
        gap = self.interval - (time.monotonic() - self.last)
        if gap > 0:
            self.waited += gap
            await asyncio.sleep(gap)
        self.last = time.monotonic()
        started = time.perf_counter()
        try:
            r = await client.get(url, params=params, headers={"User-Agent": USER_AGENT})
        except httpx.HTTPError as e:
            self.errors[type(e).__name__] = self.errors.get(type(e).__name__, 0) + 1
            return None
        finally:
            self.calls += 1
            self.seconds += time.perf_counter() - started
        if r.status_code == 429:
            self.stopped = f"429 Retry-After={r.headers.get('Retry-After')}"
            return None
        if r.status_code != 200:
            self.errors[f"HTTP {r.status_code}"] = self.errors.get(f"HTTP {r.status_code}", 0) + 1
            return None
        try:
            body = r.json()
        except ValueError:
            self.errors["bad json"] = self.errors.get("bad json", 0) + 1
            return None
        if isinstance(body, dict) and "error" in body:
            err = body["error"]
            code = err.get("code") if isinstance(err, dict) else err
            msg = f"error {code}"
            self.errors[msg] = self.errors.get(msg, 0) + 1
            if code == 4:  # Deezer quota
                self.stopped = "quota error 4"
            return None
        return body


async def main():
    global KEY
    s = Settings.load()
    KEY = s.lastfm_api_key or ""
    out = {}
    deezer, lastfm = Paced("deezer", 0.25), Paced("lastfm", 0.3)
    async with httpx.AsyncClient(timeout=30) as client:
        data = OpenData(client, contact=s.open_data_contact)
        await load_algos(client)
        for seed in SEEDS:
            row = out[seed] = {}
            res = await data.mb("artist", query=f'artist:"{seed}"', limit=3)
            top = res["artists"][0] if res["artists"] else {}
            mbid = top.get("id")
            row["mbid"] = mbid
            row["mb_name"] = top.get("name")
            # ListenBrainz
            sim = await data.labs_get("similar-artists", artist_mbids=mbid, algorithm=ALGORITHM)
            row["lb_similar"] = len(sim)
            row["lb_similar_names"] = [r.get("name") for r in sim[:10]]
            # Deezer
            found = await deezer.get(client, f"{DEEZER}/search/artist", q=seed, limit=5)
            cand = (found or {}).get("data", [])
            d = next((a for a in cand if a["name"].casefold() == seed.casefold()), cand[0] if cand else None)
            row["deezer_artist"] = d and {"id": d["id"], "name": d["name"], "fans": d.get("nb_fan")}
            row["deezer_search_hits"] = [(a["name"], a.get("nb_fan")) for a in cand[:3]]
            if d:
                for ep in ("related", "top", "radio"):
                    body = await deezer.get(client, f"{DEEZER}/artist/{d['id']}/{ep}", limit=100)
                    items = (body or {}).get("data", [])
                    row[f"deezer_{ep}"] = len(items)
                    row[f"deezer_{ep}_names"] = [
                        (i.get("name") or f"{i['artist']['name']} - {i['title']}") for i in items[:10]
                    ]
                    if items and ep != "related":
                        row[f"deezer_{ep}_fields"] = sorted(items[0])
                    if items and ep == "related":
                        row["deezer_related_fields"] = sorted(items[0])
            # Last.fm
            if KEY:
                base = {"api_key": KEY, "format": "json", "artist": seed, "limit": 100}
                body = await lastfm.get(client, LASTFM, method="artist.getsimilar", autocorrect=1, **base)
                items = ((body or {}).get("similarartists") or {}).get("artist", [])
                row["lastfm_similar"] = len(items)
                row["lastfm_similar_mbid"] = sum(1 for i in items if i.get("mbid"))
                row["lastfm_similar_names"] = [i["name"] for i in items[:10]]
                body = await lastfm.get(client, LASTFM, method="artist.gettoptracks", autocorrect=1, **base)
                items = ((body or {}).get("toptracks") or {}).get("track", [])
                row["lastfm_top"] = len(items)
                row["lastfm_top_mbid"] = sum(1 for i in items if i.get("mbid"))
                if items:
                    row["lastfm_top_fields"] = sorted(items[0])
        # Songs (taste1)
        print("computing song neighbours...")
        for seed, songs in SONGS.items():
            rows = await data.acr_lookup([(seed, t) for t in songs])
            canon = await data.canonical([r["recording_mbid"] if r else "" for r in rows])
            per = out[seed]["songs"] = {}
            for t, r, c in zip(songs, rows, canon):
                e = per[t] = {"lb_found": bool(r)}
                if c:
                    pinned = await data.labs_get("similar-recordings", recording_mbids=c, algorithm=ALGORITHM)
                    e["lb_neighbours_pinned"] = len(pinned)
                    best = 0
                    for a in ALL_RECORDING_ALGOS:
                        got = await data.labs_get("similar-recordings", recording_mbids=c, algorithm=a)
                        best = max(best, len(got))
                    e["lb_neighbours_best_of_7"] = best
                if KEY:
                    body = await lastfm.get(client, LASTFM, method="track.getsimilar", api_key=KEY,
                                            format="json", artist=seed, track=t, autocorrect=1, limit=100)
                    items = ((body or {}).get("similartracks") or {}).get("track", [])
                    e["lastfm_neighbours"] = len(items)
                    e["lastfm_neighbours_mbid"] = sum(1 for i in items if i.get("mbid"))
                    if items and "lastfm_fields" not in out:
                        out["lastfm_track_fields"] = sorted(items[0])
                body = await deezer.get(client, f"{DEEZER}/search/track", q=f'artist:"{seed}" track:"{t}"', limit=1)
                hit = (body or {}).get("data", [])
                e["deezer_track_found"] = bool(hit)
                if hit:
                    tid = hit[0]["id"]
                    rad = await deezer.get(client, f"{DEEZER}/track/{tid}/radio", limit=100)
                    e["deezer_track_radio"] = len((rad or {}).get("data", []))
    out["_calls"] = {
        n: {"calls": p.calls, "seconds": round(p.seconds, 1), "paced_wait": round(p.waited, 1),
            "stopped": p.stopped, "errors": p.errors} for n, p in (("deezer", deezer), ("lastfm", lastfm))
    }
    Path("data/benchmark/eval/coverage.json").write_text(redact(json.dumps(out, indent=1, ensure_ascii=False)))
    show(out)


ALL_RECORDING_ALGOS = []


async def load_algos(client):
    r = await client.get(
        "https://labs.api.listenbrainz.org/similar-recordings/json",
        params={"recording_mbids": "00000000-0000-0000-0000-000000000000", "algorithm": "x"},
    )
    ALL_RECORDING_ALGOS[:] = re.findall(r"&#39;([^&]+)&#39;", r.text.split("permitted:")[1].split("(type=")[0])


def show(out):
    print("\n## artist-level matrix (neighbour counts)")
    print(f"{'seed':18} {'LB sim':>6} | {'DZ rel':>6} {'top':>4} {'radio':>5} {'fans':>10} | {'LF sim':>6} {'mbid':>5} {'top':>4}")
    for seed in SEEDS:
        r = out[seed]
        fans = (r.get("deezer_artist") or {}).get("fans")
        print(f"{seed:18} {r['lb_similar']:>6} | {r.get('deezer_related', '-'):>6} {r.get('deezer_top', '-'):>4} "
              f"{r.get('deezer_radio', '-'):>5} {fans if fans is not None else '-':>10} | "
              f"{r.get('lastfm_similar', '-'):>6} {r.get('lastfm_similar_mbid', '-'):>5} {r.get('lastfm_top', '-'):>4}")
    print("\n## song matrix (taste1): LB pinned / best of 7 strings | Last.fm (with mbid) | Deezer track radio")
    for seed, songs in SONGS.items():
        for t in songs:
            e = out[seed]["songs"][t]
            print(f"{seed[:16]:16} {t:22} found={e['lb_found']!s:5} LB {e.get('lb_neighbours_pinned', '-')}/"
                  f"{e.get('lb_neighbours_best_of_7', '-')} | LF {e.get('lastfm_neighbours', '-')}"
                  f"({e.get('lastfm_neighbours_mbid', '-')}) | DZ radio {e.get('deezer_track_radio', '-')}")
    print("\n## fields seen")
    r = out["sombr"]
    for k in ("deezer_related_fields", "deezer_top_fields", "deezer_radio_fields", "lastfm_top_fields"):
        print(" ", k, r.get(k))
    print("  lastfm_track_fields", out.get("lastfm_track_fields"))
    print("\n## first 10 neighbours for sombr, per source")
    print("  MBID:", r["mbid"], "| Deezer artist:", r.get("deezer_artist"), "| search hits:", r["deezer_search_hits"])
    for k in ("lb_similar_names", "deezer_related_names", "deezer_radio_names", "deezer_top_names",
              "lastfm_similar_names"):
        print(f"  {k}: {r.get(k)}")
    print("\n## source call stats", json.dumps(out["_calls"]))


asyncio.run(main())
