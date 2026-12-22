# AI tool disclosure log

Why this file exists: Spotify's Developer Terms allow AI development tools to be given only
Spotify's Documentation, Sample Materials and API reference (Terms IV.4.1). Any other Spotify
Content (data, metadata, titles, artist names, durations, ISRCs, Spotify track, playlist or user
ids, response bodies) must never enter a tool's context, outputs or logs. This is the record.

## Scope and rules

- Tools may read: Spotify Documentation and API reference pages; MusicBrainz and ListenBrainz data;
  this repository's code.
- Tools must never see: anything returned by the Spotify API, the Spotify id columns of the
  registry, `data/review/`, `data/audit/` label files, `data/exports/` per-row detail, or legacy
  generations (read only `json_extract(document,'$.algorithm_version')`).
- Spotify-touching commands print only counts, HTTP statuses, units, timings, outcome and
  `chosen_by` codes, and MusicBrainz MBIDs. Labelled output goes to encrypted review files that
  only the owner reads (`pixi run review show`, interactive terminal only).
- Spotify-derived data is encrypted at rest, expires after `SPOTIFY_DATA_TTL_DAYS`, and is deleted on
  Disconnect (Terms IV.3, V.8, Annex II). `pixi run compliance-check` verifies this.
- If a tool ever receives Spotify Content: stop, tell the owner, add an INCIDENT entry below, and
  purge the artifact.

## AI tools used

<!-- OWNER: fill in the table below. The assistant must not fill it in. -->

| Tool | Model / version | Used for | Date range | Retention / training settings checked |
| --- | --- | --- | --- | --- |
| Claude Code (CLI / IDE) | named in the commit trailers (`Co-Authored-By`) | writing and testing this repository's code | OWNER: fill in | OWNER: fill in |
| Claude (chat assistant) | OWNER: fill in | OWNER: fill in | OWNER: fill in (date range) | OWNER: fill in |

## Development activities (general)

Generation from MusicBrainz and ListenBrainz data; the quota meter; the recipe and replay tooling;
the Spotify export pipeline (identification of tracks MusicBrainz and ListenBrainz already chose,
and playlist creation); encryption, expiry and compliance tooling; tests with hand-written
synthetic data.

## Spotify documentation used as input

Rate limits for personal apps (developer.spotify.com/personal/documentation/web-api/concepts/rate-limits-personal);
access tiers and quota modes; the Web API reference for search, tracks, playlists and users;
changelogs and migration guides; the Developer Terms and the Developer Policy.

## Owner statement

Date I checked the retention and training settings of each tool listed above:
**OWNER: enter the date (YYYY-MM-DD) here.**

## Entries

<!-- Append-only. `pixi run ai-log` adds entries below this line. Do not edit earlier entries. -->

### 2026-12-22 10:09 UTC · 5420aa9 · compliance rules took effect
- Tool: Claude Code (model named in the commit trailers)
- Notes: output rules, encryption at rest, expiry of Spotify-derived data, review files, compliance-check and this disclosure log apply from this entry onward
- Spotify Content seen in tool output: none

### 2026-12-22 10:09 UTC · 5420aa9 · Task A fixes and Task B compliance foundation
- Tool: Claude Code (model named in the commit trailers)
- Notes: locked-input fix, paced ListenBrainz retry, meter fixes, encryption, registry expiry, review files, compliance-check, purge inventory, audit rounds and stage commands; all Spotify behaviour tested against hand-written mocks only; no live Spotify call was made
- Spotify Content seen in tool output: none

### 2026-12-22 10:09 UTC · 5420aa9 · INCIDENT · benchmark and bake-off scripts on 16-17 Dec 2026
- Tool: Claude Code (model named in the commit trailers)
- Notes: recorded after the two entries above (the first attempt to write it failed on shell quoting); written truthfully from the tool's own knowledge
- Spotify Content seen in tool output: the Spotify-calling benchmark and bake-off scripts run by the AI tool during 16-17 December 2026 printed Spotify search results (titles, durations, ISRCs and ids) into the tool's output, before Terms IV.4 was known. No Spotify Content is repeated here. Measures: those scripts no longer print such fields; the artifacts they wrote are inventoried and are to be purged on the owner's decision

### 2026-12-22 10:10 UTC · 5420aa9 · correction to the incident entry above
- Tool: Claude Code (model named in the commit trailers)
- Notes: the entry above said the scripts no longer print such fields. That was not yet true: popularity_bakeoff.py still printed Spotify-derived lines. Both Spotify-calling legacy scripts (benchmark_walk.py and popularity_bakeoff.py) were removed from the working tree today; they remain in git history, and nothing in the repository now calls the Spotify API except the metered provider, the export pipeline and the audit and stage commands, which print codes only
- Spotify Content seen in tool output: none

### 2026-12-22 11:07 UTC · 2e513b1 · follow-up: purge, audit top-up, stage 1 preparation
- Tool: Claude Code (model named in the commit trailers)
- Notes: deleted the Spotify-derived inventory items the owner selected, added eight genre generations from open data, rebuilt the audit sample (MBIDs and strata only), made uncertain stages require --yes; no live Spotify call was made
- Spotify Content seen in tool output: none

### 2026-12-22 12:37 UTC · 46e1286 · live Spotify stage 1
- Tool: Claude Code (model named in the commit trailers)
- Live Spotify stage run: 1; units from the quota ledger: {'me': 1.0}
- Notes: automatic entry by spotify-stage
- Spotify Content seen in tool output: none

### 2026-12-22 12:37 UTC · 46e1286 · stage 1 report
- Tool: Claude Code (model named in the commit trailers)
- Live Spotify stage run: 1; units from the quota ledger: {'me': 1.0}
- Notes: ran GET /me once; ok; ledger matched the plan; compliance-check passed before and after
- Spotify Content seen in tool output: none

### 2026-12-22 12:51 UTC · 7789c2b · live Spotify stage 2
- Tool: Claude Code (model named in the commit trailers)
- Live Spotify stage run: 2; units from the quota ledger: {'tracks': 3.0}
- Notes: automatic entry by spotify-stage
- Spotify Content seen in tool output: none

### 2026-12-22 12:51 UTC · 7789c2b · stage 2 report
- Tool: Claude Code (model named in the commit trailers)
- Live Spotify stage run: 2; units from the quota ledger: {'tracks': 3.0}
- Notes: ran GET /tracks with three ids once; all three returned; ledger matched the plan; compliance-check passed
- Spotify Content seen in tool output: none

### 2026-12-22 12:53 UTC · dfa47d1 · audit round 1 report
- Tool: Claude Code (model named in the commit trailers)
- Live Spotify stage run: audit; units from the quota ledger: {'tracks': 100.0}
- Notes: round 1 of the ID audit: two requests of 50 ids; aggregates only were printed; the labelled report is in an encrypted review file; compliance-check passed
- Spotify Content seen in tool output: none

### 2026-12-22 14:36 UTC · 0e7f8f3 · Owner pasted audit round 1 labelled review (about 26 Spotify title/artist/duration rows) into the Claude chat assistant
- Tool: Claude Code (model named in the commit trailers)
- Notes: Incident; no further pasting; chat deletion decision pending
- Spotify Content seen in tool output: none

### 2026-12-22 14:37 UTC · 0e7f8f3 · INCIDENT · labelled audit report text reached the tool's context
- Tool: Claude Code (model named in the commit trailers)
- Notes: the owner's editor selection (an unsaved buffer holding the decrypted audit round 1 report) was attached to a chat message, so the tool received Spotify catalogue labels (titles, artist names, durations) for about 26 cases. No live command printed it; it arrived through the editor. The content is not repeated or used. Actions: this entry; the owner is asked to discard the unsaved buffer and not to select review output while the tool is attached; the tool cannot delete its own context, so the exposure stands for this session
- Spotify Content seen in tool output: about 26 audit-report cases with Spotify titles, artist names and durations, via an editor selection (owner-pasted, not from a command)

### 2026-12-22 15:08 UTC · a2e6da1 · Audit classifier changes and Spotify-free UI (part 1), offline
- Tool: Claude Code (model named in the commit trailers)
- Notes: new audit categories with MusicBrainz artist equivalence, export gate with edit-variant and strict-length, audit-recheck stage (not run), review show pager; reserve chooser, branching, lineage, recipe import and export in the main page; all tests use hand-written synthetic data; no live Spotify call was made; no label file or Spotify id was read
- Spotify Content seen in tool output: none

### 2026-12-22 15:09 UTC · a2e6da1 · live Spotify stage audit-recheck
- Tool: Claude Code (model named in the commit trailers)
- Live Spotify stage run: audit-recheck; units from the quota ledger: {'auth': 0.0, 'tracks': 11.0}
- Notes: automatic entry by spotify-stage
- Spotify Content seen in tool output: none
