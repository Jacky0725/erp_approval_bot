from __future__ import annotations

import json
import logging
import hashlib
import os
from uuid import uuid4
from threading import Lock
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any


_HANDLER_LOCK = Lock()


class CloseAfterEmitFileHandler(logging.FileHandler):
    """Release the Windows file handle after each record while retaining logger locking."""

    def __init__(self, *args, max_bytes: int = 10 * 1024 * 1024, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_bytes = max(0, max_bytes)

    def _archive_if_full(self) -> None:
        path = Path(self.baseFilename)
        try:
            if self.max_bytes and path.exists() and path.stat().st_size >= self.max_bytes:
                stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
                archive = path.with_name(f"{path.stem}.{stamp}.{os.getpid()}.{uuid4().hex[:8]}{path.suffix}")
                os.replace(path, archive)
        except (FileNotFoundError, PermissionError):
            # Another writer may have rotated or still hold the file. Keep
            # appending the audit record; retry rotation on the next emit.
            return

    def emit(self, record: logging.LogRecord) -> None:
        try:
            if self.stream is None:
                self._archive_if_full()
                self.stream = self._open()
            logging.StreamHandler.emit(self, record)
        finally:
            if self.stream is not None:
                try:
                    self.stream.flush()
                finally:
                    self.stream.close()
                    self.stream = None


@dataclass
class AuditLogger:
    logger: logging.Logger
    log_dir: Path

    @classmethod
    def from_settings(cls, settings: dict[str, Any], root_dir: Path) -> "AuditLogger":
        paths = settings.get("paths", {})
        log_dir = root_dir / paths.get("audit_log_dir", "data/logs")
        log_dir.mkdir(parents=True, exist_ok=True)

        log_file = (log_dir / "bot.log").resolve()
        logger_id = hashlib.sha256(str(log_file).encode("utf-8")).hexdigest()
        logger = logging.getLogger(f"reagent_approval_bot.audit.{logger_id}")
        logger.setLevel(logging.INFO)

        with _HANDLER_LOCK:
            if not logger.handlers:
                maintenance = settings.get("maintenance", {}) or {}
                max_bytes = int(maintenance.get("audit_log_max_bytes", 10 * 1024 * 1024))
                handler = CloseAfterEmitFileHandler(log_file, encoding="utf-8", delay=True, max_bytes=max_bytes)
                formatter = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
                handler.setFormatter(formatter)
                logger.addHandler(handler)
        logger.propagate = False

        return cls(logger=logger, log_dir=log_dir)

    def info(self, message: str) -> None:
        self.logger.info(message)

    def warning(self, message: str) -> None:
        self.logger.warning(message)

    def record_decision(self, item_text: str, decision: dict[str, Any], dry_run: bool) -> None:
        record = {
            "event": "approval_decision",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "dry_run": dry_run,
            "item_text": item_text,
            "decision": decision,
        }

        self.logger.info(json.dumps(record, ensure_ascii=False))

    def record_execution(self, name: str, success: bool, detail: str, dry_run: bool) -> None:
        record = {
            "event": "execution_result",
            "timestamp": datetime.now().isoformat(timespec="seconds"),
            "dry_run": dry_run,
            "name": name,
            "success": bool(success),
            "detail": detail,
        }
        self.logger.info(json.dumps(record, ensure_ascii=False))
