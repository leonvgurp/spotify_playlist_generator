"""Scan for the LISTENBRAINZ_TOKEN value. Prints ONLY 'found'/'not found', counts and paths.

The value is read from .env and never printed. It is not passed on any command line (it goes to
git through a 0600 temporary file), so it does not appear in the process list either.
"""

import os
import subprocess
import tempfile
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
SKIP_DIRS = {".git", ".pixi", "__pycache__", ".ruff_cache", "node_modules"}
MAX_BYTES = 300 * 1024 * 1024


def walk(base):
    for dirpath, dirs, files in os.walk(base, onerror=lambda e: None):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in files:
            yield Path(dirpath) / name


def spotify_token():
    """The Spotify access token from the app's own (encrypted) store: its one legitimate home."""
    from playlist_garden.config import Settings
    from playlist_garden.secure import Vault
    from playlist_garden.store import Store

    settings = Settings.load()
    path = Path(settings.data_dir) / "playlist.sqlite3"
    if not path.exists():
        return ""
    return (Store(Path(settings.data_dir), Vault(settings.key_file)).get("token") or {}).get("access_token") or ""  # fmt: skip


def main(name="LISTENBRAINZ_TOKEN"):
    print(f"\n=== {name} ===")
    token = (
        spotify_token()
        if name == "SPOTIFY_ACCESS_TOKEN"
        else (dotenv_values(ROOT / ".env").get(name) or "").strip()
    )
    if not token:
        print("not set in .env: nothing to scan for.")
        return
    needle = token.encode()
    targets = {
        "repo working tree": [ROOT],
        "data/": [ROOT / "data"],
        "/tmp": [Path("/private/tmp"), Path("/tmp")],
        "session logs and task output": [
            Path.home()
            / ".claude"
            / "projects"
            / "-Users-leva-Documents-personal-repos-spotify-playlist-generator"
        ],
    }
    total_hits = 0
    for label, bases in targets.items():
        seen = set()  # de-duplicate within a location only
        scanned, hits = 0, []
        for base in bases:
            if not base.exists():
                continue
            for path in walk(base):
                try:
                    real = path.resolve()
                    if real in seen or not real.is_file() or real.stat().st_size > MAX_BYTES:
                        continue
                    seen.add(real)
                    scanned += 1
                    if real.name.startswith("playlist.sqlite3"):
                        continue  # the store is where the Spotify token legitimately lives
                    if needle in real.read_bytes() and real != (ROOT / ".env").resolve():
                        hits.append(str(path))  # .env is the one place the token belongs
                except OSError:
                    continue
        total_hits += len(hits)
        print(f"{label:30s} {scanned:6d} files scanned: {'FOUND' if hits else 'not found'}")
        for h in hits:
            print("   ", h)
    # git history: file contents of every commit, and commit messages
    with tempfile.NamedTemporaryFile("wb", delete=False) as handle:
        os.chmod(handle.name, 0o600)
        handle.write(needle + b"\n")
    try:
        revs = subprocess.run(
            ["git", "rev-list", "--all"], cwd=ROOT, capture_output=True, text=True
        ).stdout.split()
        grep = subprocess.run(
            ["git", "grep", "-l", "-F", "-f", handle.name, *revs, "--"],
            cwd=ROOT,
            capture_output=True,
        )
        msgs = subprocess.run(
            ["git", "log", "--all", "--format=%B"], cwd=ROOT, capture_output=True
        ).stdout
        in_history = bool(grep.stdout.strip()) or needle in msgs
    finally:
        os.unlink(handle.name)
    print(
        f"{'git history (all commits)':30s} {len(revs):6d} commits scanned: {'FOUND' if in_history else 'not found'}"
    )
    print("\nRESULT:", "FOUND" if total_hits or in_history else "not found anywhere scanned")


if __name__ == "__main__":
    for secret in ("LISTENBRAINZ_TOKEN", "LASTFM_API_KEY", "SPOTIFY_ACCESS_TOKEN"):
        main(secret)
