from __future__ import annotations

import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable

from dingtalk_state import DingTalkState


SAFE_STOP_EXIT_CODE = 20
STOPPABLE_ACTIONS = ("suggestions", "workbuddy_loop", "workbuddy_prepare", "workbuddy_import")
WORKBUDDY_DISPATCH_CHECKPOINT_PHASES = (
    "WorkBuddy 投递前安全点",
    "WorkBuddy 无头投递前安全点",
    "WorkBuddy 无头 CLI 等待结果",
)


def selected_lists(options: dict[str, Any]) -> set[str]:
    if str(options.get("PROCESS_ALL_TODOS", "")).lower() in {"true", "1", "yes", "on"}:
        return set()
    value = options.get("TARGET_LIST_NUMBERS") or options.get("TARGET_LIST_NUMBER") or ""
    return {part for part in re.split(r"[,，;；\s]+", str(value)) if part}


def isolates_paused_workbuddy(action: str, options: Any, resume: str = "") -> bool:
    return (
        action == "workbuddy_loop" and not resume
        and (str(options.get("PROCESS_ALL_TODOS", "")).lower() == "true" or selected_lists(options))
        and options.get("APPROVAL_WRITE_MODE") in {"multi_page", "generate_library"}
        and str(options.get("AUTO_PASS", "")).lower() == "false"
        and str(options.get("WORKBUDDY_CANARY_BATCH", "")).lower() != "true"
    )


class SafeStop(BaseException):
    """Not caught by ERP retry handlers: a checkpoint is not an ERP failure."""


def rules_digest(root: Path, settings: dict[str, Any]) -> str:
    path = Path((settings.get("paths", {}) or {}).get("structured_rules_excel", "config/rules_structured.xlsx"))
    path = path if path.is_absolute() else root / path
    if not path.is_file():
        return ""
    policy = {key: settings.get(key) for key in ("approval", "reagent", "app", "workbuddy")}
    if isinstance(policy["workbuddy"], dict):
        policy["workbuddy"] = {key: value for key, value in policy["workbuddy"].items()
                               if key not in {"auto_recover", "accepted_batch_sizes", "batch_size_canary"}}
    policy["runtime"] = {key: os.getenv(key, "") for key in ("APP_DRY_RUN", "DRY_RUN", "ERP_URL")}
    return hashlib.sha256(path.read_bytes() + json.dumps(policy, sort_keys=True, default=str).encode()).hexdigest()


def erp_recovery_digest(settings: dict[str, Any]) -> str:
    identity = [os.getenv("ERP_USERNAME", ""), os.getenv("ERP_WRITE_BACKEND", ""), settings.get("erp_api")]
    return hashlib.sha256(json.dumps(identity, sort_keys=True, default=str).encode()).hexdigest()


class TaskControl:
    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.storage = DingTalkState(root)

    def connect(self):
        return self.storage.connection()

    @staticmethod
    def schema(db) -> None:
        db.execute("CREATE TABLE IF NOT EXISTS task_control (id TEXT PRIMARY KEY, action TEXT NOT NULL, options TEXT NOT NULL, actor TEXT NOT NULL, state TEXT NOT NULL, phase TEXT NOT NULL, details TEXT NOT NULL, rule_hash TEXT NOT NULL, requested_by TEXT, created REAL NOT NULL)")

    def register(self, task_id: str, action: str, options: dict[str, Any], actor: dict[str, str], settings: dict[str, Any], *, resume: str = "") -> None:
        with self.connect() as db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            details = {}
            if resume:
                row = db.execute("SELECT state, details, rule_hash FROM task_control WHERE id=?", (resume,)).fetchone()
                if not row or not self.can_resume(action, row[0], json.loads(row[1])):
                    raise ValueError("原任务并非可恢复的人工停止状态。")
                if row[2] != rules_digest(self.root, settings):
                    raise ValueError("规则、执行配置或 ERP 环境已变化，禁止直接恢复旧任务；请先人工核对。")
                details = json.loads(row[1])
                details.pop("readonly_results", None)
                if details.get("erp_recovery_digest") and details["erp_recovery_digest"] != erp_recovery_digest(settings):
                    raise ValueError("ERP 账号或接口配置已变化，禁止直接恢复旧任务；请先人工核对。")
                details.pop("automatic_recovery_blocked", None)
                details.pop("workbuddy_result_expired", None)
                details["resume_ancestors"] = list(dict.fromkeys([*(details.get("resume_ancestors") or []), resume]))
                db.execute("UPDATE task_control SET state='resuming' WHERE id=?", (resume,))
            if action == "workbuddy_loop" and (settings.get("workbuddy") or {}).get("auto_recover") is True:
                details["automatic_recovery"] = True
                details["erp_recovery_digest"] = erp_recovery_digest(settings)
                if not resume:
                    details["process_restarts"] = 0
                details.pop("operator_force_stop", None)
                details.pop("worker_pid", None)
                details.pop("worker_launching", None)
            elif action == "workbuddy_loop":
                details.pop("automatic_recovery", None)
            db.execute("INSERT INTO task_control VALUES (?, ?, ?, ?, 'running', '准备启动', ?, ?, NULL, ?)",
                       (task_id, action, json.dumps(options), json.dumps(actor), json.dumps(details), rules_digest(self.root, settings), time.time()))

    def claim_workbuddy_restart(self, task_id: str, settings: dict[str, Any], *,
                                before_scope: set[str]) -> dict[str, str] | None:
        with self.connect() as db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT action,state,options,phase,details,rule_hash,requested_by FROM task_control WHERE id=?",
                             (task_id,)).fetchone()
            if not row or row[0] != "workbuddy_loop" or row[1] != "running":
                return None
            _, _, options, phase, details, digest, stopped_by = row
            details, options = json.loads(details), json.loads(options)
            if not details.get("automatic_recovery"):
                return None
            if stopped_by or details.get("operator_force_stop"):
                db.execute("UPDATE task_control SET state='stopped' WHERE id=?", (task_id,))
                return None
            reason = ""
            if details.get("worker_launching"):
                reason = "原审批进程启动状态不明。"
            elif (settings.get("workbuddy") or {}).get("auto_recover") is not True:
                reason = "自动恢复已关闭。"
            elif details.get("process_restarts", 0):
                reason = "自动接续次数已用完。"
            elif not digest or digest != rules_digest(self.root, settings) or details.get("erp_recovery_digest") != erp_recovery_digest(settings):
                reason = "规则、审批设置或 ERP 环境已变化。"
            elif details.get("scope_frozen") and details.get("scope"):
                options.update(TARGET_LIST_NUMBERS=",".join(details["scope"]), TARGET_LIST_NUMBER="", PROCESS_ALL_TODOS="false")
            elif not selected_lists(options) and phase not in before_scope:
                reason = "原任务缺少可核对的清单范围。"
            if reason:
                details["automatic_recovery_blocked"] = reason
                db.execute("UPDATE task_control SET state='stopped', details=? WHERE id=?", (json.dumps(details, ensure_ascii=False), task_id))
                return None
            details.update(process_restarts=1, worker_pid=None)
            db.execute("UPDATE task_control SET details=? WHERE id=?", (json.dumps(details), task_id))
            options["AUTOMATION_TASK_ID"] = task_id
            if details.get("resume_ancestors"):
                options["RESUME_STOPPED_TASK_ID"] = details["resume_ancestors"][-1]
            return options

    def has_unsettled_recovery(self) -> bool:
        with self.connect() as db:
            self.schema(db)
            rows = db.execute("SELECT details FROM task_control WHERE action='workbuddy_loop' "
                              "AND state IN ('running','stop_requested','stopped','needs_review')").fetchall()
        return any(json.loads(row[0]).get("automatic_recovery") for row in rows)

    def ensure_allowed_start(self, action: str, options: dict[str, Any], resume: str = "",
                             *, isolatable: dict[tuple[str, str], set[tuple[str, str]]] | None = None) -> None:
        if action not in STOPPABLE_ACTIONS:
            return
        with self.connect() as db:
            self.schema(db)
            rows = db.execute("""SELECT id,options,details,state,requested_by,action FROM task_control
                                 WHERE action IN (?,?,?,?) AND state IN ('stopped','stop_requested','needs_review')""",
                              STOPPABLE_ACTIONS).fetchall()
        selected = selected_lists(options)
        for task_id, old_options, details, state, requested_by, old_action in rows:
            if task_id == resume:
                continue
            details, old_options = json.loads(details), json.loads(old_options)
            if state == "needs_review" and not (requested_by or self.can_resume(old_action, state, details)):
                continue
            scope = set(details.get("scope") or []) or selected_lists(old_options)
            batch_id = details.get("batch_id")
            keys = [(owner, batch_id) for owner in [task_id, *(details.get("resume_ancestors") or [])]]
            pause = next((key for key in keys if key in (isolatable or ())), None)
            if pause and old_action == "workbuddy_loop" and state != "stop_requested":
                scope = {number for number, _ in isolatable[pause]}
            if not selected or not scope or selected & scope:
                if (isolates_paused_workbuddy(action, options, resume) and state in {"stopped", "needs_review"}
                        and old_action == "workbuddy_loop" and pause):
                    continue
                raise ValueError("该范围存在人工停止或停止结果待核对的任务，禁止自动接续。请先在 Web UI 核对。")

    def get(self, task_id: str) -> dict[str, Any]:
        with self.connect() as db:
            self.schema(db)
            row = db.execute("SELECT id,action,options,actor,state,phase,details,requested_by FROM task_control WHERE id=?", (task_id,)).fetchone()
        if not row:
            return {}
        keys = ("task_id", "action", "options", "actor", "state", "phase", "details", "requested_by")
        data = dict(zip(keys, row))
        for key in ("options", "actor", "details", "requested_by"):
            data[key] = json.loads(data[key]) if data[key] else {}
        return data

    @staticmethod
    def can_resume(action: str, state: str, details: dict[str, Any]) -> bool:
        return state == "stopped" or (
            action == "workbuddy_loop" and state == "needs_review"
            and bool(details.get("resume_ancestors") or details.get("workbuddy_result_expired"))
        )

    @staticmethod
    def failed_workbuddy_dispatch(task: dict[str, Any]) -> bool:
        return (task.get("action") == "workbuddy_loop" and task.get("state") == "failed"
                and task.get("phase") in WORKBUDDY_DISPATCH_CHECKPOINT_PHASES
                and bool(task.get("details", {}).get("batch_id")))

    def stopped(self, *, limit: int | None = 50) -> list[dict[str, Any]]:
        placeholders = ",".join("?" for _ in WORKBUDDY_DISPATCH_CHECKPOINT_PHASES)
        with self.connect() as db:
            self.schema(db)
            rows = db.execute(
                f"SELECT id, action, state, phase, details FROM task_control WHERE state IN ('stopped','needs_review','stop_requested') "
                f"OR (state='failed' AND action='workbuddy_loop' AND phase IN ({placeholders})) "
                "ORDER BY created DESC",
                WORKBUDDY_DISPATCH_CHECKPOINT_PHASES,
            ).fetchall()
        ids = [task_id for task_id, action, state, phase, details in rows
               if state in {'stopped', 'needs_review', 'stop_requested'}
               or (state == "failed" and action == "workbuddy_loop" and phase in WORKBUDDY_DISPATCH_CHECKPOINT_PHASES)]
        return [self.get(task_id) for task_id in ids[:limit]]

    def has_unresolved_workbuddy(self, failed_requires_review: Callable[[dict[str, Any]], bool] | None = None) -> bool:
        placeholders = ",".join("?" for _ in WORKBUDDY_DISPATCH_CHECKPOINT_PHASES)
        with self.connect() as db:
            self.schema(db)
            row = db.execute(
                "SELECT 1 FROM task_control WHERE action IN ('workbuddy_loop','workbuddy_import','workbuddy_prepare') "
                "AND state IN ('needs_review', 'stop_requested') LIMIT 1"
            ).fetchone()
            if row:
                return True
            failed = db.execute(
                f"SELECT id FROM task_control WHERE action='workbuddy_loop' AND state='failed' "
                f"AND phase IN ({placeholders}) ORDER BY created DESC",
                WORKBUDDY_DISPATCH_CHECKPOINT_PHASES,
            ).fetchall()
        return any(failed_requires_review(self.get(task_id)) for task_id, in failed) if failed_requires_review else bool(failed)

    def close_workbuddy_review(self, task_id: str, ancestors: list[str], batch_id: str) -> None:
        with self.connect() as db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE task_control SET state='closed', phase=? WHERE id=? AND state IN ('stopped','needs_review','failed')",
                       ("旧批次已作废", task_id))
            db.executemany("UPDATE task_control SET state='closed', phase=? WHERE id=? AND action='workbuddy_loop' "
                           "AND state='resuming' AND json_extract(details, '$.batch_id')=?",
                           [("旧批次已作废", ancestor, batch_id) for ancestor in ancestors])

    def clear_review_state(self, task: dict[str, Any], actor: dict[str, str]) -> list[str]:
        """Close local recovery state only; retain batch files and business results."""
        if task.get("action") not in STOPPABLE_ACTIONS or task.get("state") not in {
            "stopped", "needs_review", "failed", "stop_requested",
        }:
            raise ValueError("只能清除已停止、失败或待核对任务的状态。")
        with self.connect() as db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            current = db.execute("SELECT state,phase,details FROM task_control WHERE id=?",
                                 (task["task_id"],)).fetchone()
            if not current or (current[0], current[1], json.loads(current[2])) != (
                task["state"], task["phase"], task["details"],
            ):
                raise ValueError("任务状态已变化，请刷新后重新确认。")
            if db.execute("SELECT 1 FROM task_control WHERE state IN ('running','stop_requested') AND id!=? LIMIT 1",
                          (task["task_id"],)).fetchone():
                raise ValueError("仍有运行中或正在停止的任务，不能清除状态。")
            closed = [task["task_id"]]
            for task_id in task["details"].get("resume_ancestors") or []:
                row = db.execute("SELECT action,state,details FROM task_control WHERE id=?", (task_id,)).fetchone()
                if (row and row[0] == "workbuddy_loop" and row[1] == "resuming"
                        and task["details"].get("batch_id")
                        and json.loads(row[2]).get("batch_id") == task["details"]["batch_id"]):
                    closed.append(task_id)
            for task_id in closed:
                state, phase, raw = db.execute("SELECT state,phase,details FROM task_control WHERE id=?", (task_id,)).fetchone()
                details = json.loads(raw)
                details["state_clearance"] = {
                    "at": time.time(), "actor": actor, "previous_state": state, "previous_phase": phase,
                    "reason": "manual_close_local_recovery_only", "root_task_id": task["task_id"],
                }
                db.execute("UPDATE task_control SET state='closed',phase=?,details=? WHERE id=?",
                           ("本地任务状态已人工清除", json.dumps(details, ensure_ascii=False), task_id))
        return closed

    def cleared_batch_ids(self) -> set[str]:
        with self.connect() as db:
            self.schema(db)
            rows = db.execute("SELECT details FROM task_control WHERE state='closed' "
                              "AND json_extract(details, '$.state_clearance.reason')='manual_close_local_recovery_only'").fetchall()
        return {details["batch_id"] for (raw,) in rows if (details := json.loads(raw)).get("batch_id")}

    def request(self, task_id: str, actor: dict[str, str]) -> bool:
        with self.connect() as db:
            self.schema(db)
            cursor = db.execute("UPDATE task_control SET state='stop_requested', requested_by=? WHERE id=? AND state='running'", (json.dumps(actor), task_id))
            if cursor.rowcount:
                return True
            row = db.execute("SELECT state FROM task_control WHERE id=?", (task_id,)).fetchone()
            return bool(row and row[0] == "stop_requested")

    def checkpoint(self, task_id: str, phase: str, **details: Any) -> None:
        with self.connect() as db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state,details FROM task_control WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise RuntimeError("任务控制记录缺失，禁止继续审批。")
            merged = {**json.loads(row[1]), **details}
            db.execute("UPDATE task_control SET phase=?,details=? WHERE id=?", (phase, json.dumps(merged, ensure_ascii=False), task_id))
            stopping = row[0] in {"stop_requested", "stopped"}
        if stopping:
            raise SafeStop(phase)

    def finish(self, task_id: str, state: str) -> None:
        with self.connect() as db:
            self.schema(db)
            db.execute("UPDATE task_control SET state=? WHERE id=?", (state, task_id))

    def record_details(self, task_id: str, **details: Any) -> None:
        with self.connect() as db:
            self.schema(db)
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT details FROM task_control WHERE id=?", (task_id,)).fetchone()
            if not row:
                raise RuntimeError("任务控制记录缺失。")
            db.execute("UPDATE task_control SET details=? WHERE id=?", (json.dumps({**json.loads(row[0]), **details}, ensure_ascii=False), task_id))

    def release_unstarted_resume(self, parent: str) -> None:
        with self.connect() as db:
            self.schema(db)
            db.execute("UPDATE task_control SET state='stopped' WHERE id=? AND state='resuming'", (parent,))


def checkpoint(phase: str, **details: Any) -> None:
    task_id = os.getenv("AUTOMATION_TASK_ID", "")
    if task_id:
        from runtime_paths import runtime_root
        TaskControl(runtime_root()).checkpoint(task_id, phase, **details)


def can_stop(task: dict[str, Any], actor: dict[str, str], settings: dict[str, Any]) -> bool:
    if actor.get("source") == "web":
        return True
    if actor.get("conversation_type") != "2" or not actor.get("user_id"):
        return False
    policy = settings.get("dingtalk_control", {}) or {}
    admin = f"{actor.get('corp_id', '')}/{actor['user_id']}" in (policy.get("admin_user_ids") or [])
    owner = task.get("actor") or {}
    same_group = bool(owner.get("conversation_id")) and actor.get("conversation_id") == owner.get("conversation_id")
    owner_match = owner.get("source") == "dingtalk" and owner.get("user_id") == actor["user_id"] and owner.get("corp_id", "") == actor.get("corp_id", "")
    return bool((same_group and (owner_match or admin)) or admin and actor.get("conversation_id") in (policy.get("management_group_ids") or []))
