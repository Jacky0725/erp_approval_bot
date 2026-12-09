"""Read-only storage retention inventory. Never deletes files or business data."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path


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
