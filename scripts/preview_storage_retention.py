"""Preview retention candidates without removing anything."""
import argparse
import hashlib
from datetime import datetime
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from storage_maintenance import retention_preview, cleanup_closed_files


def inventory(root: Path):
    """On-demand hashing only. Never used by scheduled cleanup."""
    groups = {}
    for folder in ("data", "data/logs", "data/backups", "dist/releases", "dist/archive/legacy",
                   "dist/test-install/old-assets"):
        directory = root / folder
        if not directory.is_dir() or directory.resolve() != directory:
            continue
        for path in sorted(directory.iterdir()):
            if not path.is_file() or path.is_symlink():
                continue
            if folder.startswith("dist"):
                if path.suffix.lower() not in {".exe", ".zip"}:
                    continue
                kind = "package"
            elif "reagent_memory" in path.name and path.name != "reagent_memory.sqlite":
                kind = "backup"
            else:
                continue
            with path.open("rb") as f:
                if kind == "backup" and f.read(16) != b"SQLite format 3\0":
                    continue
                f.seek(0)
                sha = hashlib.file_digest(f, "sha256").hexdigest()
            info = path.stat()
            groups.setdefault(sha, []).append(dict(kind=kind, path=str(path.relative_to(root)),
                bytes=info.st_size, modified=datetime.fromtimestamp(info.st_mtime).isoformat(timespec="seconds")))
    return groups

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--keep-days", type=int, default=90)
    parser.add_argument("--keep-backups", type=int, default=10)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    result = retention_preview(args.root, keep_days=args.keep_days, keep_backups=args.keep_backups)
    result["automatic_preview"] = cleanup_closed_files(args.root)
    result["inventory_only_by_sha256"] = inventory(args.root.resolve())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"mode": result["mode"], "candidates": len(result["candidates"]), "candidate_bytes": result["candidate_bytes"]}))
