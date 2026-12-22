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
