# Playlist Garden

Annoyed with AI playlist generators and Spotify's built-in playlist tools? Playlist Garden takes a collection of bands and songs, evaluates them as a group, and suggests songs from the connections across the whole collection.

Generation is **Spotify-free**: it uses open data from MusicBrainz and ListenBrainz and needs no account for either (a ListenBrainz token is optional). Spotify is used only to sign in, to resolve Spotify links you paste, and, once enabled, to convert a finished list into a private playlist. **Conversion to Spotify is not enabled yet** (the route returns 501), so the list is exported as CSV or JSON. Spotify Premium is required for the development app's owner under [Spotify's API rules](https://developer.spotify.com/documentation/web-api/concepts/quota-modes).

## Install

Install [Pixi](https://pixi.prefix.dev/latest/installation/), then clone the repository and install its pinned environment:

```sh
git clone https://github.com/leonvgurp/spotify_playlist_generator.git
cd spotify_playlist_generator
pixi install --locked
```

Apple Silicon macOS and Linux x86-64 are supported. Complete the [one-time setup in INIT.md](INIT.md) (a contact address for MusicBrainz; the Spotify app only if you want to sign in) before starting the app.

## Run and connect

From the repository root:

```sh
pixi run dev
```

Open [http://127.0.0.1:8000](http://127.0.0.1:8000), click **Connect Spotify**, and sign in with the account allowed in your Spotify developer app. Approve permission to read and modify private playlists. Spotify returns you to the local app.

Keep the server running during login and use. Stop it with Ctrl+C; restart after changing `.env`. For configuration or login problems, see [INIT.md](INIT.md#registration-and-login-troubleshooting).

To check the legacy Spotify and Last.fm providers, run this in a second terminal (not needed for open-data generation):

```sh
pixi run smoke
```

A successful check reports `PASS`. Missing configuration or login returns exit code `2`. This check does not create a playlist.

## Options and workflow

1. Search for up to **10 bands or artists** and optionally choose up to **10 songs per artist**. Spotify artist/track links and URIs also work.
2. Set the playlist title, **song count (1–200)**, and integer **random seed** (default `42`).
3. Generate a preview, review the suggestions, and replace or remove songs.
4. Click **Save to Spotify** to create a new private playlist. CSV and JSON downloads are also available. Generating a preview never creates a Spotify playlist automatically.

| Option | What it does |
| --- | --- |
| **Include all input songs** | On by default: reserves a place for every unique selected recording. When off, input songs can still appear but have no guaranteed place. |
| **Choose the mix** | Sets the share of recommended songs from bands you did not supply. With mandatory inputs, it applies to the remaining places; otherwise, it applies to the whole playlist. Fractional quotas round to the nearest song, with halves rounded up. |
| **Let relevance decide** | Selects without a quota for other bands. |
| **Order the playlist** | Sorts by band or song, or uses a seeded shuffle. Title and ordering do not affect membership. |
| **Random seed** | Resolves score ties and controls shuffling. Different seeds do not necessarily change which songs are selected. |

Mandatory input songs stay locked in the preview. Removing a recommendation reduces the saved target count by one; replacing it preserves the count and, in adjustable mode, its discovery category.

The preview shows the **saved** title and settings. **Apply settings to saved data** rebuilds it from the same provider snapshot and discards manual edits in the new copy. After changing input bands or songs, use **Refresh recommendations** to fetch current data. If there are too few matches, the app keeps the snapshot so you can reduce the count or adjust the mix without downloading again.

**Reproduce this generation** creates an editable local copy without a Spotify export attached. It reruns the algorithm for an unedited generation, or copies the exact selections of a manually edited preview.

### Reserves, branching and recipes in the page

- **Replace with…** (on each non-locked row) lists this generation's reserves (MusicBrainz title and artist, source, low-confidence flag). Clicking one swaps that exact reserve into the row's position; the swapped-out song becomes the last reserve, ranks are renumbered, the generation is marked edited and each edit is recorded in `edits`. **Remove** is unchanged. A generation whose export has started or finished is frozen and refuses edits. A recipe's rows already include manual edits; an offline replay re-scores from the snapshot and says that the edits are not repeated.
- **Branch** opens a picker with the generation's artists (its seeds plus the artists of its selected and reserve rows, only those with a MusicBrainz id) and their songs (locked inputs, selected, reserve). Tick up to 10 artists and up to 10 songs each, then **Create branch**: the normal form opens prefilled from the parent's settings with those artists (by MBID, no ambiguity picker) and songs (recording MBIDs and any *third-party* Spotify id from the row or the registry, never one learned through Spotify). The title defaults to `{parent title} (branch)`, then `(branch 2)`, `(branch 3)`. The parent is never changed; a branch has one parent (`parent_id`), and its recipe carries `parent_id` and `branch_picks`. History shows children indented under their parent with a "branched from…" link, and an export badge.
- **Download recipe (JSON)** is on every loaded generation; the recipe leaves out the export section (playlist ids and links) unless "include export details" is ticked.
- **Import recipe (JSON)** (history section): the browser checks for `.json` and at most 20 MB; the server validates the schema, refuses unknown `schema_version`, and shows title, mode, seeds, date, app version, counts and checksum status. A checksum mismatch needs a ticked box to continue. Then either *Load as saved generation* (an offline re-score from the file's snapshot, no network; identical with the same app version, otherwise it says so and lists what differs) or *Re-run with fresh data* (MusicBrainz and ListenBrainz, then overlap and rows added and removed; the detailed report stays on `/dev/replay`). An import always gets a new id and `imported_from` (it never overwrites; an existing identical id asks "keep both"). The file's export section and parent id are discarded, and a `spotify_id` is kept only if it looks like one (22 letters and digits); imports never write ids to the registry or an export record. Strings are rendered with `textContent`.
- The header shows a neutral "Spotify: connected / not connected" with Connect or Disconnect. Generation needs no Spotify configuration; a missing `SPOTIFY_CLIENT_ID` is mentioned only next to the export controls.

### How recommendations work

1. **Seeds.** Each artist is resolved to a MusicBrainz ID (a given ID, a Spotify link's MusicBrainz relationship, a ListenBrainz lookup, then a MusicBrainz name search). Ambiguous names are shown for you to choose.
2. **Walk.** The app walks ListenBrainz's listening-based similarity (labs `similar-artists`, a pinned algorithm string) outwards from every seed: depth 1, 2 or 3 for the three modes, keeping the best 25 artists per hop.
3. **Thin seeds.** If the pinned string gives a seed fewer than 10 neighbours, the other permitted strings are queried and fused by reciprocal rank, and `lb-radio` (a random sample of the seed's neighbour list from the ListenBrainz server) is added. If there is still nothing, tag radio and then MusicBrainz tags stand in, and rows built on them carry `data: tags`. Seeds with enough neighbours behave exactly as without these extras.
4. **Songs.** Each input song is looked up (labs `acr-lookup`, then a MusicBrainz title search where the seed is any credited artist, so "(feat. X)" credits work) and its listening-based neighbour recordings are fetched. A song's artist evidence is averaged with the others, so one song and ten songs weigh the same, and songs with no data are left out of the average (they stay in the list, locked, with a note). A seed's profile is `(1 - w) * artist + w * mean(songs)`, with `w` = *song weight* (default 0.5).
5. **Scoring.** Everything is scale-free (divided by the list maximum, or turned into ranks) and every seed has an equal voice. Each seed is guaranteed about half an equal share of the slots (`N / 2k`). A small `support_bonus` rewards artists several seeds and sources support; it never filters.
6. **Modes.**

| Mode | Depth | Repeat penalty γ | Diversity λ | Per artist | Notes |
| --- | --- | --- | --- | --- | --- |
| a, within | 1 | 1.0 | 0 | 3 | closest neighbours |
| b, combined | 2 | 0.6 | 0.2 | 3 | default |
| c, outside | 3 | 0 | 0.4 | 1 | excludes seeds and their direct neighbours; per-seed walk with hub discount, a tag-coherence gate and a per-seed merge |

   `own_songs` (off / limited / all) controls how many songs by the seed artists themselves appear in modes a and b (limited: about a third of the slots).
7. **Recordings.** Each chosen artist's recordings come from neighbour recordings first, then ListenBrainz listen counts (when `LISTENBRAINZ_TOKEN` is set), then MusicBrainz single ratings and dates. Rows say where they came from. Without a token, popularity is a **proxy** (MusicBrainz release-group data) and is labelled as one on every row. About 30% extra rows are kept as reserves for replacing songs.

**What "supported by" means.** Every pick has `seed_shares`: each seed's share of that artist's score, adding up to 1. A pick is *supported by* the seeds with a share of at least 10% (and always its best supporter), and *by the sources* behind those shares (`similarity`, `lb-radio`, `recording-neighbours`, `tag-radio`, `mb-tags`; `seed artist` for a seed's own song). All of these sources are built from the same ListenBrainz listener population, so agreement between them shows consistency across algorithms, not independent confirmation. The per-seed contribution table (in the saved JSON, and printed by `scripts/eval_generation.py`) lists, for each seed, the picks it supports, the picks where it is the best supporter, and the data it had.

## Reproducibility: the recipe and replay

**Download JSON** now gives a *recipe*: one versioned file (`schema/generation.schema.json`) with the request (every setting and the random seed), what was fetched (enough for an offline re-score), the result, which code made it (version, git commit, whether the tree was dirty), and sha256 checksums. It never contains a token. The `export` section keeps dropped rows and their reason codes, but playlist ids and links only with `?include_export=1`, and account identifiers never.

```sh
pixi run replay recipe.json --mode offline            # re-score from the saved snapshot; must match exactly
pixi run replay recipe.json --mode fresh --repeat 2   # re-run against live MusicBrainz and ListenBrainz
```

Offline replay with the same code reproduces the saved result exactly (also across `PYTHONHASHSEED` values; a test checks this). If the code differs it says so and shows the differences. Fresh replay reports overlap at N of the selected recordings, artist overlap, Kendall tau on shared rows, rows added and removed (with their sources), and support changes; `--repeat 2` runs twice so data drift and lb-radio's random sampling can be told apart. Files are untrusted input: 20 MB cap, schema validation, unknown versions rejected, checksum mismatches refused unless `--allow-checksum-mismatch`, and nothing in a file is executed or used as a path. The `export` section is ignored on replay and never imported into the registry.

A developer page at `/dev/replay` (set `PLAYLIST_DEV=1` in `.env`; not linked from the main page) uploads a recipe, shows schema and checksum status, runs either replay, and lists saved generations with "Download recipe".

## Export to Spotify (phase 1: command line)

Generation never touches Spotify and works with no Spotify configuration. Exporting is a second step, and **Spotify is used only to identify which track id is which for songs that MusicBrainz and ListenBrainz already chose, and to receive the playlist.** It never decides which songs are in a playlist or how they rank: Spotify's search order, popularity, followers and play counts are not used for selection, ranking or tie-breaking (a test shuffles the candidates and expects the same pick).

**Requirements.** The app owner needs Spotify Premium. The account you connect must be the app owner or be added under **Settings → User Management** in the developer dashboard (the Personal tier allows the owner plus up to five users). Spotify limits requests with an undocumented quota; see `/quota` and [the meter]. Connect through the app's **Connect Spotify** button; the export commands check for the login, for an active block, and for the meter's verdict, and refuse otherwise.

```sh
pixi run export <generation_id> --dry-run            # no HTTP at all: what has ids, what needs a search, units, verdicts
pixi run export <generation_id> --confirm [--yes] [--force] [--verify all|exceptions|off] \
      [--reserves "12:<reserve recording mbid>,15:<mbid>"] [--no-refill] [--strict-length]
```

**Assigning ids, cheapest first.** (a) a known id: the registry, the row's own id from labs or MusicBrainz, a link you gave; (b) otherwise the best Spotify candidate for the *canonical* recording; (c) if nothing passes, the song is dropped from the export with a reason code, its slot is refilled from the next reserve that has an id (flagged `refill`, unless `--no-refill`), the registry marks the recording `missing` for about 14 days, and the generation and recipe are untouched. If more than 20% of rows need a substitute, the run stops and asks (`--yes` to continue).

**A canonical-form pick.** The search uses the artist and title MusicBrainz gives for the canonical recording. A candidate *passes* if its artist credit contains the artist and (its ISRC is one of MusicBrainz's ISRCs for the recording, or its title matches and its length is within 3 s). Among those that pass the order is: version class (remaster, studio, live, other; live or other only when nothing better passes or the recording is itself live, and then flagged), ISRC-confirmed before metadata-confirmed, smaller length difference, non-compilation before compilation, earlier release date, then the Spotify id. The deciding rule is saved as `chosen_by`, with how many candidates passed and the confirmation level (`confirmed-isrc` or `confirmed-metadata`). Only ids and codes are stored; titles and lengths come from MusicBrainz.

**Verification** (default `all` until the audit is reviewed): ids that were *supplied* (by labs, MusicBrainz or the registry) are looked up with `GET /tracks?ids=` in batches of 50 (one unit per id) and judged against MusicBrainz; a failing row is replaced by a verified reserve. All resolving and verifying finishes before anything is written. The playlist is private, named exactly as the title, with no description, items in generated order, reserves not added. A quota stop keeps the state and a later run resumes without repeating resolved work.

**Quota gating** is per group: `known safe` and `probably fits` proceed, `uncertain` needs `--yes`, `likely exceeds` needs `--force`, and an active block is always refused.

**Staged live checks** (`pixi run spotify-stage 1|2|3|4|5 [--plan]`, `audit`): 1 `GET /me` (ok or status only), 2 `GET /tracks` with 3 ids, 3 three searches that need a canonical-form pick, 4 a private 3-track test playlist named "Playlist Garden test (safe to delete)", 5 the full export of a generation you name. Each prints a plan and units with `--plan`, runs only with a login, no block and a meter verdict other than `likely exceeds`, and stops on any 429, 401, 403, 5xx or ledger mismatch.

### Spotify's Developer Terms, and how this app follows them

The Terms (last updated 8 Dec 2026) set hard rules; the app is built around them.

| Rule | What the app does |
| --- | --- |
| **IV.4.1** Only Spotify Documentation, Sample Materials and the API reference may go into AI development tools; any other Spotify Content (data, metadata, titles, artist names, durations, ISRCs, Spotify track, playlist and user ids, response bodies) must never enter their context, outputs or logs. | Every Spotify-touching command prints only counts, HTTP statuses, units, timings, outcome and `chosen_by` codes and MusicBrainz MBIDs. Anything labelled goes to an **encrypted review file** that only you read: `pixi run review list \| show <name> \| purge` (`show` prints only on an interactive terminal). `httpx` request logging is switched off and response bodies are never logged. Hand-written mocks with unique marker strings test that nothing leaks. |
| **IV.3** No persistent copies, aggregations or databases of Spotify Content; temporary storage only as essential, deleted promptly. | Spotify-derived registry rows (search picks, verification outcomes, "missing") are stored with the id **encrypted** and **expire** after `SPOTIFY_DATA_TTL_DAYS`; expiry deletes and is never extended. Ids from labs or MusicBrainz are third-party data and persist. We never store Spotify titles, durations, ISRC strings or artist names. |
| **V.8** Delete a disconnecting user's personal data within five days. | **Disconnect** removes the token, the encrypted export records (playlist id and link), saved export results and every Spotify-derived registry row at once. |
| **Annex II** Encrypt tokens and stored Spotify Content at rest. | Fernet encryption (`cryptography`): the token record, Spotify-derived ids, export records and review files. Existing plaintext tokens are migrated on first start, then the database is vacuumed with `secure_delete` so no plaintext remnants stay. |
| **VI.1.4** You are responsible for activity under your keys. | `pixi run compliance-check` and the quota meter; every live stage is logged in `docs/ai-tool-disclosure.md`. |

**Settings** (in `.env`; effective values are printed by `pixi run compliance-check`):

| Setting | Default | Meaning |
| --- | --- | --- |
| `SPOTIFY_DATA_TTL_DAYS` | 7 | lifetime of Spotify-derived registry rows and their derived outcomes. It never alters or deletes generations, recipes, replays, CSV or JSON, which hold third-party ids only. Spotify-derived ids live only in the registry and in the encrypted export record. |
| `REVIEW_FILE_TTL_HOURS` | 48 | encrypted review files are deleted after this long |
| `PLAYLIST_KEY_FILE` | `~/.config/playlist-garden/secret.key` | the encryption key. It is created (mode 0600, directory 0700) only if it does not exist; an existing file is used and never overwritten, regenerated, printed, logged or copied. It must stay outside the repository and `data/` (checked). **Back it up yourself: losing the key means reconnecting Spotify**, because Spotify-derived data is disposable and is never re-keyed silently. Key rotation and an OS keychain are not implemented. |

**Checks.** `pixi run compliance-check` prints PASS/FAIL for: Spotify-derived rows past their expiry; review files older than the TTL or unencrypted; token stored encrypted; `.env`, `data/` and the key file untracked by git and the key outside the work tree with mode 0600; all Spotify URLs https and TLS verification never disabled; every live stage in the quota ledger has a log entry; no review or audit-label content tracked. It runs at app start (failures become warnings in the server log) and before every `spotify-stage` and `export --confirm`, which refuse on a critical FAIL. `pixi run purge-spotify-data` deletes expired rows; with `--inventory` it lists, with counts and file metadata only, the old benchmark and `/tmp` outputs of earlier Spotify scripts, `data/audit/` and legacy generations, and `--confirm [--legacy-generations delete|keep]` deletes what you approve.

**Disclosure log.** `docs/ai-tool-disclosure.md` records the rules, the AI tools used (a table for you to complete), the Spotify documentation used as input, and an append-only list of entries. `pixi run ai-log --task ... [--stage N] --notes ...` adds an entry (UTC time, commit, tool, task, live stage units from the ledger, "Spotify Content seen in tool output: none"); it refuses text that looks like a token, a Spotify URL or URI, or a Spotify id. Each live stage appends its own entry.

**Staged live checks** (`pixi run spotify-stage 1|2|3|4|5 [--plan]`; `audit`): 1 `GET /me`, 2 `GET /tracks` with 3 ids, 3 three searches that need a canonical-form pick, 4 a private 3-track test playlist ("Playlist Garden test (safe to delete)"), 5 the full export of a generation you name. They run only with a login, no block, a meter verdict other than `likely exceeds`, and a clean compliance-check, and stop on any 429, 401, 403, 5xx or ledger mismatch. Attribution and a link back to Spotify will be shown wherever the planned UI displays Spotify-supplied details; Spotify is not used to select, rank or break ties.

### ID mapping audit

`scripts/spotify_id_audit.py` checks ids in rounds of 100 (two requests of 50 each; round 2 only on the owner's "go audit round 2"), in two frames that are never pooled: playlist-like (selected and reserve rows plus top-ranked recordings of neighbour artists) and stress (tail ranks, MusicBrainz-only ids, labs/MusicBrainz disagreements). Each id is judged in code against MusicBrainz (`audit.classify`):

| Category | Meaning | Kind |
| --- | --- | --- |
| `confirmed-isrc`, `confirmed-metadata` | ISRC match; or artist, title and length within 3 s | pass |
| `confirmed-credit-variant` | artist not equivalent by the MusicBrainz rule below, but `title_key` equal and either the length is within 3 s or the ISRC matches | soft, flagged |
| `same-song-edit` | artist equivalent, `title_key` equal, length differs by more than 3 s | soft, flagged |
| `different-version` | version classes differ (live versus studio, or an edit marker), or the length is unknown | soft |
| `relinked` | the id resolves to a relinked track; it passes | soft |
| `different-artist`, `different-song`, `not-found`, `unplayable` | not the song, or not usable | **hard** |

**Artist equivalence** (no Spotify involved): a Spotify credit matches when any of its artist names equals, after normalising, any credited name of the recording, or any alias, group or member name MusicBrainz lists (`artist?inc=aliases+artist-rels`, the 1/s limiter, cached 30 days). Superset credits (featured artists) still match. Titles compare by `title_key`: brackets and dash suffixes are dropped, and punctuation, dotted abbreviations and middle dots do not matter. A venue or a full date in a bracket, or "live at/in", marks a live recording; "Remastered 2011" stays a remaster.

The report gives hard-error and soft rates separately, per frame and per id source (labs, MusicBrainz), with 95% Wilson intervals; hard errors are the headline. There is no automatic pass or fail rule. `pixi run spotify-stage audit-recheck` (only on the owner's "go audit recheck") re-fetches only the round-1 ids that were not confirmed (one request, about one unit each), applies the current classifier and prints counts, and per case the MBID, the old and new category and numeric deltas; labelled detail goes only to the encrypted review file `audit-recheck`. `pixi run review show <name>` prints a banner and pages the text (`less`, alternate screen) and refuses on a non-terminal or without a pager.

**Export gate.** In `export`, `confirmed-*` and `same-song-edit` pass (edits are counted as `edit-variant` in the summary and flagged on the row); hard errors and live-versus-studio mismatches substitute a reserve; `--strict-length` also substitutes edits (default off). Version class and nearest length stay tie-breaks, never gates, and the pick is still independent of Spotify's order.

## Considerations and technical details

### Results and reproducibility

A generation stores its inputs, settings, algorithm version (`open-data-v1`), and a snapshot of everything fetched (seed IDs, per-source neighbour lists, song neighbours, tags, recordings, funnel counts, notices). **Re-scoring** (changing the mode, γ, λ, song weight, length, own-songs, sources or support bonus) reads only the snapshot and makes no network calls; it can only choose among artists whose recordings were already collected and reports a shortage otherwise. **Refresh** fetches again and can change results, including because ListenBrainz's `lb-radio` samples at random.

Matching: titles must equal after normalising case, accents on Latin letters, punctuation and `(feat. X)`. Live, remix, demo, acoustic and other alternate versions are skipped for automatic picks. Recordings are de-duplicated by MusicBrainz canonical recording ID.

Limits: 25 artists per hop, 50 stored neighbours per list, 30 neighbour recordings per song, one MusicBrainz request per second (503s are retried with back-off), and ListenBrainz calls paced from the API's rate-limit headers (30 per window; a 429 stops the extra sources for that run). A failing source is skipped with a notice and never fails the run. If ListenBrainz is unreachable, the run falls back to MusicBrainz tags and says so.

### Local data and Spotify exports

The stack is Python 3.12, FastAPI, and SQLite. `pyproject.toml` defines the environment and tasks; `pixi.lock` pins dependencies.

`data/playlist.sqlite3` holds generation history, provider snapshots, and Spotify tokens. The data directory has private permissions and the database has owner-only permissions, but tokens have no application-level encryption. Protect the computer and its backups. `.env`, data, and caches are ignored by Git; credentials and tokens are never sent to the UI.

Open-data generation sends artist and song names to MusicBrainz and ListenBrainz (public, read-only endpoints; your contact address from `OPEN_DATA_CONTACT` is in the User-Agent, as MusicBrainz asks). Your ListenBrainz token, if set, goes only to `api.listenbrainz.org` and only for popularity counts; it is never written to snapshots, caches, logs or exports. Spotify is contacted only for sign-in, Spotify-link resolution, and (once enabled) conversion. The app does not request your listening history.

A 30-day cache under `data/` holds public MusicBrainz and ListenBrainz-popularity responses (never Spotify, never the token). **Disconnect Spotify** removes local tokens. To delete local history, stop the server and delete the directory configured by `PLAYLIST_DATA_DIR` (default `data`). Playlists already saved to Spotify remain there.

Keep the server on loopback. It includes host restrictions and CSRF protection and is intended for personal local use; public multi-user hosting is outside its scope.

Saving an already exported generation reuses its playlist. Interrupted appends are reconciled with Spotify before retrying. If playlist creation times out, check Spotify and attach the playlist link in the app, or confirm that no playlist exists before resetting the attempt. The app will not overwrite externally edited playlists. Reproduce a completed generation to make changes or create another playlist.

### Validation

```sh
pixi run lint
pixi run test
pixi run smoke
```

Tests use isolated databases, mocked providers and a few recorded public responses (secrets stripped) to cover scoring, modes, sources, fallbacks, replay, matching, authentication and edits. They do not establish live API access or recommendation quality. `scripts/eval_generation.py` runs seed sets against the live open-data services and prints the lists, funnel and per-seed contribution for you to judge; `scripts/scan_secret.py` checks the repo, `data/`, `/tmp`, logs and git history for your keys.

To also check playlist creation:

```sh
pixi run smoke --write
```

This creates a private one-song playlist called **Playlist Garden integration check** and records its generation for recovery. Delete the test playlist in Spotify when finished.

Recommendation quality still needs listening evaluation by you; nothing here measures it.

### API references

- MusicBrainz: [web service](https://musicbrainz.org/doc/MusicBrainz_API) and its [rate limiting](https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting).
- ListenBrainz: [API](https://listenbrainz.readthedocs.io/en/latest/users/api/index.html) (rate limits, user agent), [popularity](https://listenbrainz.readthedocs.io/en/latest/users/api/popularity.html), and the labs similarity endpoints at `labs.api.listenbrainz.org` (no published documentation; the permitted algorithm strings are read from the service's own error response).
- Spotify (sign-in and the not-yet-enabled conversion): [search](https://developer.spotify.com/documentation/web-api/reference/search), [create playlist](https://developer.spotify.com/documentation/web-api/reference/create-playlist), [playlist items](https://developer.spotify.com/documentation/web-api/reference/add-items-to-playlist), and [2026 API changes](https://developer.spotify.com/documentation/web-api/tutorials/february-2026-migration-guide).
- Last.fm (legacy provider code only; its API now requires a Pro subscription for the key owner, so it is not used): [terms](https://www.last.fm/api/tos).
