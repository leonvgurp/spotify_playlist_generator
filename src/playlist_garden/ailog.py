"""Append-only entries in docs/ai-tool-disclosure.md.

  pixi run ai-log --task "..." [--stage N] --notes "..." [--incident "..."]

An entry holds: UTC time, short commit hash, tool, task, the live stage (id and units read from
the quota ledger: aggregates only), and "Spotify Content seen in tool output: none" (or an incident).
Text that looks like a token, a Spotify URL, a spotify: URI or a Spotify id is refused.
"""

import argparse
import re
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

DOC = Path(__file__).resolve().parents[2] / "docs" / "ai-tool-disclosure.md"
TOOL = "Claude Code (model named in the commit trailers)"
SECRETISH = re.compile(r"[A-Za-z0-9_\-]{32,}")
SPOTIFY_URL = re.compile(r"(open|api|accounts)\.spotify\.com|spotify:[a-z]+:", re.I)
BASE62_ID = re.compile(
    r"\b(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[a-z])(?=[A-Za-z0-9]*[A-Z])[A-Za-z0-9]{22}\b"
)


class Refused(ValueError):
    pass


def check_text(*texts):
    for text in texts:
        if text and (SECRETISH.search(text) or SPOTIFY_URL.search(text) or BASE62_ID.search(text)):
            raise Refused("Refused: the text looks like a token, a Spotify URL or URI, or a Spotify id. Describe it in words instead.")  # fmt: skip


def short_commit():
    root = Path(__file__).resolve().parents[2]
    try:
        out = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, capture_output=True, text=True, timeout=5)  # fmt: skip
        return out.stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def stage_units(quota, stage, day):
    """Units per group the ledger recorded for a stage on a UTC day: aggregates only."""
    units = {}
    for r in quota.rows():
        if r["source"] == f"stage-{stage}" and r["counted"] and datetime.fromtimestamp(r["ts"], UTC).strftime("%Y-%m-%d") == day:  # fmt: skip
            units[r["grp"]] = units.get(r["grp"], 0) + r["units"]
    return units


def format_entry(
    task, notes="", stage=None, units=None, incident=None, tool=TOOL, commit=None, when=None
):
    when = when or datetime.now(UTC)
    lines = [
        f"### {when:%Y-%m-%d %H:%M} UTC · {commit or short_commit()} · {'INCIDENT · ' if incident else ''}{task}",
        f"- Tool: {tool}",
    ]
    if stage:
        lines.append(f"- Live Spotify stage run: {stage}; units from the quota ledger: {units if units else 'none recorded'}")  # fmt: skip
    if notes:
        lines.append(f"- Notes: {notes}")
    lines.append(f"- Spotify Content seen in tool output: {incident if incident else 'none'}")
    return "\n".join(lines) + "\n"


def append_entry(task, notes="", stage=None, units=None, incident=None, path=None, **kw):
    check_text(task, notes, incident)
    path = path or DOC  # looked up at call time so tests and tools can point it elsewhere
    text = Path(path).read_text()
    if "## Entries" not in text:
        raise Refused("The disclosure log has no Entries section.")
    entry = format_entry(task, notes, stage, units, incident, **kw)
    with open(path, "a") as f:
        f.write("\n" + entry)
    return entry


def main(argv=None):
    ap = argparse.ArgumentParser(prog="ai-log")
    ap.add_argument("--task", required=True)
    ap.add_argument("--notes", default="")
    ap.add_argument("--stage", default=None)
    ap.add_argument(
        "--incident", default=None, help="describe a Spotify Content exposure, in words"
    )
    args = ap.parse_args(argv)
    units = None
    if args.stage:
        from .config import Settings
        from .quota import Quota

        units = stage_units(Quota.open(Settings.load().data_dir), args.stage, datetime.now(UTC).strftime("%Y-%m-%d"))  # fmt: skip
    try:
        entry = append_entry(args.task, args.notes, args.stage, units, args.incident)
    except Refused as exc:
        print(exc)
        return 2
    print(entry)
    return 0


if __name__ == "__main__":
    sys.exit(main())
