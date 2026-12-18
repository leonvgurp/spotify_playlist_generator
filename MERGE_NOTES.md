# Merge notes: `open-data-generation`

Status: **not merged, not pushed.** This file is a checklist for whoever merges. Delete it after merging.

## What the branch does
Replaces Last.fm discovery and Spotify-search resolution with open data, and makes generation Spotify-free.

- **Data:** MusicBrainz (web service) and ListenBrainz (labs similarity, `lb-radio`, tag radio, popularity). Nothing is downloaded in bulk; the dump-ingestion code lives only on branch `dump-ingestion`.
- **Pipeline:** `walk.py` (seeds, similarity fallback chain, lb-radio, tag fallbacks, songs and their rescue) -> `scoring.py` (profiles, RRF, modes a/b/c, quotas, support bonus) -> `picker.py` (recordings) -> `generate.py` (rows, attribution, snapshot, offline re-score).
- **Kept:** Spotify OAuth, editing UI, CSRF, loopback checks, job runner. `ConvertPlaylist` is an interface; `/api/open/generations/<id>/convert` returns 501.
- **New request settings:** `mode, gamma, lam, song_weight, length_mode, count, reserve_percent, beam, include_inputs, own_songs, candidate_source, discount, sources, source_weights, support_bonus, ordering, seed, title`. Re-score accepts all of them except the seeds and `beam`; `candidate_source` only takes effect on Refresh.
- **Algorithm version:** `open-data-v1`. Old Last.fm snapshots are not replayable.

## Needs a human before merging
1. **UI click-through (not done).** The UI was reworked earlier and only checked with `node --check`. README's "Options and workflow" table still describes the old UI and must be rewritten after the click-through. No UI code was changed in the latest rounds, so the new `sources`, `source_weights` and `support_bonus` settings, the contribution table and the notices are **not exposed in the UI**.
2. **Review the lists** (`data/benchmark/eval/taste*-output.txt`); quality is judged by you, not measured.
3. Delete `lastfm.txt` (untracked, git-ignored, holds a key) and the `LASTFM_API_KEY` line from `.env`.
4. Run `pixi run python scripts/scan_secret.py` and expect "not found" for both secrets.
5. Decide the open items below.

## Security and privacy facts to preserve
- `LISTENBRAINZ_TOKEN` is a full account credential. It is held privately by `ListenBrainzPopularity`, sent only as a header to `api.listenbrainz.org`, and appears in no cache, snapshot, log, exception or export (tests assert this). lb-radio, tag radio and recording counts are sent **without** it.
- `.env` and `data/` are git-ignored. The disk cache (30 days) holds public MusicBrainz and popularity data only, never Spotify, never labs.
- The Spotify circuit breaker (`spotify_block` in the store, `providers.py`) is untouched. There are **no Spotify calls** in generation or in any open-data script.

## Known gaps and open decisions
- Songs without ListenBrainz data stay locked and out of the song average (accepted for v1). Why some well-listened songs (e.g. "undressed", 5,183 listeners) have zero neighbours is unexplained.
- The pinned recording-similarity string (`days_9000`) misses recent songs; the fallback chain covers them (extra labs calls only for thin songs and seeds).
- lb-radio samples at random, so Refresh can change results; the snapshot keeps what was fetched. Its recordings are stored but not used as candidates.
- The earlier slow ListenBrainz popularity lookups (91-309 s summed) were not reproduced; reasons are now recorded per lookup and a notice appears above 25% fallbacks. All ListenBrainz calls share one pace.
- Mode c tail drift (famous artists far from the seeds), IDF tag weighting and cover filtering are deferred. `discount` (sqrt | inverse) stays a setting.
- Conversion to Spotify, the quota monitor and the `/quota` page are deferred; nothing about Spotify has been tested since the lockout.
- Last.fm is legacy code that no longer works for this key (Pro required). It can be deleted in a follow-up.
- `src/playlist_garden/app.py` still builds the legacy Last.fm/Spotify discovery for the old routes.

## Verify
```sh
pixi run lint && pixi run test            # 140 tests, no network
pixi run python scripts/eval_generation.py --custom 'Artist A; Artist B:Song 1|Song 2' --name try --count 30
pixi run python scripts/source_agreement.py --set recent
pixi run python scripts/scan_secret.py
```
Web app: `pixi run dev`, then generate, re-score, edit, download CSV/JSON; "Convert to Spotify" should report that it is not available.
