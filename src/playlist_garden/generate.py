"""Spotify-free playlist generation: walk -> score -> rank slots -> pick recordings -> rows.

`generate` may use the network (MusicBrainz and ListenBrainz labs only, never Spotify).
`rescore` re-ranks from a stored snapshot and makes NO network calls: it only considers artists
whose recordings were already collected, and reports a shortage rather than fetching more.
"""

import math
import random

from .matching import normalized, title_key
from .models import OPEN_ALGORITHM_VERSION, OpenRequest
from .picker import PROXY_LABEL, Funnel, PickRow, RecordingPicker
from .scoring import (
    params_for,
    rank_slots,
    relevance_ex,
    shortlist,
    tag_vector,
    window_for,
)
from .walk import BeamWalk, WalkData, fuse_seed_lists


def resolve_candidate_source(setting, popularity):
    """auto -> listens when a token is configured and usable, else MusicBrainz singles."""
    usable = popularity is not None and popularity.enabled
    if setting == "musicbrainz":
        return "musicbrainz"
    return "listenbrainz" if usable else "musicbrainz"


def locked_rows(request: OpenRequest, walk: WalkData):
    rows = []
    for seed in request.seeds:
        info = walk.seeds.get(seed.key)
        for song in seed.songs:
            known = walk.songs.get(f"{seed.key}|{title_key(song.title)}")
            flags = [] if known and known.mbid else ["input song not found in MusicBrainz"]
            rows.append(
                {
                    "artist": seed.name,
                    "artist_mbid": info.mbid if info else None,
                    "title": song.title,
                    "recording_mbid": known.mbid if known else None,
                    "source": "seed song",
                    "proxy": "",
                    "score": None,
                    "listens": 0,
                    "spotify_id": song.spotify_id or None,
                    "flags": flags,
                    "locked": True,
                    "explanation": "Selected input · locked",
                }
            )
    return rows


def target_counts(request: OpenRequest, n_locked: int):
    """(songs to add, reserves). `total` counts the locked inputs toward the length."""
    locked = n_locked if request.include_inputs else 0
    add = request.count - locked if request.length_mode == "total" else request.count
    if add < 1:
        raise ValueError(f"Choose a total above {locked} or switch to 'number to add'.")
    return add, math.ceil(add * request.reserve_percent / 100)


def _locked_keys(rows):
    keys = set()
    for r in rows:
        if r["recording_mbid"]:
            keys.add(r["recording_mbid"])
        keys.add(normalized(r["artist"]) + "|" + title_key(r["title"]))
    return keys


def _ordered(rows, request):
    if request.ordering == "artist":
        return sorted(rows, key=lambda r: (r["artist"].casefold(), r["title"].casefold()))
    if request.ordering == "random":
        rows = sorted(rows, key=lambda r: r["recording_mbid"])
        random.Random(f"{request.seed}:order").shuffle(rows)
    return rows


async def _rank_and_pick(request, walk, picker, data, offline, funnel, allowed=None):
    params = params_for(request)
    # Source choices and weights re-fuse the saved per-source lists, so they work offline too.
    fuse_seed_lists(walk, request.sources, request.source_weights)
    locked = locked_rows(request, walk) if request.include_inputs else []
    add, reserves = target_counts(request, len(locked))
    total = add + reserves
    res = relevance_ex(walk, params, add)
    if not offline:
        # Tags (and names) only for the shortlist that needs a tag distance, one MB call per 25.
        wanted = res.shortlist + shortlist(res.rel, max(60, total * 2))
        await BeamWalk(data).fetch_tags(wanted, walk)
        # Scored artists that no similarity list happened to name: batched artist cards (one MB
        # call per 25), best-ranked first, before the ones without a name are dropped.
        unnamed = [a for a in shortlist(res.rel, 1000) if not walk.names.get(a)][:100]
        if unnamed:
            funnel.counts["names_fetched"] = len(unnamed)
            await BeamWalk(data).add_cards(unnamed, walk)
        res = relevance_ex(walk, params, add)
    rel = res.rel
    funnel.attribution = (res.shares, res.evidence)
    funnel.counts["artists_reached"] = len(walk.hops)
    funnel.counts["artists_scored"] = len(rel)
    roots = {i.mbid for i in walk.seeds.values() if i.mbid}
    if not params.exclude_near and params.own_songs == "off":
        rel = {a: v for a, v in rel.items() if a not in roots}
    # Untagged artists stay in (rank_slots gives them a neutral diversity penalty).
    tag_vecs = {a: tag_vector(t) for a, t in walk.tags.items() if t}
    names = {a: walk.names.get(a, "") for a in rel}
    for a in [a for a in rel if not names[a]]:
        funnel.dropped["artist:no_name"] += 1
        rel.pop(a)
    group_cap = None
    if not params.exclude_near and params.own_songs == "limited":
        group_cap = (roots, math.ceil(add / 3))  # seed artists: about a third of the slots
    exclude = _locked_keys(locked)
    picker.locked = set(exclude)
    slots = rank_slots(
        rel,
        tag_vecs,
        params.gamma,
        params.lam,
        params.per_artist,
        total * 2,
        params.seed,
        bonus={a: 1.0 for a in res.protected},
        group_cap=group_cap,
        window=window_for(request.mode, add),
    )
    if allowed is not None:
        # Offline: rank the WHOLE pool exactly as the live run did (so the same request gives
        # the same artists), then use only artists whose recordings were saved.
        slots = [s for s in slots if s[0] in allowed]
    chosen = await picker.collect(slots, names, walk, total, exclude)
    if len(chosen) < total and params.per_artist == 1 and rel:
        # Pool ran short: allow a second track from the top artists before widening the beam.
        already = {a: 1 for a, _, _ in slots}
        more = rank_slots(
            rel,
            tag_vecs,
            0.05,
            params.lam,
            2,
            total,
            params.seed,
            already=already,
            skip={(a, 0) for a in rel},
        )
        if allowed is not None:
            more = [s for s in more if s[0] in allowed]
        extra = await picker.collect(
            more, names, walk, total - len(chosen), exclude | {c.recording_mbid for c, _ in chosen}
        )
        for pick, score in extra:
            pick.flags.append("second track from this artist (pool was short)")
        chosen += extra
    if not offline:
        # ListenBrainz listens (when a token is set) re-rank the FINAL selected artists only.
        chosen = await picker.refine(chosen)
    funnel.notices = (
        getattr(funnel, "pre_notes", [])
        + res.notes
        + (picker.popularity.notes if picker.popularity else [])
    )
    return params, locked, add, reserves, chosen


TAG_LABELS = {"tags", "tag-radio", "mb-tags"}


SUPPORT_MIN_SHARE = 0.10  # a seed "supports" a pick when it carries at least this share of it


def attribution(walk, funnel, artist_mbid):
    """Per-row support.

    Definitions (also in the README):
      * seed_shares: every seed's share of the pick's artist score; they add up to 1.
      * supported_by_seeds: the seeds whose share is at least SUPPORT_MIN_SHARE (10%), plus the
        best supporter even when it is below that. Ordered by share.
      * supported_by_sources: the data behind THOSE seeds' shares (similarity, lb-radio,
        recording-neighbours, tag-radio, mb-tags; a seed artist's own song says "seed artist").
    All sources share one ListenBrainz listener population, so several sources agreeing is
    consistency, not independent confirmation."""
    shares, evidence = getattr(funnel, "attribution", ({}, {}))
    names = {i.mbid: i.name for i in walk.seeds.values() if i.mbid}
    mine = sorted(
        ((m, s) for m, s in shares.get(artist_mbid, {}).items() if m in names and s > 0),
        key=lambda kv: (-kv[1], names[kv[0]]),
    )
    supporters = [(m, s) for m, s in mine if s >= SUPPORT_MIN_SHARE] or mine[:1]
    sources = sorted(
        {lab for m, _ in supporters for lab in evidence.get(artist_mbid, {}).get(m, [])}
    )
    return {
        "supported_by_seeds": [names[m] for m, _ in supporters],
        "supported_by_seed_count": len(supporters),
        "seed_shares": {names[m]: round(s, 3) for m, s in mine},
        "supported_by_sources": sources,
        "supported_by_source_count": len(sources),
    }


def contribution_table(walk, rows):
    """Per seed: picks it supports, picks where it is the best supporter, and the data it had."""
    table = []
    picked = [r for r in rows if not r["locked"]]
    for info in walk.seeds.values():
        songs = [
            {
                "title": s.title,
                "found": bool(s.mbid),
                "neighbour_recordings": len(s.neighbours),
                "via": sorted({v for n in s.neighbours for v in n.via}),
                "choice": s.choice,
                "listens": s.listens,
                "listeners": s.listeners,
                "note": s.note,
            }
            for s in walk.songs.values()
            if s.seed_key == info.key
        ]
        mine = [r for r in picked if info.name in r.get("supported_by_seeds", [])]
        used = set()
        lists = walk.sources.get(info.mbid or "", {})
        if lists:
            used.update(name for name, items in lists.items() if items)
        elif info.mbid and walk.neighbours.get(info.mbid):
            used.add("tags" if info.fallback == "tags" else "similarity")
        if any(s["neighbour_recordings"] for s in songs):
            used.add("recording-neighbours")
        table.append(
            {
                "seed": info.name,
                "mbid": info.mbid,
                "has_similarity": bool(info.mbid) and info.has_similarity,
                "data_used": sorted(used),
                "artist_neighbours": len(walk.neighbours.get(info.mbid, [])) if info.mbid else 0,
                "neighbours_by_source": {
                    name: len(items)
                    for name, items in walk.sources.get(info.mbid or "", {}).items()
                },
                "songs": songs,
                "picks_supported": sum(1 for r in mine if not r["reserve"]),
                "reserves_supported": sum(1 for r in mine if r["reserve"]),
                "best_supporter_of": sum(
                    1 for r in mine if r["supported_by_seeds"][0] == info.name
                ),
                "mean_share": round(sum(r["seed_shares"][info.name] for r in mine) / len(mine), 3)
                if mine
                else 0.0,
            }
        )
    return table


def _rows(locked, chosen, add, request, walk=None, funnel=None):
    ranked = [(p, s) for p, s in chosen]
    body = []
    for i, (pick, score) in enumerate(ranked):
        body.append(
            {
                "artist": pick.artist,
                "artist_mbid": pick.artist_mbid,
                "title": pick.title,
                "recording_mbid": pick.recording_mbid,
                "source": pick.source,
                "proxy": pick.proxy,
                "score": round(score, 4),
                "listens": pick.listens,
                "spotify_id": pick.spotify_id,
                "flags": pick.flags,
                "locked": False,
                **(attribution(walk, funnel, pick.artist_mbid) if walk else {}),
                "reserve": i >= add,
                "explanation": (
                    "Recording also listened to alongside your songs"
                    if pick.source == "similar-recording"
                    else "Single by a related artist (popularity proxy)"
                ),
            }
        )
    for r in body:
        labels = set(r.get("supported_by_sources", []))
        if labels and labels <= TAG_LABELS:
            r["flags"] = [*r["flags"], "data: tags"]
    selected = _ordered([r for r in body if not r["reserve"]], request)
    reserve = [r for r in body if r["reserve"]]
    rows = locked + selected + reserve
    for r in locked:
        r.update(
            supported_by_seeds=[r["artist"]],
            supported_by_seed_count=1,
            seed_shares={r["artist"]: 1.0},
            supported_by_sources=["input"],
            supported_by_source_count=1,
        )
    for rank, row in enumerate(rows, 1):
        row["rank"] = rank
        row.setdefault("reserve", False)
    return rows


def _document(request, walk, picker, funnel, rows, add, locked, status, message=""):
    selected = sum(1 for r in rows if not r["reserve"] and not r["locked"])
    return {
        "kind": "open",
        "request": request.model_dump(),
        "snapshot": {
            "walk": walk.model_dump(mode="json"),
            "picks": {a: [p.model_dump() for p in ps] for a, ps in picker.cache.items()},
            "funnel": funnel.as_dict(),
            "data_version": {
                "similarity": "ListenBrainz labs similar-artists / similar-recordings",
                "algorithm": walk.algorithm,
                "captured_at": walk.captured_at,
            },
            "proxy": PROXY_LABEL,
            "candidate_source": getattr(funnel, "candidate_source", "musicbrainz"),
            "contributions": contribution_table(walk, rows),
            "listenbrainz_events": getattr(funnel, "lb_events", []),
            "warnings": [message] if message else [],
            "notices": getattr(funnel, "notices", []),
        },
        "algorithm_version": OPEN_ALGORITHM_VERSION,
        "tracks": rows,
        "status": status,
        "shortage": {"message": message, "wanted": add, "got": selected} if message else None,
        "export": {},
        "excluded": [],
        "edited": False,
    }


def _finish(request, walk, picker, funnel, locked, chosen, add):
    rows = _rows(locked, chosen, add, request, walk, funnel)
    got = sum(1 for r in rows if not r["reserve"] and not r["locked"])
    message = ""
    if got < add:
        message = (
            f"Found {got} of {add} songs. Reduce the length, try another mode, or refresh "
            "recommendations to widen the search."
        )
    return _document(
        request,
        walk,
        picker,
        funnel,
        rows,
        add,
        locked,
        "ready" if not message else "shortage",
        message,
    )


async def generate(
    data,
    request: OpenRequest,
    have: WalkData | None = None,
    progress=None,
    picks_cache=None,
    popularity=None,
    candidate_source=None,
    lb=None,
    registry=None,
):
    """Network path (MusicBrainz + labs). `have` and `picks_cache` come from an earlier snapshot."""
    say = progress or (lambda m: None)
    say("Resolving your artists and songs…")
    walk = await BeamWalk(data, lb).run(
        request.seeds,
        request.mode,
        request.beam,
        have=have,
        sources=request.sources,
        weights=request.source_weights,
    )
    if not any(i.mbid for i in walk.seeds.values()):
        raise ValueError("None of your artists could be found in MusicBrainz. Check the spelling.")
    funnel = Funnel()
    source = resolve_candidate_source(candidate_source or request.candidate_source, popularity)
    picker = RecordingPicker(
        data,
        funnel,
        per_artist=params_for(request).per_artist,
        popularity=popularity,
        source=source,
    )
    funnel.candidate_source = source
    funnel.pre_notes = []
    if (candidate_source or request.candidate_source) == "listenbrainz" and source == "musicbrainz":
        funnel.pre_notes.append(
            "ListenBrainz listens are unavailable (no token or it was rejected), so MusicBrainz "
            "singles were used."
        )
    picker.cache = {a: [PickRow(**p) for p in ps] for a, ps in (picks_cache or {}).items()}
    say("Ranking artists and choosing recordings…")
    params, locked, add, reserves, chosen = await _rank_and_pick(
        request, walk, picker, data, False, funnel
    )
    if popularity is not None:
        for reason, count in popularity.reasons.items():
            funnel.dropped[f"listenbrainz_popularity:{reason}"] += count
        funnel.lb_events = popularity.events  # status / exception / seconds / Retry-After / attempt
        funnel.counts["listenbrainz_popularity_sleep_s"] = round(popularity.sleep_s)
        funnel.counts["listenbrainz_popularity_queue_s"] = round(popularity.queue_s)
    if lb is not None:
        funnel.notices = funnel.notices + lb.notes
        for reason, count in lb.events.items():
            funnel.dropped[f"listenbrainz:{reason}"] += count
        funnel.counts["listenbrainz_extra_calls"] = sum(lb.calls.values())
    doc = _finish(request, walk, picker, funnel, locked, chosen, add)
    if registry is not None:
        # Spotify ids already learned (local registry only; Spotify is never contacted here).
        doc["snapshot"]["registry_ids_filled"] = registry.fill_rows(doc["tracks"])
    return doc


async def rescore(request: OpenRequest, snapshot: dict):
    """Re-rank from a stored snapshot with ZERO network calls."""
    walk = WalkData.model_validate(snapshot["walk"])
    funnel = Funnel()
    picker = RecordingPicker(None, funnel, per_artist=params_for(request).per_artist)
    picker.cache = {a: [PickRow(**p) for p in ps] for a, ps in snapshot["picks"].items()}
    params, locked, add, reserves, chosen = await _rank_and_pick(
        request, walk, picker, None, True, funnel, allowed=set(picker.cache)
    )
    return _finish(request, walk, picker, funnel, locked, chosen, add)
