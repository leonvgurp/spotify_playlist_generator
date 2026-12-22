import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


def default_key_file() -> Path:
    """PLAYLIST_KEY_FILE, else ~/.config/playlist-garden/secret.key. Always outside the repo."""
    return Path(
        os.getenv("PLAYLIST_KEY_FILE") or "~/.config/playlist-garden/secret.key"
    ).expanduser()


@dataclass
class Settings:
    spotify_client_id: str = ""
    redirect_uri: str = "http://127.0.0.1:8000/auth/callback"
    lastfm_api_key: str = ""
    data_dir: Path = Path("data")
    # Contact URL or email appended to the User-Agent of MusicBrainz/ListenBrainz requests.
    open_data_contact: str = ""
    # Hard cap on Spotify searches per run (used by the later conversion step, never by generation).
    spotify_search_cap: int = 20
    # Optional ListenBrainz user token (a full account credential). Read from .env only; never
    # logged, stored, cached or shown. repr=False keeps it out of tracebacks and test output.
    listenbrainz_token: str = field(default="", repr=False)
    # Developer pages (e.g. /dev/replay) exist only when PLAYLIST_DEV=1 in .env.
    dev: bool = False
    # Spotify's Terms bar keeping Spotify Content: Spotify-derived registry rows expire after this.
    spotify_data_ttl_days: float = 7
    review_file_ttl_hours: float = 48
    # Where the encryption key lives (outside the repo and data/). Never printed or logged.
    key_file: Path = field(default_factory=default_key_file)

    @classmethod
    def load(cls):
        load_dotenv()
        return cls(
            spotify_client_id=os.getenv("SPOTIFY_CLIENT_ID", ""),
            redirect_uri=os.getenv("SPOTIFY_REDIRECT_URI", cls.redirect_uri),
            lastfm_api_key=os.getenv("LASTFM_API_KEY", ""),
            data_dir=Path(os.getenv("PLAYLIST_DATA_DIR", "data")),
            open_data_contact=os.getenv("OPEN_DATA_CONTACT", ""),
            spotify_search_cap=int(os.getenv("SPOTIFY_SEARCH_CAP", "20")),
            listenbrainz_token=os.getenv("LISTENBRAINZ_TOKEN", "").strip(),
            dev=os.getenv("PLAYLIST_DEV", "") == "1",
            spotify_data_ttl_days=float(os.getenv("SPOTIFY_DATA_TTL_DAYS", "7")),
            review_file_ttl_hours=float(os.getenv("REVIEW_FILE_TTL_HOURS", "48")),
            key_file=default_key_file(),
        )
