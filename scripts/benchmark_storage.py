"""Offline storage benchmark. Uses only synthetic rows and temporary databases."""
from __future__ import annotations

import argparse
from contextlib import nullcontext, redirect_stdout
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from excel_exports import ExcelExportsMixin


def load(name, directory):
    spec = importlib.util.spec_from_file_location(name, directory / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def benchmark(directory, sizes, *, memory_only=False):
    memory_module = load("reagent_memory", directory)
    review_module = load("review_queue", directory)
    report = {"source_hashes": {name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
                               for name in ("reagent_memory.py", "review_queue.py", "review_queue_storage.py")
                               if (directory / name).exists()}, "cases": []}
    for size in sizes:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            memory = memory_module.ReagentMemory(root, {})
            memory.add_record(raw_name="synthetic sample", cas="64-17-5", final_category="普通类")
            counts = {"connections": 0, "ddl": 0, "pragmas": 0}
            real_connect = memory_module.sqlite3.connect
            def connect(*args, **kwargs):
                counts["connections"] += 1
                conn = real_connect(*args, **kwargs)
                def trace(sql):
                    if sql.lstrip().upper().startswith("CREATE "): counts["ddl"] += 1
                    if sql.lstrip().upper().startswith("PRAGMA "): counts["pragmas"] += 1
                conn.set_trace_callback(trace)
                return conn
            started = time.perf_counter()
            with patch.object(memory_module.sqlite3, "connect", connect):
                results = []
                for _ in range(size):
                    row = memory_module.ReagentMemory(root, {}).lookup(raw_name="synthetic sample", cas="64-17-5")
                    results.append({key: row[key] for key in ("raw_name", "cas", "final_category", "confidence", "need_manual_review", "reusable")})
            report["cases"].append({"kind": "memory", "rows": size, "seconds": time.perf_counter()-started,
                                    **counts, "result_sha256": digest(results)})

        if memory_only:
            continue
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            counts = {"excel_reads": 0, "excel_writes": 0}
            class Bot(review_module.ReviewQueueMixin, ExcelExportsMixin):
                def write_excel_with_fallback(self, frame, path):
                    counts["excel_writes"] += 1
                    return super().write_excel_with_fallback(frame, path)
            bot = Bot()
            bot.root_dir, bot.settings = root, {}
            bot._current_detail_info = {"当前清单号": "SYNTHETIC"}
            real_read = pd.read_excel
            def read(*args, **kwargs):
                counts["excel_reads"] += 1
                return real_read(*args, **kwargs)
            started = time.perf_counter()
            with patch.object(pd, "read_excel", read), redirect_stdout(io.StringIO()):
                # One page / write round. Baseline has no context wrapper.
                context = getattr(bot, "manual_review_batch", nullcontext)
                with context():
                    for index in range(size):
                        bot.add_manual_review_item({"序号": str(index+1), "试剂名称": f"测试样本{index}", "CAS号": ""},
                                                   {}, reason="已有测试复核项", classification={"final_category": "普通类", "need_manual_review": True})
            elapsed = time.perf_counter()-started
            frame = real_read(root / "data/review_queue.xlsx", dtype=str).fillna("")
            semantic = frame.drop(columns=[c for c in frame if "timestamp" in c or c in {"updated_at"}], errors="ignore").to_dict("records")
            report["cases"].append({"kind": "review_queue", "rows": size, "seconds": elapsed,
                                    **counts, "columns": len(frame.columns), "result_sha256": digest(semantic)})
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-dir", type=Path, default=ROOT / "src")
    parser.add_argument("--sizes", nargs="+", type=int, default=[20, 100, 500])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--memory-only", action="store_true")
    parser.add_argument("--compare", type=Path)
    args = parser.parse_args()
    result = benchmark(args.source_dir, args.sizes, memory_only=args.memory_only)
    if args.compare:
        previous = json.loads(args.compare.read_text(encoding="utf-8"))
        before = {(case["kind"], case["rows"]): case for case in previous["cases"]}
        for case in result["cases"]:
            prior = before[(case["kind"], case["rows"])]
            if case["result_sha256"] != prior["result_sha256"]:
                raise AssertionError(f"Result changed: {case['kind']} / {case['rows']}")
            case["speedup"] = prior["seconds"] / case["seconds"]
        result["semantic_comparison"] = "all_match"
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result, ensure_ascii=False, indent=2))
