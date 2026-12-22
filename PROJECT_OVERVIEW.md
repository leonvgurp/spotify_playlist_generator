# Playlist Garden: project overview

State as of 2026-12-22, branch `spotify-export` (nothing pushed or merged to `main`).
This document says what exists, what was verified, what was not built, and what is left to decide.
It holds no Spotify Content: only counts, categories, codes and MusicBrainz IDs.

## 1. What the project is

A local, personal playlist generator. You give it up to 10 artists and up to 10 songs per artist;
it grows a playlist from the listening-based connections between them.

- **Generation is Spotify-free.** It uses MusicBrainz and ListenBrainz open data. No Spotify account
  or configuration is needed to generate, re-score, edit, branch or download.
- **Spotify is only a last step.** Its role is to identify which Spotify track ID corresponds to a song
  MusicBrainz/ListenBrainz already chose, and to receive the finished playlist. It never selects, ranks
  or breaks ties (a test shuffles candidates and expects the same pick).
- Stack: Python 3.12, FastAPI, SQLite, vanilla JS, Pixi for the environment.
  `pixi run dev` starts the app on `127.0.0.1:8000`; `pixi run test` runs the tests.

## 2. Status at a glance

| Area | Status |
| --- | --- |
| Open-data generation (walk, scoring, modes a/b/c, picker, offline re-score) | Done, tested |
| Recipe (versioned JSON) and replay (offline / fresh) | Done, tested |
| Quota meter and `/quota` page | Done, tested |
| Spotify compliance foundation (encryption, expiry, review files, disclosure log) | Done, tested |
| Export pipeline (CLI): dry run, tiered IDs, canonical pick, verification, create/fill, resume | Done, tested with mocks; run live in stages 1, 2 and audit only |
| ID-mapping audit: classifier, round 1, recheck | Round 1 and recheck run; round 2 not run |
| Main UI, Part 1 (header, reserve chooser, branching, lineage, recipe import/export) | Built and tested; **never clicked through in a browser** |
| Export UI, Part 2 (`EXPORT_ENABLED` panel, preflight, progress, unresolved songs) | **Not built** |
| `docs/ui-manual-test.md` (Step 3) | **Not written** |
| Live export of a full playlist (stage 5), stages 3 and 4 | **Not run** |

Test suite at the last commit: 294 Python tests plus 7 `node --test` tests, lint clean,
`compliance-check` all PASS, secret scan "not found".

## 3. Architecture

```
seeds ──> walk (ListenBrainz similarity, fallbacks, lb-radio, tags) ──> scoring (modes a/b/c)
      ──> picker (recordings) ──> generate (rows + snapshot) ──> store (SQLite)
                                         │
                      rescore (snapshot only, no network)      recipe JSON ⇄ replay
                                         │
                       export (CLI) ── registry (MBID ⇄ Spotify id) ── Spotify (identify + write)
```

Main modules (all under `src/playlist_garden/`):

| Module | Role |
| --- | --- |
| `walk.py`, `scoring.py`, `picker.py`, `generate.py` | The open-data algorithm (`open-data-v1`) |
| `open_data.py`, `lbapi.py`, `popularity.py` | MusicBrainz and ListenBrainz clients: pacing, 30-day cache, retries |
| `recipe.py`, `replay.py` | Versioned recipe, checksums, offline/fresh replay |
| `app.py`, `templates/`, `static/` | Web app, routes, UI (`helpers.js` holds the pure, tested helpers) |
| `store.py`, `registry.py`, `secure.py` | Storage; recording registry; Fernet encryption |
| `spotify_export.py`, `spotify_pick.py`, `export.py` | Export service and the canonical-form pick |
| `audit.py`, `artists.py`, `audit_recheck.py` | ID-mapping classifier, MusicBrainz artist equivalence, recheck stage |
| `quota/` | Spotify quota ledger, estimator, block state |
| `compliance.py`, `ailog.py`, `review.py`, `purge.py` | Compliance checks, disclosure log, encrypted review files, purge |

## 4. How recommendations work (short)

1. Each artist is resolved to a MusicBrainz ID.
2. A walk over ListenBrainz's listening-based similarity (depth 1, 2 or 3 depending on mode).
3. Thin seeds get extra sources (other algorithm strings, `lb-radio`, tag radio, MusicBrainz tags).
4. Input songs are looked up and weighted so that one song or ten weigh the same.
5. Scoring is scale-free; every seed has an equal voice; a small support bonus never filters.
6. Modes: `within` (depth 1), `combined` (default, depth 2), `outside` (depth 3, one song per artist).
7. Recordings come from neighbour recordings, then ListenBrainz listens (if a token is set), then
   MusicBrainz data. About 30% extra rows are kept as reserves. Popularity without a token is a
   labelled proxy.

Same seed plus same saved data gives the same playlist. Re-scoring reads only the snapshot.
Recommendation quality is judged by listening; nothing here measures it.

## 5. What was built in this phase

### 5.1 Spotify compliance foundation (Developer Terms IV.3, IV.4, V.8, Annex II)

- Spotify Content (titles, artists, durations, ISRCs, IDs, response bodies) never goes to AI tools,
  outputs or logs. Spotify-touching commands print only counts, statuses, units, outcome codes, MBIDs.
- Spotify-derived registry rows are encrypted and expire (`SPOTIFY_DATA_TTL_DAYS`, default 7).
  Disconnect deletes the token, export records and every Spotify-derived row.
- Anything labelled goes to encrypted review files (`pixi run review list|show|purge`),
  readable only on an interactive terminal; `show` now prints a banner and pages through `less`.
- `pixi run compliance-check`, `pixi run ai-log`, `pixi run purge-spotify-data`.
  Every live stage appends its own entry to `docs/ai-tool-disclosure.md`.

### 5.2 Export pipeline (CLI)

`pixi run export <generation> --dry-run | --confirm [--yes] [--force] [--verify all|exceptions|off]
[--reserves "rank:mbid,..."] [--no-refill] [--strict-length]`

- IDs are assigned cheapest first: registry or the row's own ID, then labs, then a Spotify search with a
  canonical-form pick, else the song is dropped (with a reason code) and a reserve refills the slot.
- All resolving and verifying finishes before anything is written. The playlist is private, named
  exactly as the title, items in generated order. A quota stop keeps state and resumes later.
- More than 20% substitutions stops the run and asks (`--yes`). Quota verdicts gate per group.

### 5.3 ID-mapping audit and classifier changes (this session)

Categories, judged against MusicBrainz in code:

| Category | Kind | Export |
| --- | --- | --- |
| `confirmed-isrc`, `confirmed-metadata` | pass | pass |
| `confirmed-credit-variant` (artist not equivalent, but title equal and length within 3 s, or ISRC match) | soft, flagged | pass |
| `same-song-edit` (artist equivalent, title equal, length differs by more than 3 s) | soft, flagged | pass, counted as `edit-variant`; substituted with `--strict-length` |
| `different-version` (live versus studio, or an edit marker) | soft | live-versus-studio substitutes a reserve |
| `relinked` | soft | pass |
| `different-artist`, `different-song`, `not-found`, `unplayable` | **hard** | substitutes a reserve |

- **Artist equivalence:** a Spotify credit matches any credited name, MusicBrainz alias, or group or
  member name (`artist?inc=aliases+artist-rels`, 1 request/s, cached 30 days). Featured-artist
  supersets still match. No Spotify involved.
- **Normalization:** a venue or full date in a bracket, or "live at/in", is a live marker; remaster
  markers stay remaster; dotted abbreviations and middle dots normalize equal.
- **Reporting:** hard and soft rates separately, per frame (playlist-like, stress) and per ID source
  (labs, MusicBrainz), with 95% Wilson intervals. Hard errors are the headline. There is no automatic
  pass or fail rule.
- **Live results so far:** round 1 (100 IDs, 2 requests) found 3 cases your review called credit-naming
  variants and 8 called different-version. The recheck re-fetched the 11 non-confirmed IDs (one request,
  11 units) and re-judged them:

  | Old → new | Count |
  | --- | --- |
  | `different-version` → `same-song-edit` | 8 |
  | `different-artist` → `confirmed-metadata` | 1 |
  | `different-artist` → `different-song` | 1 |
  | `different-artist` → `different-artist` | 1 |

  Two items to look at by eye in `pixi run review show audit-recheck`: the case now called
  `different-song` (artist equivalent, length delta 0, title keys differ), and the one that stayed
  `different-artist` (ISRC matched, title equal, length 1 s off). Under the final rules above, the
  second now classifies as `confirmed-credit-variant`; it has not been re-fetched since. The recheck
  stage's "ledger does not match" line was a false alarm: the ledger also counted a 0-unit token
  refresh.
- Round 2 (100 more IDs) has not been run. It needs your explicit "go audit round 2".

### 5.4 Main UI, Part 1 (built, not clicked through)

- **Header:** neutral "Spotify: connected / not connected" with Connect/Disconnect. The setup banner is
  gone. A missing `SPOTIFY_CLIENT_ID` is mentioned only next to the export controls.
- **Reserve chooser:** "Replace with…" lists that generation's reserves (MusicBrainz title and artist,
  source, low-confidence flag). The chosen reserve takes the row's place; the old row becomes the last
  reserve; ranks renumber; edits are recorded and carried in the recipe. Exported (frozen)
  generations refuse edits.
- **Branching:** pick up to 10 artists and 10 songs each from a generation; the normal form opens
  prefilled (artist MBIDs, recording MBIDs, third-party Spotify IDs only). Titles `(branch)`,
  `(branch 2)`, … The parent is never modified; one parent per branch; the recipe carries `parent_id`
  and `branch_picks`. History shows children indented with a "branched from" link and an export badge.
- **Recipe download/import:** "Download recipe (JSON)" on every loaded generation (export section left
  out unless "include export details" is ticked). Import checks `.json` and 20 MB in the browser, then
  validates the schema server-side, rejects unknown `schema_version`, shows a summary, and gates a
  checksum mismatch behind a ticked box. Then either *Load as saved generation* (offline re-score, no
  network) or *Re-run with fresh data* (with a short comparison). Imports get a new ID and
  `imported_from`, never overwrite, ignore the export section, keep a `spotify_id` only if it is shaped
  like one, and never write IDs into the registry. Strings render with `textContent`.

## 6. Live Spotify activity to date

All live calls were run under the staged protocol, each on an explicit "go" from you.

| When (UTC, 2026-12-22) | Stage | Requests | Units | Result |
| --- | --- | --- | --- | --- |
| 12:37 | 1: `GET /me` | 1 | 1 | ok |
| 12:51 | 2: `GET /tracks`, 3 IDs | 1 | 3 | ok |
| 12:53 | Audit round 1: 100 IDs | 2 | 100 | ok |
| 15:09 | Audit recheck: 11 IDs | 1 | 11 | ok |

Quota meter after these: not blocked; about 115 units in the assumed 24 h window; working limit about
1047 (approximate; not enough trips yet to estimate the real ceiling).

## 7. Incidents and corrections (full text in `docs/ai-tool-disclosure.md`)

- **16–17 Dec:** the earlier benchmark and bake-off scripts printed Spotify search results (titles,
  durations, ISRCs, IDs) into the AI tool's output before Terms IV.4 was known. Both scripts were
  removed from the working tree; their artifacts were inventoried and purged on your selection.
- **22 Dec, 14:36:** the labelled audit round 1 review was pasted into the Claude chat assistant.
  Your decision about deleting that chat is pending.
- **22 Dec, 14:37:** the same labelled text reached Claude Code through an editor selection (an
  unsaved buffer). It was not used or repeated, and the exposure stands for that session.
  Standing advice: read review output in a standalone terminal and never select it while an
  assistant is attached.

## 8. What is not done

1. **Export UI (Part 2):** the `EXPORT_ENABLED` flag, "Export to Spotify", preflight panel with gating
   (not connected, blocked, uncertain, likely exceeds, >20% substitutions), progress and result view,
   unresolved-songs panel with paste-a-link, frozen state with "Branch from this playlist", Spotify
   branding/attribution review. Today the page still shows "Convert to Spotify", which answers
   "not available yet" (HTTP 501). Export works only through the CLI.
2. **`docs/ui-manual-test.md`:** the click-through guide, including a dev-only mock Spotify mode.
3. **Browser verification of Part 1.** Scripts are syntax-checked and their pure helpers tested; the
   DOM code has not been exercised in a browser.
4. **Live stages 3, 4 and 5** (searches, test playlist, full export) and **audit round 2**.
5. Not implemented by design: OS keychain, key rotation, public multi-user hosting.
6. `MERGE_NOTES.md` still lists the older open-data-branch items (including the unrewritten
   "Options and workflow" README table). Delete it once those are settled.

## 9. Decisions made (this session)

| Question | Decision |
| --- | --- |
| Relinked IDs | Pass (soft, not hard) |
| Imported `spotify_id` values | Keep ones that look well-formed; never into the registry or an export record |
| ISRC match under a non-equivalent artist | Flag as `confirmed-credit-variant` |
| Search picks | Still require an equivalent artist (credit variants pass only when verifying supplied IDs) |
| Commit | Done: `2469d1c` |

## 10. Known limits and caveats

- Spotify's quota is undocumented; the meter's ceiling is an estimate. Verdicts `uncertain` need `--yes`;
  `likely exceeds` needs `--force` (CLI only).
- An ISRC match overrides an artist mismatch only in classification, not in search picking.
- Importing keeps shape-valid IDs, which cannot be proven third-party; this was an accepted trade-off.
- Spotify-derived registry data expires after 7 days by design, so a recheck or export after that
  re-asks Spotify.
- `pixi.lock` pins dependencies; Apple Silicon macOS and Linux x86-64 are supported.

## 11. Where to look

| Need | File |
| --- | --- |
| Install, run, options, export, compliance table, audit | `README.md` |
| One-time setup (contact address, Spotify app) | `INIT.md` |
| Rules, incident entries, every live stage | `docs/ai-tool-disclosure.md` |
| Recipe schema | `schema/generation.schema.json` |
| Older merge checklist | `MERGE_NOTES.md` |
| Everyday commands | `pixi run dev | test | lint | quota status | compliance-check | review list | ai-log` |
