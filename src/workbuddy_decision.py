"""Rule-first classification, before result freezing/import and before any ERP IO."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re
from typing import Any
from playwright.sync_api import Error as PlaywrightError

from category_mapper import to_erp_property
from reagent_identity import ReagentIdentityResolver
from reagent_name_rules import direct_unknown_name_reason
from rule_engine import RuleEngine
from workbuddy_identity import parse_identity_assessment

VERSION = "rule-first-20261204-v1"
INSTRUCTIONS = (
    "【规则引擎优先】输入的本地名称规则命中是预判，不是最终身份确认；不可漏用巯基/硫醇/吡啶等规则。"
    "汇总全部命中按本批类别优先级判定，不能直接以普通类兜底。"
    "在身份JSON补充verified_name、verified_cas（来源实际确认的物质名/CAS，无则空）。"
    "需要物化事实的规则，请在同一身份JSON中附rule_facts:[{source_url:实际来源URL,quote:来源逐字原文,entity_cas:该实体CAS}]。"
    "quote应包含闪点及状态、LD50/LC50及途径/单位/介质、H/R代码、反应性等实际事实，不能写推测或规则解释；"
    "优先引用同一实体页面；补充网站的quote须同时包含同一CAS和物化事实，不混用其他试剂。没有原文不填；不重复查询已有资料。"
    "本地引擎会根据名称和可追溯原文执行正式规则；规则无结论时模型类别才作为兜底。"
)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def rows_digest(rows: list[dict]) -> str:
    return digest(sorted(({k: row[k] for k in ("记录ID", "物化特性类别", "判断依据")} for row in rows),
                         key=lambda row: row["记录ID"]))


def engine_for(bridge: Any, state: dict) -> RuleEngine:
    path = bridge.batch_path(state) / "rules.xlsx"
    if hashlib.sha256(path.read_bytes()).hexdigest() != state["rules_sha256"]:
        raise ValueError("规则优先判定：规则快照摘要不一致。")
    return RuleEngine.from_structured_excel(path)


def prepare(bridge: Any, state: dict) -> None:
    if not (bridge.config.get("rule_first") or {}).get("enabled", False):
        return
    engine = engine_for(bridge, state)
    state["rule_first_version"] = VERSION
    for item in state["items"]:
        item["name_rule_plan"] = engine.classify({"reagent_name": item["input"]["试剂名称"],
            "cas": item["input"].get("CAS号", ""), "ordinary_evidence_complete": False})


def cached_rule_conflicts(bridge: Any, records: list[dict], client: Any) -> list[str]:
    """Prevent a known lower-risk library result bypassing the new classifier."""
    if not (bridge.config.get("rule_first") or {}).get("enabled", False):
        return []
    engine = RuleEngine.from_structured_excel(bridge.rules_path())
    names = {}
    for record in records:
        if str(record.get("物化特性") or "").strip() not in {"", "-", "--"}:
            continue
        if ReagentIdentityResolver.is_valid_cas(str(record.get("CAS号") or "")):
            continue  # Names must not contradict CAS-first identity selection.
        name = str(record.get("试剂名称") or "")
        decision = engine.classify({"reagent_name": name, "ordinary_evidence_complete": False})
        category = decision.get("final_category")
        if category and category != "普通类" and not decision.get("need_manual_review", True):
            names[name] = category
    if not names:
        return []
    if getattr(client, "protocol", None) != "odoo_jsonrpc":
        return ["无法核对旧试剂库名称规则，不执行整单一键匹配。"]
    try:
        result = client._rpc_call("reagent.cas", "search_read", [], {"domain": [["name", "in", list(names)]],
            "fields": ["name", "cas_code", "phchproperty_id"], "limit": 1000})
    except (RuntimeError, ValueError, OSError, PlaywrightError):
        return ["旧试剂库暂不可核对，改为逐条判定，不执行整单匹配。"]
    if not isinstance(result, list) or len(result) >= 1000:
        return ["旧试剂库响应不完整，改为逐条判定。"]
    conflicts = []
    for entry in result:
        if not isinstance(entry, dict) or entry.get("name") not in names:
            return ["旧试剂库响应不符合查询范围，改为逐条判定。"]
        prop = entry.get("phchproperty_id")
        cached = str(prop[1]) if isinstance(prop, list) and len(prop) == 2 else ""
        expected = to_erp_property(names[entry["name"]], bridge.settings)
        def rank(value: str) -> int:
            return next((i for i, category in enumerate(engine.priority)
                         if to_erp_property(category, bridge.settings) == to_erp_property(value, bridge.settings)), 999)
        if cached and expected and cached != expected and (direct_unknown_name_reason(entry["name"])
                                                         or rank(cached) > rank(expected)):
            conflicts.append(f"{entry['name']}：库类别{cached}，名称规则{names[entry['name']]}")
    return conflicts


def _source_text(url: str, trace: list[dict]) -> str:
    return "\n".join(str(entry.get("output") or "") for entry in trace if url and
        (url in str(entry.get("output") or "") or url in (entry.get("reference_urls") or [])))


def _compact(value: str) -> str:
    return re.sub(r"\s+", "", value).casefold()


def classify(engine: RuleEngine, item: dict, row: dict, trace: list[dict], settings: dict) -> tuple[dict, dict]:
    raw_name = item["input"]["试剂名称"]
    raw_cas = item["input"].get("CAS号", "")
    assessment = parse_identity_assessment(row["判断依据"])
    source = assessment or {}
    url = str(source.get("source_url") or "")
    page_text = _source_text(url, trace)
    local = item.get("identity_evidence") or {}
    identity_ok = source.get("status") == "verified" and bool(page_text or local or
        source.get("source_ref") == "input.desc" and str(item["input"].get("desc") or "").strip())
    name, cas = raw_name, raw_cas
    binding = "erp_name"
    if ReagentIdentityResolver.is_valid_cas(raw_cas):
        # A different ERP name must never override a verified CAS identity.
        verified_cas = str(source.get("verified_cas") or local.get("cas") or "")
        verified_name = str(source.get("verified_name") or local.get("standard_name") or "")
        bound = verified_cas == raw_cas and bool(verified_name) and bool(
            local.get("cas") == raw_cas and local.get("standard_name") == verified_name or
            _compact(verified_name) in _compact(page_text) and raw_cas in page_text)
        name = verified_name if bound else ""
        binding = "verified_cas_name" if bound else "cas_name_unbound"
    quotes, accepted, rejected = [], [], []
    facts = source.get("rule_facts") or []
    if not isinstance(facts, list):
        facts = []
    for fact in facts[:20]:
        if not isinstance(fact, dict):
            rejected.append("invalid_fact")
            continue
        quote = fact.get("quote")
        fact_url = fact.get("source_url")
        entity_cas = raw_cas if ReagentIdentityResolver.is_valid_cas(raw_cas) else str(source.get("verified_cas") or local.get("cas") or "")
        other_page = _source_text(fact_url, trace) if isinstance(fact_url, str) else ""
        same_entity = fact_url == url or (ReagentIdentityResolver.is_valid_cas(entity_cas)
            and fact.get("entity_cas") == entity_cas and (entity_cas in page_text or local.get("cas") == entity_cas)
            and isinstance(quote, str) and set(re.findall(r"\b\d{2,7}-\d{2}-\d\b", quote)) == {entity_cas})
        if (identity_ok and isinstance(quote, str) and 4 <= len(quote) <= 8000 and same_entity
                and _compact(quote) in _compact(other_page)):
            quotes.append(quote)
            accepted.append({"source_url": fact_url, "quote": quote})
        else:
            rejected.append("fact_not_in_verified_entity_source")
    info = {"reagent_name": name, "cas": cas, "evidence": "\n".join(quotes),
            "ordinary_evidence_complete": False}
    decision = engine.classify(info)
    pre = item.get("name_rule_plan") or engine.classify({"reagent_name": raw_name, "ordinary_evidence_complete": False})
    local_only = "BUS-HMT-ELEMENT-FORM-001" in pre.get("matched_rule_ids", [])
    explicit_unknown = bool(direct_unknown_name_reason(raw_name))
    if explicit_unknown:
        decision = engine.classify({"reagent_name": raw_name})
    elif local_only and not ReagentIdentityResolver.is_valid_cas(raw_cas):
        decision = pre
    identity_eligible = bool(explicit_unknown or local_only or identity_ok)
    eligible = identity_eligible and not decision.get("need_manual_review", True)
    category = str(decision.get("final_category") or "")
    result = deepcopy(row)
    origin = "llm_fallback"
    if identity_eligible and category and decision.get("need_manual_review", True):
        result["物化特性类别"] = "需人工复核"
        origin = "rule_engine_review"
        result["判断依据"] += "\n本地规则已有命中但要求复核，不允许模型兜底清除复核标记。" + str(decision.get("reason") or "")
    if eligible and category and (category != "普通类" or decision.get("matched_rule_ids")):
        def rank(value: str) -> int:
            mapped = to_erp_property(value, settings)
            return next((i for i, c in enumerate(engine.priority) if c == value or
                         mapped and to_erp_property(c, settings) == mapped), 999)
        model = row["物化特性类别"]
        if not explicit_unknown and rank(model) < rank(category) and model not in {"未知类", "需人工复核"}:
            # Missing verifiable facts must not silently downgrade a higher hazard.
            result["物化特性类别"] = "需人工复核"
            origin = "higher_model_hazard_without_rule_proof"
            result["判断依据"] += "\n模型提出更高危险类别，但尚无可核对原文支持，不能自动降级，保留人工复核。"
        else:
            result["物化特性类别"] = category
            origin = "rule_engine"
        result["判断依据"] += (f"\n本地正式规则判定：{category}；采用方式：{origin}；"
            f"规则ID：{','.join(decision.get('matched_rule_ids', []))}；规则版本：{engine.rule_version}。"
            + str(decision.get("reason") or ""))
    return result, {"record_id": item["key"], "model_category": row["物化特性类别"],
        "final_category": result["物化特性类别"], "decision_origin": origin, "identity_binding": binding,
        "rule_result": decision, "accepted_facts": accepted, "rejected_facts": rejected}


def finalize(bridge: Any, state: dict, rows: list[dict], trace: list[dict] | None = None) -> list[dict]:
    if state.get("rule_first_version") != VERSION:
        return rows  # Existing frozen historical batches are never silently reclassified.
    engine = engine_for(bridge, state)
    path = bridge.batch_path(state) / "rule_decisions.json"
    inputs_sha = digest([i["input"] for i in state["items"]])
    if state.get("rule_decisions_sha256"):
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != state["rule_decisions_sha256"]:
            raise ValueError("本地规则判定检查点已变化。")
        saved = json.loads(payload)
        if saved["inputs_sha256"] != inputs_sha or rows_digest(rows) not in {saved["model_sha256"], saved["final_sha256"]}:
            raise ValueError("本地规则判定检查点与本批输入/结果不一致。")
        return saved["final_rows"]
    items = {i["key"]: i for i in state["items"]}
    if len(rows) != len(items) or {r["记录ID"] for r in rows} != set(items):
        raise ValueError("本地规则判定记录范围不完整。")
    final, audit = [], []
    for row in rows:
        resolved, entry = classify(engine, items[row["记录ID"]], row, trace or [], bridge.settings)
        final.append(resolved)
        audit.append(entry)
    saved = {"version": VERSION, "rules_sha256": state["rules_sha256"], "inputs_sha256": inputs_sha,
             "model_sha256": rows_digest(rows), "final_sha256": rows_digest(final), "model_rows": rows,
             "final_rows": final, "decisions": audit}
    payload = json.dumps(saved, ensure_ascii=False, indent=2).encode()
    temporary = path.with_suffix(".pending")
    temporary.write_bytes(payload)
    bridge._replace_checkpoint(temporary, path)
    state["rule_decisions_sha256"] = hashlib.sha256(payload).hexdigest()
    bridge.save(state)
    bridge.audit.info(json.dumps({"event": "workbuddy_rule_decisions", "batch_id": state["batch_id"],
                                 "decisions": audit}, ensure_ascii=False))
    return final
