"""`pixi run purge-spotify-data`: delete Spotify-derived data. Nothing is opened or read.

(no flag)                 purge expired Spotify-derived registry rows
--inventory               list what exists: counts and file metadata only
--confirm [--legacy-generations delete|keep]
                          delete the benchmark and /tmp outputs of earlier Spotify scripts,
                          data/audit/, and (if asked) legacy-pipeline generations
"""

import argparse
import glob
import os
import sys
import time
from pathlib import Path

BENCH_PATTERNS = ["inputs.json", "*.jsonl", "*cache.sqlite3"]  # written by Spotify-calling scripts
TMP_PATTERNS = ["*spotify*", "*bakeoff*", "*smoke*", "*benchmark*", "*popularity*", "*bake_off*"]


def meta(path):
    st = Path(path).stat()
    return {"name": Path(path).name, "bytes": st.st_size, "age_h": round((time.time() - st.st_mtime) / 3600, 1)}  # fmt: skip


def benchmark_files(data_dir):
    base = Path(data_dir) / "benchmark"
    seen = {}
    for pattern in BENCH_PATTERNS:
        for f in glob.glob(str(base / pattern)):
            seen[f] = None  # top level only: eval/ holds open-data outputs, not Spotify's
    return sorted(seen)


TMP_ROOTS = ("/tmp", "/private/tmp")


def tmp_files(roots=TMP_ROOTS):
    out = {}
    for root in roots:
        for pattern in TMP_PATTERNS:
            for f in glob.glob(os.path.join(root, pattern)):
                if os.path.isfile(f):
                    out[os.path.realpath(f)] = None
    return sorted(out)


def audit_files(data_dir):
    base = Path(data_dir) / "audit"
    return sorted(str(f) for f in base.rglob("*") if f.is_file()) if base.is_dir() else []


def legacy_count(store):
    """Generations that are not open-data ones, counted in SQL (their content is never read)."""
    with store.connect() as db:
        return db.execute(
            "SELECT COUNT(*) FROM generations WHERE COALESCE(json_extract(document,'$.algorithm_version'),'') != 'open-data-v1'"  # fmt: skip
        ).fetchone()[0]


def inventory(settings, store, registry, tmp_roots=TMP_ROOTS):
    return {
        "benchmark_files": [meta(f) for f in benchmark_files(settings.data_dir)],
        "tmp_files": [meta(f) for f in tmp_files(tmp_roots)],
        "audit_files": [meta(f) for f in audit_files(settings.data_dir)],
        "legacy_generations": legacy_count(store),
        "registry_rows": registry.counts(),  # (kind, status, count): never an id
    }


def purge(settings, store, registry, select=(), legacy="keep", tmp_roots=TMP_ROOTS):
    """Delete ONLY what was approved: files named in `select` (benchmark, /tmp and audit files,
    by file name), legacy generations if legacy == 'delete', and expired registry rows. Then
    VACUUM the app store with secure_delete so nothing deleted lingers in free pages."""
    wanted = set(select)
    done = {"expired_registry_rows": registry.purge_expired()}
    removed = []
    for f in [
        *benchmark_files(settings.data_dir),
        *tmp_files(tmp_roots),
        *audit_files(settings.data_dir),
    ]:
        if Path(f).name in wanted:
            Path(f).unlink(missing_ok=True)
            removed.append(Path(f).name)
    done["files_deleted"] = len(removed)
    unknown = sorted(wanted - set(removed))
    if unknown:
        done["not_found"] = unknown
    if legacy == "delete":
        with store.connect() as db:
            done["legacy_generations_deleted"] = db.execute(
                "DELETE FROM generations WHERE COALESCE(json_extract(document,'$.algorithm_version'),'') != 'open-data-v1'"  # fmt: skip
            ).rowcount
    store.vacuum()
    done["vacuumed"] = True
    return done


def main(argv=None):
    from .config import Settings
    from .registry import Registry
    from .store import Store

    ap = argparse.ArgumentParser(prog="purge-spotify-data")
    ap.add_argument("--inventory", action="store_true")
    ap.add_argument("--confirm", action="store_true")
    ap.add_argument("--legacy-generations", choices=["delete", "keep"], default="keep")
    ap.add_argument(
        "--select", default="", help="comma-separated file names to delete (from --inventory)"
    )
    args = ap.parse_args(argv)
    s = Settings.load()
    store = Store(s.data_dir)
    reg = Registry(store, s.spotify_data_ttl_days)
    if args.inventory:
        inv = inventory(s, store, reg)
        for key in ("benchmark_files", "tmp_files", "audit_files"):
            print(f"{key}: {len(inv[key])}")
            for m in inv[key]:
                print(f"  {m['name']}  {m['bytes']} bytes  {m['age_h']} h old")
        print("legacy_generations:", inv["legacy_generations"])
        print("registry rows (kind, status, count):", inv["registry_rows"])
    elif args.confirm:
        chosen = [n for n in args.select.split(",") if n]
        if not chosen and args.legacy_generations != "delete":
            print("Nothing selected. Name files with --select a.json,b.jsonl and/or --legacy-generations delete.")  # fmt: skip
            return 2
        print(purge(s, store, reg, chosen, args.legacy_generations))
    else:
        print({"expired_registry_rows_deleted": reg.purge_expired()})
    return 0


if __name__ == "__main__":
    sys.exit(main())
