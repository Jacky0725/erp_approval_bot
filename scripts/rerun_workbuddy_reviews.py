"""Explicit, ID-scoped rerun of settled WorkBuddy model reviews. No notifications."""
from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
import traceback
from uuid import uuid4

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from browser_bot import BrowserBot
from task_control import SafeStop, TaskControl
from workbuddy_bridge import WorkBuddyBridge, review_can_be_rejudged


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--batch-id", required=True)
    parser.add_argument("--expected-count", type=int, required=True)
    parser.add_argument("--record-id", action="append", help="Restrict the rerun to this stable ERP detail ID; repeat for multiple records")
    parser.add_argument("--local-aqueous-only", action="store_true", help="Use only complete frozen aqueous-rule decisions; never invoke the model")
    parser.add_argument("--resume-request-id", help="Resume an existing controlled request for the exact records selected")
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    parser.add_argument("--apply", action="store_true", help="Authorize only the selected records through the existing ERP write path")
    args = parser.parse_args()
    if (args.local_aqueous_only or args.resume_request_id) and not args.record_id:
        parser.error("Local-only judgment or request resumption requires explicit --record-id values")
    load_dotenv(ROOT / ".env")
    settings = yaml.safe_load((ROOT / "config/settings.yaml").read_text(encoding="utf-8"))
    bridge = WorkBuddyBridge(ROOT, settings)
    parent = next((batch for batch in bridge.batches() if batch["batch_id"] == args.batch_id), None)
    if not parent:
        raise ValueError("指定原批次不存在。")
    targets = [item for item in parent["items"] if review_can_be_rejudged(parent, item, explicitly_requested=bool(args.record_id))
               and (not args.record_id or item["input"]["_erp_record_id"] in args.record_id)]
    if len(targets) != args.expected_count or args.expected_count <= 0:
        raise ValueError(f"安全复核条数 {len(targets)} 与指定 {args.expected_count} 不同，未执行。")
    if args.record_id and set(args.record_id) != {item["input"]["_erp_record_id"] for item in targets}:
        raise ValueError("符合重跑条件的 ERP 明细 ID 与指定范围不同，未执行。")
    target_keys = {item["key"] for item in targets}
    request = bridge.controlled_review_request(args.resume_request_id) if args.resume_request_id else None
    if request and (request["batch_id"] != args.batch_id or set(request["record_keys"]) != target_keys):
        raise ValueError("已有受控请求与本次清单及明细范围不同，未恢复。")
    preview = {"parent_batch": args.batch_id, "count": len(targets), "apply": args.apply,
               "lists": sorted({item["input"]["试剂清单号"] for item in targets}),
               "record_ids": [item["input"]["_erp_record_id"] for item in targets]}
    print(json.dumps(preview, ensure_ascii=False), flush=True)
    if not args.apply:
        return
    control = TaskControl(ROOT)
    with control.connect() as db:
        control.schema(db)
        active = db.execute("SELECT id FROM task_control WHERE state IN ('running','resuming','stop_requested')").fetchall()
    if active:
        raise RuntimeError("已有活跃任务，未发起受控重跑。")
    readiness = BrowserBot(settings=settings, root_dir=ROOT)
    if readiness.dry_run_enabled() or readiness.approval_write_mode() == "disabled":
        raise RuntimeError("当前仍为测试/禁写设置，受控正式重跑未启动。")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    from reagent_memory import ReagentMemory
    memory = ReagentMemory.from_settings(settings, ROOT)
    backup = ROOT / "data/backups" / f"reagent_memory.before_controlled_{stamp}.sqlite"
    if memory.path.exists():
        backup.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(memory.path) as original, sqlite3.connect(backup) as destination:
            original.backup(destination)
    parent_digest = hashlib.sha256((bridge.batch_path(parent) / "state.json").read_bytes()).hexdigest()
    options = {"TARGET_LIST_NUMBERS": ",".join(preview["lists"]), "PROCESS_ALL_TODOS": "false", "WORKBUDDY_AUTO_PASS": "false"}
    control.ensure_allowed_start("workbuddy_loop", options)
    if not request:
        request = bridge.request_review_rejudgment(args.batch_id, sorted(target_keys), "用户授权：选定复核项证据补全后重判")
    options.update(WORKBUDDY_REJUDGMENT_REQUEST_ID=request["request_id"], TARGET_LIST_NUMBER="",
                   WORKBUDDY_BATCH_SIZE="50", WORKBUDDY_RESULT_TIMEOUT_SECONDS=str(args.timeout_seconds),
                   WORKBUDDY_LOCAL_AQUEOUS_ONLY="true" if args.local_aqueous_only else "false")
    task_id = uuid4().hex
    run_settings = deepcopy(settings)
    run_settings["workbuddy"]["batch_size"] = 50
    run_settings["workbuddy"]["selected_result_timeout_seconds"] = args.timeout_seconds
    run_settings["approval"]["auto_pass"] = False
    run_settings["workbuddy"]["headless"]["auto_pass_enabled"] = False
    control.register(task_id, "workbuddy_loop", options, {"source": "codex_controlled_rerun"}, settings)
    options["AUTOMATION_TASK_ID"] = task_id
    for key in ("WORKBUDDY_CANARY_BATCH", "RESUME_STOPPED_TASK_ID"):
        os.environ.pop(key, None)
    os.environ.update(options)
    log_path = ROOT / "data/logs/runs" / f"{stamp}_workbuddy_controlled_review.log"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    receipt = log_path.with_suffix(".json")
    control.record_details(task_id, scope=preview["lists"], scope_frozen=True, worker_pid=os.getpid(),
                           run_log_path=str(log_path), controlled_request_id=request["request_id"])
    print(json.dumps({"task_id": task_id, "log": str(log_path), "request_id": request["request_id"]}), flush=True)
    outcome = "failed"
    try:
        with log_path.open("w", encoding="utf-8", buffering=1) as stream, redirect_stdout(stream), redirect_stderr(stream):
            print(json.dumps({"event": "controlled_rerun_started", **preview, "request_id": request["request_id"]}, ensure_ascii=False), flush=True)
            try:
                bot = BrowserBot(settings=run_settings, root_dir=ROOT)
                bot.target_list_number = ""
                bot.target_list_numbers = preview["lists"]
                bot.run_workbuddy_loop()
                outcome = "completed"
            except SafeStop:
                outcome = "stopped"
                raise
            except Exception:
                traceback.print_exc()
                raise
    finally:
        control.finish(task_id, outcome)
        children = [batch for batch in bridge.batches() if any(
            prior.get("request_id") == request["request_id"] for item in batch["items"] for prior in item.get("rejudges", []))]
        result = {**preview, "task_id": task_id, "outcome": outcome, "request_id": request["request_id"],
                  "parent_audit_unchanged": parent_digest == hashlib.sha256((bridge.batch_path(parent) / "state.json").read_bytes()).hexdigest(),
                  "memory_backup": str(backup) if backup.exists() else "",
                  "batches": [{"batch_id": batch["batch_id"], "status": batch["status"],
                               "saved": sum(item["status"] == "saved" for item in batch["items"]),
                               "review": sum(item["status"] == "review" for item in batch["items"])} for batch in children]}
        receipt.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
