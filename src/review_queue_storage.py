"""Durable checkpoints for batched Excel output; Excel remains the public format."""
from __future__ import annotations

from contextlib import nullcontext
from functools import wraps
import hashlib
import json
import os
from pathlib import Path
import tempfile
from threading import Lock

import pandas as pd
from excel_exports import write_excel_atomic

_LOCKS: dict[str, Lock] = {}
_GUARD = Lock()


def fingerprint(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


class QueueCheckpoint:
    def __init__(self, path: Path):
        self.path = path.resolve()
        self.pending = self.path.with_suffix(self.path.suffix + ".pending.json")
        self.stream = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _GUARD:
            self.lock = _LOCKS.setdefault(str(self.path), Lock())
        if not self.lock.acquire(blocking=False):
            raise BlockingIOError("Review queue is being written")
        try:
            self.stream = self.path.with_suffix(self.path.suffix + ".batch.lock").open("a+b")
            self.stream.seek(0, 2)
            if self.stream.tell() == 0:
                self.stream.write(b"0")
                self.stream.flush()
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            if self.stream is not None:
                self.stream.close()
            self.lock.release()
            raise
        return self

    def __exit__(self, *args):
        try:
            if os.name == "nt":
                import msvcrt
                self.stream.seek(0)
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream, fcntl.LOCK_UN)
        finally:
            self.stream.close()
            self.lock.release()

    def recover(self) -> bool:
        if not self.pending.exists():
            return False
        text = self.pending.read_text(encoding="utf-8")
        first = json.loads(text.splitlines()[0])
        saved = first
        if saved.get("path") != str(self.path):
            raise ValueError("Invalid review queue checkpoint; original retained")
        if saved.get("version") == 1:
            frame = pd.DataFrame(saved["data"], columns=saved["columns"])
        elif saved.get("version") == 2:
            columns, rows = [], {}
            for line in text.splitlines(keepends=True)[1:]:
                # A write interrupted before its trailing newline did not
                # finish checkpointing. Earlier fsynced records remain valid.
                if not line.endswith("\n"):
                    break
                change = json.loads(line)
                columns = change.get("columns", columns)
                for index, values in change["rows"]:
                    rows[int(index)] = values
                count = int(change["row_count"])
            if not rows or set(rows) != set(range(count)):
                raise ValueError("Incomplete review queue checkpoint; original retained")
            frame = pd.DataFrame([rows[i] for i in range(count)], columns=columns)
        else:
            raise ValueError("Invalid review queue checkpoint; original retained")
        if fingerprint(self.path) != saved["base_sha256"]:
            # A crash can occur after Excel publication but before checkpoint
            # deletion. Only accept the exact already-published content.
            current = pd.read_excel(self.path, dtype=str).fillna("") if self.path.exists() else pd.DataFrame()
            if list(current.columns) != list(frame.columns) or not current.equals(frame.fillna("").astype(str)):
                raise RuntimeError("Review workbook changed; checkpoint retained without overwriting it")
        else:
            write_excel_atomic(frame, self.path)
        self.pending.unlink()
        return True

    def begin(self):
        self.base_sha256 = fingerprint(self.path)

    def save(self, frame: pd.DataFrame):
        columns = list(frame.columns)
        values = frame.fillna("").values.tolist()
        previous = getattr(self, "_checkpoint_rows", [])
        changed = [[i, row] for i, row in enumerate(values) if i >= len(previous) or row != previous[i]]
        change = {"rows": changed, "row_count": len(values)}
        if columns != getattr(self, "_checkpoint_columns", None):
            change["columns"] = columns
        entry = json.dumps(change, ensure_ascii=False, default=str) + "\n"
        if not self.pending.exists():
            header = {"version": 2, "path": str(self.path), "base_sha256": self.base_sha256}
            fd, name = tempfile.mkstemp(prefix=".review_checkpoint_", suffix=".json", dir=self.path.parent)
            temporary = Path(name)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(json.dumps(header, ensure_ascii=False) + "\n" + entry)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, self.pending)
            finally:
                temporary.unlink(missing_ok=True)
        else:
            with self.pending.open("a", encoding="utf-8") as stream:
                stream.write(entry)
                stream.flush()
                os.fsync(stream.fileno())
        self._checkpoint_rows, self._checkpoint_columns = values, columns

    def publish(self, frame, writer):
        if fingerprint(self.path) != self.base_sha256:
            raise RuntimeError("Review workbook changed during batch; durable checkpoint retained")
        published = writer(frame, self.path)
        # A locked Excel file may have been written to a fallback name. Keep
        # the checkpoint so the canonical workbook can recover next time.
        if Path(published).resolve() == self.path:
            self.pending.unlink(missing_ok=True)
        return published


def recover_review_queue(path: Path) -> bool:
    if not path.with_suffix(path.suffix + ".pending.json").exists():
        return False
    try:
        with QueueCheckpoint(path) as checkpoint:
            return checkpoint.recover()
    except BlockingIOError:
        return False  # Active batch; readers keep the previous complete Excel.


def batch_review_writes(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        batch = getattr(self, "manual_review_batch", None)
        with batch() if callable(batch) else nullcontext():
            return method(self, *args, **kwargs)
    return wrapped
