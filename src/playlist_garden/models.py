from typing import Literal

from pydantic import BaseModel, Field, model_validator

ALGORITHM_VERSION = "equal-band-v1"


class Artist(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)


class Track(BaseModel):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    artists: list[Artist] = Field(min_length=1)
    album: str = ""
    album_type: str = ""
    isrc: str | None = None
    duration_ms: int = 0
    playable: bool = True

    @property
    def uri(self):
        return f"spotify:track:{self.id}"


class BandInput(BaseModel):
    artist: Artist
    tracks: list[Track] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def belongs_to_artist(self):
        if any(self.artist.id not in {a.id for a in t.artists} for t in self.tracks):
            raise ValueError("Each input song must credit its selected band.")
        return self


class GenerationRequest(BaseModel):
    bands: list[BandInput] = Field(min_length=1, max_length=10)
    count: int = Field(default=50, ge=1, le=200)
    include_inputs: bool = True
    discovery_mode: Literal["adjustable", "relevance"] = "adjustable"
    discovery_percent: int = Field(default=50, ge=0, le=100)
    ordering: Literal["band", "song", "random"] = "random"
    seed: int = Field(default=42, ge=-(2**63), le=2**63 - 1)
    title: str = Field(default="Discovery playlist", max_length=100)

    @model_validator(mode="after")
    def unique_bands(self):
        if len({b.artist.id for b in self.bands}) != len(self.bands):
            raise ValueError("Choose each band only once.")
        return self


class Candidate(BaseModel):
    track: Track
    # Per-band normalized affinity. Provider provenance is kept in the snapshot.
    affinities: dict[str, float] = Field(default_factory=dict)


class Snapshot(BaseModel):
    candidates: list[Candidate]
    captured_at: str
    provider_responses: list[dict] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


# --- Spotify-free generation ----------------------------------------------------------------------
OPEN_ALGORITHM_VERSION = "open-data-v1"


class SongInput(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    mbid: str | None = None  # a MusicBrainz recording id (any version; canonicalised later)
    spotify_id: str | None = None  # kept so a locked input needs no later lookup


class SeedInput(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    mbid: str | None = None  # a MusicBrainz artist id when the user has confirmed one
    spotify_id: str | None = None
    songs: list[SongInput] = Field(default_factory=list, max_length=10)

    @property
    def key(self):
        from .matching import normalized

        return self.mbid or self.spotify_id or "name:" + normalized(self.name)


class OpenRequest(BaseModel):
    seeds: list[SeedInput] = Field(min_length=1, max_length=10)
    mode: Literal["within", "combined", "outside"] = "combined"
    gamma: float | None = Field(default=None, ge=0, le=1)  # None = the mode's preset
    lam: float | None = Field(default=None, ge=0, le=1)
    song_weight: float = Field(default=0.5, ge=0, le=1)
    length_mode: Literal["total", "add"] = "total"
    count: int = Field(default=50, ge=1, le=200)
    reserve_percent: int = Field(default=30, ge=0, le=100)
    beam: int = Field(default=25, ge=5, le=50)
    include_inputs: bool = True
    # How many non-input songs by the seed artists themselves (modes a and b): none, about a third
    # of the selected slots (default), or no cap.
    own_songs: Literal["off", "limited", "all"] = "limited"
    # Where per-artist candidate recordings come from. auto = ListenBrainz listens when a token is
    # set (MusicBrainz singles for artists whose listens are thin), otherwise MusicBrainz singles.
    candidate_source: Literal["auto", "musicbrainz", "listenbrainz"] = "auto"
    # Mode c hub discount: divide a candidate's walk score by sqrt(in-degree) or by in-degree.
    # Not decided by the tag-cosine metric alone, so it stays a setting (default sqrt).
    discount: Literal["sqrt", "inverse"] = "sqrt"
    # Artist-level ListenBrainz sources to use: None = automatic (similarity always; lb-radio for
    # seeds with fewer than 10 neighbours; tag radio / MusicBrainz tags only as a last resort).
    sources: list[Literal["similarity", "lb-radio", "tag-radio", "mb-tags"]] | None = None
    source_weights: dict[str, float] = Field(default_factory=dict)  # default 1 each
    # Small bonus for artists supported by several seeds and sources (0 disables). Never a filter.
    support_bonus: float = Field(default=0.1, ge=0, le=0.5)
    ordering: Literal["score", "artist", "random"] = "score"
    seed: int = Field(default=42, ge=-(2**63), le=2**63 - 1)
    title: str = Field(default="Discovery playlist", max_length=100)

    @model_validator(mode="after")
    def unique_seeds(self):
        if len({s.key for s in self.seeds}) != len(self.seeds):
            raise ValueError("Choose each artist only once.")
        return self
