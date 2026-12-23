"""Dashboard policy fields and bounded, synthetic maintenance diagnostics."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import os
from pathlib import Path
import tempfile
import time

import pandas as pd
from excel_exports import ExcelExportsMixin
from reagent_memory import ReagentMemory
from review_queue import ReviewQueueMixin

MIB = 1024 * 1024


def enabled(value) -> bool:
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def operational_controls(form: dict) -> dict:
    updates = {"approval": {}, "maintenance": {}, "env": {}}
    if enabled(form.get("advice_policy_present", False)):
        mode = str(form.get("llm_manual_review_advice_mode", "")).strip()
        if mode not in {"batch", "on_demand"}:
            raise ValueError("第二意见生成方式须选择运行时自动或按需生成。")
        advice = enabled(form.get("enable_llm_manual_review_advice", False))
        adopt = enabled(form.get("adopt_llm_second_opinion_when_rule_unresolved", False))
        updates["approval"] = {"enable_llm_manual_review_advice": advice,
                               "llm_manual_review_advice_mode": mode,
                               "adopt_llm_second_opinion_when_rule_unresolved": adopt}
        updates["env"] = {"ENABLE_LLM_MANUAL_REVIEW_ADVICE": str(advice).lower(),
                          "ADOPT_LLM_SECOND_OPINION_WHEN_RULE_UNRESOLVED": str(adopt).lower()}
    if enabled(form.get("maintenance_config_present", False)):
        try:
            value = Decimal(str(form.get("audit_log_max_mib", "")))
            if not value.is_finite() or not 0 <= value <= 1024:
                raise ValueError
            size = round(value * MIB)
            if value > 0 and size == 0:
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError("日志归档大小须为 0–1024 MiB；0 表示关闭归档。") from None
        updates["maintenance"] = {"audit_log_max_bytes": int(size)}
        if form.get("auto_cleanup") != "" and "auto_cleanup" in form:
            if form["auto_cleanup"] not in ("true", "false"):
                raise ValueError("自动清理开关无效。")
            updates["maintenance"]["auto_cleanup"] = enabled(form["auto_cleanup"])
            for key in ("snapshot_days", "log_days"):
                days = str(form.get(key, ""))
                if not days.isdecimal() or not 1 <= int(days) <= 3650:
                    raise ValueError("保留天数须为 1 至 3650 的整数。")
                updates["maintenance"][key] = int(days)
    return updates


def operational_snapshot(settings: dict, environment=None) -> dict:
    environment = os.environ if environment is None else environment
    approval = settings.get("approval") or {}
    maintenance = settings.get("maintenance") or {}
    return {
        "web_maintenance_controls_available": True,
        "auto_cleanup": maintenance.get("auto_cleanup", True) is True,
        "snapshot_days": maintenance.get("snapshot_days", 30),
        "log_days": maintenance.get("log_days", 90),
        "enable_llm_manual_review_advice": enabled(environment.get("ENABLE_LLM_MANUAL_REVIEW_ADVICE", approval.get("enable_llm_manual_review_advice", True))),
        "llm_manual_review_advice_mode": str(approval.get("llm_manual_review_advice_mode") or "batch"),
        "adopt_llm_second_opinion_when_rule_unresolved": enabled(environment.get("ADOPT_LLM_SECOND_OPINION_WHEN_RULE_UNRESOLVED", approval.get("adopt_llm_second_opinion_when_rule_unresolved", False))),
        "audit_log_max_mib": int(maintenance.get("audit_log_max_bytes", 10 * MIB)) / MIB,
    }


def quick_storage_benchmark() -> dict:
    """20 synthetic rows only; no global monkeypatching, live paths or ERP IO."""
    class Memory(ReagentMemory):
        connections = 0
        def _connect(self):
            self.connections += 1
            return super()._connect()

    class Queue(ReviewQueueMixin, ExcelExportsMixin):
        writes = 0
        def _log_review_queue(self, message):
            pass
        def write_excel_with_fallback(self, frame, path):
            self.writes += 1
            return super().write_excel_with_fallback(frame, path)

    with tempfile.TemporaryDirectory(prefix="reagent_storage_diagnostic_") as directory:
        root = Path(directory)
        memory = Memory(root)
        memory.add_record(raw_name="synthetic sample", final_category="普通类")
        memory.connections = 0
        started = time.perf_counter()
        matches = sum(memory.lookup(raw_name="synthetic sample") is not None for _ in range(20))
        memory_ms = (time.perf_counter() - started) * 1000
        queue = Queue()
        queue.root_dir, queue.settings = root, {}
        started = time.perf_counter()
        with queue.manual_review_batch():
            for index in range(20):
                queue.add_manual_review_item({"序号": str(index+1), "试剂名称": "synthetic sample"}, {}, reason="synthetic review")
        queue_ms = (time.perf_counter() - started) * 1000
        rows = len(pd.read_excel(root / "data/review_queue.xlsx"))
        if matches != 20 or rows != 20:
            raise RuntimeError("模拟存储结果不完整。")
        return {"sample_rows": 20, "scope": "synthetic_temporary_storage", "erp_calls": 0,
                "memory": {"elapsed_ms": round(memory_ms, 1), "connections": memory.connections, "matched_rows": matches},
                "queue": {"elapsed_ms": round(queue_ms, 1), "excel_writes": queue.writes, "rows": rows}}
