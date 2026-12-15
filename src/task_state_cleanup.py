"""Manual closure of inactive local tasks, without discarding batch evidence."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from audit_logger import AuditLogger
from task_control import STOPPABLE_ACTIONS, TaskControl
from web_runner import worker_may_be_alive
from workbuddy_bridge import WorkBuddyBridge


def clearance_revision(task: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(task, sort_keys=True, ensure_ascii=True).encode()).hexdigest()


def clearance_issue(root: Path, task: dict[str, Any], bridge: WorkBuddyBridge) -> str:
    if task.get("action") not in STOPPABLE_ACTIONS or task.get("state") not in {
        "stopped", "needs_review", "failed", "stop_requested",
    }:
        return "只能清除已停止、失败或待核对任务的状态。"
    control = TaskControl(root)
    related = [task]
    batch_id = task["details"].get("batch_id")
    for task_id in task["details"].get("resume_ancestors") or []:
        ancestor = control.get(task_id)
        if ancestor and batch_id and ancestor["details"].get("batch_id") == batch_id:
            related.append(ancestor)
    for entry in related:
        details = entry["details"]
        if details.get("worker_launching") or worker_may_be_alive(details.get("worker_pid")):
            return "原任务进程仍在运行或启动状态不明，不能清除状态。"
    if batch_id:
        try:
            path = bridge.batch_path({"batch_id": batch_id}) / "state.json"
            if path.exists():
                batch = json.loads(path.read_text(encoding="utf-8"))
                if batch.get("batch_id") != batch_id:
                    return "批次身份不一致，不能清除状态。"
                pid = batch.get("headless_pid")
                if pid and worker_may_be_alive(pid):
                    return "批次 CLI 进程仍在运行或状态不明，不能清除状态。"
        except (OSError, ValueError, TypeError, AttributeError):
            return "无法读取批次进程状态，请先检查批次文件。"
    return ""


def clear_task_state(root: Path, settings: dict[str, Any], task_id: str,
                     revision: str, actor: dict[str, str]) -> dict[str, Any]:
    bridge = WorkBuddyBridge(root, settings)
    with bridge.exclusive():
        control = TaskControl(root)
        task = control.get(task_id)
        if clearance_revision(task) != revision:
            raise ValueError("任务状态已变化，请刷新后重新确认。")
        issue = clearance_issue(root, task, bridge)
        if issue:
            raise ValueError(issue)
        closed = control.clear_review_state(task, actor)
        AuditLogger.from_settings(settings, root).info(json.dumps({
            "event": "manual_task_state_cleared", "task_id": task_id, "closed_task_ids": closed,
            "batch_id": task["details"].get("batch_id"), "actor": actor,
            "previous_state": task["state"], "batch_and_erp_unchanged": True,
        }, ensure_ascii=False))
    return {"cleared": True, "task_id": task_id, "closed_task_ids": closed}
