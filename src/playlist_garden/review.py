"""Encrypted review files: the only place Spotify labels (titles, artists, durations) are ever
written, for the owner to read. `show` decrypts and prints ONLY to an interactive terminal.

  pixi run review list | show <name> | purge [--all]

Files live in data/review/ as <name>.enc, mode 0600, and are deleted after REVIEW_FILE_TTL_HOURS.
"""

import argparse
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .secure import Vault

BANNER = "READ IN A STANDALONE TERMINAL. Do not copy this into an editor or a chat: it holds Spotify catalogue labels. (q closes the pager.)"  # fmt: skip


def page(text):
    """Show text in `less` (alternate screen, so nothing stays in the scrollback). Returns False
    when no pager is available: the caller then refuses rather than print into the scrollback."""
    less = shutil.which("less")
    if not less:
        return False
    body = f"{BANNER}\n{'=' * min(len(BANNER), 100)}\n{text}\n"
    subprocess.run([less, "-S"], input=body, text=True, check=False)  # no -R: escapes stay inert
    return True


class ReviewFiles:
    def __init__(self, directory, vault: Vault, ttl_hours=48):
        self.dir = Path(directory) / "review"
        self.vault, self.ttl = vault, ttl_hours

    def write(self, name, text):
        if not name.replace("-", "").replace("_", "").isalnum():
            raise ValueError("Review file names use letters, digits, - and _ only.")
        self.dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        path = self.dir / f"{name}.enc"
        path.write_text(self.vault.encrypt(text))
        os.chmod(path, 0o600)
        return path

    def files(self):
        return sorted(self.dir.glob("*.enc")) if self.dir.is_dir() else []

    def listing(self):
        """Metadata only: name, size, age in hours."""
        now = time.time()
        return [(f.stem, f.stat().st_size, (now - f.stat().st_mtime) / 3600) for f in self.files()]

    def resolve(self, name):
        """An exact name, or a prefix that matches exactly one file ('audit' for 'audit-round-1')."""
        names = [f.stem for f in self.files()]
        if name in names:
            return name
        starts = [n for n in names if n.startswith(name)]
        if len(starts) == 1:
            return starts[0]
        raise FileNotFoundError(
            f"No review file called '{name}'" + (f" (several start with it: {', '.join(starts)})" if starts else "")
            + f". Available: {', '.join(names) or 'none'}."
        )  # fmt: skip

    def show(self, name):
        return self.vault.decrypt((self.dir / f"{self.resolve(name)}.enc").read_text())

    def purge(self, everything=False):
        """Delete files past the TTL (or all). Returns how many."""
        gone = 0
        for f in self.files():
            if everything or (time.time() - f.stat().st_mtime) / 3600 > self.ttl:
                f.unlink()
                gone += 1
        return gone

    def problems(self):
        """For compliance-check: files that are old or not encrypted."""
        out = []
        for f in self.files():
            if (time.time() - f.stat().st_mtime) / 3600 > self.ttl:
                out.append(f"{f.name}: older than {self.ttl:g} h")
            if not f.read_text().startswith("enc1:"):
                out.append(f"{f.name}: not encrypted")
        if self.dir.is_dir():
            out += [f"{f.name}: not an encrypted review file" for f in self.dir.iterdir() if f.suffix != ".enc"]  # fmt: skip
        return out


def main(argv=None):
    from .config import Settings

    ap = argparse.ArgumentParser(prog="review")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list")
    sh = sub.add_parser("show")
    sh.add_argument("name")
    pg = sub.add_parser("purge")
    pg.add_argument("--all", action="store_true")
    args = ap.parse_args(argv)
    s = Settings.load()
    files = ReviewFiles(s.data_dir, Vault(s.key_file), s.review_file_ttl_hours)
    if args.cmd == "list":
        for name, size, age in files.listing():
            print(f"{name}  {size} bytes  {age:.1f} h old")
        print(f"{len(files.files())} review file(s); TTL {s.review_file_ttl_hours:g} h")
    elif args.cmd == "show":
        if not sys.stdout.isatty():
            print("Refused: review files are shown only on an interactive terminal (stdout is not one). Run this yourself in a terminal.", file=sys.stderr)  # fmt: skip
            return 2
        try:
            text = files.show(args.name)
        except FileNotFoundError as exc:
            print(exc, file=sys.stderr)
            return 1
        print(BANNER)
        if not page(text):
            print("Refused: no pager (less) found, and review text is never printed into the scrollback.", file=sys.stderr)  # fmt: skip
            return 2
    else:
        print(f"deleted {files.purge(args.all)} file(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
