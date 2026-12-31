"""Small, resumable file hand-off to the WorkBuddy reagent project.

No model calls or chemical decisions live here. ERP identity comes exclusively
from the saved input, never from an ID invented in the returned spreadsheet.
"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator
from uuid import uuid4

import pandas as pd
from openpyxl import load_workbook

from audit_logger import AuditLogger
from category_mapper import erp_candidates_for_rule_category, erp_property_options, to_erp_property
from excel_exports import write_excel_atomic
from erp_api_client import ErpListNotPending, require_pending_match_records
from runtime_paths import source_root
from task_control import checkpoint, TaskControl
from workbuddy_result_writer import (
    FIXED_WRITER_INSTRUCTIONS, JUDGMENTS_NAME, RESULT_COLUMNS, WRITER_NAME,
    parse_judgments, publish_result, read_judgments, valid_basis,
)
from workbuddy_rules import copy_compact, publish_compact, verify_compact
from workbuddy_consistency import classification_key, conflicting_groups, reagent_group_key
from workbuddy_identity import IDENTITY_INSTRUCTIONS, IDENTITY_POLICY_VERSION, identity_result_issue, parse_identity_assessment, batch_identity_lookup
from reagent_name_catalog import load_catalog, search_hints
from workbuddy_evidence import raw_assessment, evidence_issue


REVIEW_CATEGORIES = {"", "需人工复核", "无法判定", "证据不足"}
EMPTY_PROPERTIES = {"", "-", "—"}
MAX_BATCH_SIZE = 100
WEB_BATCH_TIMEOUTS = {20: 900, 30: 1200, 50: 1500}
SUPERSEDED_FAILURE = "superseded_failed"
ISOLATED_RESPONSE_FAILURE = "protocol_isolated"
DISCARDED_FOR_REJUDGMENT = "operator_discarded_for_rejudgment"
# An explicit overwrite prompt is terminal: the existing library record is kept.
LIBRARY_DONE = {"created_verified", "existing_unchanged", "needs_confirmation", "skipped_list_approved"}
JSON_INPUT_NAME = "input.json"
MAX_JUDGMENTS_BYTES = 1024 * 1024


def batch_in_scope(state: dict[str, Any], scope: set[str] | None, *, reject_partial: bool = False) -> bool:
    if scope is None:
        return True
    numbers = {item["input"]["试剂清单号"] for item in state["items"]}
    if reject_partial and numbers & scope and not numbers <= scope:
        raise RuntimeError(f"批次 {state['batch_id']} 与所选清单部分重合，请选择原批次的全部清单：{', '.join(sorted(numbers))}。")
    return numbers <= scope


def pending_model_review(item: dict[str, Any]) -> bool:
    return item.get("status") == "review" and item.get("error_code") in {
        "MODEL_UNRESOLVED", "DUPLICATE_CATEGORY_CONFLICT", "REJUDGMENT_CATEGORY_CONFLICT"}


def requires_review(state: dict[str, Any], item: dict[str, Any]) -> bool:
    return pending_model_review(item) or item["key"] in (state.get("replacement") or {}).get("identity_review", [])


def configured_batch_size(config: dict[str, Any]) -> int:
    value = config.get("batch_size", 20)
    if isinstance(value, bool) or not str(value).strip().isdigit():
        raise ValueError("workbuddy.batch_size 必须是 1–100 的整数。")
    size = int(value)
    if not 1 <= size <= MAX_BATCH_SIZE:
        raise ValueError("workbuddy.batch_size 必须是 1–100 的整数。")
    return size


def web_batch_sizes(config: dict[str, Any]) -> list[int]:
    accepted = config.get("accepted_batch_sizes") or []
    if config.get("fixed_result_writer") is not True or 30 not in accepted:
        return [20]
    return [20, 30, 50] if 50 in accepted else [20, 30]


def text(value: Any) -> str:
    return "" if value is None or value is False else str(value).strip()


def record_identity(record: dict[str, Any]) -> dict[str, str]:
    from workbuddy_aqueous import formulation_spec

    identity = {
        "试剂清单号": text(record.get("试剂清单号") or record.get("清单号")),
        "_erp_record_id": text(record.get("_erp_record_id") or record.get("id")),
        "试剂名称": text(record.get("试剂名称") or record.get("name")),
        "CAS号": text(record.get("CAS号") or record.get("cas_code")),
        "序号": text(record.get("序号") or record.get("sequence")),
        "type": text(record.get("type")),
        "desc": text(record.get("desc")),
    }
    relevant_spec = formulation_spec(record)
    if relevant_spec:
        identity["_formulation_spec"] = relevant_spec
    return identity


def record_key(record: dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(record_identity(record), ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def stable_erp_identity(record: dict[str, Any]) -> tuple[str, str]:
    return text(record.get("试剂清单号")), text(record.get("_erp_record_id"))


def judgment_input(record: dict[str, Any]) -> tuple[str, ...]:
    identity = record_identity(record)
    return tuple(identity.get(field, "") for field in ("试剂名称", "CAS号", "type", "desc", "_formulation_spec"))


def review_can_be_rejudged(state: dict[str, Any], item: dict[str, Any], *, explicitly_requested: bool = False) -> bool:
    # Only a settled model-review result can be replaced automatically. Never
    # replay uncertain ERP/library operations, operator holds or dispatch failures.
    return (state.get("status") == "review_pending" and not state.get("operator_stop_task")
            and not state.get("replacement") and item.get("status") == "review"
            and (item.get("error_code") == "MODEL_UNRESOLVED"
                 or explicitly_requested and item.get("error_code") in {
                     "DUPLICATE_CATEGORY_CONFLICT", "REJUDGMENT_CATEGORY_CONFLICT",
                 })
            and not item.get("attempts") and not item.get("write_started")
            and not item.get("library") and not item.get("operator_confirmed_category"))


def rejudged_review_keys(batches: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """Resolve durable per-row lineage without modifying historical review data."""
    originals = {(batch["batch_id"], item["key"]): (batch, item)
                 for batch in batches for item in batch["items"] if batch.get("batch_id") and item.get("key")}
    replaced = set()
    for batch in batches:
        if (batch.get("status") == "superseded_before_dispatch"
                or (batch.get("operator_disposition") or {}).get("reason") == DISCARDED_FOR_REJUDGMENT):
            continue
        for item in batch["items"]:
            for prior in item.get("rejudges", []):
                key = (prior["batch_id"], prior["record_key"])
                original = originals.get(key)
                if original is None or key[0] == batch["batch_id"]:
                    continue
                old_batch, old_item = original
                if (review_can_be_rejudged(old_batch, old_item, explicitly_requested=bool(prior.get("request_id")))
                        and stable_erp_identity(old_item["input"]) == stable_erp_identity(item["input"])
                        and (judgment_input(old_item["input"]) != judgment_input(item["input"])
                             or prior.get("request_id"))):
                    replaced.add(key)
    return replaced


class WorkBuddyBridge:
    def __init__(self, root_dir: Path, settings: dict[str, Any]):
        self.root_dir = Path(root_dir)
        self.settings = settings
        self.config = settings.get("workbuddy", {}) or {}
        self.directory = self.root_dir / self.config.get("batch_dir", "data/workbuddy")
        self.audit = AuditLogger.from_settings(settings, self.root_dir)
        self._batch_cache: dict[Path, tuple[int, int, dict[str, Any]]] = {}

    def rules_path(self) -> Path:
        path = Path(self.settings.get("paths", {}).get("structured_rules_excel", "config/rules_structured.xlsx"))
        return path if path.is_absolute() else self.root_dir / path

    def request_review_rejudgment(self, batch_id: str, record_keys: list[str], reason: str) -> dict[str, Any]:
        """Authorize selected settled reviews for a future run; never write ERP."""
        if not record_keys or not reason.strip():
            raise ValueError("必须选择复核记录并填写重新判定原因。")
        with self.exclusive():
            batches = self.batches()
            batch = next((state for state in batches if state["batch_id"] == batch_id), None)
            rejudged = rejudged_review_keys(batches)
            selected = {item["key"]: item for item in (batch or {}).get("items", [])
                        if item["key"] in record_keys}
            if (not batch or len(selected) != len(set(record_keys))
                    or any(not review_can_be_rejudged(batch, item, explicitly_requested=True) or (batch_id, key) in rejudged
                           for key, item in selected.items())):
                raise ValueError("仅能重新判定未尝试写入、未隔离且尚未被替代的模型复核记录。")
            current_digest = hashlib.sha256(self.rules_path().read_bytes()).hexdigest()
            if (batch.get("rules_sha256") == current_digest
                    and any(i.get("error_code") == "REJUDGMENT_CATEGORY_CONFLICT" for i in selected.values())):
                raise ValueError("同版规则的复判类别冲突须先核对，不重复投递。")
            request = {"batch_id": batch_id, "record_keys": sorted(selected), "reason": reason.strip(),
                       "policy_version": IDENTITY_POLICY_VERSION,
                       "rules_sha256": current_digest}
            request_id = hashlib.sha256(json.dumps(request, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            path = self.directory / "review_rejudgments" / f"{request_id}.json"
            if not path.exists():
                path.parent.mkdir(parents=True, exist_ok=True)
                request.update(request_id=request_id, requested_at=datetime.now().isoformat())
                temporary = path.with_suffix(".tmp")
                temporary.write_text(json.dumps(request, ensure_ascii=False, indent=2), encoding="utf-8")
                self._replace_checkpoint(temporary, path)
                self.audit.info(json.dumps({"event": "workbuddy_review_rejudgment_requested", **request}, ensure_ascii=False))
            return json.loads(path.read_text(encoding="utf-8"))

    def _requested_rejudgments(self, rule_digest: str) -> dict[tuple[str, str], str]:
        result = {}
        for path in (self.directory / "review_rejudgments").glob("*.json"):
            request = json.loads(path.read_text(encoding="utf-8"))
            if request["policy_version"] == IDENTITY_POLICY_VERSION and request["rules_sha256"] == rule_digest:
                for key in request["record_keys"]:
                    result[request["batch_id"], key] = request["request_id"]
        return result

    def controlled_review_request(self, request_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9a-f]{64}", request_id):
            raise ValueError("受控重跑请求ID无效。")
        request = json.loads((self.directory / "review_rejudgments" / f"{request_id}.json").read_text(encoding="utf-8"))
        if (request.get("request_id") != request_id or request.get("policy_version") != IDENTITY_POLICY_VERSION
                or request.get("rules_sha256") != hashlib.sha256(self.rules_path().read_bytes()).hexdigest()):
            raise ValueError("受控重跑请求与当前规则或身份策略不一致。")
        parent = next((batch for batch in self.batches() if batch["batch_id"] == request["batch_id"]), None)
        selected = [item for item in (parent or {}).get("items", []) if item["key"] in request["record_keys"]]
        if len(selected) != len(request["record_keys"]) or any(
                not review_can_be_rejudged(parent, item, explicitly_requested=True) for item in selected):
            raise ValueError("受控重跑的原始复核记录已变化或不再安全。")
        return {**request, "inputs": [item["input"] for item in selected]}

    def controlled_review_records(self, request: dict[str, Any], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
        expected = {stable_erp_identity(identity): identity for identity in request["inputs"]}
        found = {}
        for record in records:
            identity = record_identity(record)
            stable = stable_erp_identity(identity)
            if stable not in expected:
                continue
            if stable in found or identity != expected[stable]:
                raise ValueError("受控重跑明细重复或名称/CAS/规格已变化，未继续写入。")
            found[stable] = record
        if set(found) != set(expected):
            raise ValueError("未读到全部受控重跑明细，未执行部分范围写入。")
        audit_path = self.directory / "controlled_scope" / f"{request['request_id']}.json"
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        current = {"/".join(stable_erp_identity(record_identity(row))): text(row.get("物化特性")) for row in records}
        baseline = json.loads(audit_path.read_text(encoding="utf-8"))["before"] if audit_path.exists() else current
        allowed = {"/".join(key) for key in expected}
        outside_changes = [key for key, value in baseline.items() if key not in allowed and current.get(key) != value]
        payload = {"before": baseline, "latest": current, "outside_changes": outside_changes}
        temporary = audit_path.with_suffix(".pending")
        temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        self._replace_checkpoint(temporary, audit_path)
        selected = [record for record in found.values() if text(record.get("物化特性")) in EMPTY_PROPERTIES]
        print(f"[workbuddy controlled] 固定 {len(expected)} 条；仍为空 {len(selected)} 条；其他记录不处理。", flush=True)
        return selected

    def publish_compact_rules(self, workbook: bytes | None = None) -> Path:
        return publish_compact(self.directory / ".rules-cache", self.rules_path().read_bytes() if workbook is None else workbook)

    def _compact_fallback(self, state: dict[str, Any], error: Exception) -> None:
        self.audit.info(json.dumps({"event": "workbuddy_compact_fallback", "batch_id": state["batch_id"],
                                    "rules_sha256": state["rules_sha256"], "detail": str(error)}, ensure_ascii=False))
        print(f"[workbuddy] 批次 {state['batch_id']} 改用本批 XLSX 分段读取：{error}", flush=True)

    def dispatch_prompts(self, state: dict[str, Any]) -> tuple[str, str, str]:
        """Return full prompt, follow-up prompt, and the verified rule representation."""
        path = self.batch_path(state)
        prompt = (path / "prompt.txt").read_text(encoding="utf-8")
        version = state["rules_sha256"]
        if hashlib.sha256((path / "rules.xlsx").read_bytes()).hexdigest() != version:
            raise ValueError("本批规则快照被修改，禁止投递。")
        if state.get("json_handoff"):
            self._verify_json_handoff(state)
            return self._json_handoff_prompt(state), "", "json"
        fixed_writer = state.get("result_writer_sha256")
        if fixed_writer and hashlib.sha256((path / WRITER_NAME).read_bytes()).hexdigest() != fixed_writer:
            raise ValueError("本批固定写表脚本被修改，禁止投递。")
        delivery = FIXED_WRITER_INSTRUCTIONS if fixed_writer else (
            "使用 Python/openpyxl 读输入和模板，按五列协议校验并关闭 pending 后重命名为 result.xlsx，再回复对应批次完成标记。"
        )
        compact_sha = state.get("compact_rules_sha256")
        if compact_sha:
            try:
                if self.config.get("compact_rules") is not True:
                    raise ValueError("紧凑规则开关已关闭。")
                verify_compact(path, version, compact_sha)
            except (OSError, ValueError, KeyError, TypeError) as error:
                self._compact_fallback(state, error)
                state.pop("compact_rules_sha256")
                self.save(state)
                compact_sha = None
        if compact_sha:
            prompt = (f"按 WB-EXCEL-v1 执行批次目录：{path}。仅处理本批，不访问 ERP 或其他批次。"
                      "本批 rules.xlsx 的完整等价读取版为 rules_compact。"
                      f"源版本 SHA-256 为 {version}。先读取 rules_compact/manifest.json 核对版本，"
                      "再按编号每次工具调用只读一个 part 文本，完整读取所有段。保留各表的原列序和规则优先级。"
                      f"禁止合并输出各段、重读 XLSX 或查阅旧结果。{delivery}")
        elif self.config.get("compact_rules") is True:
            prompt += "\n只读取本批原始 XLSX。分段完整读取规则和示例，禁止一次输出整表或引用旧批次结果。"
        followup = (f"按 WB-EXCEL-v1 续做同一会话的新批次目录：{path}。仅处理本批，不访问 ERP 或旧结果。"
                    f"本批 rules.xlsx 源 SHA-256 为 {version}。核对版本相同后沿用本会话已完整读取的规则，"
                    "包括优先级、阈值、排除条件和示例。只在需要时定向核对，不全量重读。"
                    f"若规则或版本无法确认，停止并说明。{delivery}")
        return prompt, followup, "compact" if compact_sha else "xlsx"

    def _json_handoff_prompt(self, state: dict[str, Any]) -> str:
        return (
            f"本任务明确使用 WB-JSON-v1 隔离试验协议，不使用项目旧的 Excel 读取或写表交付步骤。"
            f"本批目录：{self.batch_path(state)}。仅处理本批，不访问 ERP、其他批次或外部连接器。"
            f"用普通文件工具读取 {JSON_INPUT_NAME} 和 rules_compact/manifest.json；"
            f"核对清单的源规则 SHA-256 为 {state['rules_sha256']}，依编号逐段读取所有 part 文本。"
            "按完整规则独立判定，保留优先级、阈值、排除条件与示例；信息不足填“需人工复核”，不要猜测。"
            f"只在本批目录写 UTF-8 {JUDGMENTS_NAME}，JSON 数组每条只含三个字符串字段："
            "记录ID、物化特性类别、判断依据。记录ID原样返回，不能重复、遗漏；依据写明适用规则及事实来源。"
            "不要读取或写入 Excel，不运行终端命令或脚本，不修改输入、规则或其他文件。"
            f"写完只回复【判定交付】{state['batch_id']}；失败则说明原因。"
        )

    def _verify_json_handoff(self, state: dict[str, Any]) -> None:
        path = self.batch_path(state)
        for name in (JSON_INPUT_NAME, "input.xlsx", "result_template.xlsx"):
            file = path / name
            if file.resolve() != file or hashlib.sha256(file.read_bytes()).hexdigest() != state["json_handoff"].get(name):
                raise ValueError(f"本批试验输入或模板摘要不匹配：{name}。")
        verify_compact(path, state["rules_sha256"], state["compact_rules_sha256"])

    def publish_json_result(self, state: dict[str, Any]) -> bool:
        """Publish the standard Excel result locally after a confirmed JSON dispatch."""
        if not state.get("json_handoff"):
            return False
        path = self.batch_path(state)
        judgments = path / JUDGMENTS_NAME
        if not judgments.exists():
            return False
        if state["status"] != "waiting_result":
            raise ValueError("试验批次不在等待结果阶段。")
        if hashlib.sha256((path / "rules.xlsx").read_bytes()).hexdigest() != state["rules_sha256"]:
            raise ValueError("本批规则快照被修改，禁止发布结果。")
        self._verify_json_handoff(state)
        payload = self._read_json_judgments(state, judgments)
        parse_judgments(payload, {item["key"] for item in state["items"]})
        digest = hashlib.sha256(payload).hexdigest()
        if state.get("judgments_sha256", digest) != digest:
            raise ValueError("判定文件在冻结后发生变化，保留现场并停止。")
        # Persist before publication so a restart can retry without changing the accepted content.
        state["judgments_sha256"] = digest
        self.save(state)
        publish_result(path, judgments_payload=payload)
        return True

    @staticmethod
    def _read_json_judgments(state: dict[str, Any], judgments: Path) -> bytes:
        started = state.get("dispatch_started_at")
        if state.get("dispatch_state") != "submitted" or not started:
            raise ValueError("试验批次未确认投递，拒绝处理结果。")
        if judgments.resolve() != judgments or not judgments.is_file():
            raise ValueError("试验判定文件路径无效，拒绝处理结果。")
        with judgments.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if info.st_size > MAX_JUDGMENTS_BYTES or info.st_mtime < started:
                raise ValueError("试验判定文件大小或时间无效，拒绝处理结果。")
            payload = stream.read(MAX_JUDGMENTS_BYTES + 1)
            final = os.fstat(stream.fileno())
        if len(payload) != info.st_size or final.st_size != info.st_size or final.st_mtime_ns != info.st_mtime_ns:
            raise ValueError("试验判定文件大小或时间无效，拒绝处理结果。")
        return payload

    @staticmethod
    def _held_identities(batches: Iterable[dict[str, Any]]) -> set[tuple[str, str]]:
        return {
            stable_erp_identity(item["input"])
            for batch in batches
            if batch["status"] == ISOLATED_RESPONSE_FAILURE or (
                batch["status"] == SUPERSEDED_FAILURE
                and (batch.get("operator_disposition") or {}).get("reason") == "operator_closed_uncertain_dispatch_without_replay"
            )
            for item in batch["items"]
        }

    @staticmethod
    def isolatable_pauses(batches: Iterable[dict[str, Any]]) -> dict[tuple[str, str], set[tuple[str, str]]]:
        pauses = {}
        for batch in batches:
            task_id = batch.get("operator_stop_task")
            if (not task_id or not (batch["status"] == "waiting_result"
                                    or batch["status"] == "operator_stopped" and batch.get("resume_status") == "waiting_result")
                    or batch.get("dispatch_state") != "submitted"
                    or batch.get("result_sha256") or not batch["items"]):
                continue
            if any(item.get("status") != "pending" or item.get("attempts") != 0
                   or item.get("write_started") or item.get("library") for item in batch["items"]):
                continue
            identities = {stable_erp_identity(item["input"]) for item in batch["items"]}
            if len(identities) == len(batch["items"]) and all(number and record_id for number, record_id in identities):
                pauses[task_id, batch["batch_id"]] = identities
        return pauses

    def review_batch(self, task: dict[str, Any]) -> dict[str, Any] | None:
        details = task.get("details") or {}
        owners = {task.get("task_id"), *(details.get("resume_ancestors") or [])}
        if task.get("action") != "workbuddy_loop" or not details.get("batch_id"):
            return None
        return next((batch for batch in self.batches() if batch["batch_id"] == details["batch_id"]
                     and (batch.get("operator_stop_task") in owners
                          or (not batch.get("operator_stop_task") and batch.get("dispatch_state") == "sending"
                              and TaskControl.failed_workbuddy_dispatch(task))
                          or (batch.get("operator_disposition") or {}).get("task_id") == task["task_id"])), None)

    def failed_dispatch_requires_review(self, task: dict[str, Any]) -> bool:
        # The checkpoint is written before the durable "sending" marker; the phase alone proves neither outcome.
        batch_id = (task.get("details") or {}).get("batch_id")
        if not isinstance(batch_id, str) or not batch_id:
            return True
        try:
            path = self.batch_path({"batch_id": batch_id})
            batch = json.loads((path / "state.json").read_text(encoding="utf-8"))
            if not isinstance(batch, dict) or batch.get("batch_id") != batch_id:
                return True
            disposition = batch.get("operator_disposition") or {}
            if batch.get("status") == SUPERSEDED_FAILURE and disposition.get("reason") in {
                DISCARDED_FOR_REJUDGMENT, "operator_closed_uncertain_dispatch_without_replay",
            }:
                return False
            if batch.get("status") not in {"waiting_result", "superseded_before_dispatch"}:
                return True
            if any(batch.get(key) for key in (
                "dispatch_state", "dispatch_started_at", "submitted_at", "workbuddy_request",
                "result_sha256", "replacement", "operator_stop_task",
            )):
                return True
            if any((path / name).exists() for name in ("result.xlsx", JUDGMENTS_NAME)):
                return True
            items = batch["items"]
            return not items or any(
                item["status"] != "pending" or item.get("attempts") != 0
                or item.get("write_started") or item.get("library") for item in items
            )
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return True

    def can_discard_review(self, task: dict[str, Any], batch: dict[str, Any]) -> bool:
        if (batch.get("operator_disposition") or {}).get("reason") == DISCARDED_FOR_REJUDGMENT:
            return batch["operator_disposition"].get("task_id") == task["task_id"]
        if batch.get("dispatch_state") == "sending":
            if batch.get("dispatch_mode") == "headless" and int(batch.get("headless_pid") or 0):
                from workbuddy_headless import _pid_is_alive
                if _pid_is_alive(int(batch["headless_pid"])):
                    return False
            path = self.batch_path(batch)
            return (batch["status"] in {"waiting_result", "operator_stopped"} and bool(batch["items"])
                    and not batch.get("result_sha256") and not batch.get("replacement")
                    and not (path / "result.xlsx").exists() and not (path / JUDGMENTS_NAME).exists()
                    and all(item["status"] == "pending" and item.get("attempts") == 0
                            and not item.get("write_started") and not item.get("library") for item in batch["items"]))
        submitted = batch.get("submitted_at") or batch.get("dispatch_started_at")
        timeout = batch.get("result_timeout_seconds", self.config.get("result_timeout_seconds", 900))
        return (bool(self.isolatable_pauses([batch])) and isinstance(submitted, (int, float))
                and time.time() >= submitted + int(timeout)
                and not batch.get("replacement") and not (self.batch_path(batch) / "result.xlsx").exists())

    def discard_review(self, task: dict[str, Any], batch: dict[str, Any]) -> None:
        if not self.can_discard_review(task, batch):
            raise ValueError("仅能作废已超时或送达不明、没有可用结果且从未开始 ERP 写入的投递。")
        if batch["status"] != SUPERSEDED_FAILURE:
            batch["status"] = SUPERSEDED_FAILURE
            batch["operator_disposition"] = {"reason": DISCARDED_FOR_REJUDGMENT,
                                             "task_id": task["task_id"], "at": datetime.now().isoformat()}
            batch.pop("operator_stop_task", None)
            self.save(batch)
            self.audit.info(json.dumps({"event": "workbuddy_result_discarded", "batch_id": batch["batch_id"],
                                        **batch["operator_disposition"]}, ensure_ascii=False))
        TaskControl(self.root_dir).close_workbuddy_review(
            task["task_id"], task["details"].get("resume_ancestors") or [], batch["batch_id"])

    def require_no_operator_hold(self, state: dict[str, Any]) -> None:
        if state.get("status") != "completed" and state["batch_id"] in TaskControl(self.root_dir).cleared_batch_ids():
            raise RuntimeError("旧任务的本地恢复状态已人工清除；批次证据仍保留，禁止自动重发或写入。")
        batches = self.batches()
        held = self._held_identities(batches)
        allowed = self.authorized_pause_ids()
        held.update(identity for (task_id, _), identities in self.isolatable_pauses(batches).items()
                    if task_id not in allowed for identity in identities)
        if held.intersection(stable_erp_identity(item["input"]) for item in state["items"]):
            raise RuntimeError(f"批次 {state['batch_id']} 包含原投递待处置记录；未发送、导入或写入。")

    def pause_operator_batch(self, state: dict[str, Any] | None) -> None:
        if not state or state.get("status") in {"completed", "review_pending"}:
            return
        task_id = os.getenv("AUTOMATION_TASK_ID", "")
        state["resume_status"] = state.get("resume_status") or state["status"]
        state["operator_stop_task"] = task_id
        state["status"] = "operator_stopped"
        self.save(state)
        if task_id:
            items = state.get("items", [])
            control = TaskControl(self.root_dir)
            if not control.get(task_id)["details"].get("scope_frozen"):
                control.record_details(task_id, scope=sorted({item["input"]["试剂清单号"] for item in items}), scope_frozen=True)
            TaskControl(self.root_dir).record_details(task_id,
                batch_id=state["batch_id"], count_scope="batch", saved=max(control.get(task_id)["details"].get("saved", 0), sum(item.get("status") == "saved" for item in items)),
                pending_library=sum(item.get("status") == "saved" and state.get("generate_library", False) and (item.get("library") or {}).get("status") not in LIBRARY_DONE for item in items),
                remaining=sum(item.get("status") == "pending" for item in items),
                uncertain=sum(item.get("error_code") in {"ERP_WRITE", "ERP_ERROR"} or (item.get("library") or {}).get("status") in {"sending", "failed"} for item in items))

    def restore_authorized_pause(self, scope: set[str] | None = None, *,
                                 isolated: set[tuple[str, str]] | None = None) -> None:
        resume = os.getenv("RESUME_STOPPED_TASK_ID", "")
        allowed = self.authorized_pause_ids()
        for state in self.batches():
            if state.get("status") == "completed" or not (state.get("operator_stop_task") or state.get("status") == "operator_stopped"):
                continue
            if (state.get("operator_stop_task"), state["batch_id"]) in (isolated or set()):
                continue
            if not batch_in_scope(state, scope, reject_partial=True):
                continue
            if not resume or state.get("operator_stop_task") not in allowed:
                raise RuntimeError("存在人工停止批次，请从 Web UI 核对恢复。")
            if state.get("status") == "operator_stopped":
                state["status"] = state.pop("resume_status", "waiting_result")
                self.save(state)

    def authorized_pause_ids(self) -> set[str]:
        resume = os.getenv("RESUME_STOPPED_TASK_ID", "")
        if not resume:
            return set()
        ids = {resume}
        task_id = os.getenv("AUTOMATION_TASK_ID", "")
        if task_id:
            ids.update(TaskControl(self.root_dir).get(task_id).get("details", {}).get("resume_ancestors") or [])
        return ids

    def release_prepared_pause(self, state: dict[str, Any]) -> None:
        if (state.get("operator_stop_task") in self.authorized_pause_ids()
                and state.get("status") == "waiting_result" and not state.get("dispatch_state")
                and not (self.batch_path(state) / "result.xlsx").exists()
                and not any(i.get("attempts") or i.get("write_started") for i in state["items"])):
            state.pop("operator_stop_task", None)
            self.save(state)

    def matched_records(self, client: Any, number: str, *, dry_run: bool) -> list[dict[str, Any]]:
        checkpoint("读取 WorkBuddy 清单", current_list=number)
        records = client.fetch_reagent_detail(number)
        try:
            require_pending_match_records(records)
        except ErpListNotPending as error:
            print(f"[workbuddy] 清单 {number} 已非待审批，跳过：{error}", flush=True)
            self.audit.info(json.dumps({"event": "workbuddy_list_skipped", "list_number": number,
                                        "reason": str(error)}, ensure_ascii=False))
            return []
        if dry_run or not any(text(r.get("物化特性")) in EMPTY_PROPERTIES for r in records):
            return records
        # One operation per list, even if its line-id set later changes. Persist before send;
        # an interrupted request must be reconciled, never blindly repeated.
        key = hashlib.sha256(json.dumps([number, sorted(text(r.get("_erp_record_id")) for r in records)], ensure_ascii=False).encode()).hexdigest()
        path = self.directory / "erp_matches.json"
        history = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        previous_matches = [entry for entry in history.values() if entry.get("list_number") == number]
        if previous_matches:
            if any(entry["status"] != "completed" for entry in previous_matches):
                raise RuntimeError(f"清单 {number} 上次一键匹配结果待核对，未自动重试。")
            return records
        def persist():
            self.directory.mkdir(parents=True, exist_ok=True)
            temporary = path.with_suffix(".tmp")
            temporary.write_text(json.dumps(history, ensure_ascii=False, indent=2), encoding="utf-8")
            self._replace_checkpoint(temporary, path)
        history[key] = {"list_number": number, "status": "sending", "started_at": datetime.now().isoformat()}
        checkpoint("ERP 一键匹配前", current_list=number)
        persist()
        try:
            outcome = client.match_reagent_list(number)
        except ErpListNotPending as error:
            # The second read caught a return/completion before the RPC write.
            # Remove only this attempt's marker; no ambiguous write took place.
            del history[key]
            persist()
            print(f"[workbuddy] 清单 {number} 匹配前已非待审批，跳过：{error}", flush=True)
            self.audit.info(json.dumps({"event": "workbuddy_list_skipped", "list_number": number,
                                        "reason": str(error)}, ensure_ascii=False))
            return []
        except Exception as error:
            history[key].update(status="needs_reconciliation", detail=str(error))
            persist()
            self.audit.info(json.dumps({"event": "workbuddy_erp_match", **history[key]}, ensure_ascii=False))
            raise
        history[key].update(status="completed", changes=outcome["changes"],
                            completed_at=datetime.now().isoformat(),
                            remaining_count=sum(text(row.get("物化特性")) in EMPTY_PROPERTIES for row in outcome["records"]))
        persist()
        self.audit.info(json.dumps({"event": "workbuddy_erp_match", **history[key]}, ensure_ascii=False))
        print(f"[workbuddy] 一键匹配 {number}：完成，{len(outcome['changes'])} 条类别变化。", flush=True)
        checkpoint("ERP 一键匹配已核对", current_list=number)
        return outcome["records"]

    @contextmanager
    def exclusive(self) -> Iterator[None]:
        """OS lock is released even when a worker is killed; no stale lock flag."""
        self.directory.mkdir(parents=True, exist_ok=True)
        with (self.directory / ".lock").open("a+b") as stream:
            try:
                # Windows byte-range locks also prohibit reads from another
                # handle. Inspect length, not the byte another worker locked.
                if stream.seek(0, os.SEEK_END) == 0:
                    stream.write(b"0")
                    stream.flush()
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as error:
                raise RuntimeError("另一个 WorkBuddy 批次正在处理，请勿重复启动。") from error
            try:
                yield
            finally:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream, fcntl.LOCK_UN)

    def batches(self) -> list[dict[str, Any]]:
        batches = []
        seen: set[Path] = set()
        for path in sorted(self.directory.glob("*/state.json")):
            seen.add(path)
            stat = path.stat()
            cached = self._batch_cache.get(path)
            if cached is not None and cached[0] == stat.st_mtime_ns and cached[1] == stat.st_size:
                state = cached[2]
            else:
                state = json.loads(path.read_text(encoding="utf-8"))
                if path.parent.name != state["batch_id"]:
                    raise ValueError(f"批次目录与状态不一致：{path}")
                self._batch_cache[path] = (stat.st_mtime_ns, stat.st_size, state)
            batches.append(state)
        for stale in [p for p in self._batch_cache if p not in seen]:
            self._batch_cache.pop(stale, None)
        return batches

    def has_unsettled_batch(self) -> bool:
        if any((state["status"] in {"imported", "needs_attention", "operator_stopped"}
               or state["status"] == "waiting_result" and (state.get("dispatch_state") or state.get("replacement")))
               and not self.reconciled_batch(state)
               for state in self.batches()):
            return True
        matches = self.directory / "erp_matches.json"
        return matches.is_file() and any(
            entry["status"] != "completed" for entry in json.loads(matches.read_text(encoding="utf-8")).values())

    def erp_observation(self, state: dict[str, Any], item: dict[str, Any]) -> dict[str, Any]:
        from workbuddy_reconciliation import latest
        return latest(self.batch_path(state) / "erp_reconciliation.json", item)

    def reconciled_batch(self, state: dict[str, Any]) -> bool:
        """Completed or quarantined from auto-writing; this never proves batch approval."""
        from workbuddy_reconciliation import candidate, DONE, UNVERIFIED
        affected = [i for i in state["items"] if candidate(i, state.get("generate_library", False))]
        return bool(affected) and not state.get("operator_stop_task") and all(
            self.erp_observation(state, item).get("status") in DONE | UNVERIFIED
            and (item.get("status") != "saved" or self.erp_observation(state, item).get("status") == "list_approved")
            for item in affected)

    def unresolved_in_scope(self, state: dict[str, Any], scope: set[str]) -> bool:
        from workbuddy_reconciliation import candidate, DONE, UNVERIFIED
        return any(i["input"]["试剂清单号"] in scope and candidate(i, state.get("generate_library", False))
                   and self.erp_observation(state, i).get("status") not in DONE | UNVERIFIED
                   for i in state["items"])

    def batch_path(self, state: dict[str, Any]) -> Path:
        batch_id = state["batch_id"]
        if not batch_id or Path(batch_id).name != batch_id or any(c not in "0123456789_abcdef" for c in batch_id):
            raise ValueError("批次 ID 无效")
        path = (self.directory / batch_id).resolve()
        if path.parent != self.directory.resolve():
            raise ValueError("批次路径越界")
        return path

    def save(self, state: dict[str, Any]) -> None:
        path = self.batch_path(state) / "state.json"
        state["updated_at"] = datetime.now().isoformat(timespec="seconds")
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        self._replace_checkpoint(temporary, path)
        self._batch_cache.pop(path, None)

    @staticmethod
    def _replace_checkpoint(temporary: Path, path: Path) -> None:
        # Windows readers/virus scanners can briefly deny rename. Retry only
        # this local commit, never the ERP operation guarded by the checkpoint.
        for attempt in range(6):
            try:
                temporary.replace(path)
                return
            except PermissionError:
                if attempt == 5:
                    raise
                time.sleep(0.05 * (2 ** attempt))

    def check_before_dispatch(self, state: dict[str, Any], client: Any, *,
                              details: dict[str, list[dict[str, Any]]] | None = None) -> list[str]:
        """Recheck unsent batch against ERP without changing it or its state."""
        cache = {} if details is None else details
        problems = []
        for item in state["items"]:
            identity = item["input"]
            number = identity["试剂清单号"]
            if number not in cache:
                cache[number] = client.fetch_reagent_detail(number)
            matches = [r for r in cache[number] if text(r.get("_erp_record_id") or r.get("id")) == identity["_erp_record_id"]]
            reason = ""
            if len(matches) != 1:
                reason = "ERP 明细不存在或不唯一"
            elif record_identity({**matches[0], "试剂清单号": number}) != identity:
                reason = "ERP 明细身份或判定信息已变化"
            elif matches[0].get("_erp_parent_state") != "wait":
                reason = "ERP 清单不是待审批状态或状态不可读取"
            elif "物化特性" not in matches[0]:
                reason = "ERP 未返回物化特性"
            elif text(matches[0]["物化特性"]) not in EMPTY_PROPERTIES:
                reason = f"ERP 物化特性已为 {text(matches[0]['物化特性'])}"
            if reason:
                problems.append(f"{number}/{identity['_erp_record_id']}：{reason}")
        return problems

    def prepare(self, records: Iterable[dict[str, Any]], *, compact: bool = False,
                scope: set[str] | None = None, require_full: bool = False,
                json_handoff: bool = False, isolated: set[tuple[str, str]] | None = None,
                record_keys: set[str] | None = None, in_flight=None) -> dict[str, Any] | None:
        checkpoint("准备 WorkBuddy 批次")
        existing = self.batches()
        cleared = TaskControl(self.root_dir).cleared_batch_ids()
        if any(state["batch_id"] in cleared and state.get("status") != "completed"
               and not (state.get("status") == SUPERSEDED_FAILURE
                        and (state.get("operator_disposition") or {}).get("reason") == DISCARDED_FOR_REJUDGMENT)
               and batch_in_scope(state, scope, reject_partial=True) for state in existing):
            raise RuntimeError("此范围存在已清除任务状态的未完成旧批次，请先人工核对；不会自动重发或写入。")
        allowed_pauses = self.authorized_pause_ids()
        if any((state.get("status") == "operator_stopped" or state.get("operator_stop_task"))
               and state.get("status") != "completed"
               and (state.get("operator_stop_task"), state["batch_id"]) not in (isolated or set())
               and batch_in_scope(state, scope, reject_partial=True)
               and state.get("operator_stop_task") not in allowed_pauses for state in existing):
            raise RuntimeError("存在人工停止的 WorkBuddy 批次，必须通过 Web UI 核对后恢复。")
        mode = self.config.get("prompt_mode", "full")
        if mode not in {"full", "project"}:
            raise ValueError("workbuddy.prompt_mode 必须为 full 或 project。")
        rule_bytes = self.rules_path().read_bytes()
        rule_digest = hashlib.sha256(rule_bytes).hexdigest()
        waiting = [s for s in existing if s["status"] == "waiting_result" and s["rules_sha256"] == rule_digest
                   and (not in_flight or s["batch_id"] not in in_flight.jobs)
                   and (s.get("operator_stop_task"), s["batch_id"]) not in (isolated or set())
                   and batch_in_scope(s, scope, reject_partial=True)]
        if waiting:
            if record_keys is not None and any(item["key"] not in record_keys for item in waiting[0]["items"]):
                raise ValueError("存在范围外未完成批次，受控重跑不接管。")
            return waiting[0]
        # A failed row is retried from its original batch, not silently reissued.
        known = {item["key"] for s in existing if s["rules_sha256"] == rule_digest
                 and s["status"] != "superseded_before_dispatch"
                 and (s.get("operator_disposition") or {}).get("reason") != DISCARDED_FOR_REJUDGMENT
                 for item in s["items"]}
        held = self._held_identities(existing)
        held.update(identity for key, identities in self.isolatable_pauses(existing).items()
                    if key in (isolated or set()) for identity in identities)
        rejudged = rejudged_review_keys(existing)
        requests = self._requested_rejudgments(rule_digest)
        pending_reviews: dict[tuple[str, str], list[tuple[dict[str, Any], dict[str, Any]]]] = {}
        for state in existing:
            for item in state["items"]:
                if requires_review(state, item) and (state["batch_id"], item["key"]) not in rejudged:
                    pending_reviews.setdefault(stable_erp_identity(item["input"]), []).append((state, item))
        stable_ids: set[tuple[str, str]] = set()
        selected = []
        size = configured_batch_size(self.config)
        for record in records:
            if record_keys is not None and record_key(record) not in record_keys:
                continue
            identity = record_identity(record)
            if not identity["_erp_record_id"] or not identity["试剂清单号"]:
                raise ValueError("WorkBuddy 输入缺少稳定明细 ID 或清单号。")
            stable_id = (identity["试剂清单号"], identity["_erp_record_id"])
            reviews = pending_reviews.get(stable_id, [])
            requested = any((state["batch_id"], item["key"]) in requests for state, item in reviews)
            if (record_key(record) in known and not requested) or text(record.get("物化特性")) not in EMPTY_PROPERTIES:
                continue
            if stable_id in held or any(not review_can_be_rejudged(
                                           state, item, explicitly_requested=(state["batch_id"], item["key"]) in requests)
                                       or (judgment_input(identity) == judgment_input(item["input"])
                                           and (state["batch_id"], item["key"]) not in requests)
                                       for state, item in reviews):
                continue
            if any(
                stable_erp_identity(item["input"]) == stable_id
                and not requires_review(state, item)
                and (item.get("status") != "saved" or state.get("generate_library")
                     and (item.get("library") or {}).get("status") not in LIBRARY_DONE)
                and state["status"] not in {"completed", SUPERSEDED_FAILURE, "superseded_before_dispatch"}
                and (reviews or state.get("dispatch_state")
                     or state["status"] in {"imported", "needs_attention", "operator_stopped"})
                for state in existing for item in state["items"]
            ):
                continue
            if in_flight and classification_key(identity) in in_flight.reserved():
                continue
            if stable_id in stable_ids:
                raise ValueError("输入中同一 ERP 明细 ID 对应多条不同记录。")
            stable_ids.add(stable_id)
            known.add(record_key(record))
            selected_item = {"key": record_key(record), "input": identity, "status": "pending", "attempts": 0}
            if record.get("_workbuddy_existing_peer_category"):
                selected_item["existing_peer_category"] = text(record["_workbuddy_existing_peer_category"])
            if reviews:
                selected_item["rejudges"] = [{"batch_id": state["batch_id"], "record_key": item["key"],
                                             **({"request_id": requests[state["batch_id"], item["key"]]}
                                                if (state["batch_id"], item["key"]) in requests else {})}
                                             for state, item in reviews]
            selected.append(selected_item)
            if len(selected) == size:
                break
        if require_full and len(selected) != size:
            raise RuntimeError(f"一键匹配后不足 {size} 条待判定记录，未投递试跑。")
        if not selected:
            return None
        return self._create_batch(selected, rule_bytes, size, compact=compact, json_handoff=json_handoff)

    def _create_batch(self, selected: list[dict[str, Any]], rule_bytes: bytes, size: int, *,
                      compact: bool, batch_id: str | None = None, replacement: dict[str, Any] | None = None,
                      json_handoff: bool = False) -> dict[str, Any]:
        mode = (replacement or {}).get("prompt_mode", self.config.get("prompt_mode", "full"))
        rule_digest = hashlib.sha256(rule_bytes).hexdigest()
        writer = None
        if replacement is not None and replacement.get("result_writer_sha256"):
            writer = (self.batch_path(replacement) / WRITER_NAME).read_bytes()
            if hashlib.sha256(writer).hexdigest() != replacement["result_writer_sha256"]:
                raise ValueError("原批次固定写表脚本已变化。")
        elif replacement is None and not json_handoff and self.config.get("fixed_result_writer") is True:
            writer = (source_root() / "src" / "workbuddy_result_writer.py").read_bytes()
        batch_id = batch_id or self._new_batch_id()
        state = {"batch_id": batch_id, "status": "waiting_result", "rules_sha256": rule_digest,
                 "identity_policy_version": IDENTITY_POLICY_VERSION, "batch_size_limit": size, "items": selected}
        policy = replacement if replacement is not None else self.config
        if not json_handoff and policy.get("adopt_explicit_model_category") is True:
            state["adopt_explicit_model_category"] = True
        verification = ((replacement or {}).get("require_query_verification", True) if replacement is not None
                        else (self.config.get("headless") or {}).get("require_query_verification", True))
        if verification is False:
            state["require_query_verification"] = False
        from reagent_memory import ReagentMemory
        from reagent_name_catalog import name_key
        catalog = load_catalog(self.root_dir, self.settings)
        ambiguous = {name_key(term) for term in catalog.get("ambiguous_terms", {})}
        learned = ReagentMemory.from_settings(self.settings, self.root_dir).spelling_hints(
            [item["input"]["试剂名称"] for item in selected])
        lookup = batch_identity_lookup(self.root_dir, self.settings, catalog)
        for item in selected:
            evidence = lookup(item["input"])
            if evidence:
                item["identity_evidence"] = evidence
            raw = item["input"]["试剂名称"]
            hints = search_hints(catalog, raw)
            prior = learned.get(raw)
            if (prior and not evidence and name_key(raw) not in ambiguous
                    and item["input"].get("CAS号", "") in {"", "-", "—", prior["cas"]}):
                hints = {"candidate_names": [prior["standard_name"]], "sources": [prior["url"]],
                         "advisory_only": True, "scope_confirmed": False,
                         "reason": "历史核实的错字候选，仅供本次核对，不自动替换名称或CAS。"}
            if hints:
                item["name_search_hints"] = hints
        if replacement is not None:
            state["replaces_batch_id"] = replacement["batch_id"]
        timeout = self.config.get("selected_result_timeout_seconds")
        if replacement is not None:
            timeout = replacement.get("result_timeout_seconds", timeout)
        if timeout is not None:
            state["result_timeout_seconds"] = timeout
        path = self.batch_path(state)
        path.mkdir(parents=True, exist_ok=replacement is not None)
        (path / "rules.xlsx").write_bytes(rule_bytes)
        from workbuddy_decision import prepare as prepare_rule_plan
        prepare_rule_plan(self, state)
        if json_handoff:
            self.publish_compact_rules(rule_bytes)
            state["compact_rules_sha256"] = copy_compact(self.directory / ".rules-cache", path, rule_digest)
        elif compact:
            try:
                state["compact_rules_sha256"] = copy_compact(self.directory / ".rules-cache", path, rule_digest)
            except (OSError, ValueError, KeyError, TypeError) as error:
                self._compact_fallback(state, error)
        rows = [{**item["input"], "批次ID": batch_id, "记录ID": item["key"],
                 **({"本地身份核验": json.dumps(item["identity_evidence"], ensure_ascii=False)}
                    if item.get("identity_evidence") else {}),
                 **({"名称搜索候选": json.dumps(item["name_search_hints"], ensure_ascii=False)}
                    if item.get("name_search_hints") else {}),
                 **({"本地名称规则预判": json.dumps(item["name_rule_plan"], ensure_ascii=False)}
                    if item.get("name_rule_plan") else {})} for item in selected]
        write_excel_atomic(pd.DataFrame(rows), path / "input.xlsx")
        result_rows = [{"批次ID": batch_id, "记录ID": i["key"], "试剂名称": i["input"]["试剂名称"], "物化特性类别": "", "判断依据": ""} for i in selected]
        write_excel_atomic(pd.DataFrame(result_rows, columns=RESULT_COLUMNS), path / "result_template.xlsx")
        if json_handoff:
            (path / JSON_INPUT_NAME).write_text(json.dumps({"batch_id": batch_id, "items": rows},
                                                          ensure_ascii=False, indent=2), encoding="utf-8")
            state["json_handoff"] = {name: hashlib.sha256((path / name).read_bytes()).hexdigest()
                                     for name in (JSON_INPUT_NAME, "input.xlsx", "result_template.xlsx")}
        prompt = (
            f"试剂审批批次 {batch_id}，共 {len(selected)} 条。独立判定，不访问或写入 ERP，不修改规则。\n"
            f"输入：{path / 'input.xlsx'}\n规则：{path / 'rules.xlsx'}\n"
            f"请完整读取本批规则（含优先级及排除条件），以此快照为准。\n"
            f"{IDENTITY_INSTRUCTIONS}\n"
            "优先复用已有 Excel 处理工具或可用 Python 环境，避免每批新建环境或重复安装依赖。\n"
            f"填写模板：{path / 'result_template.xlsx'}，仅一个工作表 Sheet1，严格五列：{'、'.join(RESULT_COLUMNS)}。\n"
            "批次ID、记录ID、试剂名称原样返回，每条一行，不漏项、不重复，不使用公式。"
            "同一清单内名称、CAS、type 和 desc 相同的重复试剂须给出一致类别；信息不足时统一说明疑点，不猜测。"
            "无法判定时类别填“需人工复核”，判断依据说明缺失信息；不得猜测。"
            "判断依据写明适用规则和事实来源，模型知识如实标注。\n"
            f"先完整保存并关闭 {path / 'result.pending.xlsx'}，最后重命名为 {path / 'result.xlsx'}。"
            "只有正式文件保存成功后才回复完成。不要只返回表格或代码。"
            "请在 pending 文件上完成校验，重命名必须是最后一次文件操作；发布后只回复完成，不再读取、修改或重建本批文件。"
        )
        if mode == "project":
            prompt = (f"按 WB-EXCEL-v1 执行批次目录：{path}。仅处理本批，结果保存到该目录的 result.xlsx。"
                      "本批使用本机 Python/openpyxl 读写 Excel，不使用表格子代理或编辑器 SDK，避免文件占用；"
                      "写完关闭文件后再重命名。分段完整读取规则及示例，避免整表输出截断。无需创建工作日志或额外产物。")
        if writer is not None:
            (path / WRITER_NAME).write_bytes(writer)
            state["result_writer_sha256"] = hashlib.sha256(writer).hexdigest()
            prompt = (
                f"按 WB-EXCEL-v1 执行批次目录：{path}。仅处理本批，不访问 ERP。"
                "用本机 Python/openpyxl 读取 input.xlsx，分段完整读取本批 rules.xlsx 并独立判定。"
                f"{FIXED_WRITER_INSTRUCTIONS}"
            )
        if json_handoff:
            prompt = self._json_handoff_prompt(state)
        if state.get("rule_first_version"):
            from workbuddy_decision import INSTRUCTIONS as RULE_FIRST_INSTRUCTIONS
            prompt += "\n" + RULE_FIRST_INSTRUCTIONS
        state["prompt_mode"] = mode
        (path / "prompt.txt").write_text(prompt, encoding="utf-8")
        self.save(state)
        self.audit.info(json.dumps({"event": "workbuddy_batch_prepared", "batch_id": batch_id, "rows": len(selected)}, ensure_ascii=False))
        return state

    @staticmethod
    def _new_batch_id() -> str:
        return datetime.now().strftime("%Y%m%d_%H%M%S_") + uuid4().hex[:8]

    def replace_failed_dispatch(self, state: dict[str, Any], client: Any, *, compact: bool,
                                still_failed: Callable[[], bool] | None = None) -> bool:
        """Reserve one replacement before materializing its files under the batch lock."""
        self.require_no_operator_hold(state)
        path = self.batch_path(state)
        if (state["status"] != "waiting_result" or state.get("dispatch_state") != "submitted"
                or state.get("replaces_batch_id") or state.get("result_sha256")
                or any(item.get("status") != "pending" or item.get("write_started") for item in state["items"])):
            raise RuntimeError("原批次不可自动补跑，结果与检查点已保留。")
        reservation = state.get("replacement")
        if reservation is None and (path / "result.xlsx").exists():
            return False
        rules = (path / "rules.xlsx").read_bytes()
        if hashlib.sha256(rules).hexdigest() != state["rules_sha256"] or rules != self.rules_path().read_bytes():
            raise RuntimeError("规则版本变化，需人工核对后补跑。")
        child = next((s for s in self.batches() if reservation and s["batch_id"] == reservation["id"]), None)
        if child is not None and child.get("replaces_batch_id") != state["batch_id"]:
            raise RuntimeError("补跑批次关联不一致。")
        if child is None:
            rows_by_list = {}
            selected, changed = [], []
            for item in state["items"]:
                identity = item["input"]
                number = identity["试剂清单号"]
                if number not in rows_by_list:
                    rows_by_list[number] = client.fetch_reagent_detail(number)
                matches = [r for r in rows_by_list[number] if text(r.get("_erp_record_id")) == identity["_erp_record_id"]]
                if (len(matches) != 1 or record_identity(matches[0]) != identity
                        or matches[0].get("_erp_parent_state") != "wait" or "物化特性" not in matches[0]):
                    changed.append(item["key"])
                elif text(matches[0]["物化特性"]) in EMPTY_PROPERTIES:
                    selected.append({"key": item["key"], "input": identity, "status": "pending", "attempts": 0})
            if reservation is None:
                if (path / "result.xlsx").exists() or still_failed is None or not still_failed():
                    return False
                reservation = state["replacement"] = {"id": self._new_batch_id(), "identity_review": changed}
                self.save(state)
            else:
                reservation["identity_review"] = list(dict.fromkeys(reservation["identity_review"] + changed))
            if selected:
                child = self._create_batch(selected, rules, state.get("batch_size_limit", 20), compact=compact,
                                           batch_id=reservation["id"], replacement=state)
        state["status"] = SUPERSEDED_FAILURE
        state["replacement"]["created"] = child is not None
        self.save(state)
        self.audit.info(json.dumps({"event": "workbuddy_failed_batch_replaced", "batch_id": state["batch_id"],
                                    **state["replacement"]}, ensure_ascii=False))
        print(f"[workbuddy] 已结束失败批次 {state['batch_id']}，补跑：{child['batch_id'] if child else '无剩余空项'}。",
              flush=True)
        if state["replacement"]["identity_review"]:
            print(f"[workbuddy attention] 批次 {state['batch_id']} 有 {len(state['replacement']['identity_review'])} 条 ERP 身份或状态变化，待核对。", flush=True)
        return True

    def reconcile_unsent_batch(self, state: dict[str, Any], client: Any, *,
                               details: dict[str, list[dict[str, Any]]] | None = None) -> bool:
        """Retire an unsent snapshot only when ERP categories have moved on."""
        if (state["status"] != "waiting_result" or state.get("dispatch_state")
                or (self.batch_path(state) / "result.xlsx").exists()
                or any(i.get("attempts", 0) or i.get("write_started") for i in state["items"])):
            return False
        cache = {} if details is None else details
        categories = {}
        for item in state["items"]:
            identity = item["input"]
            number = identity["试剂清单号"]
            if number not in cache:
                cache[number] = client.fetch_reagent_detail(number)
            matches = [r for r in cache[number] if text(r.get("_erp_record_id")) == identity["_erp_record_id"]]
            if (len(matches) != 1 or record_identity(matches[0]) != identity
                    or matches[0].get("_erp_parent_state") != "wait" or "物化特性" not in matches[0]):
                raise RuntimeError("旧批次 ERP 身份或状态变化，需核对，未自动结束。")
            categories[item["key"]] = text(matches[0]["物化特性"])
        changed = sum(c not in EMPTY_PROPERTIES for c in categories.values())
        if not changed:
            return False
        state.update(status="superseded_before_dispatch", reconciliation={"reason": "未发送批次中已有记录由ERP完成分类，按当前状态重新组批。", "categories": categories})
        self.save(state)
        self.audit.info(json.dumps({"event": "workbuddy_unsent_superseded", "batch_id": state["batch_id"], "classified": changed, "categories": categories}, ensure_ascii=False))
        print(f"[workbuddy] 旧批次 {state['batch_id']} 未曾投递，{changed} 条已分类；原文件保留，按 ERP 当前状态重新组批。", flush=True)
        return True

    def isolate_response_failure(self, state: dict[str, Any], *, code: str, reason: str) -> None:
        path = self.batch_path(state)
        if (state["status"] != "waiting_result" or state.get("headless_pid")
                or state.get("result_sha256") or state.get("judgments_sha256")
                or (path / "result.xlsx").exists() or (path / JUDGMENTS_NAME).exists()):
            raise RuntimeError("无法确认批次在发布结果前失败，停止处理并保留现场。")
        state["status"] = ISOLATED_RESPONSE_FAILURE
        state["dispatch_state"] = "rejected"
        state["response_failure"] = {"code": code, "reason": reason, "at": datetime.now().isoformat(timespec="seconds")}
        self.save(state)

    def release_safe_isolated_batches(self, client: Any, scope: set[str] | None, *, dry_run: bool = False) -> list[str]:
        """Auto-release protocol_isolated batches when no result was published and all ERP rows remain empty."""
        released: list[str] = []
        details: dict[str, list[dict[str, Any]]] = {}
        for batch in self.batches():
            if batch.get("status") != ISOLATED_RESPONSE_FAILURE or not batch_in_scope(batch, scope):
                continue
            path = self.batch_path(batch)
            if (batch.get("dispatch_state") != "rejected" or batch.get("headless_pid")
                    or batch.get("replacement") or batch.get("result_sha256") or batch.get("judgments_sha256")
                    or (path / "result.xlsx").exists() or (path / JUDGMENTS_NAME).exists() or not batch.get("items")):
                continue
            safe = True
            for item in batch["items"]:
                identity = item["input"]
                number = identity["试剂清单号"]
                if number not in details:
                    details[number] = client.fetch_reagent_detail(number)
                matches = [r for r in details[number] if text(r.get("_erp_record_id") or r.get("id")) == identity["_erp_record_id"]]
                if (len(matches) != 1 or record_identity(matches[0]) != identity
                        or matches[0].get("_erp_parent_state") != "wait"
                        or text(matches[0].get("物化特性")) not in EMPTY_PROPERTIES):
                    safe = False
                    break
            if not safe:
                continue
            released.append(batch["batch_id"])
            if dry_run:
                continue
            batch["status"] = SUPERSEDED_FAILURE
            batch["operator_disposition"] = {
                "reason": DISCARDED_FOR_REJUDGMENT,
                "task_id": batch["batch_id"],
                "at": datetime.now().isoformat(timespec="seconds"),
            }
            self.save(batch)
            self.audit.info(json.dumps({
                "event": "workbuddy_isolated_auto_released",
                "batch_id": batch["batch_id"],
                "count": len(batch["items"]),
            }, ensure_ascii=False))
            print(f"[workbuddy] 已核验 ERP 为空并自动释放隔离批次：{batch['batch_id']}（{len(batch['items'])} 条），本轮将重新判定。",
                  flush=True)
        return released

    def load_results(self, state: dict[str, Any]) -> None:
        if state["status"] == ISOLATED_RESPONSE_FAILURE:
            raise ValueError("批次的模型回复未通过校验，禁止导入。")
        if state.get("replacement") or state["status"] == SUPERSEDED_FAILURE:
            raise ValueError("批次已交由补跑流程，禁止导入原结果。")
        self.require_no_operator_hold(state)
        rules = self.batch_path(state) / "rules.xlsx"
        if hashlib.sha256(rules.read_bytes()).hexdigest() != state["rules_sha256"]:
            raise ValueError("本批规则快照被修改，禁止导入。")
        judgments_payload = None
        if state.get("json_handoff"):
            self._verify_json_handoff(state)
            judgments_payload = self._read_json_judgments(state, self.batch_path(state) / JUDGMENTS_NAME)
            if hashlib.sha256(judgments_payload).hexdigest() != state.get("judgments_sha256"):
                raise ValueError("判定文件未经本机冻结或已发生变化，禁止导入。")
        elif state.get("dispatch_mode") == "headless" and state.get("judgments_sha256"):
            if state.get("compact_rules_sha256"):
                verify_compact(self.batch_path(state), state["rules_sha256"], state["compact_rules_sha256"])
            judgments_file = self.batch_path(state) / JUDGMENTS_NAME
            if judgments_file.resolve() != judgments_file or not judgments_file.is_file():
                raise ValueError("无头判定文件缺失或路径越界，禁止导入。")
            judgments_payload = judgments_file.read_bytes()
            if hashlib.sha256(judgments_payload).hexdigest() != state.get("judgments_sha256"):
                raise ValueError("无头判定文件未经本机冻结或已发生变化，禁止导入。")
        elif state.get("compact_rules_sha256"):
            verify_compact(self.batch_path(state), state["rules_sha256"], state["compact_rules_sha256"])
        path = self.batch_path(state) / "result.xlsx"
        if path.resolve() != path:
            raise ValueError("结果文件路径越界。")
        payload = path.read_bytes()
        digest = hashlib.sha256(payload).hexdigest()
        if state.get("result_sha256"):
            if digest != state["result_sha256"]:
                raise ValueError("已导入的结果文件发生变化；为避免同批混用，拒绝继续写入。")
            return
        # Read formulas as formulas: data_only would conceal them as cached values.
        import io
        workbook = load_workbook(io.BytesIO(payload), read_only=False, data_only=False, keep_links=False)
        try:
            if len(workbook.worksheets) != 1:
                raise ValueError("结果 Excel 必须只有一个工作表。")
            sheet = workbook.worksheets[0]
            if sheet.merged_cells.ranges:
                raise ValueError("结果 Excel 不允许合并单元格。")
            if sheet.max_row > len(state["items"]) + 1 or sheet.max_column != len(RESULT_COLUMNS):
                raise ValueError("结果 Excel 行列数不符合本批约定。")
            if any(c.data_type == "f" for row in sheet for c in row):
                raise ValueError("结果 Excel 不允许公式。")
            rows = list(sheet.iter_rows(values_only=True))
            if not rows or list(rows[0]) != RESULT_COLUMNS:
                raise ValueError(f"结果表头必须为：{'、'.join(RESULT_COLUMNS)}")
            expected = {i["key"]: i for i in state["items"]}
            judgments = None
            if state.get("result_writer_sha256") or state.get("json_handoff") or judgments_payload is not None:
                try:
                    judgments = (parse_judgments(judgments_payload, set(expected)) if judgments_payload is not None
                                 else read_judgments(self.batch_path(state) / JUDGMENTS_NAME, set(expected)))
                except (ValueError, OSError) as error:
                    raise self._result_rejection(state, "", f"原始判定文件校验失败。{error}") from error
            parsed = {}
            for raw in rows[1:]:
                if not any(v is not None for v in raw):
                    continue
                values = dict(zip(RESULT_COLUMNS, map(text, raw)))
                key = values["记录ID"]
                if key not in expected or key in parsed or values["批次ID"] != state["batch_id"]:
                    raise ValueError("结果存在重复记录、未知记录或批次不一致。")
                if values["试剂名称"] != expected[key]["input"]["试剂名称"]:
                    raise ValueError("试剂名称被修改。")
                if not valid_basis(values["判断依据"]):
                    raise self._result_rejection(state, key, "判断依据为空、仅含符号或不足两个有效字符。")
                if judgments is not None and raw[3:] != judgments[key]:
                    raise self._result_rejection(state, key, "结果 Excel 与原始判定不一致。")
                parsed[key] = values
            if set(parsed) != set(expected):
                raise ValueError("结果记录不完整，禁止部分导入。")
            from workbuddy_decision import finalize as finalize_decisions
            resolved = finalize_decisions(self, state, list(parsed.values()))
            parsed = {row["记录ID"]: {**parsed[row["记录ID"]], **row} for row in resolved}
            for key, values in parsed.items():
                expected[key]["result"] = values
            state["result_sha256"] = digest
            state["status"] = "imported"
            self.save(state)
        finally:
            workbook.close()

    def _result_rejection(self, state: dict[str, Any], key: str, reason: str) -> ValueError:
        batch = state["batch_id"]
        self.audit.warning(json.dumps({"event": "workbuddy_result_rejected", "batch_id": batch,
                                       "record_id": key, "detail": reason}, ensure_ascii=False))
        location = f"批次 {batch}" + (f" 记录 {key}" if key else "")
        return ValueError(f"{location}：{reason}")

    def rejudgment_conflicts(self, state: dict[str, Any]) -> dict[str, str]:
        """Compare explicit rejudgments with frozen suggestions, not the old review placeholder."""
        refs = [(item, ref) for item in state["items"] for ref in item.get("rejudges", [])
                if ref.get("request_id") and ref["record_key"] == item["key"]]
        if not refs:
            return {}
        parents = {b["batch_id"]: b for b in self.batches()}
        models = {}
        conflicts = {}
        for item, ref in refs:
            batch_id = ref["batch_id"]
            parent = parents[batch_id]
            if parent["rules_sha256"] != state["rules_sha256"] or not parent.get("rule_decisions_sha256"):
                continue
            if batch_id not in models:
                payload = (self.batch_path(parent) / "rule_decisions.json").read_bytes()
                if hashlib.sha256(payload).hexdigest() != parent["rule_decisions_sha256"]:
                    raise ValueError("原复判批次的判定记录已变化，禁止写入。")
                models[batch_id] = {r["记录ID"]: r["物化特性类别"] for r in json.loads(payload)["model_rows"]}
                repair = parent.get("evidence_repair") or {}
                if repair.get("initial_sha256"):
                    from workbuddy_evidence import initial_checkpoint
                    initial, _ = initial_checkpoint(self, parent)
                    for original in initial:
                        key = original["记录ID"]
                        if key in repair["target_keys"] and not to_erp_property(models[batch_id][key], self.settings):
                            models[batch_id][key] = original["物化特性类别"]
            previous = to_erp_property(models[batch_id][item["key"]], self.settings)
            current = to_erp_property(item["result"]["物化特性类别"], self.settings)
            if previous and current and previous != current:
                conflicts[item["key"]] = f"同一输入和规则下，原模型建议{previous}，复判为{current}，未写入，请核对。"
        return conflicts

    def duplicate_result_conflicts(self, state: dict[str, Any]) -> set[tuple[str, ...]]:
        """Check the entire incoming batch before any write, plus earlier batches."""
        evidence = []
        historical = [b for b in self.batches() if b["batch_id"] != state["batch_id"]
                      and b.get("rules_sha256") == state.get("rules_sha256")
                      and b.get("status") not in {SUPERSEDED_FAILURE, "superseded_before_dispatch", DISCARDED_FOR_REJUDGMENT}
                      and (b.get("operator_disposition") or {}).get("reason") != DISCARDED_FOR_REJUDGMENT]
        rejudged = rejudged_review_keys([*historical, state])
        for batch in [*historical, state]:
            for item in batch["items"]:
                if (batch["batch_id"], item["key"]) in rejudged:
                    continue
                category = (item.get("operator_confirmed_category") or item.get("reconciled_erp_category")
                            or (item.get("result") or {}).get("物化特性类别"))
                if category is None:
                    continue
                candidates = [c for c in erp_candidates_for_rule_category(category, self.settings)
                              if c in erp_property_options(self.settings)]
                evidence.append((item["input"], candidates[0] if len(candidates) == 1 else category))
        return conflicting_groups(evidence)

    def recheck_library_confirmations(self, number: str, client: Any) -> None:
        """Refresh explicit overwrite prompts; never replay unknown ERP writes."""
        pending = [(batch, item) for batch in self.batches() if batch.get("status") == "completed"
                   and not batch.get("operator_stop_task") for item in batch["items"]
                   if item["input"]["试剂清单号"] == number and item.get("status") == "saved"
                   and not item.get("error_code")
                   and (item.get("library") or {}).get("status") == "needs_confirmation"]
        if not pending:
            return
        rows = client.fetch_reagent_detail(number)
        if conflicting_groups([(r, text(r.get("物化特性"))) for r in rows]):
            raise ValueError("同单重复试剂当前分类不一致，须先核对后重新检查。")
        allowed = set(erp_property_options(self.settings)) - {"拒收类", "不建议接收类", *REVIEW_CATEGORIES, *EMPTY_PROPERTIES}
        for batch, item in pending:
            checkpoint("试剂库重新核对", batch_id=batch["batch_id"], current_list=number)
            identity = item["input"]
            matches = [r for r in rows if text(r.get("_erp_record_id")) == identity.get("_erp_record_id")]
            if (len(matches) != 1 or record_identity(matches[0]) != identity
                    or matches[0].get("_erp_parent_state") != "wait"
                    or text(matches[0].get("物化特性")) not in allowed):
                raise ValueError("试剂库重新核对失败：明细身份、状态或类别不符合要求。")
            previous = dict(item["library"])
            result = client.recheck_reagent_library_by_id(identity["_erp_record_id"], identity, previous.get("library_id"))
            if (result.get("status") != "existing_unchanged"
                    or result.get("library_id") != previous.get("library_id")
                    or result.get("erp_category") != text(matches[0].get("物化特性"))):
                raise ValueError("试剂库重新核对期间数据发生变化，保持待确认。")
            entry = {"at": datetime.now().isoformat(timespec="seconds"), "previous": previous,
                     "previous_erp_category": item.get("erp_category"), "observed": result}
            item.setdefault("library_rechecks", []).append(entry)
            item["library"] = result
            item["erp_category"] = result["erp_category"]
            item["reconciled_erp_category"] = result["erp_category"]
            self.save(batch)
            self.audit.info(json.dumps({"event": "workbuddy_library_rechecked", "batch_id": batch["batch_id"],
                "record_id": item["key"], **entry}, ensure_ascii=False))

    def process(self, state: dict[str, Any], client: Any, memory: Any, *, dry_run: bool = True,
                generate_library: bool = False, confirm_reviews: bool = False,
                import_audit: dict[str, Any] | None = None) -> dict[str, Any]:
        """Reconcile the original record before each write; no chemical reclassification."""
        if state.get("json_handoff") and not dry_run:
            raise RuntimeError("WB-JSON-v1 试验批次仅允许测试运行，禁止写入 ERP。")
        if state.get("status") == "operator_stopped":
            raise RuntimeError("人工停止批次禁止直接导入，请从受控恢复入口启动。")
        if not dry_run and self.reconciled_batch(state):
            print(f"[workbuddy reconciled] {state['batch_id']}：保留原审计，已核对/隔离记录不重复写入。", flush=True)
            return state
        checkpoint("校验 WorkBuddy 结果", batch_id=state["batch_id"])
        if state["status"] == "completed":
            return state
        validation_started = time.monotonic()
        self.load_results(state)
        if import_audit:
            self.audit.info(json.dumps({**import_audit, "event": "workbuddy_result_accepted",
                                       "batch_id": state["batch_id"], "result_sha256": state["result_sha256"],
                                       "validation_seconds": round(time.monotonic() - validation_started, 3)}, ensure_ascii=False))
            print(f"[workbuddy] 批次 {state['batch_id']}：{import_audit['confirmation']}；开始同步 ERP。", flush=True)
        if (not dry_run and hashlib.sha256(self.rules_path().read_bytes()).hexdigest() != state["rules_sha256"]
                and not (confirm_reviews and self.can_confirm_stale_reviews(state))):
            raise ValueError("正式规则已更新，本批旧版本结果禁止写入；请按新规则重新判定。")
        if not dry_run:
            # Freeze the operation requested on first import; resume must not
            # silently drop a pending library operation when UI mode changes.
            state.setdefault("generate_library", generate_library)
            if confirm_reviews:
                self._confirm_reviewed_rows(state, client)
        duplicate_conflicts = self.duplicate_result_conflicts(state)
        changed_categories = self.rejudgment_conflicts(state)
        from workbuddy_decision import adopted_model_decisions
        model_decisions = adopted_model_decisions(self, state)
        consensus_rule_ids = None
        name_rule_engine = None
        for item in state["items"]:
            checkpoint("WorkBuddy 明细安全点", batch_id=state["batch_id"])
            if item["status"] in {"saved", "review"} or item.get("error_code") == "SAVED_DECISION_MISMATCH":
                continue
            model_decision = model_decisions.get(item["key"])
            changed = item["key"] in changed_categories
            if changed and not (model_decision and "pending" in model_decision):
                reason = changed_categories[item["key"]]
                if not dry_run:
                    memory.record_workbuddy_result(state["batch_id"], item["key"], item["input"], item["result"],
                                                   category_only=True, conflict=True)
                    self._record(state, item, "review", "复判一致性", "REJUDGMENT_CATEGORY_CONFLICT", reason)
                else:
                    print(f"[workbuddy preview] {reason}", flush=True)
                continue
            if reagent_group_key(item["input"]) in duplicate_conflicts:
                if not dry_run:
                    memory.record_workbuddy_result(state["batch_id"], item["key"], item["input"], item["result"],
                                                   category_only=True, conflict=True)
                    self._record(state, item, "review", "一致性校验", "DUPLICATE_CATEGORY_CONFLICT",
                                 "同单相同试剂判定冲突，已暂停写入；请统一复核，不自动选择类别。")
                else:
                    print(f"[workbuddy preview] {item['input']['试剂名称']}：同单重复试剂判定冲突，正式运行将暂停写入。")
                continue
            result = item["result"]
            category = result["物化特性类别"]
            basis = str(result.get("判断依据") or "")
            assessment = parse_identity_assessment(basis)
            if assessment and assessment.get("source_ref") in {"local_name_rule", "local_aqueous_rule", "local_named_pure_rule"} and name_rule_engine is None:
                from workbuddy_decision import engine_for
                name_rule_engine = engine_for(self, state)
            if assessment and assessment.get("status") == "category_consensus" and consensus_rule_ids is None:
                from workbuddy_decision import candidate_rule_categories, engine_for
                name_rule_engine = name_rule_engine or engine_for(self, state)
                consensus_rule_ids = candidate_rule_categories(name_rule_engine)
            name_issue = identity_result_issue(item["input"], category, basis, item.get("identity_evidence"),
                                               settings=self.settings, rule_ids=consensus_rule_ids, name_rule_engine=name_rule_engine,
                                               aqueous_plan=item.get("aqueous_plan"),
                                               named_pure_plan=item.get("named_pure_plan"),
                                               require_query_verification=(state.get("dispatch_mode") != "headless"
                                                                           or state.get("require_query_verification") is not False))
            if name_issue and not model_decision:
                if not dry_run:
                    item["evidence_issue_code"] = (raw_assessment(basis).get("evidence_issue_code")
                                                   or evidence_issue(basis, item.get("identity_evidence")) or "identity_validation")
                    self._record(state, item, "review", "名称核验", "MODEL_UNRESOLVED", name_issue)
                else:
                    print(f"[workbuddy preview] {item['input']['试剂名称']}：{name_issue}，不写 ERP。")
                continue
            candidates = [c for c in erp_candidates_for_rule_category(category, self.settings) if c in erp_property_options(self.settings)]
            conflict = changed or bool(model_decision and model_decision.get("conflict"))
            model_only = bool(model_decision and (
                name_issue or conflict or model_decision.get("pending", model_decision["overrode_rule_category"])))
            if dry_run:
                peer = text(item.get("existing_peer_category"))
                if peer not in EMPTY_PROPERTIES and len(candidates) == 1 and peer != candidates[0]:
                    print(f"[workbuddy preview] {item['input']['试剂名称']}：同单已有类别快照为{peer}，本次建议{candidates[0]}，冲突未解除则不写 ERP。")
                    continue
                print(f"[workbuddy preview] {item['input']['试剂名称']} -> {category}; ERP={candidates}")
                continue
            if model_only:
                item["model_adopted_unverified"] = True
                self.audit.info(json.dumps({"event": "workbuddy_explicit_model_category",
                    "batch_id": state["batch_id"], "record_id": item["key"], "category": category,
                    "rule_category": model_decision["rule_category"], "identity_issue": name_issue,
                    "conflict": conflict, "previous_disagreement": changed}, ensure_ascii=False))
            # Store model provenance separately from manually verified memory.
            # An ERP placeholder is not a model classification to learn from.
            memory_result = (dict(result, 物化特性类别="需人工复核")
                             if model_decision and model_decision.get("placeholder") else result)
            memory.record_workbuddy_result(state["batch_id"], item["key"], item["input"], memory_result,
                                           category_only=model_only, conflict=conflict)
            if category in REVIEW_CATEGORIES:
                self._record(state, item, "review", "判定", "MODEL_UNRESOLVED", result["判断依据"])
                continue
            if len(candidates) != 1:
                self._record(state, item, "blocked", "类别映射", "CATEGORY_MAPPING", f"判定类别“{category}”没有唯一 ERP 映射；候选：{candidates}")
                continue
            target = candidates[0]
            item["erp_category"] = target
            identity = item["input"]
            try:
                records = client.fetch_reagent_detail(identity["试剂清单号"])
                matches = [r for r in records if text(r.get("_erp_record_id") or r.get("id")) == identity["_erp_record_id"]]
                if len(matches) != 1 or record_identity(matches[0]) != identity:
                    self._record(state, item, "blocked", "写前核对", "IDENTITY_CHANGED", "ERP 明细身份或判定相关信息已变化。")
                    continue
                if matches[0].get("_erp_parent_state") != "wait":
                    self._record(state, item, "blocked", "写前核对", "TASK_NOT_PENDING", "ERP 清单不是待审批状态，或未能读取其状态。")
                    continue
                group = reagent_group_key(identity)
                if any(text(r.get("物化特性")) not in EMPTY_PROPERTIES and text(r.get("物化特性")) != target
                       and text(r.get("_erp_record_id") or r.get("id")) != identity["_erp_record_id"]
                       and reagent_group_key(r) == group for r in records):
                    memory.record_workbuddy_result(state["batch_id"], item["key"], identity, result,
                                                   category_only=model_only, conflict=True)
                    self._record(state, item, "review", "一致性校验", "DUPLICATE_CATEGORY_CONFLICT",
                                 "同单重复试剂的 ERP 现有分类与本次建议不同，未写入；请统一复核。")
                    continue
                if "物化特性" not in matches[0]:
                    self._record(state, item, "blocked", "写前核对", "PROPERTY_UNAVAILABLE", "ERP 返回中缺少物化特性字段，未写入。")
                    continue
                current = text(matches[0].get("物化特性"))
                if current == target:
                    if item.get("write_started"):
                        memory.record_workbuddy_result(state["batch_id"], item["key"], identity, memory_result, synced=True,
                                                       verified_spelling=item.get("verified_spelling"), category_only=model_only)
                        self._record(state, item, "saved", "回读", "", "上次写入结果已在 ERP 中确认。")
                    else:
                        self._record(state, item, "blocked", "写前核对", "ALREADY_CLASSIFIED", "ERP 已有类别，未覆盖；不能确认由本批写入。")
                    continue
                if current not in EMPTY_PROPERTIES:
                    memory.record_workbuddy_result(state["batch_id"], item["key"], identity, result,
                                                   category_only=model_only, conflict=True)
                    self._record(state, item, "blocked", "写前核对", "PROPERTY_CHANGED", f"ERP 物化特性已为“{current}”，未覆盖。")
                    continue
                if item["attempts"] >= max(1, int(self.config.get("max_write_attempts", 2))):
                    continue
                checkpoint("ERP 类别保存前", batch_id=state["batch_id"], current_list=identity["试剂清单号"])
                item["attempts"] += 1
                item["write_started"] = True
                self.save(state)  # Durable before sending a non-idempotent request.
                outcome = client.save_physicochemical_property_by_id(identity["_erp_record_id"], target, {**identity, "最终建议类别": target}, matches[0])
                if outcome.saved and outcome.verified:
                    memory.record_workbuddy_result(state["batch_id"], item["key"], identity, memory_result, synced=True,
                                                   verified_spelling=item.get("verified_spelling"), category_only=model_only)
                    self._record(state, item, "saved", "回读", "", outcome.detail)
                else:
                    code = "ERP_CATEGORY_UNAVAILABLE" if "category is not available" in outcome.detail else "ERP_WRITE"
                    self._record(state, item, "failed", "保存/回读", code, outcome.detail)
            except Exception as error:
                self._record(state, item, "failed", "保存/回读", "ERP_ERROR", str(error))
        if not dry_run:
            from workbuddy_decision import saved_decision_issues
            problems = saved_decision_issues(self, state)
            for item in state["items"]:
                if item["key"] in problems:
                    self._record(state, item, "blocked", "保存后核查", "SAVED_DECISION_MISMATCH",
                                 problems[item["key"]] + "，ERP 已有值，禁止重写或生成试剂库。")
            if state.get("generate_library"):
                for item in state["items"]:
                    checkpoint("试剂库生成前安全点", batch_id=state["batch_id"])
                    if item["status"] != "saved" or item.get("manual_save_only"):
                        continue
                    library = item.get("library") or {}
                    if library.get("status") in LIBRARY_DONE:
                        if library["status"] == "needs_confirmation":
                            print(f"[workbuddy library] {item['input']['试剂名称']}：保留已有试剂库记录，跳过覆盖。", flush=True)
                        continue
                    if library:
                        print(f"[workbuddy attention] {item['input']['试剂名称']} 试剂库待核对：{library.get('detail', library['status'])}")
                        continue
                    item["library"] = {"status": "sending", "detail": "请求结果未确认时禁止自动重发。"}
                    self.save(state)
                    try:
                        item["library"] = client.generate_reagent_library_by_id(item["input"]["_erp_record_id"], item["input"], item["erp_category"])
                    except Exception as error:
                        item["library"] = {"status": "failed", "detail": str(error)}
                    self.audit.info(json.dumps({"event": "workbuddy_library", "batch_id": state["batch_id"], "record_id": item["key"], **item["library"]}, ensure_ascii=False))
                    self.save(state)
                    print(f"[workbuddy library] {item['input']['试剂名称']} {item['library']['status']}: {item['library']['detail']}", flush=True)
            checkpoint("WorkBuddy 批次结束安全点", batch_id=state["batch_id"])
            reviews = sum(pending_model_review(item) for item in state["items"])
            blocked = sum(not pending_model_review(item) and (
                item["status"] != "saved" or (state.get("generate_library") and not item.get("manual_save_only")
                                             and (item.get("library") or {}).get("status") not in LIBRARY_DONE)
            ) for item in state["items"])
            state["status"] = "needs_attention" if blocked else "review_pending" if reviews else "completed"
            state["pending_verification_count"] = blocked
            if state["status"] == "review_pending":
                state.pop("operator_stop_task", None)
            self.save(state)
            if state["status"] == "completed":
                self.cleanup(state)
            elif blocked:
                print(f"[workbuddy attention] 批次 {state['batch_id']} 有 {blocked} 条写入或入库待核对，结果文件已保留。")
            if reviews:
                print(f"[workbuddy review] 批次 {state['batch_id']} 有 {reviews} 条待人工复核，原始结果已保留。")
        return state

    def require_safe_continuation(self, state: dict[str, Any], scope: set[str] | None) -> None:
        if self.reconciled_batch(state):
            self.report_pending_reviews(scope)
            print(f"[workbuddy reconciled] {state['batch_id']}：已完成项排除；不可核实项隔离，不重写。", flush=True)
            return
        count = state.get("pending_verification_count", 0)
        if any(item.get("error_code") in {"ERP_ERROR", "ERP_WRITE"} for item in state["items"]):
            self.report_pending_reviews(scope)
            raise RuntimeError(f"批次 {state['batch_id']} 有 {count} 条写入或入库待核对。ERP 保存或回读异常，结果已保留。")
        if state.get("generate_library") and state["status"] == "needs_attention":
            self.report_pending_reviews(scope)
            raise RuntimeError(f"批次 {state['batch_id']} 有 {count} 条写入或入库待核对，类别保存状态和结果已保留。")

    def report_pending_reviews(self, scope: set[str] | None) -> None:
        batches = self.batches()
        rejudged = rejudged_review_keys(batches)
        records = {(item["input"]["试剂清单号"], item["input"]["_erp_record_id"])
                   for state in batches for item in state["items"]
                   if pending_model_review(item) and self.erp_observation(state, item).get("status") not in {"erp_classified", "list_approved", "not_visible", "query_error", "identity_changed"}
                   and (state["batch_id"], item["key"]) not in rejudged
                   and (scope is None or item["input"]["试剂清单号"] in scope)}
        print(f"[workbuddy review_pending] {len(records)}", flush=True)

    def review_confirmation_path(self, state: dict[str, Any]) -> Path:
        return self.root_dir / "data" / "workbuddy_review_confirmations" / f"{state['batch_id']}.json"

    def can_confirm_stale_reviews(self, state: dict[str, Any]) -> bool:
        items = state["items"]
        return bool(state.get("result_sha256") and self.review_confirmation_path(state).is_file()
                    and any(pending_model_review(item) or item.get("operator_confirmed_category") for item in items)
                    and all(pending_model_review(item) or (
                        item["status"] == "saved" and (item.get("operator_confirmed_category")
                        or not state.get("generate_library") or (item.get("library") or {}).get("status") in LIBRARY_DONE)
                    ) for item in items))

    def _confirm_reviewed_rows(self, state: dict[str, Any], client: Any) -> None:
        path = self.review_confirmation_path(state)
        if not path.is_file():
            return
        confirmations = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(confirmations, dict):
            raise ValueError("人工复核确认文件必须为记录 ID 到已在 ERP 保存类别的 JSON 对象。")
        eligible = {item["key"]: item for item in state["items"]
                    if pending_model_review(item) or item.get("operator_confirmed_category")}
        verified = []
        for key, category in confirmations.items():
            if key not in eligible or category not in erp_property_options(self.settings):
                raise ValueError(f"记录 {key} 不属于待复核范围或类别无效。")
            item = eligible[key]
            if item.get("operator_confirmed_category"):
                if item["operator_confirmed_category"] != category:
                    raise ValueError(f"记录 {key} 已核对的类别发生变化。")
                continue
            identity = item["input"]
            matches = [row for row in client.fetch_reagent_detail(identity["试剂清单号"])
                       if text(row.get("_erp_record_id") or row.get("id")) == identity["_erp_record_id"]]
            if (len(matches) != 1 or record_identity(matches[0]) != identity
                    or matches[0].get("_erp_parent_state") != "wait" or text(matches[0].get("物化特性")) != category):
                raise ValueError(f"记录 {key} 的 ERP 身份、状态或人工保存类别未核对通过。")
            verified.append((item, category))
        for item, category in verified:
            item.update(status="saved", stage="人工复核回读", error_code="", detail="已确认 ERP 中人工保存的类别。",
                        erp_category=category, operator_confirmed_category=category)
            self.save(state)
            self.audit.info(json.dumps({"event": "workbuddy_manual_review_confirmed", "batch_id": state["batch_id"],
                                        "record_id": item["key"], "erp_category": category}, ensure_ascii=False))
            print(f"[workbuddy review] 记录 {item['key']} 的人工保存类别已回读。", flush=True)

    def cleanup(self, state: dict[str, Any]) -> None:
        if state["status"] != "completed" or not all(i["status"] == "saved" for i in state["items"]):
            return
        if any((i.get("library") or {}).get("status") == "skipped_list_approved" for i in state["items"]):
            return
        try:
            (self.batch_path(state) / "result.xlsx").unlink(missing_ok=True)
            if state.get("result_writer_sha256") or state.get("dispatch_mode") == "headless":
                (self.batch_path(state) / JUDGMENTS_NAME).unlink(missing_ok=True)
            state["cleaned"] = True
            state.pop("cleanup_error", None)
        except OSError as error:
            state["cleanup_error"] = str(error)
        self.save(state)

    def _record(self, state: dict[str, Any], item: dict[str, Any], status: str, stage: str, code: str, reason: str) -> None:
        item.update(status=status, stage=stage, error_code=code, detail=reason)
        event = {"event": "workbuddy_result", "batch_id": state["batch_id"], "record_id": item["key"], "status": status, "stage": stage, "code": code, "detail": reason, "category": item["result"]["物化特性类别"], "erp_category": item.get("erp_category", "")}
        self.audit.info(json.dumps(event, ensure_ascii=False))
        self.save(state)
        task_id = os.getenv("AUTOMATION_TASK_ID", "")
        if status == "saved" and task_id:
            control = TaskControl(self.root_dir)
            keys = set(control.get(task_id)["details"].get("verified_saved_keys", []))
            keys.add(f"{state['batch_id']}:{item['key']}")
            control.record_details(task_id, verified_saved_keys=sorted(keys), saved=len(keys))
        summary = reason
        if status == "review" and state.get("model_solution_judgment"):
            if code == "DUPLICATE_CATEGORY_CONFLICT":
                summary = "同单相同试剂类别冲突"
            elif "更高危险类别" in reason:
                summary = "模型与本地规则的危险类别冲突"
            elif reason.lstrip().startswith("身份核验："):
                summary = next((line.strip() for line in reason.splitlines()[1:] if line.strip()), "需核对身份或分类依据")
            summary = summary[:120]
        print(f"[workbuddy] {item['input']['试剂名称']} {status}: {summary}")
