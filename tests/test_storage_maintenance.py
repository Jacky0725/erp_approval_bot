from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
import os
import subprocess
import sys
from pathlib import Path
import sqlite3
from unittest.mock import patch

import pandas as pd
import pytest

from audit_logger import AuditLogger
from excel_exports import ExcelExportsMixin, write_excel_atomic
from reagent_memory import ReagentMemory
from review_queue import ReviewQueueMixin
from review_queue_storage import QueueCheckpoint, recover_review_queue
from storage_maintenance import retention_preview


def test_idle_cleanup_whitelist_and_protection(tmp_path):
    from storage_maintenance import cleanup_closed_files
    folder = tmp_path / "data/logs"
    folder.mkdir(parents=True)
    allowed = {"write_mode_multi_page_12.png", "write_mode_single_page_6.html",
               "bot.20260101_112233_123456.123.1234abcd.log"}
    protected = {"write_mode_multi_page_8.png", "write_fail_8_attempt1_error.png",
                 "bot.log", "db_backup.sqlite", "manual.png", "pending.html",
                 "bot.20260101_112233_123456.123.1234abce.log"}
    for name in allowed | protected:
        path = folder / name
        path.write_text("stamp INFO approval_decision" if name in protected else "stamp INFO ready")
        os.utime(path, (1000000000, 1000000000))
    fresh = folder / "write_mode_multi_page_7.png"
    fresh.touch()
    assert cleanup_closed_files(tmp_path)["count"] == 3
    assert all((folder / name).exists() for name in allowed)
    assert cleanup_closed_files(tmp_path, preview=False)["count"] == 3
    assert {f.name for f in folder.iterdir()} == protected | {fresh.name}
    assert not cleanup_closed_files(tmp_path, preview=False)["count"]


def test_cleanup_avoids_hardlinks_and_races(tmp_path, monkeypatch):
    from storage_maintenance import cleanup_closed_files
    folder = tmp_path / "data/logs"
    folder.mkdir(parents=True)
    path = folder / "write_mode_multi_page_2.png"
    path.touch()
    os.utime(path, (1000000000, 1000000000))
    link = tmp_path / "outside"
    os.link(path, link)
    assert not cleanup_closed_files(tmp_path, preview=False)["count"]
    link.unlink()
    original = Path.lstat
    calls = []
    def changed(p):
        if p == path:
            calls.append(p)
            if len(calls) == 2:
                path.write_bytes(b"updated")
        return original(p)
    monkeypatch.setattr(Path, "lstat", changed)
    assert not cleanup_closed_files(tmp_path, preview=False)["count"]
    assert path.exists()


def test_memory_uses_one_connection_and_no_repeated_ddl(tmp_path):
    ReagentMemory(tmp_path).add_record(raw_name="测试样本", final_category="普通类")
    real_connect = sqlite3.connect
    queries = []
    def connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        conn.set_trace_callback(queries.append)
        return conn
    with patch("reagent_memory.sqlite3.connect", side_effect=connect) as factory:
        for _ in range(10):
            assert ReagentMemory(tmp_path).lookup(raw_name="测试样本")
    assert factory.call_count == 10
    assert not any(q.lstrip().upper().startswith("CREATE ") for q in queries)


def test_schema_recovers_after_replacement_and_changed_schema(tmp_path):
    memory = ReagentMemory(tmp_path)
    memory.add_record(raw_name="old", final_category="普通类")
    replacement = tmp_path / "replacement.sqlite"
    sqlite3.connect(replacement).close()
    os.replace(replacement, memory.path)
    assert memory.count_records() == 0
    with closing(memory._connect()) as conn, conn:
        conn.execute("DROP TABLE reagent_identity_memory")
    assert memory.lookup_verified_identity(raw_name="old") is None
    memory.add_record(raw_name="new", final_category="普通类")
    assert memory.lookup(raw_name="new")


def test_failed_schema_initialization_is_not_cached(tmp_path):
    memory = ReagentMemory(tmp_path)
    with patch.object(memory, "_create_schema", side_effect=sqlite3.OperationalError("synthetic DDL failure")):
        with pytest.raises(sqlite3.OperationalError, match="synthetic"):
            memory.count_records()
    assert ReagentMemory(tmp_path).count_records() == 0


def test_concurrent_cold_database_initialization(tmp_path):
    with ThreadPoolExecutor(max_workers=6) as pool:
        counts = list(pool.map(lambda _: ReagentMemory(tmp_path).count_records(), range(12)))
    assert counts == [0] * 12


class QueueBot(ReviewQueueMixin, ExcelExportsMixin):
    def __init__(self, root):
        self.root_dir, self.settings = root, {}
        self._current_detail_info = {"当前清单号": "SYNTHETIC"}


def add(bot, sequence):
    bot.add_manual_review_item({"序号": str(sequence), "试剂名称": "测试样本"}, {}, reason="测试复核原因")


def test_queue_batches_duplicate_updates_and_flushes_on_exception(tmp_path):
    bot = QueueBot(tmp_path)
    with patch.object(bot, "write_excel_with_fallback", wraps=bot.write_excel_with_fallback) as writer:
        with pytest.raises(ValueError, match="interrupted"):
            with bot.manual_review_batch():
                add(bot, 1)
                add(bot, 1)
                add(bot, 2)
                raise ValueError("interrupted")
    assert writer.call_count == 1
    frame = pd.read_excel(tmp_path / "data/review_queue.xlsx", dtype=str).fillna("")
    assert len(frame) == 2 and set(frame["序号"]) == {"1", "2"}


def test_checkpoint_recovers_after_failed_publication(tmp_path):
    bot = QueueBot(tmp_path)
    with patch.object(bot, "write_excel_with_fallback", side_effect=OSError("disk unavailable")):
        with pytest.raises(OSError, match="disk unavailable"):
            with bot.manual_review_batch():
                add(bot, 1)
    path = tmp_path / "data/review_queue.xlsx"
    assert not path.exists()
    assert recover_review_queue(path)
    assert len(pd.read_excel(path)) == 1
    assert not recover_review_queue(path)


def test_checkpoint_never_overwrites_external_workbook_change(tmp_path):
    path = tmp_path / "queue.xlsx"
    write_excel_atomic(pd.DataFrame([{"row": "original"}]), path)
    with QueueCheckpoint(path) as checkpoint:
        checkpoint.begin()
        checkpoint.save(pd.DataFrame([{"row": "batch"}]))
        write_excel_atomic(pd.DataFrame([{"row": "external"}]), path)
        with pytest.raises(RuntimeError, match="changed"):
            checkpoint.publish(pd.DataFrame([{"row": "batch"}]), lambda frame, target: write_excel_atomic(frame, target))
    with pytest.raises(RuntimeError, match="changed"):
        recover_review_queue(path)
    assert pd.read_excel(path).iloc[0]["row"] == "external"
    assert path.with_suffix(".xlsx.pending.json").exists()


def test_active_batch_cannot_be_recovered_or_written_by_another_owner(tmp_path):
    path = tmp_path / "queue.xlsx"
    with QueueCheckpoint(path) as checkpoint:
        checkpoint.begin()
        checkpoint.save(pd.DataFrame([{"row": "batch"}]))
        assert not recover_review_queue(path)
        with pytest.raises(BlockingIOError):
            with QueueCheckpoint(path):
                pass
    assert recover_review_queue(path)


def test_abrupt_worker_exit_leaves_recoverable_queue(tmp_path):
    source = Path(__file__).resolve().parents[1] / "src"
    code = """
import os,sys
from pathlib import Path
sys.path.insert(0,sys.argv[1])
from review_queue import ReviewQueueMixin
from excel_exports import ExcelExportsMixin
class Bot(ReviewQueueMixin,ExcelExportsMixin): pass
bot=Bot(); bot.root_dir=Path(sys.argv[2]); bot.settings={}
bot.begin_manual_review_batch()
bot.add_manual_review_item({'序号':'1','试剂名称':'synthetic sample'}, {}, reason='synthetic review')
os._exit(0)
"""
    result = subprocess.run([sys.executable, "-c", code, str(source), str(tmp_path)], capture_output=True, timeout=20)
    assert result.returncode == 0, result.stderr.decode(errors="replace")
    path = tmp_path / "data/review_queue.xlsx"
    assert recover_review_queue(path)
    assert pd.read_excel(path).iloc[0]["chemical_name"] == "synthetic sample"


def test_checkpoint_recognizes_already_published_workbook(tmp_path):
    path = tmp_path / "queue.xlsx"
    frame = pd.DataFrame([{"sequence": "1", "reason": "test"}])
    with QueueCheckpoint(path) as checkpoint:
        checkpoint.begin()
        checkpoint.save(frame)
        write_excel_atomic(frame, path)  # crash just before checkpoint removal
    assert recover_review_queue(path)
    assert len(pd.read_excel(path)) == 1


def test_checkpoint_recovers_all_complete_records_before_partial_tail(tmp_path):
    path = tmp_path / "queue.xlsx"
    with QueueCheckpoint(path) as checkpoint:
        checkpoint.begin()
        checkpoint.save(pd.DataFrame([{"row": "first"}]))
        checkpoint.save(pd.DataFrame([{"row": "first"}, {"row": "second"}]))
        with checkpoint.pending.open("ab") as stream:
            stream.write(b'{"rows": [[2, ["unfinished')
    assert recover_review_queue(path)
    assert list(pd.read_excel(path)["row"]) == ["first", "second"]


def test_locked_excel_fallback_retains_checkpoint_for_canonical_recovery(tmp_path):
    path = tmp_path / "queue.xlsx"
    fallback = tmp_path / "queue_fallback.xlsx"
    frame = pd.DataFrame([{"sequence": "1", "reason": "test"}])
    with QueueCheckpoint(path) as checkpoint:
        checkpoint.begin()
        checkpoint.save(frame)
        def write(frame, _):
            write_excel_atomic(frame, fallback)
            return fallback
        checkpoint.publish(frame, write)
        assert checkpoint.pending.exists()
    assert recover_review_queue(path)
    pd.testing.assert_frame_equal(pd.read_excel(path), pd.read_excel(fallback))


def test_audit_rotation_retains_every_record_and_closes_handles(tmp_path):
    audit = AuditLogger.from_settings({"maintenance": {"audit_log_max_bytes": 120}}, tmp_path)
    try:
        for index in range(30):
            audit.info(f"audit-record-{index:03d}")
        files = list(audit.log_dir.glob("bot*.log"))
        assert len(files) > 1
        content = "".join(p.read_text(encoding="utf-8") for p in files)
        for index in range(30):
            assert content.count(f"audit-record-{index:03d}") == 1
        assert all(handler.stream is None for handler in audit.logger.handlers)
    finally:
        for handler in list(audit.logger.handlers):
            audit.logger.removeHandler(handler)
            handler.close()


def test_retention_is_preview_only_and_preserves_failures_and_latest_backups(tmp_path):
    logs = tmp_path / "data/logs"
    logs.mkdir(parents=True)
    names = ["old.png", "browser_failure_old.png", "web_run_state.yaml", "web_ui_stdout.log",
             "reagent_memory_backup_old.sqlite", "reagent_memory_backup_recent.sqlite"]
    for index, name in enumerate(names):
        p = logs / name
        p.write_text(name)
        os.utime(p, (100+index, 100+index))
    before = {p.name: p.read_bytes() for p in logs.iterdir()}
    report = retention_preview(tmp_path, now=datetime(2026, 12, 8, tzinfo=timezone.utc), keep_backups=1)
    assert {Path(p["path"]).name for p in report["candidates"]} == {"old.png", "reagent_memory_backup_old.sqlite"}
    assert before == {p.name: p.read_bytes() for p in logs.iterdir()}
