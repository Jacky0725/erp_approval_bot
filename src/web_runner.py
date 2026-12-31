from __future__ import annotations

import contextlib
import ctypes
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import traceback
import hashlib
import uuid
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

import pandas as pd
import yaml
from dotenv import load_dotenv

from approval_suggestion_metrics import aggregate_suggestion_summaries
from llm_providers import (
    configured_llm_api_key,
    get_llm_provider,
    provider_base_url,
    provider_default_model,
    provider_options,
)
from dingtalk_notifier import (
    workbuddy_notification_issues,
    workbuddy_unapproved_items,
    review_queue_unapproved_items,
    build_task_result_message,
    dingtalk_notification_config,
    send_task_result_notification,
    task_notification_binding,
)
from dingtalk_state import DingTalkState
from audit_logger import AuditLogger
from run_summary_parser import (
    ACTION_LABELS,
    MOJIBAKE_MARKERS,
    WORKFLOW_STEPS,
    action_label,
    active_workflow_step,
    automation_failure_reason,
    build_run_summary,
    chemical_source_summary,
    confirmed_api_write_count,
    confirmed_write_count,
    current_approval_list_number,
    dropdown_failure_details,
    extract_after,
    extract_between,
    extract_number_before,
    extract_stage_seconds,
    highest_seen_workflow_index,
    light_run_summary,
    line_to_workflow_step,
    mojibake_score,
    parse_flow_stage,
    parse_target_list_numbers,
    repair_display_text,
    reported_workbuddy_reviews,
    result_label,
    run_health,
    stage_to_workflow_step,
    workbuddy_outcome_counts,
    workflow_step_index,
    workflow_summary,
)
from task_control import TaskControl, SAFE_STOP_EXIT_CODE, STOPPABLE_ACTIONS, can_stop, selected_lists
from dingtalk_stream_bot import dingtalk_stream_config
from dingtalk_conversation import chat_config, DEFAULT_PERSONA_PROMPT, normalize_persona_prompt
from erp_api_client import normalize_erp_write_backend
from reagent_page import normalize_todo_list_number
from category_mapper import (
    category_mapping_summary,
    erp_property_options,
    is_non_writable_rule_category,
    to_erp_property,
    to_rule_category,
)
from app_info import app_version
from memory_sync import MemorySyncError, MemorySyncService, memory_sync_config
from reagent_memory import ReagentMemory
from review_queue import (
    canonicalize_review_queue_columns,
    migrate_pending_review_reasons,
    review_display_summary_from_row,
)
from runtime_paths import ensure_runtime_layout, runtime_root, source_root
from scheduler import scheduler_config
from llm_extractor import LlmExtractor
from rule_engine import RuleEngine
from excel_exports import write_excel_atomic
from workbuddy_discovery import client_path, update_client_settings


PRE_LOGIN_PHASES = {"准备启动", "准备登录", "ERP 登录前安全点", "ERP 登录完成安全点"}
BEFORE_SCOPE_PHASES = PRE_LOGIN_PHASES | {
    "V1 待办循环安全点", "V1 清单审批前", "V1 一键匹配前安全点",
    "V1 一键匹配提交前", "WorkBuddy 批次循环安全点",
}


def worker_may_be_alive(pid: int | None) -> bool:
    if pid is None:
        return False
    if not isinstance(pid, int) or pid <= 0:
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x00100000, False, pid)
    if not handle:
        return ctypes.get_last_error() != 87
    try:
        return kernel.WaitForSingleObject(handle, 0) != 0
    finally:
        kernel.CloseHandle(handle)


ensure_runtime_layout()
ROOT_DIR = runtime_root()
SOURCE_ROOT = source_root()
CONFIG_PATH = ROOT_DIR / "config" / "settings.yaml"
ENV_PATH = ROOT_DIR / ".env"
LOG_DIR = ROOT_DIR / "data" / "logs"
RUN_LOG_DIR = LOG_DIR / "runs"
REVIEW_QUEUE_PATH = ROOT_DIR / "data" / "review_queue.xlsx"
REVIEW_QUEUE_LOCK = threading.RLock()
WEB_RUN_STATE_PATH = LOG_DIR / "web_run_state.yaml"
TODO_TASKS_PATH = LOG_DIR / "todo_tasks.xlsx"
TODO_TASKS_JSON_PATH = LOG_DIR / "todo_tasks.json"
ALLOWED_WEB_WRITE_MODES = {"disabled", "multi_page", "generate_library"}

WEB_WRITE_MODE_LABELS = {
    "disabled": "禁用网页写入",
    "multi_page": "全清单分页保存",
    "generate_library": "保存并生成试剂库",
}
ERP_WRITE_BACKEND_LABELS = {
    "web_ui": "页面写入",
    "api_read_web_write": "接口读取 + 页面写入",
    "api_write_with_web_verify": "接口写入 + 接口/页面校验",
}
RETIRED_WEB_WRITE_MODES = {"test_one", "save_one", "single_page", ""}

_FILE_CACHE_LOCK = threading.Lock()
_FILE_CACHE: dict[tuple[str, str], tuple[tuple[bool, int, int], Any]] = {}


def normalize_web_write_mode(value: Any, *, default: str = "disabled") -> str:
    normalized = str(value or "").strip().lower()
    if normalized in ALLOWED_WEB_WRITE_MODES:
        return normalized
    if normalized in RETIRED_WEB_WRITE_MODES:
        return "disabled"
    return default if default in ALLOWED_WEB_WRITE_MODES else "disabled"


BLOCKING_REVIEW_STATUSES = {
    "",
    "pending",
    "manual_review",
    "open",
    "todo",
    "待处理",
    "待复核",
    "人工复核",
    "需人工复核",
}


def load_settings() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as file:
        return yaml.safe_load(file) or {}


def save_settings(settings: dict[str, Any]) -> None:
    payload = yaml.safe_dump(settings, allow_unicode=True, sort_keys=False)
    atomic_write_text(CONFIG_PATH, payload)


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp_path.open("w", encoding="utf-8") as file:
            file.write(text)
            file.flush()
            os.fsync(file.fileno())
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


class LineBufferWriter(io.TextIOBase):
    def __init__(self, lines: list[str], paths: Path | list[Path], limit: int = 800) -> None:
        self.lines = lines
        self.paths = [paths] if isinstance(paths, Path) else list(paths)
        self.limit = limit
        self.failure_reason = ""
        self._lock = threading.RLock()
        self._files = []
        for path in self.paths:
            path.parent.mkdir(parents=True, exist_ok=True)
            self._files.append(path.open("a", encoding="utf-8"))

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        if not text:
            return 0
        cleaned_text = repair_display_text(text)
        with self._lock:
            for file in self._files:
                file.write(cleaned_text)
                file.flush()
            for line in cleaned_text.splitlines():
                if line.strip():
                    self.lines.append(line)
                    if not self.failure_reason:
                        self.failure_reason = automation_failure_reason([line])
            if len(self.lines) > self.limit:
                del self.lines[: len(self.lines) - self.limit]
        return len(text)

    def flush(self) -> None:
        with self._lock:
            for file in self._files:
                file.flush()

    def close(self) -> None:
        with self._lock:
            for file in self._files:
                if not file.closed:
                    file.close()


@dataclass
class AutomationJobManager:
    root_dir: Path = ROOT_DIR
    running: bool = False
    action: str = ""
    started_at: str = ""
    finished_at: str = ""
    success: bool | None = None
    error: str = ""
    lines: list[str] = field(default_factory=list)
    _thread: threading.Thread | None = None
    _process: subprocess.Popen[str] | None = None
    _stop_requested: bool = False
    _last_action: str = ""
    _last_options: dict[str, str] = field(default_factory=dict)
    _run_log_path: str = ""
    _task_id: str = ""
    _shutting_down: bool = False
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _completion_callbacks: list[Callable[..., None]] = field(default_factory=list)

    def start(self, action: str, options: dict[str, str] | None = None, *,
              notification_target: dict[str, Any] | None = None, actor: dict[str, str] | None = None,
              resume_task_id: str = "") -> dict[str, Any]:
        options = options or {}
        with self._lock:
            from config_transfer import import_pending

            if self._shutting_down:
                return {"started": False, "message": "控制台正在退出或重启，不能启动新任务。"}
            if import_pending(self.root_dir):
                return {"started": False, "message": "配置恢复尚未完成，请先重启控制台以恢复本机配置。"}
            if self.running:
                return {"started": False, "message": "已有任务正在运行。"}
            if self._unsettled_workbuddy_startup():
                return {"started": False, "message": "原 WorkBuddy 进程仍待核对，暂不能启动新任务。"}

            task_id = uuid.uuid4().hex
            try:
                isolatable = {}
                if action == "workbuddy_loop":
                    settings = load_settings()
                    workbuddy = settings.get("workbuddy") or {}
                    from workbuddy_headless import (
                        preflight as headless_preflight,
                        workbuddy_dispatch_mode,
                        workbuddy_mode_enabled,
                    )
                    if workbuddy_dispatch_mode(workbuddy) == "headless":
                        if not workbuddy_mode_enabled(workbuddy):
                            raise ValueError("WorkBuddy 无头模式尚未启用，请在基础设置中开启。")
                        issue = headless_preflight(workbuddy)
                        if issue:
                            raise ValueError(issue)
                    elif not workbuddy.get("desktop_enabled") or client_path(str(workbuddy.get("executable") or "")) is None:
                        raise ValueError("WorkBuddy 联动未启用或客户端路径失效，请在基础设置核对本机配置。")
                    from workbuddy_bridge import WorkBuddyBridge
                    bridge = WorkBuddyBridge(self.root_dir, settings)
                    isolatable = bridge.isolatable_pauses(bridge.batches())
                TaskControl(self.root_dir).ensure_allowed_start(action, options, resume_task_id, isolatable=isolatable)
                binding = task_notification_binding(load_settings(), notification_target, self.root_dir)
                DingTalkState(self.root_dir).save_target(task_id, binding)
                source = "scheduler" if str(options.get("SCHEDULED_RUN", "")).lower() == "true" else "web"
                TaskControl(self.root_dir).register(task_id, action, options, actor or {"source": source}, load_settings(), resume=resume_task_id)
            except ValueError as error:
                return {"started": False, "message": str(error)}
            except Exception:
                return {"started": False, "message": "任务通知目标无法持久化，任务未启动；请检查本地数据目录。"}

            options = {**options, "AUTOMATION_TASK_ID": task_id}
            if resume_task_id:
                options["RESUME_STOPPED_TASK_ID"] = resume_task_id

            self.running = True
            self._task_id = task_id
            self.action = action
            self.started_at = datetime.now().isoformat(timespec="seconds")
            self.finished_at = ""
            self.success = None
            self.error = ""
            self.lines = []
            self._stop_requested = False
            self._last_action = action
            self._last_options = dict(options)
            try:
                self._run_log_path = str(new_run_log_path(action, self.root_dir))
                self._persist_state()
                self._thread = threading.Thread(
                    target=self._run,
                    args=(action, options, {"task_id": task_id, "started_at": self.started_at}),
                    name="approval-web-runner",
                    daemon=True,
                )
                self._thread.start()
            except Exception:
                self.running = False
                self.success = False
                self.error = "启动工作线程失败，未执行审批。"
                self._thread = None
                try:
                    registry = TaskControl(self.root_dir)
                    registry.finish(task_id, "failed")
                    if resume_task_id:
                        registry.release_unstarted_resume(resume_task_id)
                    self._persist_state()
                except Exception:
                    self.error += " 本地状态写入失败，请人工核对。"
                return {"started": False, "message": self.error}
            return {"started": True, "task_id": task_id, "message": f"已启动任务：{action}"}

    def begin_shutdown(self) -> bool:
        with self._lock:
            if (self._shutting_down or self.running or self._unsettled_workbuddy_startup()
                    or self._thread is not None and self._thread.is_alive()):
                return False
            self._shutting_down = True
            return True

    def cancel_shutdown(self) -> None:
        with self._lock:
            self._shutting_down = False

    def request_safe_stop(self, task_id: str, actor: dict[str, str]) -> dict[str, Any]:
        with self._lock:
            if not self.running or self._task_id != task_id:
                return {"requested": False, "message": "原任务已结束或已经切换，本次未停止任何任务。"}
            control = TaskControl(self.root_dir)
            task = control.get(task_id)
            if self.action not in STOPPABLE_ACTIONS:
                return {"requested": False, "message": "当前任务不支持安全停止。"}
            allowed = can_stop(task, actor, load_settings())
            AuditLogger.from_settings(load_settings(), self.root_dir).info(json.dumps({"event": "safe_stop_request", "task_id": task_id, "allowed": allowed, "actor": actor}, ensure_ascii=False))
            if not allowed:
                return {"requested": False, "message": "仅任务发起人或已配置管理员可在授权群停止此任务。"}
            accepted = control.request(task_id, actor)
            return {"requested": accepted, "message": "停止请求已受理，等待当前操作完成并核对；已保存结果不会撤销。" if accepted else "任务状态已变化，停止请求未生效。"}

    def control_status(self, task_id: str = "") -> dict[str, Any]:
        if not task_id:
            task_id = self._task_id
            if not task_id:
                state_path = self.root_dir / "data/logs/web_run_state.yaml"
                if state_path.exists():
                    task_id = str((yaml.safe_load(state_path.read_text(encoding="utf-8")) or {}).get("task_id") or "")
        if not task_id:
            return {}
        task = TaskControl(self.root_dir).get(task_id)
        if not task:
            return {}
        state = task["state"]
        if not self.running and state in {"running", "stop_requested"}:
            state = "needs_review"
        labels = {"running": "运行中", "stop_requested": "等待安全停止", "stopped": "已人工停止", "needs_review": "结果待核对", "completed": "已正常结束", "failed": "失败", "resuming": "已进入人工恢复"}
        label = labels.get(state, state)
        if state == "stopped" and (reason := task["details"].get("automatic_recovery_blocked")):
            label = f"自动接续暂停。{reason}"
        return {"task_id": task_id, "state": state, "label": label, "phase": task["phase"], "details": task["details"]}

    def resume_stopped_task(self, task_id: str) -> dict[str, Any]:
        task = TaskControl(self.root_dir).get(task_id)
        if not task or not TaskControl.can_resume(task["action"], task["state"], task["details"]):
            return {"started": False, "message": "仅可人工恢复明确已停止的任务。"}
        options = {key: value for key, value in task["options"].items() if key not in {"AUTOMATION_TASK_ID", "RESUME_STOPPED_TASK_ID"}}
        details = task["details"]
        if task["state"] == "needs_review":
            from workbuddy_bridge import WorkBuddyBridge
            bridge = WorkBuddyBridge(self.root_dir, load_settings())
            batch = bridge.review_batch(task)
            if not batch or not (bridge.batch_path(batch) / "result.xlsx").is_file():
                return {"started": False, "message": "旧批次没有可导入的结果，请先处置旧批次。"}
            details = {**details, "scope": sorted({item["input"]["试剂清单号"] for item in batch["items"]})}
        if "scope" in details:
            if not details.get("scope"):
                return {"started": False, "message": "原任务范围为空，无待恢复清单。"}
            options.update(TARGET_LIST_NUMBERS=",".join(details["scope"]), TARGET_LIST_NUMBER="", PROCESS_ALL_TODOS="false")
        elif not selected_lists(options) and task["phase"] not in BEFORE_SCOPE_PHASES:
            if (task["action"] == "suggestions" and details.get("current_list")
                    and str(options.get("PROCESS_ALL_TODOS", "")).lower() not in {"true", "1", "yes", "on"}):
                options.update(TARGET_LIST_NUMBERS=details["current_list"], TARGET_LIST_NUMBER="", PROCESS_ALL_TODOS="false")
            else:
                return {"started": False, "message": "原任务尚未记录可核对的清单范围，不能直接恢复。请人工核对后处理。"}
        target = DingTalkState(self.root_dir).load_target(task_id)
        return self.start(task["action"], options, actor={"source": "web"}, notification_target=target, resume_task_id=task_id)

    def stop(self) -> dict[str, Any]:
        with self._lock:
            if not self.running:
                return {"stopped": False, "message": "No automation task is running."}
            if self.action == "workbuddy_loop" and self._task_id:
                TaskControl(self.root_dir).record_details(self._task_id, operator_force_stop=True)
            self._stop_requested = True
            process = self._process

        self._terminate_process_tree(process)

        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout=10)
        stopped = not (thread and thread.is_alive())
        return {
            "stopped": stopped,
            "message": "Current automation task stopped." if stopped else "Stop requested; waiting for task cleanup.",
        }

    def status(self, *, light: bool = False) -> dict[str, Any]:
        result = self._status_snapshot(light=light)
        control = self.control_status()
        result["control"] = control
        if control:
            result["task_id"] = control["task_id"]
            if result["action"] in {"workbuddy_loop", "workbuddy_import"}:
                summary = result["summary"]
                verified = len(control["details"].get("verified_saved_keys", []))
                missing = verified - summary["write_success_count"]
                if missing > 0:
                    # The dashboard's log tail can omit saves from earlier batches.
                    for key in ("write_success_count", "suggestion_count", "api_write_success_count"):
                        summary[key] += missing
                    summary["api_write_attempt_count"] = max(verified, summary["api_write_attempt_count"] + missing)
            if control["state"] in {"stop_requested", "stopped", "needs_review"}:
                result["result_label"] = control["label"]
                result.setdefault("summary", {})["outcome"] = control["label"]
        return result

    def _status_snapshot(self, *, light: bool = False) -> dict[str, Any]:
        with self._lock:
            if not self.running and not self.action:
                return self._status_from_persisted_state(light=light)
            log_tail = self.lines[-160:]
            running = self.running
            success = self.success
            error = self.error
            if light:
                health = run_health(log_tail, success, error)
                summary = light_run_summary(
                    log_tail,
                    action=self.action,
                    options=self._last_options,
                    running=running,
                    success=success,
                    error=error,
                )
                return {
                    "running": running,
                    "action": self.action,
                    "action_label": action_label(self.action),
                    "started_at": self.started_at,
                    "finished_at": self.finished_at,
                    "success": success,
                    "error": error,
                    "result_label": result_label(running, success, error, health, action=self.action),
                    "result_health": health,
                    "run_log_path": self._run_log_path,
                    "current_list_number": current_approval_list_number(log_tail, self._last_options),
                    "summary": summary,
                    "log_tail": log_tail,
                    "workflow": workflow_summary(log_tail, running=running, success=success, error=error),
                }
            summary_lines = current_run_lines(self._run_log_path, fallback=self.lines)
            health = run_health(summary_lines, success, error)
            summary = run_summary(
                summary_lines,
                action=self.action,
                options=self._last_options,
                running=running,
                success=success,
                error=error,
                root_dir=self.root_dir,
            )
            return {
                "running": running,
                "action": self.action,
                "action_label": action_label(self.action),
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "success": success,
                "error": error,
                "result_label": result_label(running, success, error, health, action=self.action),
                "result_health": health,
                "run_log_path": self._run_log_path,
                "current_list_number": current_approval_list_number(summary_lines, self._last_options),
                "summary": summary,
                "log_tail": log_tail,
                "workflow": workflow_summary(log_tail, running=running, success=success, error=error),
            }

    def recover_workbuddy_on_startup(self) -> None:
        state_path = self.root_dir / "data" / "logs" / "web_run_state.yaml"
        if not state_path.is_file():
            return
        try:
            prior = yaml.safe_load(state_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return
        if not isinstance(prior, dict):
            return
        task_id = str(prior.get("task_id") or "")
        if prior.get("action") != "workbuddy_loop" or not prior.get("running") or not task_id:
            return
        control = TaskControl(self.root_dir)
        task = control.get(task_id)
        if not task.get("details", {}).get("automatic_recovery"):
            return
        with self._lock:
            if self.running:
                return
            from workbuddy_bridge import WorkBuddyBridge
            settings = load_settings()
            try:
                with WorkBuddyBridge(self.root_dir, settings).exclusive():
                    if worker_may_be_alive(control.get(task_id).get("details", {}).get("worker_pid")):
                        return
                    options = control.claim_workbuddy_restart(task_id, settings, before_scope=BEFORE_SCOPE_PHASES)
            except RuntimeError:
                return
            if options is None:
                return
            self.running = True
            self._task_id, self.action = task_id, "workbuddy_loop"
            self.started_at = str(prior.get("started_at") or datetime.now().isoformat(timespec="seconds"))
            self._last_action, self._last_options = self.action, options
            old_log = Path(str(prior.get("run_log_path") or "")).resolve()
            log_root = (self.root_dir / "data" / "logs" / "runs").resolve()
            self._run_log_path = str(old_log if old_log.is_relative_to(log_root) and old_log.is_file()
                                     else new_run_log_path(self.action, self.root_dir))
            self.lines = current_run_lines(self._run_log_path)[-160:]
            self._persist_state()
            self._thread = threading.Thread(target=self._run, args=(self.action, options, {
                "task_id": task_id, "started_at": self.started_at, "recovered": True}),
                name="approval-web-recovery", daemon=True)
            try:
                self._thread.start()
            except Exception:
                self.running = False
                self.success = False
                self.error = "自动恢复工作线程启动失败，请核对原任务。"
                control.finish(task_id, "stopped")
                self._persist_state()

    def _unsettled_workbuddy_startup(self) -> bool:
        state_path = self.root_dir / "data" / "logs" / "web_run_state.yaml"
        if not state_path.is_file():
            return False
        try:
            prior = yaml.safe_load(state_path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            return False
        if not isinstance(prior, dict) or prior.get("action") != "workbuddy_loop" or not prior.get("running"):
            return False
        task = TaskControl(self.root_dir).get(str(prior.get("task_id") or ""))
        details = task.get("details") or {}
        return bool(task.get("state") == "running" and details.get("automatic_recovery"))

    def _run(self, action: str, options: dict[str, str], task_context: dict[str, Any] | None = None) -> None:
        log_dir = self.root_dir / "data" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        aggregate_log_path = log_dir / "web_run_stdout.txt"
        rotate_aggregate_log(aggregate_log_path)
        run_log_path = Path(self._run_log_path) if self._run_log_path else new_run_log_path(action, self.root_dir)
        self._run_log_path = str(run_log_path)
        writer = LineBufferWriter(self.lines, [aggregate_log_path, run_log_path])
        memory_signature_before = memory_file_signature(self.root_dir) if action == "suggestions" else None

        try:
            if options.get("SCHEDULED_FALLBACK_REASON"):
                writer.write(f"[scheduler fallback] WorkBuddy unavailable before dispatch: {options['SCHEDULED_FALLBACK_REASON']}; running V1, AUTO_PASS=false.\n")
            replayed = bool((task_context or {}).get("recovered"))
            if action == "todo_export":
                clear_todo_task_cache(self.root_dir)
            writer.write(f"{datetime.now().isoformat(timespec='seconds')} START {action}\n")
            if replayed:
                writer.write("[workbuddy] Web UI 重启后接续原任务。\n")
            return_code = self._run_worker_process(action, options, writer)
            if action == "workbuddy_loop" and (return_code < 0 or return_code >= 0x80000000):
                with self._lock:
                    retry = None
                    if not self._stop_requested and options.get("AUTOMATION_TASK_ID"):
                        from workbuddy_bridge import WorkBuddyBridge
                        settings = load_settings()
                        with WorkBuddyBridge(self.root_dir, settings).exclusive():
                            retry = TaskControl(self.root_dir).claim_workbuddy_restart(
                                options["AUTOMATION_TASK_ID"], settings, before_scope=BEFORE_SCOPE_PHASES)
                if retry is not None:
                    replayed = True
                    writer.write(f"[workbuddy] 审批进程异常退出 ({return_code})，按原范围接续一次。\n")
                    writer.failure_reason = ""
                    return_code = self._run_worker_process(action, retry, writer)
                    if return_code < 0 or return_code >= 0x80000000:
                        TaskControl(self.root_dir).claim_workbuddy_restart(
                            options["AUTOMATION_TASK_ID"], load_settings(), before_scope=BEFORE_SCOPE_PHASES)
            control = TaskControl(self.root_dir).get((task_context or {}).get("task_id", "")) if (task_context or {}).get("task_id") else {}
            if return_code == SAFE_STOP_EXIT_CODE and control.get("state") == "stopped":
                success = None
                error = ""
                writer.write("[safe_stop] 已人工停止；已保存结果未撤销。\n")
            elif self._stop_requested:
                success = False
                error = "用户停止运行"
                writer.write(f"{datetime.now().isoformat(timespec='seconds')} STOPPED {action}\n")
            elif return_code == 0:
                failure_reason = writer.failure_reason or ("" if replayed else automation_failure_reason(self.lines))
                if failure_reason:
                    success = False
                    error = failure_reason
                    writer.write(
                        f"{datetime.now().isoformat(timespec='seconds')} END {action} WITH WARNINGS: "
                        f"{failure_reason}\n"
                    )
                else:
                    success = True
                    error = ""
                    writer.write(f"{datetime.now().isoformat(timespec='seconds')} END {action}\n")
            else:
                success = False
                error = f"Automation worker exited with code {return_code}"
                if action in {"workbuddy_loop", "workbuddy_prepare", "workbuddy_import"}:
                    error = next((line.removeprefix("Browser session failed: ") for line in reversed(self.lines)
                                  if line.startswith("Browser session failed: ")), error)
        except Exception as exc:  # noqa: BLE001 - surfaced in web UI for local operator diagnosis
            success = False
            error = str(exc)
            writer.write(traceback.format_exc())
        finally:
            writer.close()
            if (
                action == "suggestions"
                and success
                and memory_signature_before != memory_file_signature(self.root_dir)
            ):
                self._auto_upload_memory_after_success()
            result_context = dict(task_context or {})
            if result_context.get("task_id"):
                try:
                    registry = TaskControl(self.root_dir)
                    existing = registry.get(result_context["task_id"])
                    parent = options.get("RESUME_STOPPED_TASK_ID")
                    unstarted = existing.get("phase") in PRE_LOGIN_PHASES
                    if existing.get("details", {}).get("automatic_recovery") and existing.get("details", {}).get("operator_force_stop"):
                        registry.finish(result_context["task_id"], "stopped")
                    elif existing.get("state") != "stopped":
                        needs_review = (existing.get("state") == "stop_requested" or (parent and not unstarted)
                                        or existing.get("details", {}).get("workbuddy_result_expired"))
                        registry.finish(result_context["task_id"], "completed" if success else "needs_review" if needs_review else "failed")
                        if success is False and parent and unstarted:
                            registry.release_unstarted_resume(parent)
                    result_context["control"] = registry.get(result_context["task_id"])
                except Exception:
                    success = False
                    error = "任务控制状态无法核对，请人工检查；不会自动恢复。"
            try:
                result_context["approval"] = approval_summary(self.root_dir)
                result_context["review_queue"] = review_queue_summary(self.root_dir)
            except Exception:
                result_context["approval"] = {}
                result_context["review_queue"] = {}
            finished_at = datetime.now().isoformat(timespec="seconds")
            task = result_context.get("control") or {}
            actor = task.get("actor") or {}
            if (action in {"suggestions", "workbuddy_loop"} and task.get("task_id")
                    and actor.get("source") == "dingtalk" and actor.get("conversation_type") == "2"
                    and actor.get("conversation_id")):
                try:
                    TaskControl(self.root_dir).record_details(task["task_id"], readonly_results={
                        **(task.get("details", {}).get("readonly_results") or {}),
                        "finished_at": finished_at,
                    })
                except Exception:
                    import logging
                    logging.getLogger(__name__).warning("Could not save read-only approval summary")
            with self._lock:
                self.running = False
                self.finished_at = finished_at
                self.success = success
                self.error = error
                self._persist_state()
            self._notify_completion_callbacks(action=action, success=success, error=error, options=options)
            self._notify_task_result(action=action, success=success, error=error,
                                     task_context={**result_context, "finished_at": finished_at,
                                                   "run_log_path": str(run_log_path)})

    def add_completion_callback(self, callback: Callable[..., None]) -> None:
        with self._lock:
            if callback not in self._completion_callbacks:
                self._completion_callbacks.append(callback)

    def _notify_completion_callbacks(
        self,
        *,
        action: str,
        success: bool,
        error: str,
        options: dict[str, str],
    ) -> None:
        with self._lock:
            callbacks = list(self._completion_callbacks)
        for callback in callbacks:
            try:
                callback(action=action, success=success, error=error, options=dict(options))
            except Exception as exc:  # noqa: BLE001 - callbacks must not block automation cleanup
                self._record_notification_failure(f"Automation completion callback failed: {exc}")

    def _persist_state(self) -> None:
        state_path = self.root_dir / "data" / "logs" / "web_run_state.yaml"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        log_tail = [repair_display_text(line) for line in self.lines[-160:]]
        payload = {
            "running": self.running,
            "action": self.action,
            "action_label": action_label(self.action),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "success": self.success,
            "error": repair_display_text(self.error),
            "run_log_path": self._run_log_path,
            "options": dict(self._last_options),
            "task_id": self._task_id,
            "log_tail": log_tail,
        }
        atomic_write_text(
            state_path,
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False),
        )

    def _status_from_persisted_state(self, *, light: bool = False) -> dict[str, Any]:
        state_path = self.root_dir / "data" / "logs" / "web_run_state.yaml"
        if not state_path.exists():
            return {
                "running": False,
                "action": "",
                "action_label": "",
                "started_at": "",
                "finished_at": "",
                "success": None,
                "error": "",
                "result_label": "未运行",
                "run_log_path": "",
                "current_list_number": "",
                "summary": {},
                "log_tail": [],
                "workflow": workflow_summary([], running=False, success=None, error=""),
            }
        try:
            with state_path.open("r", encoding="utf-8") as file:
                payload = yaml.safe_load(file) or {}
        except Exception:
            payload = {}
        log_tail = [repair_display_text(line) for line in (payload.get("log_tail") or [])]
        run_log_path = str(payload.get("run_log_path") or "")
        success = payload.get("success")
        error = repair_display_text(payload.get("error") or "")
        action = str(payload.get("action") or "")
        if light:
            health = run_health(log_tail, success, error)
            summary = light_run_summary(
                log_tail,
                action=action,
                options=payload.get("options") or {},
                running=False,
                success=success,
                error=error,
            )
            return {
                "running": False,
                "action": action,
                "action_label": action_label(action),
                "started_at": str(payload.get("started_at") or ""),
                "finished_at": str(payload.get("finished_at") or ""),
                "success": success,
                "error": error,
                "result_label": result_label(False, success, error, health, action=action),
                "result_health": health,
                "run_log_path": run_log_path,
                "current_list_number": current_approval_list_number(log_tail, payload.get("options") or {}),
                "summary": summary,
                "log_tail": log_tail,
                "workflow": workflow_summary(log_tail, running=False, success=success, error=error),
            }
        summary_lines = current_run_lines(run_log_path, fallback=log_tail)
        health = run_health(summary_lines, success, error)
        summary = run_summary(
            summary_lines,
            action=action,
            options=payload.get("options") or {},
            running=False,
            success=success,
            error=error,
            root_dir=self.root_dir,
        )
        return {
            "running": False,
            "action": action,
            "action_label": action_label(action),
            "started_at": str(payload.get("started_at") or ""),
            "finished_at": str(payload.get("finished_at") or ""),
            "success": success,
            "error": error,
            "result_label": result_label(False, success, error, health, action=action),
            "result_health": health,
            "run_log_path": run_log_path,
            "current_list_number": current_approval_list_number(summary_lines, payload.get("options") or {}),
            "summary": summary,
            "log_tail": log_tail,
            "workflow": workflow_summary(log_tail, running=False, success=success, error=error),
        }

    def _run_worker_process(self, action: str, options: dict[str, str], writer: LineBufferWriter) -> int:
        env = os.environ.copy()
        env.pop("WORKBUDDY_MANUAL_ROWS", None)
        overrides = self._env_overrides(options)
        for key, value in overrides.items():
            if value == "":
                env.pop(key, None)
            else:
                env[key] = value
        env.setdefault("PYTHONIOENCODING", "utf-8")
        env.setdefault("PYTHONUTF8", "1")

        with self._lock:
            if self._stop_requested:
                return 130
            tracked = action == "workbuddy_loop" and options.get("AUTOMATION_TASK_ID")
            if tracked:
                TaskControl(self.root_dir).record_details(tracked, worker_pid=None, worker_launching=True)
            popen_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 0
                popen_kwargs["startupinfo"] = startupinfo
                popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)

            process = subprocess.Popen(
                [sys.executable, "-u", "-m", "automation_worker", action],
                cwd=str(SOURCE_ROOT / "src"),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                **popen_kwargs,
            )
            job_handle = self._assign_windows_kill_on_close_job(process)
            self._process = process
            if self._stop_requested:
                self._terminate_process_tree(process)
        try:
            if tracked:
                try:
                    TaskControl(self.root_dir).record_details(tracked, worker_pid=process.pid, worker_launching=False)
                except Exception:
                    self._terminate_process_tree(process)
                    raise
            assert process.stdout is not None
            for line in process.stdout:
                writer.write(line)
            return process.wait()
        finally:
            self._close_windows_job_handle(job_handle)
            with self._lock:
                self._process = None

    @staticmethod
    def _assign_windows_kill_on_close_job(process: subprocess.Popen[str]) -> int | None:
        if os.name != "nt":
            return None
        try:
            kernel32 = ctypes.windll.kernel32
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return None

            class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("PerProcessUserTimeLimit", ctypes.c_int64),
                    ("PerJobUserTimeLimit", ctypes.c_int64),
                    ("LimitFlags", ctypes.c_uint32),
                    ("MinimumWorkingSetSize", ctypes.c_size_t),
                    ("MaximumWorkingSetSize", ctypes.c_size_t),
                    ("ActiveProcessLimit", ctypes.c_uint32),
                    ("Affinity", ctypes.c_size_t),
                    ("PriorityClass", ctypes.c_uint32),
                    ("SchedulingClass", ctypes.c_uint32),
                ]

            class IO_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("ReadOperationCount", ctypes.c_uint64),
                    ("WriteOperationCount", ctypes.c_uint64),
                    ("OtherOperationCount", ctypes.c_uint64),
                    ("ReadTransferCount", ctypes.c_uint64),
                    ("WriteTransferCount", ctypes.c_uint64),
                    ("OtherTransferCount", ctypes.c_uint64),
                ]

            class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
                _fields_ = [
                    ("BasicLimitInformation", JOBOBJECT_BASIC_LIMIT_INFORMATION),
                    ("IoInfo", IO_COUNTERS),
                    ("ProcessMemoryLimit", ctypes.c_size_t),
                    ("JobMemoryLimit", ctypes.c_size_t),
                    ("PeakProcessMemoryUsed", ctypes.c_size_t),
                    ("PeakJobMemoryUsed", ctypes.c_size_t),
                ]

            info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = 0x00002000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            if not kernel32.SetInformationJobObject(
                job,
                9,  # JobObjectExtendedLimitInformation
                ctypes.byref(info),
                ctypes.sizeof(info),
            ):
                kernel32.CloseHandle(job)
                return None
            if not kernel32.AssignProcessToJobObject(job, int(process._handle)):  # noqa: SLF001 - Windows handle
                kernel32.CloseHandle(job)
                return None
            return int(job)
        except Exception:
            return None

    @staticmethod
    def _close_windows_job_handle(job_handle: int | None) -> None:
        if os.name != "nt" or not job_handle:
            return
        try:
            ctypes.windll.kernel32.CloseHandle(job_handle)
        except Exception:
            return

    @staticmethod
    def _terminate_process_tree(process: subprocess.Popen[str] | None) -> None:
        if process is None or process.poll() is not None:
            return
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=3)

    def _env_overrides(self, options: dict[str, str]) -> dict[str, str]:
        allowed_keys = {
            "TARGET_LIST_NUMBER",
            "PROCESS_ALL_TODOS",
            "PROCESS_ALL_TODOS_MAX",
            "TARGET_LIST_NUMBERS",
            "APPROVAL_WRITE_MODE",
            "APPROVAL_WRITE_MIN_CONFIDENCE",
            "AUTO_PASS",
            "SCHEDULED_RUN",
            "SCHEDULED_SKIP_MANUAL_REVIEW_LISTS",
            "APPROVAL_PIPELINE_VERSION",
            "FREEZE_TODO_SCOPE",
            "AUTOMATION_TASK_ID",
            "RESUME_STOPPED_TASK_ID",
            "ERP_WRITE_BACKEND",
            "APPROVAL_WRITE_BATCH_SIZE",
            "WORKBUDDY_BATCH_SIZE",
            "WORKBUDDY_REJUDGMENT_REQUEST_ID",
            "WORKBUDDY_MANUAL_ROWS",
            "WORKBUDDY_AUTO_PASS",
            "WORKBUDDY_RESULT_TIMEOUT_SECONDS",
            "WORKBUDDY_CANARY_BATCH",
        }
        return {
            key: value
            for key, value in options.items()
            if key in allowed_keys and value is not None
        }

    def _notify_task_result(self, *, action: str, success: bool, error: str,
                            task_context: dict[str, Any] | None = None) -> None:
        task_id = (task_context or {}).get("task_id")
        try:
            settings = load_settings()
            load_dotenv(ENV_PATH)
            run_lines = current_run_lines((task_context or {}).get("run_log_path", "")) if action == "workbuddy_loop" else []
            review_queue_data = task_context["review_queue"] if task_context and "review_queue" in task_context else review_queue_summary(self.root_dir, per_page=100)
            batch_dir = ((settings or {}).get("workbuddy") or {}).get("batch_dir")
            if action == "workbuddy_loop":
                if not (task_context and (task_context.get("control") or {}).get("state") == "stopped"):
                    from dingtalk_notifier import WORKBUDDY_BATCH_ID_RE
                    from workbuddy_reconciliation import refresh_notification
                    batch_ids = {match for line in run_lines for match in WORKBUDDY_BATCH_ID_RE.findall(line)}
                    refresh_notification(self.root_dir, settings, batch_ids)
                unapproved_items = workbuddy_unapproved_items(self.root_dir, run_lines, batch_dir=batch_dir)
            elif action == "suggestions":
                unapproved_items = review_queue_unapproved_items(review_queue_data)
            else:
                unapproved_items = None
            message = build_task_result_message(
                action=action,
                success=success,
                started_at=(task_context or {}).get("started_at", self.started_at),
                finished_at=(task_context or {}).get("finished_at", self.finished_at),
                error=error,
                workbuddy_issues=workbuddy_notification_issues(run_lines) if action == "workbuddy_loop" else None,
                unapproved_items=unapproved_items,
                approval=task_context["approval"] if task_context and "approval" in task_context else approval_summary(self.root_dir),
                review_queue=review_queue_data,
                stopped=bool(task_context and (task_context.get("control") or {}).get("state") == "stopped"),
                stop_details={**(((task_context or {}).get("control") or {}).get("details") or {}),
                    "task_id": task_id or "", "phase": ((task_context or {}).get("control") or {}).get("phase", "")},
            )
            binding = DingTalkState(self.root_dir).load_target(task_id) if task_id else None
            result = send_task_result_notification(settings, message, root_dir=self.root_dir, binding=binding)
            for warning in result.get("warnings") or []:
                self._record_result_notification_failure(f"DingTalk notification warning: {warning}", task_id)
            if result.get("sent") or result.get("skipped"):
                return
            self._record_result_notification_failure(f"DingTalk notification failed: {result.get('error') or result}", task_id)
        except Exception as exc:  # noqa: BLE001 - notification must not block automation
            self._record_result_notification_failure(f"DingTalk notification failed: {exc}", task_id)

    def _record_result_notification_failure(self, message: str, task_id: str | None) -> None:
        with self._lock:
            if task_id and task_id != self._task_id:
                with contextlib.suppress(Exception):
                    AuditLogger.from_settings(load_settings(), self.root_dir).warning(json.dumps(
                        {"event": "task_notification_failure", "task_id": task_id, "detail": message}, ensure_ascii=False))
                return
            self._record_notification_failure(message)

    def _auto_upload_memory_after_success(self) -> None:
        try:
            result = auto_upload_memory_if_configured(self.root_dir)
            if result.get("skipped"):
                return
            message = result.get("message") or "试剂记忆库自动上传完成。"
            self._record_notification_failure(f"Memory sync: {message}")
        except Exception as exc:  # noqa: BLE001 - memory sync must not block automation cleanup
            try:
                service = memory_sync_service(self.root_dir)
                service.update_state(last_error=f"自动上传失败：{exc}")
            except Exception:
                pass
            self._record_notification_failure(f"Memory sync auto upload failed: {exc}")

    def _record_notification_failure(self, message: str) -> None:
        self.lines.append(message)
        aggregate_log_path = self.root_dir / "data" / "logs" / "web_run_stdout.txt"
        for path in [aggregate_log_path, Path(self._run_log_path) if self._run_log_path else None]:
            if path is None:
                continue
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("a", encoding="utf-8") as file:
                    file.write(message + "\n")
            except OSError:
                pass
        self._persist_state()


def rotate_aggregate_log(path: Path, *, max_bytes: int = 10 * 1024 * 1024) -> bool:
    try:
        if not path.exists() or path.stat().st_size <= max_bytes:
            return False
        backup = path.with_name(f"{path.stem}.prev{path.suffix}")
        os.replace(path, backup)
        return True
    except OSError:
        return False


def new_run_log_path(action: str, root_dir: Path = ROOT_DIR) -> Path:
    safe_action = "".join(char if char.isalnum() or char in {"-", "_"} else "_" for char in str(action or "run"))
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    return root_dir / "data" / "logs" / "runs" / f"{stamp}_{safe_action}.log"


def current_run_lines(run_log_path: str | Path | None, *, fallback: list[str] | None = None) -> list[str]:
    if run_log_path:
        try:
            path = Path(run_log_path)
            if path.exists():
                return [repair_display_text(line.rstrip("\n")) for line in path.read_text(encoding="utf-8", errors="replace").splitlines()]
        except OSError:
            pass
    return [repair_display_text(line) for line in (fallback or [])]


def memory_file_signature(root_dir: Path = ROOT_DIR) -> tuple[bool, int, int]:
    try:
        memory = ReagentMemory.from_settings(load_settings(), root_dir)
        path = memory.path
        if not path.exists():
            return (False, 0, 0)
        stat = path.stat()
        return (True, int(stat.st_size), int(stat.st_mtime_ns))
    except OSError:
        return (False, 0, 0)


def run_summary(
    lines: list[str],
    *,
    action: str,
    options: dict[str, Any] | None,
    running: bool,
    success: bool | None,
    error: str,
    root_dir: Path = ROOT_DIR,
) -> dict[str, Any]:
    todo = todo_tasks_summary(root_dir)
    return build_run_summary(
        lines,
        action=action,
        options=options,
        running=running,
        success=success,
        error=error,
        todo_count=int(todo.get("rows") or 0),
    )


@contextlib.contextmanager
def temporary_env(overrides: dict[str, str]) -> Iterator[None]:
    previous = {key: os.environ.get(key) for key in overrides}
    try:
        for key, value in overrides.items():
            if value == "":
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in previous.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


def is_downloadable_artifact(path: Path) -> bool:
    return (path.suffix.lower() in {".xlsx", ".png", ".html", ".txt"}
            and path.name.lower() != "web_run_stdout.txt"
            and "backup" not in path.name.lower())


def artifact_summary(root_dir: Path = ROOT_DIR) -> list[dict[str, Any]]:
    log_dir = root_dir / "data" / "logs"
    if not log_dir.exists():
        return []
    artifacts = []
    for path in sorted(log_dir.iterdir(), key=lambda item: item.stat().st_mtime, reverse=True):
        if not path.is_file() or not is_downloadable_artifact(path):
            continue
        stat = path.stat()
        if stat.st_size > 20 * 1024 * 1024:
            continue
        artifacts.append(
            {
                "name": path.name,
                "size": stat.st_size,
                "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                "download_url": f"/artifacts/{path.name}",
            }
        )
    return artifacts[:24]






def file_signature(path: Path) -> tuple[bool, int, int]:
    try:
        stat = path.stat()
    except OSError:
        return (False, 0, 0)
    return (True, int(stat.st_size), int(stat.st_mtime_ns))


def cached_file_payload(cache_name: str, path: Path, loader: Callable[[], Any]) -> Any:
    signature = file_signature(path)
    key = (cache_name, str(path))
    with _FILE_CACHE_LOCK:
        cached = _FILE_CACHE.get(key)
        if cached and cached[0] == signature:
            return cached[1]
    payload = loader()
    with _FILE_CACHE_LOCK:
        _FILE_CACHE[key] = (signature, payload)
    return payload


def approval_summary(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    path = root_dir / "data" / "logs" / "approval_suggestions.xlsx"
    if not path.exists():
        return {"exists": False, "rows": 0, "categories": {}, "manual_review": 0, "preview": []}

    try:
        frame = pd.read_excel(path, dtype=str).fillna("")
    except Exception as exc:  # noqa: BLE001
        return {"exists": True, "error": str(exc), "rows": 0, "categories": {}, "manual_review": 0, "preview": []}

    category_column = "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"
    manual_column = "\u9700\u4eba\u5de5\u590d\u6838"
    categories = frame[category_column].value_counts().to_dict() if category_column in frame.columns else {}
    manual_review = 0
    if manual_column in frame.columns:
        manual_review = int(frame[manual_column].astype(str).str.lower().isin(["true", "1", "yes"]).sum())

    preview_columns = [
        "\u5e8f\u53f7",
        "\u8bd5\u5242\u540d\u79f0",
        "CAS\u53f7",
        "\u6807\u51c6\u5316\u540d\u79f0",
        "\u67e5\u8be2\u6765\u6e90",
        "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b",
        "\u7f6e\u4fe1\u5ea6",
        "\u9700\u4eba\u5de5\u590d\u6838",
    ]
    present_columns = [column for column in preview_columns if column in frame.columns]
    preview = frame[present_columns].head(12).to_dict(orient="records") if present_columns else []

    return {
        "exists": True,
        "rows": int(len(frame)),
        "categories": categories,
        "manual_review": manual_review,
        "preview": preview,
        "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
    }


def todo_tasks_summary(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    json_path = root_dir / "data" / "logs" / "todo_tasks.json"
    if json_path.exists():
        try:
            return cached_file_payload("todo_tasks_json", json_path, lambda: build_todo_tasks_json_payload(json_path))
        except Exception:
            pass

    path = root_dir / "data" / "logs" / "todo_tasks.xlsx"
    if not path.exists():
        return {"exists": False, "rows": 0, "tasks": [], "modified": ""}

    try:
        return cached_file_payload("todo_tasks_xlsx", path, lambda: build_todo_tasks_excel_payload(path))
    except Exception as exc:  # noqa: BLE001
        return {"exists": True, "error": str(exc), "rows": 0, "tasks": [], "modified": ""}


def build_todo_tasks_json_payload(json_path: Path) -> dict[str, Any]:
    rows = json.loads(json_path.read_text(encoding="utf-8"))
    if isinstance(rows, dict):
        rows = rows.get("tasks", [])
    tasks = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue
        list_number = normalize_todo_list_number(first_dict_value(row, ["试剂清单号", "清单号", "list_number"]))
        if not list_number:
            continue
        tasks.append(
            {
                "list_number": list_number,
                "customer_id": first_dict_value(row, ["客户编号", "customer_id"]),
                "customer_name": first_dict_value(row, ["客户名称", "customer_name"]),
                "progress": first_dict_value(row, ["技术审批进度", "progress"]),
                "status": first_dict_value(row, ["技术审批状态", "状态", "status"]),
                "salesman": first_dict_value(row, ["业务员", "salesman"]),
                "applicant": first_dict_value(row, ["申请人", "applicant"]),
                "contact": first_dict_value(row, ["联系人", "contact"]),
            }
        )
    return {
        "exists": True,
        "rows": int(len(tasks)),
        "tasks": tasks,
        "modified": datetime.fromtimestamp(json_path.stat().st_mtime).isoformat(timespec="seconds"),
    }


def build_todo_tasks_excel_payload(path: Path) -> dict[str, Any]:
    frame = pd.read_excel(path, dtype=str).fillna("")

    def first_existing(row: pd.Series, columns: list[str]) -> str:
        for column in columns:
            if column in row.index:
                value = repair_display_text(row.get(column, "")).strip()
                if value:
                    return value
        return ""

    tasks = []
    for _, row in frame.iterrows():
        list_number = normalize_todo_list_number(first_existing(row, ["试剂清单号", "清单号", "list_number"]))
        if not list_number:
            continue
        tasks.append(
            {
                "list_number": list_number,
                "customer_id": first_existing(row, ["客户编号"]),
                "customer_name": first_existing(row, ["客户名称"]),
                "progress": first_existing(row, ["技术审批进度"]),
                "status": first_existing(row, ["技术审批状态", "状态"]),
                "salesman": first_existing(row, ["业务员"]),
                "applicant": first_existing(row, ["申请人"]),
                "contact": first_existing(row, ["联系人"]),
            }
        )

    return {
        "exists": True,
        "rows": int(len(tasks)),
        "tasks": tasks,
        "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
    }


def first_dict_value(row: dict[str, Any], keys: list[str]) -> str:
    for key in keys:
        value = str(row.get(key, "")).strip()
        if value:
            return value
    return ""


def clear_todo_task_cache(root_dir: Path = ROOT_DIR) -> None:
    for path in (
        TODO_TASKS_PATH if root_dir == ROOT_DIR else root_dir / "data" / "logs" / "todo_tasks.xlsx",
        TODO_TASKS_JSON_PATH if root_dir == ROOT_DIR else root_dir / "data" / "logs" / "todo_tasks.json",
    ):
        try:
            path.unlink(missing_ok=True)
        except OSError as error:
            print(f"Could not clear old todo cache {path}: {error}")


def review_queue_summary(
    root_dir: Path = ROOT_DIR,
    *,
    page: int = 1,
    per_page: int = 20,
    list_number: str = "",
    sort_direction: str = "desc",
) -> dict[str, Any]:
    path = root_dir / "data" / "review_queue.xlsx"
    from review_queue_storage import recover_review_queue
    try:
        recover_review_queue(path)
    except Exception as exc:
        return {"exists": True, "error": str(exc), "rows": 0, "pending": 0, "preview": [], "list_numbers": []}
    if not path.exists():
        return {"exists": False, "rows": 0, "pending": 0, "preview": [], "list_numbers": []}

    try:
        payload = cached_file_payload("review_queue", path, lambda: build_review_queue_payload(path))
    except Exception as exc:  # noqa: BLE001
        return {"exists": True, "error": str(exc), "rows": 0, "pending": 0, "preview": [], "list_numbers": []}

    rows = list(payload.get("pending_rows") or [])
    if list_number:
        rows = [row for row in rows if str(row.get("list_number") or "") == list_number]
    reverse = sort_direction != "asc"
    rows.sort(key=lambda row: DateSortKey.from_text(str(row.get("timestamp") or "")), reverse=reverse)
    page = max(1, int(page or 1))
    per_page = max(1, min(100, int(per_page or 20)))
    total = len(rows)
    pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, pages)
    start = (page - 1) * per_page
    preview = rows[start : start + per_page]

    return {
        "exists": True,
        "rows": int(payload.get("rows") or 0),
        "pending": int(payload.get("pending") or 0),
        "filtered": total,
        "page": page,
        "per_page": per_page,
        "pages": pages,
        "preview": preview,
        "list_numbers": payload.get("list_numbers") or [],
        "modified": payload.get("modified") or "",
    }


@dataclass(frozen=True)
class DateSortKey:
    value: float

    @classmethod
    def from_text(cls, value: str) -> "DateSortKey":
        parsed = pd.to_datetime(value, errors="coerce")
        if pd.isna(parsed):
            return cls(0.0)
        return cls(float(parsed.timestamp()))

    def __lt__(self, other: "DateSortKey") -> bool:
        return self.value < other.value


def build_review_queue_payload(path: Path) -> dict[str, Any]:
    from review_queue_storage import recover_review_queue
    recover_review_queue(path)
    frame = canonicalize_review_queue_columns(pd.read_excel(path, dtype=str).fillna(""))
    migrate_pending_review_reasons(path, frame=frame)
    settings = load_settings()

    def first_existing(row: pd.Series, columns: list[str]) -> str:
        for column in columns:
            if column in row.index:
                value = str(row.get(column, "")).strip()
                if value:
                    return value
        return ""

    status_column = next((column for column in ("status", "状态", "处理状态") if column in frame.columns), "")
    if status_column:
        normalized = frame[status_column].astype(str).str.strip().str.lower()
        pending_frame = frame[normalized.isin(BLOCKING_REVIEW_STATUSES)].copy()
    else:
        pending_frame = frame.copy()

    def compact_reason(value: str, limit: int = 260) -> str:
        text = " ".join(str(value or "").split())
        if len(text) <= limit:
            return text
        return text[:limit].rstrip() + "..."

    def natural_reason(value: str) -> str:
        text = " ".join(str(value or "").split())
        lowered = text.lower()
        if not text:
            return "缺少足够可信的物性证据，需要人工确认后再写入网页。"
        if "duplicate search url" in lowered:
            return "检索到的网页与其他试剂重复，可能没有匹配到当前试剂的专属页面，需要人工确认检索结果。"
        if "chemsrc" in lowered and "chemicalbook" in lowered and ("失败" in text or "无有效结果" in text):
            return "官方化学数据源未查到可信结果，需要人工核对清洗名称、CAS 或补充 SDS。"
        if "lookup failed" in lowered or "query failed" in lowered or "查询失败" in text:
            return "化学资料查询失败，需要人工确认试剂名称、CAS 号或补充可靠资料来源。"
        if "similarity" in lowered or "relevance" in lowered or "相似" in text:
            return "检索结果与当前试剂名称相似度不足，可能不是同一种试剂，需要人工确认。"
        if "confidence" in lowered or "置信度" in text:
            return "规则判定置信度不足，需要人工复核后再决定物化特性。"
        if "llm" in lowered or "大模型" in text:
            return "大模型整理出的物性信息不够明确，需要人工复核证据。"
        if "pubchem cid" in lowered or "molecularformula" in lowered or "iupacname" in lowered:
            return "查询到了化学资料，但资料没有被规则稳定归类，需要人工核对物性证据后再处理。"
        if "缺少" in text or "无足够" in text or "证据" in text:
            return "缺少足够可信的物性证据，需要人工确认后再写入网页。"
        return compact_reason(text)

    def sort_value(row: pd.Series) -> pd.Timestamp:
        raw_time = first_existing(row, ["timestamp", "时间"])
        parsed = pd.to_datetime(raw_time, errors="coerce")
        if pd.isna(parsed):
            return pd.Timestamp.min
        return parsed

    if not pending_frame.empty:
        pending_frame["_sort_time"] = pending_frame.apply(sort_value, axis=1)
        pending_frame["_list_number"] = pending_frame.apply(
            lambda row: first_existing(row, ["试剂清单号", "当前清单号", "清单号", "list_number"]),
            axis=1,
        )
        pending_frame["_reagent_name"] = pending_frame.apply(
            lambda row: first_existing(row, ["试剂名称", "chemical_name", "reagent_name"]),
            axis=1,
        )
        pending_frame["_cas"] = pending_frame.apply(lambda row: first_existing(row, ["cas", "CAS号"]), axis=1)
        pending_frame["_standard_name"] = pending_frame.apply(
            lambda row: first_existing(row, ["standard_name", "标准化名称"]),
            axis=1,
        )
        pending_frame["_review_key"] = (
            pending_frame["_list_number"].astype(str)
            + "|"
            + pending_frame["_cas"].astype(str)
            + "|"
            + pending_frame["_reagent_name"].astype(str)
            + "|"
            + pending_frame["_standard_name"].astype(str)
        )
        pending_frame = (
            pending_frame.sort_values("_sort_time", ascending=True)
            .drop_duplicates("_review_key", keep="last")
            .sort_values("_sort_time", ascending=False)
        )

    list_numbers = []
    if not pending_frame.empty and "_list_number" in pending_frame.columns:
        list_numbers = sorted(value for value in pending_frame["_list_number"].dropna().astype(str).unique() if value)

    preview: list[dict[str, str]] = []
    for _, row in pending_frame.iterrows():
        reason = first_existing(row, ["reason", "原因", "复核原因", "manual_review_reason"])
        display_summary = review_display_summary_from_row(row, reason=reason)
        review_kind = str(display_summary.get("review_kind") or first_existing(row, ["review_kind"])).strip()
        write_verification = review_kind == "erp_write_verification"
        suggested_category = first_existing(row, ["suggested_category"])
        mapped_suggested_category = to_erp_property(suggested_category, settings) or suggested_category
        preview.append(
            {
                "review_key": first_existing(row, ["_review_key"]),
                "timestamp": first_existing(row, ["timestamp", "时间"]),
                "list_number": first_existing(row, ["试剂清单号", "当前清单号", "清单号", "list_number"]),
                "sequence": first_existing(row, ["序号", "sequence", "index"]),
                "reagent_name": first_existing(row, ["试剂名称", "chemical_name", "reagent_name"]),
                "cas": first_existing(row, ["cas", "CAS号"]),
                "candidate_cas": first_existing(row, ["candidate_cas", "网页候选CAS"]),
                "standard_name": first_existing(row, ["standard_name", "标准化名称"]),
                "cleaned_name": first_existing(row, ["cleaned_name", "清洗后名称"]),
                "specification": first_existing(row, ["specification", "规格"]),
                "unit": first_existing(row, ["unit", "规格单位"]),
                "reason": display_summary["display_reason"] if write_verification else natural_reason(reason),
                "reason_full": first_existing(row, ["reason_raw", "write_failure_reason"]) or reason,
                "status": first_existing(row, ["status", "状态", "处理状态"]) or "pending",
                "suggested_category": mapped_suggested_category,
                "classification_confidence": first_existing(row, ["classification_confidence"]),
                "property_summary": first_existing(row, ["property_summary"]),
                "evidence_source_type": first_existing(row, ["evidence_source_type"]),
                "source_confidence": first_existing(row, ["source_confidence"]),
                "llm_confidence": first_existing(row, ["llm_confidence"]),
                "evidence_quality": first_existing(row, ["evidence_quality"]),
                "source_url": first_existing(row, ["source_url"]),
                "source_evidence_items": first_existing(row, ["source_evidence_items"]),
                "property_enrichment": first_existing(row, ["property_enrichment"]),
                "matched_rule_ids": first_existing(row, ["matched_rule_ids"]),
                "rule_version": first_existing(row, ["rule_version"]),
                "flash_point": first_existing(row, ["flash_point"]),
                "boiling_point": first_existing(row, ["boiling_point"]),
                "toxicity": first_existing(row, ["toxicity"]),
                "corrosive": first_existing(row, ["corrosive"]),
                "oxidizing": first_existing(row, ["oxidizing"]),
                "flammable": first_existing(row, ["flammable"]),
                "water_reactive": first_existing(row, ["water_reactive"]),
                "explosive_risk": first_existing(row, ["explosive_risk"]),
                "used_llm_knowledge_fallback": first_existing(row, ["used_llm_knowledge_fallback"]),
                "used_llm_rule_fallback": first_existing(row, ["used_llm_rule_fallback"]),
                "used_llm_manual_review_advice": first_existing(row, ["used_llm_manual_review_advice"]),
                "llm_rule_confidence": first_existing(row, ["llm_rule_confidence"]),
                "llm_rule_reason": first_existing(row, ["llm_rule_reason"]),
                "llm_rule_matched_rule": first_existing(row, ["llm_rule_matched_rule"]),
                "llm_rule_evidence_type": first_existing(row, ["llm_rule_evidence_type"]),
                "llm_rule_must_manual_review": first_existing(row, ["llm_rule_must_manual_review"]),
                "llm_advisory_category": first_existing(row, ["llm_advisory_category"]),
                "llm_advisory_summary_cn": first_existing(row, ["llm_advisory_summary_cn"]),
                "llm_advisory_reason_cn": first_existing(row, ["llm_advisory_reason_cn"]),
                "llm_advisory_rule_cn": first_existing(row, ["llm_advisory_rule_cn"]),
                "llm_advisory_uncertainties_cn": first_existing(row, ["llm_advisory_uncertainties_cn"]),
                "llm_advisory_confidence": first_existing(row, ["llm_advisory_confidence"]),
                "llm_advisory_evidence_basis": first_existing(row, ["llm_advisory_evidence_basis"]),
                "llm_advisory_only": first_existing(row, ["llm_advisory_only"]),
                "llm_advisory_high_risk": first_existing(row, ["llm_advisory_high_risk"]),
                "llm_model": first_existing(row, ["llm_model"]),
                "llm_provider": first_existing(row, ["llm_provider"]),
                "llm_generated_at": first_existing(row, ["llm_generated_at"]),
                "llm_rules_fingerprint": first_existing(row, ["llm_rules_fingerprint"]),
                "review_advice": first_existing(row, ["review_advice"]),
                "original_erp_cas": first_existing(row, ["original_erp_cas"]),
                "corrected_cas": first_existing(row, ["corrected_cas"]),
                "cas_name_conflict": first_existing(row, ["cas_name_conflict"]),
                "cas_correction_candidate": first_existing(row, ["cas_correction_candidate"]),
                "cas_correction_applied": first_existing(row, ["cas_correction_applied"]),
                "cas_correction_reason": first_existing(row, ["cas_correction_reason"]),
                "cas_correction_source": first_existing(row, ["cas_correction_source"]),
                "cas_correction_url": first_existing(row, ["cas_correction_url"]),
                "identity_decision_basis": first_existing(row, ["identity_decision_basis"]),
                "identity_resolution": first_existing(row, ["identity_resolution"]),
                "name_identity": first_existing(row, ["name_identity"]),
                "cas_identity": first_existing(row, ["cas_identity"]),
                "identity_status": first_existing(row, ["identity_status"]),
                "identity_candidates": first_existing(row, ["identity_candidates"]),
                "llm_identity_opinion": first_existing(row, ["llm_identity_opinion"]),
                "llm_name_identity_opinion": first_existing(row, ["llm_name_identity_opinion"]),
                "llm_cas_identity_opinion": first_existing(row, ["llm_cas_identity_opinion"]),
                "llm_identity_second_opinion": first_existing(row, ["llm_identity_second_opinion"]),
                "llm_identity_trigger_status": first_existing(row, ["llm_identity_trigger_status"]),
                "review_kind": review_kind or "classification_review",
                "expected_category": first_existing(row, ["expected_category"]) or mapped_suggested_category,
                "write_failure_reason": first_existing(row, ["write_failure_reason", "reason_raw"]),
                "display_suggestion": display_summary["display_suggestion"] if write_verification else first_existing(row, ["display_suggestion"]) or display_summary["display_suggestion"],
                "display_reason": display_summary["display_reason"] if write_verification else first_existing(row, ["display_reason"]) or display_summary["display_reason"],
                "evidence_status": display_summary["evidence_status"] if write_verification else first_existing(row, ["evidence_status"]) or display_summary["evidence_status"],
                "detail_summary": display_summary["detail_summary"] if write_verification else first_existing(row, ["detail_summary"]) or display_summary["detail_summary"],
                "allow_suggestion_preselect": str(display_summary["allow_suggestion_preselect"])
                if write_verification
                else first_existing(row, ["allow_suggestion_preselect"]) or str(display_summary["allow_suggestion_preselect"]),
            }
        )

    return {
        "rows": int(len(frame)),
        "pending": int(len(pending_frame)),
        "pending_rows": preview,
        "list_numbers": list_numbers,
        "modified": datetime.fromtimestamp(path.stat().st_mtime).isoformat(timespec="seconds"),
    }


def confirm_review_item(payload: dict[str, Any], root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    path = root_dir / "data" / "review_queue.xlsx"
    if not path.exists():
        return {"confirmed": False, "message": "review_queue.xlsx does not exist."}

    frame = canonicalize_review_queue_columns(pd.read_excel(path, dtype=str).fillna(""))
    if frame.empty:
        return {"confirmed": False, "message": "review_queue.xlsx is empty."}

    final_category = str(payload.get("final_category") or "").strip()
    if not final_category:
        return {"confirmed": False, "message": "请先选择人工确认后的物化特性。"}
    settings = load_settings()
    options = erp_property_options(settings)
    rule_category = to_rule_category(final_category, settings, root_dir)
    non_writable_decision = is_non_writable_rule_category(rule_category, settings, root_dir)
    if non_writable_decision:
        final_category = rule_category
    elif final_category not in options:
        mapped_category = to_erp_property(final_category, settings)
        if not mapped_category:
            return {
                "confirmed": False,
                "message": f"物化特性类别未映射到 ERP 下拉选项：{final_category}",
            }
        final_category = mapped_category

    if "_review_key" not in frame.columns:
        frame["_review_key"] = frame.apply(review_queue_row_key, axis=1)

    status_column = next((column for column in ("status", "状态", "处理状态") if column in frame.columns), "")
    if status_column:
        normalized_status = frame[status_column].astype(str).str.strip().str.lower()
        blocking_indices = set(frame.index[normalized_status.isin(BLOCKING_REVIEW_STATUSES)].tolist())
    else:
        blocking_indices = set(frame.index.tolist())

    review_key = str(payload.get("review_key") or "").strip()
    matched_indices: list[int] = []
    if review_key:
        matched_indices = frame.index[frame["_review_key"].astype(str) == review_key].tolist()

    if not matched_indices:
        matched_index = match_review_item_by_fields(frame, payload)
        if matched_index is not None:
            matched_indices = [matched_index]

    if not matched_indices:
        return {"confirmed": False, "message": "没有找到对应的人工复核记录，可能已被处理或文件已刷新。"}

    pending_matched_indices = [index for index in matched_indices if index in blocking_indices]
    if not pending_matched_indices:
        pending_matched_indices = [matched_indices[-1]]
    matched_index = pending_matched_indices[-1]

    row = frame.loc[matched_index]
    memory = ReagentMemory.from_settings(settings, root_dir)
    conflict_candidate = str(row.get("cas_name_conflict") or "").strip().lower() in {"1", "true", "yes", "y"}
    original_erp_cas = best_review_text(row, ["original_erp_cas", "原ERP CAS号"], payload, "")
    corrected_cas = best_review_text(row, ["corrected_cas", "修正CAS号"], payload, "")
    candidate_cas = best_review_text(row, ["candidate_cas", "网页候选CAS"], payload, "")
    confirmed_cas_input = str(payload.get("confirmed_cas") or "").strip()
    confirmed_cas = normalize_confirmed_cas(confirmed_cas_input) if confirmed_cas_input else ""
    if confirmed_cas_input and not confirmed_cas:
        return {"confirmed": False, "message": "人工确认 CAS 格式或校验位无效，请检查后重试。"}

    row_cas = best_review_text(row, ["cas", "CAS号"], payload, "cas")
    identity_status = best_review_text(row, ["identity_status", "身份验证状态"], payload, "").lower()
    cas_missing = identity_status == "cas_missing" or (
        not original_erp_cas and bool(candidate_cas) and row_cas == candidate_cas
    )
    if confirmed_cas:
        memory_cas = confirmed_cas
    elif conflict_candidate and corrected_cas:
        memory_cas = corrected_cas
    else:
        # Name-only memory records are safe to retain but cannot promote an unconfirmed
        # provider candidate to the canonical CAS identity.
        memory_cas = "" if cas_missing else row_cas
    memory_reason = repair_display_text(payload.get("reason") or "人工复核确认后加入高可信试剂记忆库。")
    if conflict_candidate and corrected_cas:
        memory_reason = (
            f"{memory_reason}\n名称身份优先修正已由人工确认：原 ERP CAS {original_erp_cas or '-'} "
            f"→ {corrected_cas}；仅更新试剂记忆映射，不自动修改 ERP。"
        ).strip()
    elif candidate_cas and not confirmed_cas:
        memory_reason = f"{memory_reason}\nERP 未提供 CAS；网页候选 CAS {candidate_cas} 未经人工确认，未作为正式 CAS 入库。".strip()
    memory_added = memory.add_record(
        raw_name=best_review_text(row, ["试剂名称", "chemical_name", "reagent_name"], payload, "reagent_name"),
        cleaned_name=best_review_text(row, ["cleaned_name", "清洗后名称"], payload, "cleaned_name"),
        standard_name=best_review_text(row, ["standard_name", "标准化名称"], payload, "standard_name"),
        cas=memory_cas,
        final_category=final_category,
        confidence=0.0 if non_writable_decision else 1.0,
        reason=memory_reason,
        source="manual_review_web_ui_name_priority_cas_correction" if conflict_candidate else "manual_review_web_ui",
        specification=best_review_text(row, ["specification", "规格"], payload, "specification"),
        unit=best_review_text(row, ["unit", "规格单位"], payload, "unit"),
        need_manual_review=False,
        manual_verified=True,
        track_conflicts=not non_writable_decision,
    )

    now = datetime.now().isoformat(timespec="seconds")
    for column, value in {
        "status": "confirmed",
        "manual_result": final_category,
        "confirmed_at": now,
        "confirmed_by": "web_ui",
        "memory_added": str(bool(memory_added)),
        "confirmed_cas": confirmed_cas,
        "cas": confirmed_cas or row_cas,
        # Confirmation in this screen is intentionally local: it records the
        # reviewer decision in the memory library.  An ERP write remains a
        # separate, verified automation action against the original ERP row.
        "erp_write_status": "not_requested",
        "erp_write_note": "本次人工确认仅写入本地试剂记忆库；尚未请求 ERP 写入。",
        "cas_correction_applied": (
            "true"
            if (conflict_candidate and bool(memory_added)) or bool(confirmed_cas)
            else str(row.get("cas_correction_applied") or "")
        ),
    }.items():
        if column not in frame.columns:
            frame[column] = ""
        for index in pending_matched_indices:
            frame.at[index, column] = value

    frame = frame.drop(columns=["_review_key"], errors="ignore")
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_excel(path, index=False)
    if non_writable_decision:
        message = "已确认人工复核项，并入库为不可自动写网页的拒收/复核决策。"
    else:
        message = (
            "已确认分类并写入高可信试剂记忆库；本次未执行 ERP 写入。"
            if memory_added
            else "已确认人工复核项；存在冲突或限制，未设为可自动复用。"
        )
    sync_result: dict[str, Any] | None = None
    if memory_added:
        try:
            sync_result = auto_upload_memory_if_configured(root_dir)
        except Exception as error:  # noqa: BLE001 - review confirmation should survive sync failures
            sync_result = {"ok": False, "message": f"试剂记忆库自动上传失败：{error}"}
    return {
        "confirmed": True,
        "memory_added": bool(memory_added),
        "erp_write_status": "not_requested",
        "message": message,
        "memory_sync": sync_result,
    }


def delete_review_item(payload: dict[str, Any], root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    path = root_dir / "data" / "review_queue.xlsx"
    if not path.exists():
        return {"deleted": False, "message": "review_queue.xlsx does not exist."}

    frame = canonicalize_review_queue_columns(pd.read_excel(path, dtype=str).fillna(""))
    if frame.empty:
        return {"deleted": False, "message": "review_queue.xlsx is empty."}

    if "_review_key" not in frame.columns:
        frame["_review_key"] = frame.apply(review_queue_row_key, axis=1)

    review_key = str(payload.get("review_key") or "").strip()
    matched_index: int | None = None
    if review_key:
        matches = frame.index[frame["_review_key"].astype(str) == review_key].tolist()
        if matches:
            matched_index = matches[-1]

    if matched_index is None:
        matched_index = match_review_item_by_fields(frame, payload)

    if matched_index is None:
        return {"deleted": False, "message": "没有找到对应的人工复核记录，可能已被处理或文件已刷新。"}

    frame = frame.drop(index=matched_index).drop(columns=["_review_key"], errors="ignore")
    path.parent.mkdir(parents=True, exist_ok=True)
    frame.to_excel(path, index=False)
    return {"deleted": True, "message": "已删除该人工复核项。"}


def generate_review_llm_advice(payload: dict[str, Any], root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    """Generate and cache one advisory-only LLM opinion for a pending review row."""
    path = root_dir / "data" / "review_queue.xlsx"
    with REVIEW_QUEUE_LOCK:
        if not path.exists():
            return {"generated": False, "message": "review_queue.xlsx does not exist."}
        frame = canonicalize_review_queue_columns(pd.read_excel(path, dtype=str).fillna(""))
        if frame.empty:
            return {"generated": False, "message": "review_queue.xlsx is empty."}
        frame["_review_key"] = frame.apply(review_queue_row_key, axis=1)
        review_key = str(payload.get("review_key") or "").strip()
        matched_index = None
        if review_key:
            matches = frame.index[frame["_review_key"].astype(str) == review_key].tolist()
            matched_index = matches[-1] if matches else None
        if matched_index is None:
            matched_index = match_review_item_by_fields(frame, payload)
        if matched_index is None:
            return {"generated": False, "message": "没有找到对应的人工复核记录。"}
        row = frame.loc[matched_index]
        if str(row.get("used_llm_manual_review_advice") or "").strip().lower() in {"true", "1", "yes"}:
            return {"generated": True, "cached": True, "message": "已返回缓存的 LLM 第二意见。"}

        settings_path = root_dir / "config" / "settings.yaml"
        settings = load_settings() if root_dir == ROOT_DIR else (yaml.safe_load(settings_path.read_text(encoding="utf-8")) or {})
        rule_engine = RuleEngine.from_settings(settings, root_dir)
        rule_path = root_dir / ((settings.get("paths", {}) or {}).get("structured_rules_excel", "config/rules_structured.xlsx"))
        rules_fingerprint = hashlib.sha256(rule_path.read_bytes()).hexdigest()[:16] if rule_path.exists() else ""
        identity_status = first_existing_value(row, ["identity_status"]).strip().lower()
        reagent_info = {
            "raw_name": first_existing_value(row, ["试剂名称", "chemical_name", "reagent_name"]),
            "standard_name": first_existing_value(row, ["standard_name", "标准化名称"]),
            "cleaned_name": first_existing_value(row, ["cleaned_name", "清洗后名称"]),
            "english_name": first_existing_value(row, ["english_name", "英文名称"]),
            "cas": first_existing_value(row, ["cas", "CAS号"]),
            "specification": first_existing_value(row, ["specification", "规格"]),
            "name_identity": first_existing_value(row, ["name_identity"]),
            "cas_identity": first_existing_value(row, ["cas_identity"]),
            "identity_status": identity_status,
            "evidence": first_existing_value(row, ["property_summary", "detail_summary"]),
            "web_source": first_existing_value(row, ["evidence_source_type"]),
            "source_url": first_existing_value(row, ["source_url"]),
            "current_rule_category": first_existing_value(row, ["suggested_category"]),
            "manual_review_reason": first_existing_value(row, ["reason", "原因", "复核原因"]),
            "rule_summary": [
                {"rule_id": rule.rule_id, "category": rule.category, "condition": rule.condition}
                for rule in rule_engine.rules if rule.rule_id
            ],
            "allowed_categories": list(erp_property_options(settings)),
            "rules_fingerprint": rules_fingerprint,
            "allow_model_knowledge": True,
        }
        extractor = LlmExtractor(settings=settings)
        if identity_status in {"cas_missing", "conflict", "ambiguous", "unresolved"}:
            advice = extractor.generate_identity_second_opinion(reagent_info)
        else:
            advice = extractor.generate_manual_review_advice(reagent_info)
        updates = {
            "used_llm_manual_review_advice": bool(advice.get("used_llm")),
            "llm_advisory_category": advice.get("candidate_category", ""),
            "llm_advisory_summary_cn": advice.get("physicochemical_summary_cn", ""),
            "llm_advisory_reason_cn": advice.get("reason_cn", ""),
            "llm_advisory_rule_cn": advice.get("matched_rule_summary_cn", ""),
            "llm_advisory_uncertainties_cn": "；".join(advice.get("uncertainties_cn") or []),
            "llm_advisory_confidence": advice.get("advisory_confidence", 0.0),
            "llm_advisory_evidence_basis": advice.get("evidence_basis", "证据不足"),
            "llm_advisory_only": True,
            "llm_model": advice.get("model", ""),
            "llm_provider": advice.get("provider", ""),
            "llm_generated_at": advice.get("generated_at", ""),
            "llm_rules_fingerprint": advice.get("rules_fingerprint", rules_fingerprint),
            "llm_identity_opinion": advice.get("identity_opinion", ""),
            "llm_name_identity_opinion": advice.get("name_identity_opinion", ""),
            "llm_cas_identity_opinion": advice.get("cas_identity_opinion", ""),
            "llm_identity_trigger_status": identity_status,
            "evidence_source_type": "llm_manual_review_advice" if advice.get("used_llm") else first_existing_value(row, ["evidence_source_type"]),
        }
        for column, value in updates.items():
            if column not in frame.columns:
                frame[column] = ""
            frame.at[matched_index, column] = "" if value is None else str(value)
        frame = frame.drop(columns=["_review_key"], errors="ignore")
        write_excel_atomic(frame, path)
        return {
            "generated": bool(advice.get("used_llm")),
            "cached": False,
            "message": advice.get("reason_cn") or "LLM 第二意见已生成并保存。",
            "advice": advice,
        }


def match_review_item_by_fields(frame: pd.DataFrame, payload: dict[str, Any]) -> int | None:
    list_number = str(payload.get("list_number") or "").strip()
    reagent_name = str(payload.get("reagent_name") or "").strip()
    cas = str(payload.get("cas") or "").strip()
    sequence = str(payload.get("sequence") or "").strip()
    if list_number and sequence:
        sequence_matches: list[int] = []
        for index, row in frame.iterrows():
            if first_existing_value(row, ["试剂清单号", "当前清单号", "清单号", "list_number"]) != list_number:
                continue
            if first_existing_value(row, ["序号", "sequence", "index"]) != sequence:
                continue
            sequence_matches.append(index)
        if sequence_matches:
            return sequence_matches[-1]

    matches: list[int] = []
    for index, row in frame.iterrows():
        if list_number and first_existing_value(row, ["试剂清单号", "当前清单号", "清单号", "list_number"]) != list_number:
            continue
        if reagent_name and first_existing_value(row, ["试剂名称", "chemical_name", "reagent_name"]) != reagent_name:
            continue
        if cas and first_existing_value(row, ["cas", "CAS号"]) != cas:
            continue
        if sequence and first_existing_value(row, ["序号", "sequence", "index"]) != sequence:
            continue
        matches.append(index)
    return matches[-1] if matches else None


def review_queue_row_key(row: pd.Series) -> str:
    return "|".join(
        [
            first_existing_value(row, ["试剂清单号", "当前清单号", "清单号", "list_number"]),
            first_existing_value(row, ["cas", "CAS号"]),
            first_existing_value(row, ["试剂名称", "chemical_name", "reagent_name"]),
            first_existing_value(row, ["standard_name", "标准化名称"]),
        ]
    )


def first_existing_value(row: pd.Series, columns: list[str]) -> str:
    for column in columns:
        if column in row.index:
            value = repair_display_text(row.get(column, "")).strip()
            if value:
                return value
    return ""


def best_review_text(
    row: pd.Series,
    columns: list[str],
    payload: dict[str, Any],
    payload_key: str,
) -> str:
    row_value = first_existing_value(row, columns)
    payload_value = repair_display_text(payload.get(payload_key) or "").strip()
    if payload_value and mojibake_score(payload_value) < mojibake_score(row_value):
        return payload_value
    return row_value or payload_value


def normalize_confirmed_cas(value: str) -> str:
    """Return a normalized CAS only when its check digit is valid."""
    match = re.fullmatch(r"\s*(\d{2,7})-(\d{2})-(\d)\s*", str(value or ""))
    if not match:
        return ""
    body = f"{match.group(1)}{match.group(2)}"
    expected = sum(int(digit) * (index + 1) for index, digit in enumerate(reversed(body))) % 10
    if expected != int(match.group(3)):
        return ""
    return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"


def memory_summary(
    *,
    query: str = "",
    category: str = "",
    reusable: str = "",
    conflict: str = "",
    limit: int = 20,
    page: int = 1,
    per_page: int | None = None,
    root_dir: Path = ROOT_DIR,
) -> dict[str, Any]:
    settings = load_settings()
    memory = ReagentMemory.from_settings(settings, root_dir)
    mapping = category_mapping_summary(settings, root_dir)
    safe_per_page = max(1, min(100, int(per_page or limit or 20)))
    total = memory.count_records(
        query=query,
        category=category,
        reusable=reusable,
        conflict=conflict,
    )
    pages = max(1, (total + safe_per_page - 1) // safe_per_page)
    safe_page = max(1, min(pages, int(page or 1)))
    offset = (safe_page - 1) * safe_per_page
    rows = memory.list_records(
        query=query,
        category=category,
        reusable=reusable,
        conflict=conflict,
        limit=safe_per_page,
        offset=offset,
    )
    categories = memory.list_categories()
    return {
        "exists": memory.path.exists(),
        "path": str(memory.path),
        "rows": total,
        "page_rows": len(rows),
        "page": safe_page,
        "pages": pages,
        "per_page": safe_per_page,
        "categories": categories,
        "erp_property_options": mapping["erp_property_options"],
        "review_decision_options": mapping["review_decision_options"],
        "category_mappings": mapping["mappings"],
        "unmapped_rule_categories": mapping["unmapped_rule_categories"],
        "non_writable_rule_categories": mapping["non_writable_rule_categories"],
        "preview": [
            {**row, "erp_category": to_erp_property(row.get("final_category", ""), settings)}
            for row in rows
        ],
    }


def update_memory_record(record_id: int, payload: dict[str, Any], root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    settings = load_settings()
    payload = dict(payload)
    if truthy_value(payload.get("reusable")):
        payload["reusable"] = True
        payload["conflict"] = False
        payload["need_manual_review"] = False
        payload["manual_verified"] = True
    memory = ReagentMemory.from_settings(settings, root_dir)
    current = memory.find_by_id(record_id) if truthy_value(payload.get("reusable")) and "final_category" not in payload else {}
    final_category = str(payload.get("final_category") or (current or {}).get("final_category") or "").strip()
    if final_category:
        options = erp_property_options(settings)
        rule_category = to_rule_category(final_category, settings, root_dir)
        if is_non_writable_rule_category(rule_category, settings, root_dir):
            payload = dict(payload)
            if "final_category" in payload:
                payload["final_category"] = rule_category
            payload["reusable"] = False
        elif final_category not in options:
            mapped_category = to_erp_property(final_category, settings)
            if not mapped_category:
                raise ValueError(f"物化特性类别未映射到 ERP 下拉选项：{final_category}")
            payload = dict(payload)
            if "final_category" in payload:
                payload["final_category"] = mapped_category
    updated = memory.update_record(record_id, payload)
    return {"updated": True, "record": updated}


def delete_memory_record(record_id: int, root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    settings = load_settings()
    memory = ReagentMemory.from_settings(settings, root_dir)
    deleted = memory.delete_record(record_id)
    return {"deleted": deleted}


def delete_conflicting_memory(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    settings = load_settings()
    memory = ReagentMemory.from_settings(settings, root_dir)
    delete_count = memory.count_conflicting_records()
    backup_path = ""
    if delete_count and memory.path.exists():
        log_dir = root_dir / "data" / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        backup = log_dir / f"reagent_memory_backup_before_delete_conflicting_{datetime.now():%Y%m%d_%H%M%S}.sqlite"
        shutil.copy2(memory.path, backup)
        backup_path = str(backup)
    deleted = memory.delete_conflicting_records()
    return {
        "deleted": deleted,
        "candidate_count": delete_count,
        "backup": backup_path,
    }


def delete_non_reusable_memory(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    memory = ReagentMemory.from_settings(load_settings(), root_dir)
    if not memory.path.exists():
        return {"deleted": 0, "backup": ""}
    backup = root_dir / "data" / "logs" / f"reagent_memory_backup_before_delete_non_reusable_{datetime.now():%Y%m%d_%H%M%S_%f}.sqlite"
    deleted = memory.delete_non_reusable_records(backup)
    return {"deleted": deleted, "backup": str(backup) if deleted else ""}


def memory_sync_service(root_dir: Path = ROOT_DIR) -> MemorySyncService:
    load_dotenv(ENV_PATH, override=True)
    return MemorySyncService(root_dir=root_dir, settings=load_settings())


def memory_sync_status(root_dir: Path = ROOT_DIR, *, check_remote: bool | None = None) -> dict[str, Any]:
    service = memory_sync_service(root_dir)
    if check_remote is None:
        check_remote = bool(service.config.get("check_remote_on_startup"))
    return service.status(check_remote=bool(check_remote))


def test_memory_sync_connection(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    try:
        return memory_sync_service(root_dir).test_connection()
    except MemorySyncError as error:
        error.payload.setdefault("ok", False)
        error.payload.setdefault("message", str(error))
        raise


def upload_memory_sync(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    return memory_sync_service(root_dir).upload()


def download_memory_sync(root_dir: Path = ROOT_DIR, *, force: bool = False) -> dict[str, Any]:
    return memory_sync_service(root_dir).download(force=force)


def memory_sync_versions(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    return memory_sync_service(root_dir).versions()


def auto_upload_memory_if_configured(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    service = memory_sync_service(root_dir)
    if not service.config.get("enabled") or not service.config.get("auto_upload_after_memory_change"):
        return {"ok": True, "skipped": True, "message": "试剂库自动上传未启用。"}
    memory_path = service.memory_path
    if not memory_path.exists():
        return {"ok": True, "skipped": True, "message": "本地试剂记忆库不存在，跳过自动上传。"}
    state = service.read_state()
    last_upload = str(state.get("last_upload_at") or "")
    local = service.local_summary()
    if last_upload and str(local.get("updated_at") or "") <= last_upload:
        return {"ok": True, "skipped": True, "message": "试剂记忆库无新增变更，跳过自动上传。"}
    return service.upload()


def import_approval_suggestions_to_memory(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    settings = load_settings()
    memory = ReagentMemory.from_settings(settings, root_dir)
    log_dir = root_dir / "data" / "logs"
    paths = sorted(
        log_dir.glob("approval_suggestions*.xlsx"),
        key=lambda item: item.stat().st_mtime,
        reverse=True,
    )
    stats: dict[str, Any] = {
        "imported": 0,
        "existing": 0,
        "conflicts": 0,
        "skipped_manual_review": 0,
        "skipped_low_confidence": 0,
        "candidate_manual_review": 0,
        "candidate_low_confidence": 0,
        "skipped_missing_category": 0,
        "candidate_unmapped_category": 0,
        "skipped_missing_identity": 0,
        "skipped_duplicate_source_row": 0,
        "skipped_memory_source": 0,
        "errors": [],
        "files": [],
        "scanned": 0,
    }
    seen_source_rows: set[tuple[str, str, str, str, str]] = set()
    for path in paths:
        if not path.exists():
            continue
        stats["files"].append(str(path))
        try:
            frame = pd.read_excel(path, dtype=str).fillna("")
        except Exception as error:  # noqa: BLE001
            stats["errors"].append(f"{path.name}: {error}")
            continue

        for _, row in frame.iterrows():
            stats["scanned"] += 1
            suggestion = row.to_dict()
            final_category = str(suggestion.get("最终建议类别") or "").strip()
            confidence = parse_float(suggestion.get("置信度"), 0.0)
            manual_review = truthy_value(suggestion.get("需人工复核"))
            raw_name = str(suggestion.get("试剂名称") or "").strip()
            cleaned_name = str(suggestion.get("清洗后名称") or "").strip()
            standard_name = str(suggestion.get("标准化名称") or "").strip()
            cas = str(suggestion.get("CAS号") or "").strip()
            query_source = str(suggestion.get("\u67e5\u8be2\u6765\u6e90") or "").strip()
            if query_source == "reagent_memory":
                stats["skipped_memory_source"] += 1
                continue
            source_key = (cas.lower(), standard_name.lower(), cleaned_name.lower(), raw_name.lower(), final_category)

            if source_key in seen_source_rows:
                stats["skipped_duplicate_source_row"] += 1
                continue
            seen_source_rows.add(source_key)

            if not final_category:
                stats["skipped_missing_category"] += 1
                continue
            if not any((cas, standard_name, cleaned_name, raw_name)):
                stats["skipped_missing_identity"] += 1
                continue
            rule_category = to_rule_category(final_category, settings, root_dir)
            if is_non_writable_rule_category(rule_category, settings, root_dir):
                erp_category = rule_category
                category_mapped = False
            else:
                erp_category = to_erp_property(final_category, settings) or final_category
                category_mapped = erp_category in erp_property_options(settings)

            existing = memory.find_any(
                cas=cas,
                standard_name=standard_name,
                cleaned_name=cleaned_name,
                raw_name=raw_name,
                final_category=erp_category,
            )
            if existing:
                stats["existing"] += 1
                continue

            if manual_review or confidence < memory.min_confidence or not category_mapped:
                memory.add_record(
                    raw_name=raw_name,
                    cleaned_name=cleaned_name,
                    standard_name=standard_name,
                    cas=cas,
                    final_category=erp_category,
                    confidence=confidence,
                    reason=str(suggestion.get("规则原因") or suggestion.get("证据") or "").strip()
                    or (
                        f"规则类别 {final_category} 未映射到 ERP 下拉选项"
                        if not category_mapped
                        else "人工复核历史候选"
                        if manual_review
                        else "低置信度历史候选"
                    ),
                    source="approval_suggestions_candidate",
                    url=str(suggestion.get("查询URL") or "").strip(),
                    specification=str(suggestion.get("规格") or "").strip(),
                    unit=str(suggestion.get("规格单位") or "").strip(),
                    need_manual_review=True,
                    manual_verified=False,
                    track_conflicts=False,
                )
                if manual_review:
                    stats["candidate_manual_review"] += 1
                    stats["skipped_manual_review"] += 1
                elif not category_mapped:
                    stats["candidate_unmapped_category"] += 1
                else:
                    stats["candidate_low_confidence"] += 1
                    stats["skipped_low_confidence"] += 1
                continue

            suggestion = dict(suggestion)
            suggestion["最终建议类别"] = erp_category
            imported = memory.remember_suggestion(suggestion)
            if imported:
                stats["imported"] += 1
            else:
                stats["conflicts"] += 1
    if stats["imported"] > 0:
        try:
            sync_result = auto_upload_memory_if_configured(root_dir)
            if not sync_result.get("skipped"):
                stats["memory_sync"] = sync_result
        except Exception as error:  # noqa: BLE001 - import result should survive sync failures
            stats["memory_sync"] = {"ok": False, "message": f"试剂记忆库自动上传失败：{error}"}
    return stats


def truthy_value(value: Any) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on", "是", "需人工复核"}


def parse_float(value: Any, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def normalize_pipeline_version(value: object, *, emit_deprecation: bool = False) -> str:
    """Normalize historical pipeline settings to the sole supported V1 path."""
    selected = str(value or "v1").strip().lower()
    if selected not in {"", "v1"} and emit_deprecation:
        print(f"Deprecated approval pipeline {selected!r} was normalized to V1.")
    return "v1"


def _workbuddy_headless_preflight_safe(workbuddy_settings: dict[str, Any]) -> str:
    try:
        from workbuddy_headless import preflight
        return preflight(workbuddy_settings)
    except Exception as error:
        return str(error)


def _update_workbuddy_headless_settings(settings: dict[str, Any], form: dict[str, str]) -> None:
    if "workbuddy_dispatch_mode" not in form and "workbuddy_headless_enabled" not in form:
        return
    from workbuddy_headless import HeadlessError, preflight, validate_model_name, workbuddy_dispatch_mode

    wb = settings.setdefault("workbuddy", {})
    if "workbuddy_dispatch_mode" in form:
        raw_mode = str(form.get("workbuddy_dispatch_mode") or "").strip().lower()
        if raw_mode not in {"desktop", "headless"}:
            raise ValueError("WorkBuddy 投递模式只能是 desktop 或 headless。")
        mode = raw_mode
    else:
        mode = workbuddy_dispatch_mode(wb)
    headless = dict(wb.get("headless")) if isinstance(wb.get("headless"), dict) else {}
    enabled = (
        form.get("workbuddy_headless_enabled") == "true"
        if "workbuddy_headless_enabled" in form
        else bool(headless.get("enabled", False))
    )
    auto_pass_enabled = (
        form.get("workbuddy_headless_auto_pass_enabled") == "true"
        if "workbuddy_headless_auto_pass_enabled" in form
        else bool(headless.get("auto_pass_enabled", False))
    )
    if auto_pass_enabled and not enabled:
        raise ValueError("需先启用 CodeBuddy CLI 无头模式，才能开启无头模式整单自动通过。")
    if "workbuddy_headless_model" in form:
        try:
            headless["model"] = validate_model_name(form.get("workbuddy_headless_model"), field_label="无头模型")
        except HeadlessError as error:
            raise ValueError(str(error)) from error
    if form.get("workbuddy_max_workers"):
        if form["workbuddy_max_workers"] not in {"1", "2", "3"}:
            raise ValueError("并发批次数只能是 1、2 或 3。")
        headless["max_workers"] = int(form["workbuddy_max_workers"])
    if form.get("workbuddy_rules_mode"):
        if form["workbuddy_rules_mode"] not in {"files", "inline", "fork"}:
            raise ValueError("不支持的 CodeBuddy 规则加载方式。")
        headless["rules_mode"] = form["workbuddy_rules_mode"]
    headless["enabled"] = enabled
    headless["auto_pass_enabled"] = auto_pass_enabled
    candidate = {**wb, "dispatch_mode": mode, "headless": headless}
    if mode == "headless" and enabled:
        issue = preflight(candidate)
        if issue:
            raise ValueError(f"无法启用 CodeBuddy CLI 无头模式：{issue}")
    wb["dispatch_mode"] = mode
    wb["headless"] = headless


def runtime_config_snapshot() -> dict[str, Any]:
    from workbuddy_bridge import web_batch_sizes
    from web_maintenance import operational_snapshot

    load_dotenv(ENV_PATH)
    settings = load_settings()
    approval = settings.get("approval", {}) or {}
    identity_enrichment = approval.get("identity_enrichment", {}) or {}
    schedule = scheduler_config(settings)
    dingtalk = dingtalk_notification_config(settings)
    dingtalk_stream = dingtalk_stream_config(settings)
    dingtalk_chat = chat_config(settings)
    llm = settings.get("llm", {}) or {}
    app_settings = settings.get("app", {}) or {}
    workbuddy_settings = settings.get("workbuddy", {}) or {}
    erp_api = settings.get("erp_api", {}) or {}
    erp_api_discovery = erp_api.get("discovery", {}) or {}
    sync_config = memory_sync_config(settings)
    mapping = category_mapping_summary(settings, ROOT_DIR)
    provider = get_llm_provider(os.getenv("LLM_PROVIDER") or llm.get("provider") or "siliconflow")
    configured_base_url = os.getenv("LLM_BASE_URL") or (
        os.getenv("SILICONFLOW_BASE_URL") if provider.id == "siliconflow" else ""
    ) or llm.get("base_url", "")
    configured_model = (
        os.getenv("LLM_MODEL")
        or (os.getenv("SILICONFLOW_MODEL") if provider.id == "siliconflow" else "")
        or llm.get("model", "")
        or provider_default_model(provider.id)
    )
    requested_write_backend = normalize_erp_write_backend(
        os.getenv("ERP_WRITE_BACKEND", str(approval.get("erp_write_backend", "web_ui")))
    )
    discovery_status = str(erp_api_discovery.get("status") or "disabled")
    api_write_verified = bool(
        erp_api.get("enabled_for_write") is True and discovery_status == "verified"
    )
    effective_write_backend = requested_write_backend
    if requested_write_backend == "api_write_with_web_verify" and not api_write_verified:
        effective_write_backend = "api_read_web_write"
    from workbuddy_headless import (
        headless_settings,
        workbuddy_dispatch_mode,
        workbuddy_headless_auto_pass_allowed,
        workbuddy_mode_enabled,
    )
    headless_cfg = headless_settings(workbuddy_settings)
    return {
        **operational_snapshot(settings),
        "app_version": app_version(),
        "app_frozen": bool(getattr(sys, "frozen", False)),
        "app_dry_run": "true" if app_settings.get("dry_run") else "false",
        "workbuddy_desktop_enabled": bool(workbuddy_settings.get("desktop_enabled", False)),
        "workbuddy_dispatch_mode": workbuddy_dispatch_mode(workbuddy_settings),
        "workbuddy_headless_enabled": bool(headless_cfg.get("enabled", False)),
        "workbuddy_headless_auto_pass_enabled": workbuddy_headless_auto_pass_allowed(workbuddy_settings),
        "workbuddy_headless_model": str(headless_cfg.get("model") or ""),
        "workbuddy_max_workers": int(headless_cfg.get("max_workers", 1)),
        "workbuddy_rules_mode": str(headless_cfg.get("rules_mode", "files")),
        "workbuddy_headless_preflight_issue": _workbuddy_headless_preflight_safe(workbuddy_settings),
        "workbuddy_available": workbuddy_mode_enabled(workbuddy_settings),
        "workbuddy_executable": str(workbuddy_settings.get("executable") or ""),
        "workbuddy_project_name": str(workbuddy_settings.get("project_name") or ""),
        "workbuddy_path_valid": client_path(str(workbuddy_settings.get("executable") or "")) is not None,
        "workbuddy_batch_size": workbuddy_settings.get("batch_size", 20),
        "workbuddy_accepted_batch_sizes": web_batch_sizes(workbuddy_settings),
        "workbuddy_batch_size_canary": (workbuddy_settings.get("batch_size_canary") or {}).get("size"),
        "update_token_configured": bool(
            os.getenv("REAGENT_APPROVAL_UPDATE_TOKEN", "").strip()
            or os.getenv("GITHUB_TOKEN", "").strip()
            or os.getenv("GH_TOKEN", "").strip()
        ),
        "erp_url_configured": bool(os.getenv("ERP_URL", "").strip()),
        "erp_url": os.getenv("ERP_URL", ""),
        "erp_username_configured": bool(os.getenv("ERP_USERNAME", "").strip()),
        "erp_username": os.getenv("ERP_USERNAME", ""),
        "erp_password_configured": bool(os.getenv("ERP_PASSWORD", "").strip()),
        "llm_api_key_configured": configured_llm_api_key(provider.id),
        "siliconflow_api_key_configured": configured_llm_api_key(provider.id),
        "auto_pass": os.getenv("AUTO_PASS", "false"),
        "target_list_number": os.getenv("TARGET_LIST_NUMBER", ""),
        "process_all_todos": os.getenv("PROCESS_ALL_TODOS", "false"),
        "process_all_todos_max": os.getenv("PROCESS_ALL_TODOS_MAX", "50"),
        "approval_write_mode": normalize_web_write_mode(
            os.getenv(
                "APPROVAL_WRITE_MODE",
                str(approval.get("write_mode", "disabled")),
            )
        ),
        "approval_write_min_confidence": os.getenv(
            "APPROVAL_WRITE_MIN_CONFIDENCE",
            str(approval.get("write_min_confidence", 0.8)),
        ),
        "approval_write_batch_size": os.getenv(
            "APPROVAL_WRITE_BATCH_SIZE",
            str(approval.get("write_batch_size", 3)),
        ),
        "erp_write_backend": effective_write_backend,
        "erp_write_backend_requested": requested_write_backend,
        "erp_write_backend_options": ERP_WRITE_BACKEND_LABELS,
        "erp_api_discovery_status": discovery_status,
        "erp_api_discovery_confidence": str(erp_api_discovery.get("confidence") or ""),
        "erp_api_write_enabled": "true" if api_write_verified else "false",
        "approval_parallel_workers": os.getenv(
            "APPROVAL_PARALLEL_WORKERS",
            str(approval.get("parallel_workers", 3)),
        ),
        "scheduler_enabled": "true" if schedule.get("enabled") else "false",
        "scheduler_pipeline": schedule.get("pipeline", "workbuddy"),
        "scheduler_mode": schedule.get("mode", "interval"),
        "scheduler_interval_hours": str(schedule.get("interval_hours", 6)),
        "scheduler_daily_time": schedule.get("daily_time", "16:00"),
        "scheduler_use_default_run_policy": "true" if schedule.get("use_default_run_policy", True) else "false",
        "scheduler_process_all_todos_max": str(schedule.get("process_all_todos_max", 50)),
        "scheduler_approval_write_mode": normalize_web_write_mode(str(schedule.get("approval_write_mode", "disabled"))),
        "scheduler_approval_write_min_confidence": str(schedule.get("approval_write_min_confidence", "0.8")),
        "scheduler_auto_pass": "true" if schedule.get("auto_pass") else "false",
        "scheduler_skip_manual_review_lists": "true" if schedule.get("skip_manual_review_lists", True) else "false",
        "dingtalk_notification_enabled": "true" if dingtalk.get("enabled") else "false",
        "dingtalk_at_all": "true" if dingtalk.get("at_all", True) else "false",
        "dingtalk_stream_enabled": "true" if dingtalk_stream.get("enabled") else "false",
        "dingtalk_chat_enabled": "true" if dingtalk_chat["enabled"] else "false",
        "dingtalk_chat_use_main_llm": "true" if dingtalk_chat["use_main_llm"] else "false",
        "dingtalk_chat_base_url": str((settings.get("dingtalk_chat", {}) or {}).get("base_url") or ""),
        "dingtalk_chat_model": str((settings.get("dingtalk_chat", {}) or {}).get("model") or ""),
        "dingtalk_chat_api_key_configured": bool(os.getenv("DINGTALK_CHAT_API_KEY", "").strip()),
        "dingtalk_chat_timeout_seconds": str(dingtalk_chat["timeout_seconds"]),
        "dingtalk_chat_context_turns": str(dingtalk_chat["context_turns"]),
        "dingtalk_chat_requests_per_minute": str(dingtalk_chat["requests_per_minute"]),
        "dingtalk_chat_persona_prompt": dingtalk_chat["persona_prompt"],
        "dingtalk_chat_default_persona_prompt": DEFAULT_PERSONA_PROMPT,
        "dingtalk_admin_user_ids": "\n".join((settings.get("dingtalk_control", {}) or {}).get("admin_user_ids") or []),
        "dingtalk_management_group_ids": "\n".join((settings.get("dingtalk_control", {}) or {}).get("management_group_ids") or []),
        "dingtalk_stream_corp_id": dingtalk_stream.get("corp_id", ""),
        "dingtalk_stream_agent_id": dingtalk_stream.get("agent_id", ""),
        "dingtalk_stream_robot_code": dingtalk_stream.get("robot_code", ""),
        "dingtalk_stream_open_conversation_id": dingtalk_stream.get("open_conversation_id", ""),
        "dingtalk_stream_client_id": os.getenv(str(dingtalk_stream.get("client_id_env")), ""),
        "dingtalk_stream_client_secret_configured": bool(
            os.getenv(str(dingtalk_stream.get("client_secret_env")), "").strip()
        ),
        "approval_pipeline_version": "v1",
        "identity_enrichment_enabled": "true" if identity_enrichment.get("enabled") else "false",
        "identity_enrichment_base_url": str(
            identity_enrichment.get("base_url") or "https://dashscope.aliyuncs.com/compatible-mode/v1"
        ),
        "identity_enrichment_model": str(identity_enrichment.get("model") or "qwen3.7-flash"),
        "identity_enrichment_timeout_seconds": str(identity_enrichment.get("timeout_seconds", 10)),
        "identity_enrichment_max_calls_per_batch": str(identity_enrichment.get("max_calls_per_batch", 20)),
        "identity_enrichment_max_calls_per_day": str(identity_enrichment.get("max_calls_per_day", 200)),
        "identity_enrichment_api_key_configured": bool(
            os.getenv(str(identity_enrichment.get("api_key_env") or "DASHSCOPE_API_KEY"), "").strip()
        ),
        "dingtalk_stream_api_token_configured": bool(
            os.getenv(str(dingtalk_stream.get("api_token_env")), "").strip()
        ),
        "memory_sync_enabled": "true" if sync_config.get("enabled") else "false",
        "memory_sync_base_url": sync_config.get("base_url", ""),
        "memory_sync_cert_set": bool(sync_config.get("server_cert")),
        "memory_sync_auto_config": bool((settings.get("memory_sync") or {}).get("auto_config")),
        "memory_sync_remote_dir": sync_config.get("remote_dir", ""),
        "memory_sync_username": os.getenv(str(sync_config.get("username_env") or ""), ""),
        "memory_sync_password_configured": bool(os.getenv(str(sync_config.get("password_env") or ""), "").strip()),
        "memory_sync_auto_upload_after_memory_change": (
            "true" if sync_config.get("auto_upload_after_memory_change") else "false"
        ),
        "memory_sync_check_remote_on_startup": "true" if sync_config.get("check_remote_on_startup") else "false",
        "memory_sync_keep_versions": str(sync_config.get("keep_versions", 10)),
        "llm_provider": provider.id,
        "llm_provider_label": provider.label,
        "llm_provider_options": provider_options(),
        "llm_base_url": provider_base_url(provider.id, configured_base_url),
        "llm_model": configured_model,
        "llm_timeout_seconds": llm.get("timeout_seconds", 45),
        "llm_max_retries": llm.get("max_retries", 1),
        "erp_property_options": mapping["erp_property_options"],
        "review_decision_options": mapping["review_decision_options"],
        "category_mappings": mapping["mappings"],
        "unmapped_rule_categories": mapping["unmapped_rule_categories"],
        "non_writable_rule_categories": mapping["non_writable_rule_categories"],
    }


def save_runtime_config(form: dict[str, str]) -> dict[str, Any]:
    with manager._lock:
        from config_transfer import import_pending

        if import_pending(manager.root_dir):
            raise ValueError("配置恢复尚未完成，请先重启控制台以恢复本机配置。")
        if manager.running:
            raise ValueError("当前有任务正在运行，不能修改基础设置。")
        return _save_runtime_config(form)


def _save_runtime_config(form: dict[str, str]) -> dict[str, Any]:
    persona = normalize_persona_prompt(form["dingtalk_chat_persona_prompt"]) if "dingtalk_chat_persona_prompt" in form else None
    from web_maintenance import operational_controls
    controls = operational_controls(form)
    existing_settings = load_settings()
    update_client_settings(existing_settings, form)
    _update_workbuddy_headless_settings(existing_settings, form)
    admins = parse_target_list_numbers(form.get("dingtalk_admin_user_ids", ""))
    if any(value.count("/") != 1 or not all(value.split("/")) for value in admins):
        raise ValueError("管理员 ID 必须使用 企业ID/用户ID 格式。")
    provider_id = form.get("llm_provider", "siliconflow").strip() or "siliconflow"
    provider = get_llm_provider(provider_id)
    llm_base_url = provider_base_url(provider.id, form.get("llm_base_url", "").strip())
    llm_model = form.get("llm_model", "").strip() or provider_default_model(provider.id)
    env_updates = {
        "ERP_URL": form.get("erp_url", "").strip(),
        "ERP_USERNAME": form.get("erp_username", "").strip(),
        "AUTO_PASS": form.get("auto_pass", "false").strip().lower(),
        "TARGET_LIST_NUMBER": form.get("target_list_number", "").strip(),
        "PROCESS_ALL_TODOS": form.get("process_all_todos", "false").strip().lower(),
        "PROCESS_ALL_TODOS_MAX": form.get("process_all_todos_max", "50").strip() or "50",
        "APPROVAL_WRITE_MODE": normalize_web_write_mode(form.get("approval_write_mode", "")),
        "APPROVAL_WRITE_MIN_CONFIDENCE": form.get("approval_write_min_confidence", "0.8").strip() or "0.8",
        "APPROVAL_WRITE_BATCH_SIZE": form.get("approval_write_batch_size", "3").strip() or "3",
        "ERP_WRITE_BACKEND": normalize_erp_write_backend(form.get("erp_write_backend", "")),
        "APP_DRY_RUN": form.get("app_dry_run", "false").strip().lower(),
        "APPROVAL_PIPELINE_VERSION": "v1",
        "LLM_PROVIDER": provider.id,
        "LLM_BASE_URL": llm_base_url,
        "LLM_MODEL": llm_model,
    }
    env_updates.update(controls["env"])
    update_token = form.get("update_token", "").strip()
    if update_token:
        env_updates["REAGENT_APPROVAL_UPDATE_TOKEN"] = update_token
    if provider.id == "siliconflow":
        env_updates["SILICONFLOW_BASE_URL"] = llm_base_url
        env_updates["SILICONFLOW_MODEL"] = llm_model

    erp_password = form.get("erp_password", "").strip()
    if erp_password:
        env_updates["ERP_PASSWORD"] = erp_password

    api_key = (form.get("llm_api_key", "") or form.get("siliconflow_api_key", "")).strip()
    if api_key:
        env_updates["LLM_API_KEY"] = api_key
        env_updates[provider.api_key_env] = api_key
    identity_enrichment_api_key = form.get("identity_enrichment_api_key", "").strip()
    if identity_enrichment_api_key:
        env_updates["DASHSCOPE_API_KEY"] = identity_enrichment_api_key

    dingtalk_stream_client_id = form.get("dingtalk_stream_client_id", "").strip()
    if dingtalk_stream_client_id:
        env_updates["DINGTALK_STREAM_CLIENT_ID"] = dingtalk_stream_client_id
    dingtalk_stream_client_secret = form.get("dingtalk_stream_client_secret", "").strip()
    if dingtalk_stream_client_secret:
        env_updates["DINGTALK_STREAM_CLIENT_SECRET"] = dingtalk_stream_client_secret
    dingtalk_stream_api_token = form.get("dingtalk_stream_api_token", "").strip()
    if dingtalk_stream_api_token:
        env_updates["DINGTALK_STREAM_API_TOKEN"] = dingtalk_stream_api_token
    dingtalk_chat_api_key = form.get("dingtalk_chat_api_key", "").strip()
    if dingtalk_chat_api_key:
        env_updates["DINGTALK_CHAT_API_KEY"] = dingtalk_chat_api_key

    memory_sync_username = form.get("memory_sync_username", "").strip()
    if memory_sync_username:
        env_updates["JIANGUOYUN_WEBDAV_USER"] = memory_sync_username
    memory_sync_password = form.get("memory_sync_password", "").strip()
    if memory_sync_password:
        env_updates["JIANGUOYUN_WEBDAV_PASSWORD"] = memory_sync_password

    update_env_file(ENV_PATH, env_updates)

    settings = existing_settings
    app = settings.setdefault("app", {})
    app["dry_run"] = form.get("app_dry_run", "false").strip().lower() == "true"

    llm = settings.setdefault("llm", {})
    llm["provider"] = provider.id
    llm["base_url"] = llm_base_url
    llm["model"] = llm_model
    llm["timeout_seconds"] = coerce_int(form.get("llm_timeout_seconds", ""), llm.get("timeout_seconds", 45))
    llm["max_retries"] = coerce_int(form.get("llm_max_retries", ""), llm.get("max_retries", 1))

    approval = settings.setdefault("approval", {})
    approval["write_mode"] = env_updates["APPROVAL_WRITE_MODE"]
    approval["write_min_confidence"] = coerce_float(
        env_updates["APPROVAL_WRITE_MIN_CONFIDENCE"],
        approval.get("write_min_confidence", 0.8),
    )
    approval["write_batch_size"] = coerce_int(
        env_updates["APPROVAL_WRITE_BATCH_SIZE"],
        approval.get("write_batch_size", 3),
    )
    approval["erp_write_backend"] = env_updates["ERP_WRITE_BACKEND"]
    approval["parallel_workers"] = coerce_int(
        form.get("approval_parallel_workers", ""),
        approval.get("parallel_workers", 3),
    )

    approval.update(controls["approval"])
    if controls["maintenance"]:
        settings.setdefault("maintenance", {}).update(controls["maintenance"])

    scheduler = settings.setdefault("scheduler", {})
    scheduler["enabled"] = form.get("scheduler_enabled", "false").strip().lower() == "true"
    requested_scheduler_pipeline = form.get("scheduler_pipeline", "workbuddy").strip().lower()
    if requested_scheduler_pipeline not in {"workbuddy", "v1"}:
        raise ValueError("定时审批链路只能是 WorkBuddy 或 V1。")
    scheduler["pipeline"] = requested_scheduler_pipeline
    scheduler["mode"] = form.get("scheduler_mode", "interval").strip() or "interval"
    scheduler["interval_hours"] = coerce_int(
        form.get("scheduler_interval_hours", ""),
        scheduler.get("interval_hours", 6),
    )
    scheduler["daily_time"] = form.get("scheduler_daily_time", "").strip() or scheduler.get("daily_time", "16:00")
    scheduler["use_default_run_policy"] = (
        form.get("scheduler_use_default_run_policy", "false").strip().lower() == "true"
    )
    scheduler["process_all_todos_max"] = coerce_int(
        form.get("scheduler_process_all_todos_max", ""),
        scheduler.get("process_all_todos_max", 50),
    )
    approval["pipeline_version"] = "v1"
    approval.pop("v3", None)
    approval.pop("llm_identity_review", None)
    identity_enrichment = approval.setdefault("identity_enrichment", {})
    identity_enrichment["enabled"] = form.get("identity_enrichment_enabled", "false").strip().lower() == "true"
    identity_enrichment["provider"] = "aliyun_bailian"
    identity_enrichment["base_url"] = (
        form.get("identity_enrichment_base_url", "").strip().rstrip("/")
        or str(identity_enrichment.get("base_url") or "https://dashscope.aliyuncs.com/compatible-mode/v1").rstrip("/")
    )
    identity_enrichment["api_key_env"] = "DASHSCOPE_API_KEY"
    identity_enrichment["model"] = form.get("identity_enrichment_model", "").strip() or "qwen3.7-flash"
    identity_enrichment["timeout_seconds"] = max(
        3,
        min(15, coerce_int(form.get("identity_enrichment_timeout_seconds", ""), identity_enrichment.get("timeout_seconds", 10))),
    )
    identity_enrichment["max_calls_per_batch"] = max(
        1,
        min(100, coerce_int(form.get("identity_enrichment_max_calls_per_batch", ""), identity_enrichment.get("max_calls_per_batch", 20))),
    )
    identity_enrichment["max_calls_per_day"] = max(
        0,
        min(10000, coerce_int(form.get("identity_enrichment_max_calls_per_day", ""), identity_enrichment.get("max_calls_per_day", 200))),
    )
    settings.pop("enrichment_v2", None)
    scheduler["approval_write_mode"] = normalize_web_write_mode(
        form.get("scheduler_approval_write_mode", ""),
        default=normalize_web_write_mode(str(scheduler.get("approval_write_mode", "disabled"))),
    )
    scheduler["approval_write_min_confidence"] = (
        form.get("scheduler_approval_write_min_confidence", "").strip()
        or scheduler.get("approval_write_min_confidence", "0.8")
    )
    scheduler["auto_pass"] = False
    scheduler["skip_manual_review_lists"] = (
        form.get("scheduler_skip_manual_review_lists", "false").strip().lower() == "true"
    )

    notification = settings.setdefault("notification", {})
    dingtalk = notification.setdefault("dingtalk", {})
    dingtalk["enabled"] = form.get("dingtalk_notification_enabled", "false").strip().lower() == "true"
    dingtalk["at_all"] = form.get("dingtalk_at_all", "false").strip().lower() == "true"

    stream = settings.setdefault("dingtalk_stream", {})
    stream["enabled"] = form.get("dingtalk_stream_enabled", "false").strip().lower() == "true"
    stream["corp_id"] = form.get("dingtalk_stream_corp_id", "").strip()
    stream["agent_id"] = form.get("dingtalk_stream_agent_id", "").strip()
    stream["robot_code"] = form.get("dingtalk_stream_robot_code", "").strip()
    stream["open_conversation_id"] = form.get("dingtalk_stream_open_conversation_id", "").strip()
    stream["client_id_env"] = "DINGTALK_STREAM_CLIENT_ID"
    stream["client_secret_env"] = "DINGTALK_STREAM_CLIENT_SECRET"
    stream["api_token_env"] = "DINGTALK_STREAM_API_TOKEN"
    stream["require_at_in_group"] = True
    settings["dingtalk_control"] = {"admin_user_ids": admins,
        "management_group_ids": parse_target_list_numbers(form.get("dingtalk_management_group_ids", ""))}

    chat = settings.setdefault("dingtalk_chat", {})
    chat["enabled"] = form.get("dingtalk_chat_enabled", "false") == "true"
    chat["use_main_llm"] = form.get("dingtalk_chat_use_main_llm", "true") == "true"
    chat["provider"] = "openai_compatible"
    chat["base_url"] = form.get("dingtalk_chat_base_url", "").strip()
    chat["model"] = form.get("dingtalk_chat_model", "").strip()
    if persona is not None:
        chat["persona_prompt"] = persona
    for name, default, low, high in (("timeout_seconds", 20, 3, 60), ("context_turns", 4, 0, 8), ("requests_per_minute", 6, 1, 30)):
        chat[name] = max(low, min(high, coerce_int(form.get("dingtalk_chat_" + name, str(default)), default)))

    memory_sync = settings.setdefault("memory_sync", {})
    memory_sync["enabled"] = form.get("memory_sync_enabled", "false").strip().lower() == "true"
    memory_sync["provider"] = "webdav"
    if form.get("memory_sync_auto_config") is not None:
        memory_sync["auto_config"] = form["memory_sync_auto_config"] == "true"
    memory_sync["base_url"] = (
        form.get("memory_sync_base_url", "").strip()
        or memory_sync.get("base_url")
        or "https://dav.jianguoyun.com/dav/"
    )
    memory_sync["remote_dir"] = (
        form.get("memory_sync_remote_dir", "").strip()
        or memory_sync.get("remote_dir")
        or "reagent-approval-bot"
    )
    if form.get("memory_sync_clear_cert"):
        memory_sync.pop("server_cert", None)
        memory_sync.pop("cert_url", None)
    elif form.get("memory_sync_cert"):
        memory_sync.update(server_cert=form["memory_sync_cert"].strip(), cert_url=memory_sync["base_url"])
    memory_sync["username_env"] = "JIANGUOYUN_WEBDAV_USER"
    memory_sync["password_env"] = "JIANGUOYUN_WEBDAV_PASSWORD"
    memory_sync["keep_versions"] = coerce_int(
        form.get("memory_sync_keep_versions", ""),
        memory_sync.get("keep_versions", 10),
    )
    memory_sync["auto_upload_after_memory_change"] = (
        form.get("memory_sync_auto_upload_after_memory_change", "false").strip().lower() == "true"
    )
    memory_sync["check_remote_on_startup"] = (
        form.get("memory_sync_check_remote_on_startup", "false").strip().lower() == "true"
    )

    save_settings(settings)

    return runtime_config_snapshot()


def update_env_file(path: Path, updates: dict[str, str]) -> None:
    lines = path.read_text(encoding="utf-8").splitlines() if path.exists() else []
    seen: set[str] = set()
    output: list[str] = []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in line:
            output.append(line)
            continue

        key = line.split("=", 1)[0].strip()
        if key in updates:
            output.append(f"{key}={escape_env_value(updates[key])}")
            seen.add(key)
        else:
            output.append(line)

    for key, value in updates.items():
        if key not in seen:
            output.append(f"{key}={escape_env_value(value)}")

    atomic_write_text(path, "\n".join(output).rstrip() + "\n")
    load_dotenv(path, override=True)


def escape_env_value(value: str) -> str:
    if any(char.isspace() for char in value) or "#" in value:
        return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return value


def coerce_int(value: str, fallback: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(fallback)


def coerce_float(value: str, fallback: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(fallback)


ERP_WRITTEN_V1_START = "2026-08-11"
ERP_WRITTEN_SCOPE = "自 2026-08-11 起，合计 V1 已核验保存和 WorkBuddy 已保存的 ERP 明细。同一明细仅计一次，按最早有据可查的日期归月。"

# (list number, ERP record ID, list sequence, date)
ErpWriteEvidence = tuple[str, str, str, str]


def _extract_workbuddy_saved_records(state_path: Path, batch_name: str) -> list[ErpWriteEvidence]:
    """Extract deduplication keys and batch date for saved items in a WorkBuddy state.json."""
    try:
        payload = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return []
    if not isinstance(payload, dict):
        return []

    if len(batch_name) >= 8 and batch_name[:8].isdigit():
        batch_date = f"{batch_name[:4]}-{batch_name[4:6]}-{batch_name[6:8]}"
    else:
        batch_date = str(payload.get("submitted_at") or payload.get("updated_at") or "")[:10]

    records: list[ErpWriteEvidence] = []
    for item in payload.get("items") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").strip().lower() != "saved":
            continue
        inp = item.get("input") or {}
        if not isinstance(inp, dict):
            inp = {}
        ln = str(inp.get("试剂清单号") or "").strip()
        erp_id = str(inp.get("_erp_record_id") or "").strip()
        sequence = str(inp.get("序号") or "").strip()
        if not ln and not erp_id:
            ln, erp_id = "key", str(item.get("key") or "").strip()
        if not erp_id and not (ln and sequence):
            continue
        records.append((ln, erp_id, sequence, batch_date))
    return records


def _extract_v1_saved_records(path: Path) -> list[ErpWriteEvidence]:
    try:
        content = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    start = re.search(r"(?m)^(\d{4}-\d{2}-\d{2})T\d{2}:\d{2}:\d{2} START suggestions\s*$", content)
    if not start or start[1] < ERP_WRITTEN_V1_START or "Dry-run mode is enabled;" in content:
        return []
    number = ""
    day = start[1]
    records: list[ErpWriteEvidence] = []
    for line in content.splitlines():
        timestamp = re.match(r"(\d{4}-\d{2}-\d{2})[ T]\d{2}:\d{2}:\d{2}", line)
        if timestamp:
            day = timestamp[1]
        detail = re.match(r"(?:当前清单号:\s*|Processing selected todo detail \d+:\s*|Opening target task detail from todo page \d+:\s*)(SJ\d+)\s*$", line)
        if detail:
            number = detail[1]
            continue
        if not number:
            continue
        api = re.match(r"\[api_property_confirmed\] sequence=(\d+) record_id=(\d+)\b", line)
        web = re.fullmatch(r"Save verified for sequence (\d+): True \(clicked_save=True\)\s*", line)
        if api:
            records.append((number, api[2], api[1], day))
        elif web:
            records.append((number, "", web[1], day))
    return records


def _load_erp_written_stats(root_dir: Path, settings: dict[str, Any], today_dt: date,
                            trend_days: list[date]) -> dict[str, Any]:
    """Combine verified V1 saves with WorkBuddy saves at ERP detail grain."""
    workbuddy_cfg = settings.get("workbuddy") if isinstance(settings, dict) else {}
    batch_rel = str((workbuddy_cfg or {}).get("batch_dir") or "data/workbuddy")
    batch_dir = root_dir / batch_rel

    evidence: list[ErpWriteEvidence] = []
    for state_path in batch_dir.glob("*/state.json"):
        evidence.extend(cached_file_payload(
            "workbuddy_erp_saved_with_sequence",
            state_path,
            lambda p=state_path: _extract_workbuddy_saved_records(p, p.parent.name),
        ))
    for log_path in (root_dir / "data" / "logs" / "runs").glob("*_suggestions.log"):
        evidence.extend(cached_file_payload(
            "v1_erp_verified_saves", log_path, lambda p=log_path: _extract_v1_saved_records(p),
        ))

    today_iso = today_dt.isoformat()
    evidence = [row for row in evidence if row[3] and row[3] <= today_iso]
    ids_by_sequence: dict[tuple[str, str], set[str]] = defaultdict(set)
    for number, erp_id, sequence, _ in evidence:
        if erp_id and number and sequence:
            ids_by_sequence[number, sequence].add(erp_id)
    seen_dates: dict[tuple[str, str, str], str] = {}
    for number, erp_id, sequence, day in evidence:
        if not erp_id:
            matches = ids_by_sequence.get((number, sequence), set())
            if len(matches) > 1:
                continue  # A reused sequence cannot identify a single ERP line.
            erp_id = next(iter(matches), "")
        uid = (number, "id", erp_id) if erp_id else (number, "sequence", sequence)
        seen_dates[uid] = min(day, seen_dates.get(uid, day))
    day_counts = Counter(seen_dates.values())
    months = Counter(day[:7] for day in seen_dates.values())

    return {
        "total": len(seen_dates),
        "month": months[today_iso[:7]],
        "today": day_counts[today_iso],
        "by_month": dict(sorted(months.items())),
        "trend": [
            {
                "iso": day.isoformat(),
                "date": day.strftime("%m-%d"),
                "approved": int(day_counts.get(day.isoformat(), 0)),
                "review": 0,
            }
            for day in trend_days
        ],
    }


def cockpit_metrics_summary(root_dir: Path = ROOT_DIR) -> dict[str, Any]:
    """Read-only cached operational KPIs for the overview cockpit."""
    today_dt = datetime.now().date()
    month_index = today_dt.year * 12 + (today_dt.month - 1) - 5
    six_month_start = today_dt.replace(year=month_index // 12, month=month_index % 12 + 1, day=1)
    span_days = (today_dt - six_month_start).days + 1
    days = [six_month_start + timedelta(days=offset) for offset in range(span_days)]
    trend_map: dict[str, dict[str, Any]] = {
        day.isoformat(): {"iso": day.isoformat(), "date": day.strftime("%m-%d"), "approved": 0, "review": 0}
        for day in days
    }
    today_iso = today_dt.isoformat()

    memory_total = 0
    memory_reusable = 0
    memory_verified = 0
    total_reuses = 0
    today_count = 0
    memory_categories: dict[str, int] = {}

    settings = load_settings()
    memory = ReagentMemory.from_settings(settings, root_dir)
    memory_path = memory.path

    def _load_memory_stats() -> dict[str, Any]:
        stats = {
            "memory_total": 0,
            "memory_reusable": 0,
            "memory_verified": 0,
            "total_reuses": 0,
            "today_count": 0,
            "trend": {k: dict(v) for k, v in trend_map.items()},
            "categories": {},
        }
        if not memory_path.exists():
            return stats
        try:
            uri = f"file:{memory_path.resolve().as_posix()}?mode=ro"
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as conn:
                row = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total,
                        SUM(CASE WHEN reusable = 1 AND conflict = 0 THEN 1 ELSE 0 END) AS reusable_cnt,
                        SUM(CASE WHEN manual_verified = 1 THEN 1 ELSE 0 END) AS verified_cnt,
                        SUM(CASE WHEN use_count > 0 THEN use_count ELSE 0 END) AS reuse_sum,
                        SUM(CASE WHEN substr(updated_at, 1, 10) = ? OR substr(last_used_at, 1, 10) = ? THEN 1 ELSE 0 END) AS today_cnt
                    FROM reagent_memory
                    """,
                    (today_iso, today_iso),
                ).fetchone()
                if row:
                    stats["memory_total"] = int(row[0] or 0)
                    stats["memory_reusable"] = int(row[1] or 0)
                    stats["memory_verified"] = int(row[2] or 0)
                    stats["total_reuses"] = int(row[3] or 0)
                    stats["today_count"] = int(row[4] or 0)

                min_day = days[0].isoformat()
                for day_key, approved_cnt, review_cnt in conn.execute(
                    """
                    SELECT
                        substr(updated_at, 1, 10) AS day_key,
                        SUM(CASE WHEN need_manual_review = 0 THEN 1 ELSE 0 END) AS approved_cnt,
                        SUM(CASE WHEN need_manual_review = 1 THEN 1 ELSE 0 END) AS review_cnt
                    FROM reagent_memory
                    WHERE substr(updated_at, 1, 10) >= ?
                    GROUP BY day_key
                    """,
                    (min_day,),
                ).fetchall():
                    if day_key in stats["trend"]:
                        stats["trend"][day_key]["approved"] = int(approved_cnt or 0)
                        stats["trend"][day_key]["review"] = int(review_cnt or 0)

                for cat, cnt in conn.execute(
                    """
                    SELECT final_category, COUNT(*)
                    FROM reagent_memory
                    WHERE final_category != ''
                    GROUP BY final_category
                    ORDER BY COUNT(*) DESC
                    """
                ).fetchall():
                    stats["categories"][str(cat)] = int(cnt or 0)
        except Exception:  # noqa: BLE001
            return stats
        return stats

    if memory_path.exists():
        cached = cached_file_payload(f"cockpit_memory_v2:{today_iso}", memory_path, _load_memory_stats)
    else:
        cached = _load_memory_stats()

    memory_total = int(cached.get("memory_total", 0))
    memory_reusable = int(cached.get("memory_reusable", 0))
    memory_verified = int(cached.get("memory_verified", 0))
    total_reuses = int(cached.get("total_reuses", 0))
    today_count = int(cached.get("today_count", 0))
    memory_categories = dict(cached.get("categories") or {})
    trend_180d = [dict(cached.get("trend", {}).get(day.isoformat(), trend_map[day.isoformat()])) for day in days]
    trend_15d = trend_180d[-15:]

    approval = approval_summary(root_dir)
    review_queue = review_queue_summary(root_dir)
    status = manager.status(light=True)
    summary = status.get("run_summary") or {}
    write_success = int(summary.get("write_success") or summary.get("api_write_success") or 0)
    write_failure = int(summary.get("write_failure") or summary.get("api_verify_failure") or 0)
    write_total = write_success + write_failure
    write_success_rate = round((write_success / write_total) * 100.0, 1) if write_total > 0 else None

    total_processed = memory_total + total_reuses
    reusable_rate = round((memory_reusable / memory_total) * 100.0, 1) if memory_total > 0 else 0.0
    batch_categories = dict(approval.get("categories") or {})
    category_source = "latest_batch" if batch_categories else "memory"
    categories = batch_categories if batch_categories else memory_categories

    erp_written = _load_erp_written_stats(root_dir, settings, today_dt, days)

    return {
        "total_processed": total_processed,
        "erp_written_total": erp_written["total"],
        "erp_written_month": erp_written["month"],
        "erp_written_today": erp_written["today"],
        "erp_written_trend_7d": erp_written["trend"][-7:],
        "erp_written_trend_180d": erp_written["trend"],
        "erp_written_by_month": erp_written["by_month"],
        "erp_written_scope": ERP_WRITTEN_SCOPE,
        "memory_total": memory_total,
        "memory_reusable": memory_reusable,
        "memory_verified": memory_verified,
        "total_reuses": total_reuses,
        "today_count": today_count,
        "reusable_rate": reusable_rate,
        "pending_review": int(review_queue.get("pending") or 0),
        "latest_batch_rows": int(approval.get("rows") or 0),
        "write_success": write_success,
        "write_failure": write_failure,
        "write_success_rate": write_success_rate,
        "trend_180d": trend_180d,
        "trend_15d": trend_15d,
        "trend_7d": trend_15d[-7:],
        "categories": categories,
        "category_source": category_source,
    }


manager = AutomationJobManager()
