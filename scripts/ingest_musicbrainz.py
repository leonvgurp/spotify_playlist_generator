"""Download the MusicBrainz full export and extract only the tables we need.

Usage: python -I scripts/ingest_musicbrainz.py --out data/raw/mb [--version 20261216-002810]

The archive is streamed (never stored whole), hashed, and verified against the published
SHA256SUMS. Only whitelisted member names are written, by this script, into a new empty
directory; nothing from the archive chooses a path.
"""

import argparse
import hashlib
import sys
import tarfile
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from playlist_garden.ingest.mbdump import NEEDED_TABLES  # noqa: E402

BASE = "https://data.metabrainz.org/pub/musicbrainz/data/fullexport"
UA = {"User-Agent": "playlist-garden-ingest/0.1 (personal, local)"}
ARCHIVE = "mbdump.tar.bz2"
# Which tar archive carries which table is NOT assumed: we scan the core archive and report
# any wanted table that was not found, so the caller knows to add another archive.
WANTED = {f"mbdump/{t}" for t in NEEDED_TABLES} | {"SCHEMA_SEQUENCE", "TIMESTAMP"}


class Hashing:
    def __init__(self, response):
        self.chunks, self.sha = response.iter_raw(1 << 20), hashlib.sha256()
        self.buffer = b""

    def read(self, n=-1):
        while len(self.buffer) < max(n, 1):
            try:
                chunk = next(self.chunks)
            except StopIteration:
                break
            self.sha.update(chunk)
            self.buffer += chunk
        data, self.buffer = self.buffer[:n], self.buffer[n:]
        return data

    def drain(self):
        while self.read(1 << 20):
            pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--version", default="")
    args = ap.parse_args()
    out: Path = args.out
    if out.exists() and any(out.iterdir()):
        raise SystemExit(f"{out} is not empty; use a new directory per dump version.")
    (out / "mbdump").mkdir(parents=True, exist_ok=True)
    with httpx.Client(headers=UA, timeout=60, follow_redirects=False) as client:
        version = args.version or client.get(f"{BASE}/LATEST").text.strip()
        sums = client.get(f"{BASE}/{version}/SHA256SUMS").text
        expected = next(
            (line.split()[0] for line in sums.splitlines() if line.endswith(ARCHIVE)), None
        )
        if not expected:
            raise SystemExit("SHA256SUMS does not list " + ARCHIVE)
        found = set()
        with client.stream("GET", f"{BASE}/{version}/{ARCHIVE}") as response:
            response.raise_for_status()
            source = Hashing(response)
            with tarfile.open(fileobj=source, mode="r|bz2") as tar:
                for member in tar:
                    name = member.name.split("/", 1)[-1] if member.name.count("/") else member.name
                    key = name if name in WANTED else f"mbdump/{name.rsplit('/', 1)[-1]}"
                    if not member.isfile() or key not in WANTED:
                        continue
                    target = out / key
                    with tar.extractfile(member) as src, open(target, "wb") as dst:
                        while chunk := src.read(1 << 20):
                            dst.write(chunk)
                    found.add(key)
                    print("extracted", key, flush=True)
            source.drain()
        if source.sha.hexdigest() != expected:
            raise SystemExit("Checksum mismatch: discard " + str(out))
    missing = sorted(WANTED - found)
    (out / "VERSION").write_text(version + "\n")
    print(f"OK version={version} sha256 verified; missing from {ARCHIVE}: {missing or 'none'}")


if __name__ == "__main__":
    main()
