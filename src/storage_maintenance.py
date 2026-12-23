"""Read-only inventory and a separate, narrowly scoped idle cleanup."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import re
import stat


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def cleanup_closed_files(root: Path, *, snapshot_days: int = 30, log_days: int = 90,
                         now: datetime | None = None, preview: bool = True) -> dict:
    """Never delete from the broad retention preview or accept user-supplied paths."""
    if not (1 <= snapshot_days <= 3650 and 1 <= log_days <= 3650):
        raise ValueError("Invalid retention period")
    now = now or datetime.now().astimezone()
    folder = root.resolve() / "data" / "logs"
    report = dict(at=now.isoformat(timespec="seconds"), count=0, bytes=0, skipped=0, preview=preview)
    if not folder.is_dir() or _linked(folder.parent) or _linked(folder):
        return report
    failed = {m[1] for p in folder.iterdir() if (m := re.match(r"write_fail_(\d+)_", p.name))}
    for path in folder.iterdir():
        shot = re.fullmatch(r"write_mode_(?:multi_page|single_page|generate_library)_(\d+)\.(?:png|html)", path.name)
        archive = re.fullmatch(r"bot\.\d{8}_\d{6}_\d{6}\.\d+\.[0-9a-f]{8}\.log", path.name)
        if not archive and not (shot and shot[1] not in failed):
            continue
        try:
            before = path.lstat()
            days = log_days if archive else snapshot_days
            if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or _linked(path)
                    or now.timestamp() - before.st_mtime < days * 86400):
                continue
            if archive:
                # Preserve audit, execution and exception records even after rotation.
                with path.open(encoding="utf-8") as stream:
                    if any(" INFO " not in line or re.search(
                            r'event|approval|erp|workbuddy|review|fail|审批|复核|失败|写入', line, re.I)
                            for line in stream):
                        continue
            if not preview:
                current = path.lstat()
                if (_linked(folder.parent) or _linked(folder) or path.resolve().parent != folder
                        or before.st_ino != current.st_ino or before.st_size != current.st_size
                        or before.st_mtime_ns != current.st_mtime_ns or current.st_nlink != 1):
                    report["skipped"] += 1
                    continue
                path.unlink()
            report["count"] += 1
            report["bytes"] += before.st_size
        except (OSError, UnicodeError):
            report["skipped"] += 1
    return report


def retention_preview(root: Path, *, keep_days: int = 90, keep_backups: int = 10,
                      now: datetime | None = None) -> dict:
    if keep_days < 1 or keep_backups < 1:
        raise ValueError("Retention must keep at least one day and one backup")
    root = root.resolve()
    log_dir = root / "data/logs"
    now = now or datetime.now(timezone.utc)
    files = {}
    if log_dir.exists():
        for path in log_dir.iterdir():
            try:
                if path.is_file() and not path.is_symlink():
                    files[path] = path.stat()
            except FileNotFoundError:
                continue  # A live logger may rotate between enumeration/stat.
    backups = sorted((p for p in files if p.suffix.lower() in {".sqlite", ".db"} and "backup" in p.name.lower()),
                     key=lambda p: (files[p].st_mtime_ns, p.name), reverse=True)
    protected_backups = set(backups[:keep_backups])
    candidates, protected = [], []
    for path in sorted(files):
        stat = files[path]
        age_days = max(0, (now.timestamp() - stat.st_mtime) / 86400)
        name = path.name.lower()
        reason = ""
        if age_days < keep_days:
            reason = "within_retention_window"
        elif path in protected_backups:
            reason = "recent_backup_reserved"
        elif any(word in name for word in ("fail", "review", "blocked", "unknown", "pending", "candidate", "state")):
            reason = "review_failure_or_runtime_state"
        elif path.suffix.lower() in {".sqlite", ".db"} and path not in backups:
            reason = "database_not_a_recognized_backup"
        elif not (path in backups or path.suffix.lower() in {".png", ".html"} or name.startswith("bot.") and name.endswith(".log")):
            reason = "active_or_unclassified_file"
        item = {"path": str(path.relative_to(root)), "bytes": stat.st_size, "age_days": round(age_days, 1)}
        if reason:
            protected.append({**item, "reason": reason})
        else:
            candidates.append({**item, "reason": "old_closed_artifact_candidate"})
    return {"mode": "preview_only", "keep_days": keep_days, "keep_backups": keep_backups,
            "candidates": candidates, "candidate_bytes": sum(p["bytes"] for p in candidates),
            "protected": protected, "excluded_directories": ["data/logs/runs", "data/workbuddy", "data/backups"],
            "note": "Candidates require review before any separate cleanup; run/batch directories are never traversed."}
