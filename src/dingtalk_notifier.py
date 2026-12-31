from __future__ import annotations

import json
import os
import re
import time
import tempfile
import urllib.request
import urllib.error
from dataclasses import dataclass
from pathlib import Path
from typing import Any


DINGTALK_STREAM_BINDING_PATH = Path("data") / "dingtalk_stream_binding.json"


def dingtalk_notification_config(settings: dict[str, Any] | None) -> dict[str, Any]:
    configured = ((settings or {}).get("notification", {}) or {}).get("dingtalk", {}) or {}
    return {
        "enabled": coerce_bool(configured.get("enabled")),
        "at_all": coerce_bool(configured.get("at_all", True)),
    }


def dingtalk_stream_notification_config(settings: dict[str, Any] | None) -> dict[str, Any]:
    stream = ((settings or {}).get("dingtalk_stream", {}) or {})
    configured = ((settings or {}).get("notification", {}) or {}).get("dingtalk", {}) or {}
    return {
        "enabled": coerce_bool(stream.get("enabled")),
        "corp_id": str(stream.get("corp_id") or "").strip(),
        "robot_code": str(
            configured.get("stream_robot_code")
            or stream.get("robot_code")
            or os.getenv(str(stream.get("client_id_env") or "DINGTALK_STREAM_CLIENT_ID"), "")
            or ""
        ).strip(),
        "open_conversation_id": str(
            configured.get("stream_open_conversation_id")
            or stream.get("open_conversation_id")
            or ""
        ).strip(),
        "client_id_env": str(stream.get("client_id_env") or "DINGTALK_STREAM_CLIENT_ID"),
        "client_secret_env": str(stream.get("client_secret_env") or "DINGTALK_STREAM_CLIENT_SECRET"),
    }


def coerce_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}


@dataclass
class DingTalkMessage:
    title: str
    markdown: str


WORKBUDDY_BATCH_ID_RE = re.compile(r"\b20\d{6}_\d{6}_[0-9a-f]{8}\b")

UNAPPROVED_REASON_ORDER: tuple[tuple[str, str], ...] = (
    ("cas_invalid", "CAS号错误或查无此号"),
    ("cas_name_mismatch", "CAS号与试剂名称不符"),
    ("name_invalid", "试剂名称残缺或疑似有误"),
    ("duplicate_conflict", "同单重复试剂判定冲突"),
    ("library_confirm", "试剂库待确认"),
    ("erp_write_or_state", "ERP写入或状态异常"),
    ("evidence_insufficient", "物性证据不足/需人工复核"),
    ("other", "其他未审批原因"),
)
UNAPPROVED_REASON_LABELS: dict[str, str] = dict(UNAPPROVED_REASON_ORDER)


def classify_unapproved_reason(
    reason: str = "",
    *,
    error_code: str = "",
    stage: str = "",
    reason_code: str = "",
) -> tuple[str, str]:
    explicit = str(reason_code or "").strip().lower()
    if explicit in UNAPPROVED_REASON_LABELS:
        return explicit, UNAPPROVED_REASON_LABELS[explicit]

    text = " ".join(str(reason or "").split())
    lowered = text.lower()
    code = str(error_code or "").strip().upper()
    stage_text = str(stage or "").strip()

    if any(marker in lowered for marker in ("model_not_searched", "untraced_search_evidence",
                                            "evidence_retention_truncated", "missing_local_evidence")):
        return "evidence_insufficient", UNAPPROVED_REASON_LABELS["evidence_insufficient"]

    if any(kw in lowered for kw in (
        "cas_name_mismatch", "cas与名称不符", "cas和名称不符", "cas号与名称不符",
        "cas号与试剂名称不符", "cas与试剂名称不符", "cas不对应", "cas与名称不对应",
        "cas号与名称不对应", "cas号与试剂名称不对应", "名称与cas不符", "名称与cas不对应",
    )):
        return "cas_name_mismatch", UNAPPROVED_REASON_LABELS["cas_name_mismatch"]
    if any(kw in lowered for kw in (
        "invalid_cas", "cas校验", "cas号校验", "cas格式", "cas号格式", "校验位错误",
        "无效cas", "cas号无效", "cas号错误", "cas错误", "cas不存在", "cas号不存在",
        "查无此cas", "未查到此cas",
    )):
        return "cas_invalid", UNAPPROVED_REASON_LABELS["cas_invalid"]
    if code == "DUPLICATE_CATEGORY_CONFLICT" or "判定冲突" in text:
        return "duplicate_conflict", UNAPPROVED_REASON_LABELS["duplicate_conflict"]
    if code == "LIBRARY_CONFIRM" or any(kw in lowered for kw in ("试剂库尚未核对", "试剂库待确认", "需要修改确认")):
        return "library_confirm", UNAPPROVED_REASON_LABELS["library_confirm"]
    if stage_text == "名称核验" or any(kw in lowered for kw in (
        "invalid_name", "名称残缺", "名称缺失", "命名不成立", "名称疑似",
        "名称有误", "名称错误", "无法唯一确认物质身份", "身份无法可靠确认",
    )):
        return "name_invalid", UNAPPROVED_REASON_LABELS["name_invalid"]
    if code in {"IDENTITY_CHANGED", "TASK_NOT_PENDING", "CATEGORY_MAPPING"} or any(kw in lowered for kw in (
        "erp_write_verification", "写入失败", "不是待审批状态", "没有唯一 erp 映射", "明细身份",
    )):
        return "erp_write_or_state", UNAPPROVED_REASON_LABELS["erp_write_or_state"]
    if code == "MODEL_UNRESOLVED" or any(kw in lowered for kw in (
        "需人工复核", "证据不足", "缺少足够", "查询失败", "相似度不足", "置信度不足", "无法判定",
    )):
        return "evidence_insufficient", UNAPPROVED_REASON_LABELS["evidence_insufficient"]
    return "other", UNAPPROVED_REASON_LABELS["other"]


def workbuddy_unapproved_items(
    root_dir: Path | str,
    run_log_lines: list[str] | None = None,
    *,
    batch_dir: Path | str | None = None,
) -> list[dict[str, Any]]:
    if not run_log_lines:
        return []
    batch_ids: list[str] = []
    seen_batches: set[str] = set()
    for line in run_log_lines:
        for match in WORKBUDDY_BATCH_ID_RE.findall(str(line or "")):
            if match not in seen_batches:
                seen_batches.add(match)
                batch_ids.append(match)
    if not batch_ids:
        return []

    root = Path(root_dir)
    if batch_dir:
        candidate = Path(batch_dir)
        batch_root = candidate if candidate.is_absolute() else root / candidate
    else:
        batch_root = root / "data" / "workbuddy"

    ignored_batch_statuses = {
        "superseded_failed",
        "superseded_before_dispatch",
        "operator_discarded_for_rejudgment",
    }
    collected: list[dict[str, Any]] = []
    for batch_id in batch_ids:
        state_path = batch_root / batch_id / "state.json"
        if not state_path.exists():
            continue
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(state, dict) or state.get("status") in ignored_batch_statuses:
            continue
        generate_library = bool(state.get("generate_library"))
        for item in state.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_input = item.get("input") or {}
            status = str(item.get("status") or "").strip()
            error_code = str(item.get("error_code") or "").strip()
            library = item.get("library") or {}
            library_status = str(library.get("status") or "").strip()
            from workbuddy_reconciliation import latest
            observation = latest(state_path.parent / "erp_reconciliation.json", item)
            library_pending = generate_library and library_status not in {"created_verified", "existing_unchanged"}
            if observation.get("status") == "list_approved":
                continue
            if (status != "saved" or error_code or library_pending) and observation.get("status") and not (
                    status == "saved" and not error_code and library_pending
                    and observation["status"] == "erp_classified"):
                original_reason = str(item.get("detail") or (item.get("result") or {}).get("判断依据") or "")
                observed_reason = observation.get("reason", "")
                if observation["status"] == "pending" and original_reason:
                    observed_reason += "；原处理原因：" + original_reason
                collected.append({"list_number": str(item_input.get("试剂清单号") or ""),
                    "sequence": str(item_input.get("序号") or ""), "reagent_name": str(item_input.get("试剂名称") or ""),
                    "cas": str(item_input.get("CAS号") or ""), "reason": observed_reason,
                    "error_code": error_code, "stage": str(item.get("stage") or ""),
                    "reconciliation_status": observation["status"], "checked_at": observation.get("checked_at", ""),
                    "erp_category": observation.get("erp_category", "")})
                continue
            if status != "saved" or error_code:
                result = item.get("result") or {}
                reason = str(
                    item.get("return_reason_detail")
                    or item.get("detail")
                    or result.get("判断依据")
                    or item.get("error_message")
                    or ""
                ).strip()
                collected.append({
                    "list_number": str(item_input.get("试剂清单号") or item_input.get("清单号") or "").strip(),
                    "sequence": str(item_input.get("序号") or "").strip(),
                    "reagent_name": str(item_input.get("试剂名称") or "").strip(),
                    "cas": str(item_input.get("CAS号") or "").strip(),
                    "reason": reason,
                    "error_code": error_code,
                    "stage": str(item.get("stage") or "").strip(),
                    "reason_code": str(item.get("return_reason_code") or "").strip(),
                })
            elif generate_library and library_status not in {"created_verified", "existing_unchanged"}:
                collected.append({
                    "list_number": str(item_input.get("试剂清单号") or item_input.get("清单号") or "").strip(),
                    "sequence": str(item_input.get("序号") or "").strip(),
                    "reagent_name": str(item_input.get("试剂名称") or "").strip(),
                    "cas": str(item_input.get("CAS号") or "").strip(),
                    "reason": str(library.get("detail") or library_status or "试剂库尚未核对完成").strip(),
                    "error_code": "LIBRARY_CONFIRM",
                    "stage": "生成试剂库",
                    "reason_code": "library_confirm",
                    "maintenance_only": True,
                })
            elif item.get("model_adopted_unverified"):
                collected.append({
                    "list_number": str(item_input.get("试剂清单号") or item_input.get("清单号") or "").strip(),
                    "sequence": str(item_input.get("序号") or "").strip(),
                    "reagent_name": str(item_input.get("试剂名称") or "").strip(),
                    "cas": str(item_input.get("CAS号") or "").strip(),
                    "reason": "已写入ERP及试剂库，待人工复核",
                    "error_code": "MODEL_UNVERIFIED_REVIEW",
                    "stage": "复核提醒",
                    "reason_code": "model_unverified_review",
                    "maintenance_only": True,
                })
    return collected


def review_queue_unapproved_items(review_queue: dict[str, Any] | None) -> list[dict[str, Any]]:
    preview = (review_queue or {}).get("preview") or []
    items: list[dict[str, Any]] = []
    for row in preview:
        if not isinstance(row, dict):
            continue
        items.append({
            "list_number": str(row.get("list_number") or "").strip(),
            "sequence": str(row.get("sequence") or "").strip(),
            "reagent_name": str(row.get("reagent_name") or "").strip(),
            "cas": str(row.get("cas") or "").strip(),
            "reason": str(row.get("reason") or row.get("reason_full") or "").strip(),
            "error_code": str(row.get("error_code") or "").strip(),
            "stage": str(row.get("stage") or "").strip(),
            "reason_code": str(row.get("reason_code") or "").strip(),
        })
    return items


def _task_item_groups(items: list[dict[str, Any]] | None) -> dict[str, list[dict]]:
    from workbuddy_reconciliation import DONE, UNVERIFIED
    groups = {status: [] for status in ("done", "uncertain", "pending", "maintenance")}
    seen = set()
    for row in items or []:
        if not isinstance(row, dict):
            continue
        if row.get("reconciliation_status") == "list_approved":
            continue
        key = tuple(str(row.get(k) or "") for k in ("list_number", "sequence", "reagent_name", "cas"))
        if key in seen:
            continue
        seen.add(key)
        status = row.get("reconciliation_status")
        group = ("uncertain" if status in UNVERIFIED else "maintenance"
                 if row.get("maintenance_only") or row.get("error_code") == "LIBRARY_CONFIRM"
                 else "done" if status in DONE else "pending")
        groups[group].append(row)
    return groups


def format_unapproved_items_summary(
    items: list[dict[str, Any]] | None,
    *,
    max_lists: int = 8,
    max_items_per_group: int = 8,
    max_chars: int = 1800,
) -> list[str]:
    groups = _task_item_groups(items)
    if not any(groups.values()):
        return []
    if groups["done"] or groups["uncertain"] or groups["maintenance"]:
        lines = format_unapproved_items_summary(groups["pending"], max_lists=max_lists,
                    max_items_per_group=max_items_per_group, max_chars=max_chars) if groups["pending"] else []
        for key, title in (("done", "ERP已分类/清单已通过（不计入未审批）"),
                           ("uncertain", "ERP状态无法核实（不计入确定未审批，不重写）"),
                           ("maintenance", "试剂库维护待确认（不计入未审批）")):
            if groups[key]:
                lines.append(f"\n**{title}：{len(groups[key])} 条**")
                for row in groups[key][:max_items_per_group]:
                    lines.append(f"- {row.get('list_number', '')} 序号{row.get('sequence', '')} {row.get('reagent_name', '')}：{truncate(row.get('reason', ''), 100)}")
        return lines

    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str, str, str]] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        list_number = str(item.get("list_number") or "").strip() or "未标注清单"
        sequence = str(item.get("sequence") or "").strip()
        reagent_name = str(item.get("reagent_name") or "").strip()
        cas = str(item.get("cas") or "").strip()
        if cas == "-":
            cas = ""
        key = (list_number, sequence, reagent_name, cas)
        if key in seen_keys:
            continue
        seen_keys.add(key)
        code, label = classify_unapproved_reason(
            str(item.get("reason") or ""),
            error_code=str(item.get("error_code") or ""),
            stage=str(item.get("stage") or ""),
            reason_code=str(item.get("reason_code") or ""),
        )
        deduped.append({
            "list_number": list_number,
            "sequence": sequence,
            "reagent_name": reagent_name or "未命名试剂",
            "cas": cas,
            "reason_code": code,
            "reason_label": label,
        })

    if not deduped:
        return []

    by_list: dict[str, list[dict[str, Any]]] = {}
    for entry in deduped:
        by_list.setdefault(entry["list_number"], []).append(entry)

    order_index = {code: idx for idx, (code, _) in enumerate(UNAPPROVED_REASON_ORDER)}
    lines = [f"\n**未审批/异常试剂归类汇总：共 {len(deduped)} 条（{len(by_list)} 张清单）**"]
    used_chars = len(lines[0])
    truncated = False

    for list_idx, (list_number, list_items) in enumerate(by_list.items()):
        if list_idx >= max_lists:
            truncated = True
            break
        header = f"- **{list_number}**（{len(list_items)} 条）"
        if used_chars + len(header) > max_chars:
            truncated = True
            break
        lines.append(header)
        used_chars += len(header) + 1

        grouped: dict[str, list[dict[str, Any]]] = {}
        for entry in list_items:
            grouped.setdefault(entry["reason_code"], []).append(entry)
        sorted_codes = sorted(grouped.keys(), key=lambda c: order_index.get(c, 999))

        for code in sorted_codes:
            group_items = grouped[code]
            label = UNAPPROVED_REASON_LABELS.get(code, "其他未审批原因")
            formatted_names: list[str] = []
            for entry in group_items[:max_items_per_group]:
                seq_part = f"序号{entry['sequence']} " if entry["sequence"] else ""
                cas_part = f"(CAS:{entry['cas']})" if entry["cas"] else ""
                formatted_names.append(f"{seq_part}{truncate(entry['reagent_name'], 36)}{cas_part}")
            suffix = f" 等共 {len(group_items)} 条" if len(group_items) > max_items_per_group else ""
            bullet = f"  - {label}（{len(group_items)} 条）：{'；'.join(formatted_names)}{suffix}"
            if used_chars + len(bullet) > max_chars:
                truncated = True
                break
            lines.append(bullet)
            used_chars += len(bullet) + 1
        if truncated:
            break

    if truncated:
        lines.append("- 其余未审批明细请查看 Web UI 复核队列或任务日志。")
    return lines


def workbuddy_notification_issues(lines: list[str]) -> list[str]:
    prefix = "[workbuddy auto_pass] "
    return list(dict.fromkeys(line[len(prefix):].strip() for line in lines
        if line.startswith(prefix) and ": blocked；" in line))


def build_task_result_message(
    *,
    action: str,
    success: bool,
    started_at: str = "",
    finished_at: str = "",
    error: str = "",
    approval: dict[str, Any] | None = None,
    review_queue: dict[str, Any] | None = None,
    stopped: bool = False,
    stop_details: dict[str, Any] | None = None,
    workbuddy_issues: list[str] | None = None,
    unapproved_items: list[dict[str, Any]] | None = None,
) -> DingTalkMessage:
    action_label = action_labels().get(action, action or "自动化任务")
    status = "已人工停止" if stopped else "成功" if success else "失败"
    groups = _task_item_groups(unapproved_items) if not stopped else _task_item_groups([])
    if action == "workbuddy_loop" and success and not stopped:
        status = ("执行结束，仍有待处理项" if groups["pending"] or workbuddy_issues else
                  "执行结束，ERP状态待核实" if groups["uncertain"] else
                  "执行结束，试剂库待确认" if groups["maintenance"] else "执行完成")
    title = f"试剂审批任务{status}"
    lines = [
        f"### {title}",
        f"- 任务：{action_label}",
        f"- 状态：{status}",
    ]
    if started_at:
        lines.append(f"- 开始：{started_at}")
    if finished_at:
        lines.append(f"- 结束：{finished_at}")

    approval = {} if stopped else approval or {}
    if approval.get("exists"):
        lines.append(f"- 审批建议：{approval.get('rows', 0)} 条")
        lines.append(f"- 需人工复核：{approval.get('manual_review', 0)} 条")

    review_queue = {} if stopped else review_queue or {}
    if action == "workbuddy_loop" and not stopped:
        lines.append(f"- 本次批次待处理：{len(groups['pending'])} 条")
        if groups["uncertain"]:
            lines.append(f"- 本次ERP状态待核实：{len(groups['uncertain'])} 条")
    if review_queue.get("exists"):
        if action == "workbuddy_loop":
            lines.append(f"- 人工复核页面队列：{review_queue.get('pending', 0)} 条（批次问题另计）")
        else:
            lines.append(f"- 复核队列待处理：{review_queue.get('pending', 0)} 条")

    if error:
        lines.append(f"- 错误：{truncate(error, 220)}")
    if workbuddy_issues:
        lines.append(f"\n**未自动通过的清单：{len(workbuddy_issues)} 项**")
        for issue in workbuddy_issues[:10]:
            lines.append(f"- {truncate(' '.join(issue.split()), 240)}")
        if len(workbuddy_issues) > 10:
            lines.append("- 其余原因请查看 Web UI 任务日志。")
    if not stopped and unapproved_items:
        lines.extend(format_unapproved_items_summary(unapproved_items))
    if stopped:
        lines.append("- 已保存结果不会撤销，未完成记录已保留。")
        if (stop_details or {}).get("task_id"):
            lines.append(f"- 任务编号：{stop_details['task_id'][:12]}")
        if (stop_details or {}).get("phase"):
            lines.append(f"- 停止位置：{stop_details['phase']}")
        for key, label in (("saved", "已保存"), ("pending_library", "待生成试剂库"), ("remaining", "未处理"), ("uncertain", "待核对")):
            if key in (stop_details or {}):
                if key in {"remaining", "uncertain", "pending_library"} and stop_details.get("count_scope") == "batch":
                    label = "本批" + label
                lines.append(f"- {label}：{stop_details[key]} 条")

    return DingTalkMessage(title=title, markdown="\n".join(lines))


def action_labels() -> dict[str, str]:
    return {
        "suggestions": "生成审批建议",
        "workbuddy_loop": "WorkBuddy 审批批次循环",
        "todo_export": "导出待办清单",
        "debug_capture": "调试截图",
        "judgement_capture": "审批页截图",
    }


def truncate(value: Any, limit: int) -> str:
    text = str(value or "").strip()
    return text if len(text) <= limit else text[: limit - 1] + "..."


def send_task_result_notification(
    settings: dict[str, Any] | None,
    message: DingTalkMessage,
    *,
    root_dir: Path | str | None = None,
    timeout_seconds: int = 8,
    binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    config = dingtalk_notification_config(settings)
    if not config.get("enabled"):
        return {"sent": False, "skipped": True, "reason": "DingTalk notification is disabled."}
    return send_stream_task_result_notification(
        settings,
        message,
        root_dir=root_dir,
        at_all=bool(config.get("at_all", True)),
        timeout_seconds=timeout_seconds,
        binding=binding,
    )


def send_stream_task_result_notification(
    settings: dict[str, Any] | None,
    message: DingTalkMessage,
    *,
    root_dir: Path | str | None = None,
    at_all: bool = True,
    timeout_seconds: int = 8,
    binding: dict[str, Any] | None = None,
) -> dict[str, Any]:
    stream_config = dingtalk_stream_notification_config(settings)
    if not stream_config.get("enabled"):
        return {"sent": False, "skipped": False, "error": "DingTalk Stream is not enabled."}

    binding = default_notification_binding(settings, root_dir) if binding is None else dict(binding)
    session_webhook = str(binding.get("sessionWebhook") or binding.get("session_webhook") or "").strip()
    try:
        expires = float(binding.get("sessionWebhookExpiredTime") or 0)
    except (ValueError, TypeError):
        expires = 0
    if session_webhook and (not expires or expires > time.time() * 1000 + 5000):
        payload = {
            "msgtype": "markdown",
            "markdown": {"title": message.title, "text": message.markdown},
            "at": {"isAtAll": bool(at_all)},
        }
        result = post_with_retry(session_webhook, payload, timeout_seconds)
        if result.get("sent"):
            body = response_body(result)
            if str(body.get("errcode")) == "0":
                return {**result, "channel": "stream_session_webhook", "at_all_requested": at_all}
            return {"sent": False, "delivery_unknown": True, "error": "Session reply acknowledgement is unrecognized; not resent."}
        if result.get("delivery_unknown") or result.get("retryable"):
            return {**result, "channel": "stream_session_webhook"}

    open_conversation_id = str(
        binding.get("openConversationId")
        or binding.get("open_conversation_id")
        or ""
    ).strip()
    robot_code = str(binding.get("robotCode") or "").strip()
    if not open_conversation_id:
        return {"sent": False, "skipped": False, "error": "DingTalk Stream openConversationId is not configured."}
    if not robot_code:
        return {"sent": False, "skipped": False, "error": "DingTalk Stream robotCode is not configured."}

    access_token = get_dingtalk_access_token(stream_config, timeout_seconds)
    if not access_token:
        return {"sent": False, "skipped": False, "error": "Could not get DingTalk access token."}

    payload = {
        "msgParam": json.dumps({"title": message.title, "text": message.markdown}, ensure_ascii=False),
        "msgKey": "sampleMarkdown",
        "openConversationId": open_conversation_id,
        "robotCode": robot_code,
    }
    result = post_with_retry(
        "https://api.dingtalk.com/v1.0/robot/groupMessages/send",
        payload,
        timeout_seconds,
        headers={"x-acs-dingtalk-access-token": access_token},
    )
    receipt = response_body(result).get("processQueryKey")
    if result.get("sent") and (not isinstance(receipt, str) or not receipt.strip()):
        return {"sent": False, "delivery_unknown": True, "error": "Group message acknowledgement is unrecognized; not resent."}
    warnings = ["OpenAPI fallback accepted the summary, but @all is not supported by the verified group-message request schema."] if at_all and result.get("sent") else []
    return {**result, "channel": "stream_openapi", "warnings": warnings, "at_all_requested": at_all, "at_all_supported": False}


def get_dingtalk_access_token(config: dict[str, Any], timeout_seconds: int) -> str:
    client_id = os.getenv(str(config.get("client_id_env") or ""), "").strip()
    client_secret = os.getenv(str(config.get("client_secret_env") or ""), "").strip()
    if not client_id or not client_secret:
        return ""

    payload = {
        "appKey": client_id,
        "appSecret": client_secret,
    }
    url = "https://api.dingtalk.com/v1.0/oauth2/accessToken"
    result = post_with_retry(url, payload, timeout_seconds, safe_to_repeat=True)
    if not result.get("sent"):
        return ""
    try:
        body = json.loads(str(result.get("body") or "{}"))
    except json.JSONDecodeError:
        return ""
    token = body.get("accessToken")
    return token.strip() if isinstance(token, str) else ""


def load_stream_binding(root_dir: Path | str | None = None) -> dict[str, Any]:
    path = stream_binding_path(root_dir)
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def save_stream_binding(data: dict[str, Any], root_dir: Path | str | None = None) -> dict[str, Any]:
    path = stream_binding_path(root_dir)
    current = load_stream_binding(root_dir)
    old_id = current.get("openConversationId") or current.get("conversationId")
    new_id = data.get("openConversationId") or data.get("conversationId")
    if new_id and old_id != new_id:
        current = {}
    merged = {**current, **{key: value for key, value in data.items() if value}}
    if not merged:
        return {}
    merged["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = ""
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            temporary = stream.name
            stream.write(json.dumps(merged, ensure_ascii=False, indent=2))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary and Path(temporary).exists():
            Path(temporary).unlink()
    return merged


def default_notification_binding(settings: dict[str, Any] | None, root_dir: Path | str | None = None) -> dict[str, Any]:
    config = dingtalk_stream_notification_config(settings)
    saved = load_stream_binding(root_dir)
    if str(saved.get("conversationType") or "2") != "2":
        saved = {}
    configured_id = config["open_conversation_id"]
    saved_id = saved.get("openConversationId") or saved.get("conversationId") or ""
    if configured_id and configured_id != saved_id:
        saved = {}
    return {**saved, "openConversationId": configured_id or saved_id,
            "robotCode": config["robot_code"] or saved.get("robotCode", "")}


def task_notification_binding(settings: dict[str, Any] | None, supplied: dict[str, Any] | None,
                              root_dir: Path | str | None = None) -> dict[str, Any]:
    config = dingtalk_stream_notification_config(settings)
    binding = default_notification_binding(settings, root_dir) if supplied is None else dict(supplied)
    keys = ("conversationId", "openConversationId", "sessionWebhook", "sessionWebhookExpiredTime", "robotCode", "conversationType")
    target = {key: binding[key] for key in keys if binding.get(key)}
    if target.get("conversationType") not in {None, "2", 2}:
        return {}
    target["robotCode"] = target.get("robotCode") or config.get("robot_code") or ""
    return target


def stream_binding_path(root_dir: Path | str | None = None) -> Path:
    base = Path(root_dir) if root_dir is not None else Path.cwd()
    return base / DINGTALK_STREAM_BINDING_PATH


def post_json(
    url: str,
    payload: dict[str, Any],
    timeout_seconds: int,
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request_headers = {"Content-Type": "application/json"}
    request_headers.update(headers or {})
    request = urllib.request.Request(url, data=data, headers=request_headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=timeout_seconds) as response:
            body = response.read().decode("utf-8", errors="replace")
            return classify_response(response.status, body)
    except urllib.error.HTTPError as error:
        with error:
            body = error.read().decode("utf-8", errors="replace")
        return classify_response(error.code, body)
    except Exception:  # A timeout may happen after the server accepted a message.
        return {"sent": False, "delivery_unknown": True, "retryable": False,
                "error": "DingTalk transport failed; delivery outcome is unknown."}


def response_body(result: dict[str, Any]) -> dict[str, Any]:
    try:
        body = json.loads(str(result.get("body") or "{}"))
        return body if isinstance(body, dict) else {}
    except (ValueError, TypeError):
        return {}


def classify_response(status: int, text: str) -> dict[str, Any]:
    try:
        body = json.loads(text)
    except (ValueError, TypeError):
        body = None
    if not isinstance(body, dict):
        return {"sent": False, "status": status, "delivery_unknown": 200 <= status < 300 or status >= 500,
                "retryable": status == 429, "error": f"DingTalk returned an invalid JSON acknowledgement (HTTP {status})."}
    code = body.get("errcode", body.get("code"))
    success = 200 <= status < 300 and (code is None or str(code).lower() in {"0", "200", "ok", "success"}) and body.get("success") is not False
    if success:
        return {"sent": True, "status": status, "body": text}
    safe_code = "".join(c for c in str(code or "http_error")[:80] if c.isalnum() or c in "_.-")
    retryable = status == 429 or str(code) in {"90018", "130101", "Throttling", "TooManyRequests"} or str(code).startswith("Throttling.")
    return {"sent": False, "status": status, "code": safe_code, "retryable": retryable,
            "delivery_unknown": status >= 500 and not retryable, "error": f"DingTalk rejected request: {safe_code} (HTTP {status})."}


def post_with_retry(url: str, payload: dict[str, Any], timeout_seconds: int, *,
                    headers: dict[str, str] | None = None, safe_to_repeat: bool = False) -> dict[str, Any]:
    for attempt in range(1, 4):
        result = post_json(url, payload, timeout_seconds, headers=headers) if headers else post_json(url, payload, timeout_seconds)
        if result.get("sent") or not (result.get("retryable") or safe_to_repeat and result.get("delivery_unknown")):
            return {**result, "attempts": attempt}
        if attempt < 3:
            time.sleep(2 ** (attempt - 1))
    return {**result, "attempts": 3}
