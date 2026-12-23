"""Approved operational guidance and group-scoped local result lookup."""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime


# Only these reviewed excerpts are published. Never read arbitrary project files.
MANUAL = {
    "A1": ("审批指令", ("指令", "怎么审批", "怎么执行", "确认审批"), "执行审批使用 WorkBuddy，执行审批V1 使用 V1，均可附一个清单号。精确指令满足条件可直接启动；自然语言启动需本人在原会话确认。取消只能放弃待确认操作。"),
    "A2": ("待办范围与批次", ("范围", "批次", "新增待办", "多少条"), "全量任务固定首次读取的待办范围，新增待办留待下次。钉钉 WorkBuddy 新批默认最多 50 条，旧批不重新分组。"),
    "A3": ("分类、入库与提交", ("流程", "入库", "自动通过", "整单", "提交"), "分类保存、入库和整单提交是不同阶段。任务结束不等于清单通过。自动提交取决于入口、配置和校验；未保存、待核对、试剂库待确认等情况可能阻止提交。"),
    "A4": ("状态、停止与恢复", ("状态", "停止", "恢复"), "状态显示当前任务和处理阶段。停止审批须授权并再次确认；已受理不等于已停止，已保存结果不回滚。恢复须在本机 Web UI 人工核对。"),
    "A5": ("自然语言与角色", ("聊天", "角色", "客官", "模型", "自然语言"), "聊天开启时可用自然语言查询状态、了解操作或发起待确认审批。角色只影响表达，不改变权限、审批规则或确认流程。"),
    "A6": ("结果通知", ("通知", "提醒", "所有人"), "任务结束通知可能显示成功、失败、人工停止或仍有待处理项。开启全员提醒不保证实际提醒，备用通道只发摘要。通知目标不授予历史查询权限。"),
    "A7": ("历史审批查询", ("历史", "查询", "未通过", "本机记录"), "查任务 <任务编号>、查清单 <清单号>、查未通过原因 <清单号> 仅在原启动群查询本机记录，不实时核对 ERP。缺少可信记录时不会推断结果。"),
}

TASK = r"(?:[0-9a-f]{12}|[0-9a-f]{32})"
LIST = r"SJ[0-9]{1,24}"
UNAVAILABLE = "当前群没有可查询的匹配记录。仅在原启动群提供本机历史结果。"
LABELS = {"running": "运行中", "completed": "任务已结束", "failed": "任务失败",
          "stopped": "已人工停止", "stop_requested": "等待安全停止", "needs_review": "结果待核对",
          "resuming": "已进入人工恢复", "closed": "本地记录已关闭"}
SUBMISSION = {"submitted_verified": "提交已核对（不代表下游流程结束）",
              "sending": "提交结果待核对", "needs_review": "提交结果待核对",
              "blocked": "未自动提交", "skipped": "未发起提交"}
REASONS = {
    "review": "有明细需要人工复核或核验",
    "library": "试剂库生成或核对未完成",
    "unsaved": "有明细未保存、写入失败或尚待核对",
    "identity": "清单、明细身份或当前阶段不满足提交条件",
    "unclassified": "存在未判定项或完整性检查未通过",
    "changed": "数据发生变化，提交前核对未通过",
    "not_pending": "记录显示该清单已不在当时的待办中",
    "unknown": "有提交阻断记录，未留下可公开的具体原因",
}


def route(text):
    match = re.fullmatch(r"(查任务|查清单|查未通过原因|项目手册|查手册)(.*)", text)
    if match:
        return match[1], match[2].strip()
    if re.search(r"(项目手册|操作手册|项目文档)", text):
        return "项目手册", text
    if re.search(r"(?:查询|看看|查一下|为什么|为何|结果|没通过|未通过|通过了吗|处理得怎么样)", text):
        lists = set(re.findall(rf"(?<![0-9a-z]){LIST}(?![0-9a-z])", text, re.I))
        tasks = set(re.findall(rf"(?<![0-9a-z]){TASK}(?![0-9a-z])", text, re.I))
        if lists or tasks:
            if len(lists) + len(tasks) != 1:
                return "查清单", ""
            if lists:
                return ("查未通过原因" if re.search(r"为什么|为何|没通过|未通过", text) else "查清单"), lists.pop()
            return "查任务", tasks.pop()
        if re.search(r"历史|清单号|任务编号|未通过原因", text):
            return "查清单", ""
    return None


def manual(topic):
    topic = topic.strip()
    if not topic or topic in {"项目手册", "操作手册", "项目文档"}:
        return "《项目操作手册》\n" + "\n".join(f"{key} {entry[0]}" for key, entry in MANUAL.items())
    matches = [(key, entry) for key, entry in MANUAL.items()
               if key == topic.upper() or any(word in topic for word in entry[1])]
    if not matches:
        return "当前项目操作手册未覆盖这个问题。发送「项目手册」查看目录。"
    return "\n\n".join(f"《项目操作手册》{key} {entry[0]}\n{entry[2]}" for key, entry in matches[:3])


def submission_reason(state, reason):
    if state == "skipped":
        return "not_pending"
    for words, code in [(("试剂库", "入库"), "library"), (("人工复核", "待核验"), "review"),
                        (("未保存", "写入", "失败明细"), "unsaved"), (("发生变化",), "changed"),
                        (("未判定", "分页", "为空"), "unclassified"), (("身份", "状态", "目标"), "identity")]:
        if any(word in reason for word in words):
            return code
    return "unknown"


def record(root, field, key, value):
    """Persist optional query evidence, never change the approval outcome."""
    from task_control import TaskControl

    task_id = os.getenv("AUTOMATION_TASK_ID")
    if not task_id:
        return
    control = TaskControl(root)
    try:
        with control.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT details FROM task_control WHERE id=?
                AND json_extract(actor,'$.source')='dingtalk'
                AND json_extract(actor,'$.conversation_type')='2'""", (task_id,)).fetchone()
            if not row:
                return
            details = json.loads(row[0])
            summary = details.setdefault("readonly_results", {})
            summary.setdefault(field, {})[key] = value
            db.execute("UPDATE task_control SET details=? WHERE id=?", (json.dumps(details), task_id))
    except (sqlite3.Error, OSError, ValueError, TypeError):
        logging.getLogger(__name__).warning("Could not save read-only approval evidence")


def batch_counts(batches):
    results = {}
    for entries in batches.values():
        for number, counts in entries.items():
            results[number] = [a + b for a, b in zip(results.get(number, [0] * 4), counts)]
    return results


def lookup(control, actor, command, value):
    if (not control or actor.get("source") != "dingtalk" or actor.get("conversation_type") != "2"
            or not actor.get("conversation_id") or not actor.get("user_id")):
        return UNAVAILABLE
    by_task = command == "查任务"
    if not re.fullmatch(TASK if by_task else LIST, value, re.I):
        return f"请发送「{command} <{'任务编号' if by_task else '完整清单号'}>」。"
    path = control.storage.path
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
            db.execute("PRAGMA query_only=ON")
            has_receipts = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='workbuddy_submissions'").fetchone()
            origin = """json_extract(actor,'$.source')='dingtalk'
                AND json_extract(actor,'$.conversation_type')='2'
                AND json_extract(actor,'$.conversation_id')=?"""
            selector = ("id LIKE ?" if by_task else """(
                EXISTS (SELECT 1 FROM json_each(details,'$.scope') WHERE value=?)
                OR json_extract(details,'$.current_list')=?
                OR EXISTS (SELECT 1 FROM json_each(details,'$.readonly_results.submissions') WHERE key=?)
                OR EXISTS (SELECT 1 FROM json_each(details,'$.readonly_results.batches') AS batch,
                           json_each(batch.value) AS counts WHERE counts.key=?)
                """ + ("OR EXISTS (SELECT 1 FROM workbuddy_submissions WHERE task_id=task_control.id AND list_number=?)" if has_receipts else "") + ")")
            args = (value.lower() + "%",) if by_task else (value.upper(),) * 3
            if not by_task:
                args += (value.upper(),) * (2 if has_receipts else 1)
            rows = db.execute(f"""SELECT id,action,state,details,created FROM task_control
                WHERE {origin} AND {selector} AND action IN ('suggestions','workbuddy_loop')
                ORDER BY created DESC LIMIT ?""", (actor["conversation_id"], *args, 2 if by_task else 3)).fetchall()
            if not rows:
                return UNAVAILABLE
            if by_task and len(rows) > 1:
                return "任务短号不唯一，请使用完整任务编号。"
            receipts = {}
            if has_receipts:
                for task_id, *_ in rows:
                    receipts[task_id] = dict(db.execute(
                        "SELECT list_number,state FROM workbuddy_submissions WHERE task_id=?", (task_id,)))
    except (OSError, sqlite3.Error):
        return "本机历史记录暂不可查询。"
    replies = []
    for task_id, action, state, payload, created in rows:
        details = json.loads(payload)
        summary = details.get("readonly_results") or {}
        scope = [n for n in (details.get("scope") or []) if isinstance(n, str) and re.fullmatch(LIST, n)]
        states = dict(summary.get("submissions") or {})
        states.update({n: {"state": s} for n, s in receipts.get(task_id, {}).items()})
        counts = batch_counts(summary.get("batches") or {})
        title = "WorkBuddy" if action == "workbuddy_loop" else "V1"
        lines = [f"任务 {task_id[:12]} · {title} · {LABELS.get(state, '状态待核对')}",
                 "启动记录：" + datetime.fromtimestamp(created).strftime("%Y-%m-%d %H:%M:%S")]
        if summary.get("finished_at") and re.fullmatch(r"[0-9T:\-]{19}", summary["finished_at"]):
            lines.append("结束记录：" + summary["finished_at"].replace("T", " "))
        if by_task:
            if scope:
                lines.append("记录范围：" + "、".join(scope[:8]) + (f" 等 {len(scope)} 单" if len(scope) > 8 else ""))
            if type(details.get("saved")) is int:
                lines.append(f"分类保存记录：{details['saved']} 条（任务级）")
            numbers = sorted(n for n in states.keys() | counts.keys() if re.fullmatch(LIST, n))[:8]
            if len(states.keys() | counts.keys()) > 8:
                lines.append("仅展示前 8 张有阶段记录的清单，可按清单号继续查询。")
        else:
            numbers = [value.upper()]
        if not numbers:
            lines.append("无可核实的整单提交记录。")
        for n in numbers:
            entry = states.get(n) or {}
            label = SUBMISSION.get(entry.get("state"), "无可核实的整单提交记录")
            reason = REASONS.get(entry.get("reason")) if entry.get("state") in {"blocked", "skipped"} else None
            if entry.get("state") in {"sending", "needs_review"}:
                reason = "本机没有确认提交结果，不能判定已通过或失败"
            lines.append(f"{n}：{label}" + (f"；{reason}" if reason else ""))
            if n in counts:
                saved, review, library, pending = counts[n]
                lines.append(f"批次记录：分类已保存 {saved}、待复核 {review}、入库已核对 {library}、入库待核对 {pending} 条。")
            elif action == "suggestions":
                keys = {key for key in (details.get("verified_saved_keys") or [])
                        if isinstance(key, str) and key.startswith(f"{n}:reagent_save_")}
                if keys:
                    lines.append(f"V1 分类保存记录：{len(keys)} 条；不代表已入库或整单通过。")
        replies.append("\n".join(lines))
    return "本机历史记录 · 非实时 ERP 状态\n\n" + "\n\n".join(replies)
