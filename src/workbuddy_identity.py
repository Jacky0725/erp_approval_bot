"""Identity evidence and result contract for WorkBuddy (not V1/V2/V3 rules)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import yaml


IDENTITY_POLICY_VERSION = "identity-20261130-v1"
IDENTITY_INSTRUCTIONS = (
    "先核对本批已核验本地身份资料；不认识的名称须检索可信化学来源、供应商或药品名称词典，"
    "核对全名、别名、俗称及缩写，不得仅凭模型记忆宣告名称不存在或化学上不成立。"
    "缩写必须结合CAS、厂家、货号、标签或用途消歧；存在多个含义时不得按最常见含义绑定CAS。"
    "名称缺失、关键部分截断、仅为取代基或结构片段、命名错误或存在多个可能物质，"
    "且无可靠CAS、完整标签、产品型号或其他可信资料唯一确认身份时，按"
    "BUS-UNK-IDENTITY-COMPOSITION-001归未知类。仅凭溴、硝基、酸等片段不推断完整物质及危险类别。"
    "名称修正并可靠确认后重新执行正式规则。仅缺CAS或单项物化数据不是未知类依据。"
    "网络不可用与检索后确认无法消歧应区分；检索失败不能宣告名称错误，应填需人工复核并说明故障。"
    "判断依据第一行必须为 身份核验： 后接单行JSON，字段status（verified/ambiguous/unresolved/unavailable）、"
    "reason（具体理由）、source_url（核验URL，无则为空）、searched（是否完成可信资料核查的布尔值）。"
    "后续写适用规则及事实来源。verified须有可追溯来源；若依据输入desc中的完整标签或产品型号，"
    "可增加source_ref=input.desc并说明对应内容，source_url为空，不得把瓶装等包装文字当作完整标签。"
    "ambiguous/unresolved完成核查且无可靠身份时"
    "输出未知类；unavailable输出需人工复核。不得把通用知识伪装成已完成的网页查询。"
    "身份已确认但产品关键配方不明时，可增加composition_status=unknown，按组成未知规则判定。"
)


def verified_local_identity(root: Path, settings: dict[str, Any], record: dict[str, Any]) -> dict[str, Any] | None:
    path = root / (settings.get("paths") or {}).get("name_aliases_yaml", "config/name_aliases.yaml")
    if not path.exists():
        return None
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    def normalize(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or "")).casefold()
    name = normalize(record.get("试剂名称"))
    cas = str(record.get("CAS号") or "").strip()
    for key, entry in (data.get("aliases") or {}).items():
        if not isinstance(entry, dict) or entry.get("identity_verified") is not True:
            continue
        if not name or name not in {normalize(key), normalize(entry.get("standard_name")),
                                    normalize(entry.get("english_name"))}:
            continue
        if cas and cas != entry.get("cas"):
            continue  # A name alias must not replace an ERP CAS identity.
        if not str(entry.get("source_url") or "").startswith("https://"):
            continue
        return {key: entry.get(key) for key in ("standard_name", "english_name", "cas", "source_url", "drug_dictionary_match")}
    return None


def parse_identity_assessment(basis: str) -> dict[str, Any] | None:
    first = basis.strip().splitlines()[0] if basis.strip() else ""
    if not first.startswith("身份核验："):
        return None
    try:
        result = json.loads(first.removeprefix("身份核验：").strip())
    except (ValueError, TypeError):
        return {"status": "invalid"}
    if (not isinstance(result, dict) or result.get("status") not in {"verified", "ambiguous", "unresolved", "unavailable"}
            or not isinstance(result.get("searched"), bool) or not isinstance(result.get("reason"), str)
            or not result["reason"].strip() or not isinstance(result.get("source_url"), str)
            or result["status"] == "verified" and not (result["source_url"].startswith("https://")
                or result["source_url"] == "" and result.get("source_ref") == "input.desc")):
        return {"status": "invalid"}
    return result


def identity_result_issue(record: dict[str, Any], category: str, basis: str,
                          local: dict[str, Any] | None = None) -> str:
    from reagent_name_rules import name_identity_hold_reason, unknown_reagent_name_reason

    assessment = parse_identity_assessment(basis)
    if assessment is not None:
        status = assessment["status"]
        if status in {"invalid", "unavailable"}:
            return "身份核验结构无效或可信资料查询未完成。"
        if (status == "verified" and not assessment["source_url"]
                and str(record.get("desc") or "").strip() in {"", "-", "瓶装", "包装", "未知", "不详"}):
            return "身份核验引用的输入标签或产品资料为空。"
        if status in {"ambiguous", "unresolved"}:
            if local:
                return "模型身份结论与已核验本地身份矛盾，请重新核对来源。"
            if category != "未知类" or not assessment["searched"]:
                return "身份未确认：须完成可信资料核查并按未知类规则处理。"
            return ""
        if category == "未知类" and (assessment.get("composition_status") != "unknown" or local):
            return "身份已确认，不得以身份不明为由输出未知类；配方问题须另行核实。"
        return ""
    if local and category == "未知类":
        return "未知类结论与已核验本地身份矛盾。"
    if category == "未知类" and unknown_reagent_name_reason(record.get("试剂名称", "")):
        return ""  # Retain the established explicit-unknown legacy protocol.
    if name_identity_hold_reason(record.get("试剂名称", "")):
        return "名称存在身份疑点，缺少结构化核验结果。"
    # Legacy batches remain readable; affirmative identity doubts require a
    # structured result. Negated phrases must not become substring vetoes.
    affirmative = re.sub(r"(?:已排除|排除|不存在|并非|不是)(?:名称残缺|命名不规范|身份无法确认)", "", basis)
    if any(token in affirmative for token in ("名称残缺", "命名不规范", "化学上不成立", "取代基片段",
            "无法唯一确认", "不能唯一确认", "身份无法确认", "名称无法识别", "无法确认物质身份",
            "关键组成无法确认", "BUS-UNK-IDENTITY-COMPOSITION-001")):
        return "名称或组成存在身份疑点，缺少结构化核验结果。"
    return ""
