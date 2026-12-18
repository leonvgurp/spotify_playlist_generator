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
