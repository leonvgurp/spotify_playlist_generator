"""`pixi run compliance-check`: PASS/FAIL for the rules Spotify's Terms set and we promised.

Critical FAILs stop every live Spotify stage. The key file is only inspected through its path and
mode: it is never read here.
"""

import re
import stat
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

from .review import ReviewFiles
from .secure import REPO, inside

SPOTIFY_HTTP = re.compile(r"http://[^\s\"']*spotify\.com", re.I)
VERIFY_OFF = re.compile(r"verify\s*=\s*False|ssl\._create_unverified|CERT_NONE")


def git_files(*paths):
    try:
        out = subprocess.run(["git", "ls-files", *paths], cwd=REPO, capture_output=True, text=True, timeout=10)  # fmt: skip
        return [line for line in out.stdout.splitlines() if line]
    except (OSError, subprocess.SubprocessError):
        return []


def check(settings, store, registry, quota=None, log_path=None):
    """-> list of (name, ok, detail, critical)."""
    out = []

    def add(name, ok, detail="", critical=True):
        out.append((name, bool(ok), detail, critical))

    expired = 0
    with store.connect() as db:
        expired = db.execute(
            "SELECT COUNT(*) FROM spotify_map WHERE source_kind='spotify' AND expires_at IS NOT NULL AND expires_at <= ?",  # fmt: skip
            (datetime.now(UTC).isoformat(),),
        ).fetchone()[0]
    add("Spotify-derived registry rows past their expiry", expired == 0, f"{expired} expired (run purge-spotify-data)")  # fmt: skip

    files = ReviewFiles(settings.data_dir, None, settings.review_file_ttl_hours)  # metadata only
    problems = files.problems()
    add("Review files fresh and encrypted", not problems, "; ".join(problems[:3]))

    with store.connect() as db:
        row = db.execute("SELECT value FROM kv WHERE key='token'").fetchone()
        oauth = db.execute("SELECT value FROM kv WHERE key='oauth'").fetchone()
    plain = [k for k, r in (("token", row), ("oauth", oauth)) if r and not r[0].startswith("enc1:")]
    add("Token stored encrypted", not plain, f"plaintext: {plain}" if plain else ("no token stored" if not row else ""))  # fmt: skip

    key = Path(settings.key_file)
    add("Key file outside the repository and data/", not inside(key, REPO) and not inside(key, Path(settings.data_dir)), "path is inside the repo or data/")  # fmt: skip
    with store.connect() as db:
        holds_encrypted = db.execute("SELECT (SELECT COUNT(*) FROM export_records) + (SELECT COUNT(*) FROM kv WHERE key IN ('token','oauth')) + (SELECT COUNT(*) FROM spotify_map WHERE source_kind='spotify')").fetchone()[0]  # fmt: skip
    if not key.exists() and not holds_encrypted:
        add("Key file present with mode 0600", True, "not created yet: nothing is encrypted so far")
    else:
        add("Key file present with mode 0600", key.exists() and stat.S_IMODE(key.stat().st_mode) == 0o600, "missing or wrong mode (never read here)")  # fmt: skip

    tracked = git_files(".env", "data", str(key)) if not inside(key, REPO) else git_files(".env", "data", str(key.relative_to(REPO.resolve())) if inside(key, REPO) else "")  # fmt: skip
    add(".env, data/ and the key file untracked by git", not tracked, f"{len(tracked)} tracked path(s)")  # fmt: skip
    add("No review or audit-label content tracked by git", not git_files("data/review", "data/audit", "data/exports"), "")  # fmt: skip
    ignored_inside = inside(key, REPO) and key.exists()
    add("Key file not sitting ignored inside the repo", not ignored_inside, "")

    bad_urls, bad_tls = [], []
    for folder in ("src", "scripts"):
        for f in (REPO / folder).rglob("*.py"):
            if f.name in ("compliance.py",):
                continue
            text = f.read_text()
            if SPOTIFY_HTTP.search(text):
                bad_urls.append(f.name)
            if VERIFY_OFF.search(text):
                bad_tls.append(f.name)
    add("All Spotify URLs are https", not bad_urls, ", ".join(bad_urls))
    add("TLS verification never disabled", not bad_tls, ", ".join(bad_tls))

    if quota is not None and log_path is not None and Path(log_path).exists():
        text = Path(log_path).read_text()
        runs = {(r["source"], datetime.fromtimestamp(r["ts"], UTC).strftime("%Y-%m-%d")) for r in quota.rows() if str(r["source"]).startswith("stage-")}  # fmt: skip
        missing = [f"{s} {d}" for s, d in sorted(runs) if not re.search(rf"{d}.*\n(?:.*\n)*?- Live Spotify stage run: {s.split('-', 1)[1]};", text)]  # fmt: skip
        add("Every live stage in the ledger has a log entry", not missing, "; ".join(missing), critical=False)  # fmt: skip
    return out


def critical_failures(results):
    return [r for r in results if not r[1] and r[3]]


def report(settings, results):
    lines = ["Effective settings:"]
    lines.append(f"  SPOTIFY_DATA_TTL_DAYS = {settings.spotify_data_ttl_days:g}")
    lines.append(f"  REVIEW_FILE_TTL_HOURS = {settings.review_file_ttl_hours:g}")
    lines.append(
        f"  PLAYLIST_KEY_FILE     = {settings.key_file}  (path only; the file is never read here)"
    )
    lines.append("")
    for name, ok, detail, critical in results:
        lines.append(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  [{detail}]" if detail and not ok else "") + ("" if critical or ok else "  (not critical)"))  # fmt: skip
    return "\n".join(lines)


def main():
    from .config import Settings
    from .quota import Quota
    from .registry import Registry
    from .store import Store

    s = Settings.load()
    store = Store(s.data_dir)
    from .ailog import DOC

    results = check(s, store, Registry(store, s.spotify_data_ttl_days), Quota.open(s.data_dir), DOC)
    print(report(s, results))
    return 1 if critical_failures(results) else 0


if __name__ == "__main__":
    sys.exit(main())
