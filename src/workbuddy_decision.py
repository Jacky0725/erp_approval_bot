"""Rule-first classification, before result freezing/import and before any ERP IO."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re
from typing import Any

from category_mapper import to_erp_property
from reagent_identity import ReagentIdentityResolver
from reagent_name_rules import direct_unknown_name_reason
from rule_engine import RuleEngine
from workbuddy_identity import parse_identity_assessment

VERSION = "rule-first-20261208-v2-sources"
INSTRUCTIONS = (
    "【规则引擎优先】输入的本地名称规则命中是预判，不是最终身份确认；不可漏用巯基/硫醇/吡啶等规则。"
    "汇总全部命中按本批类别优先级判定，不能直接以普通类兜底。"
    "在身份JSON补充verified_name、verified_cas（来源实际确认的物质名/CAS，无则空）。"
    "需要物化事实的规则，请在同一身份JSON中附rule_facts:[{source_id:已提供来源编号,source_url:实际来源URL,quotes:[连续原文片段1,连续原文片段2],entity_cas:该实体CAS}]。"
    "quote应包含闪点及状态、LD50/LC50及途径/单位/介质、H/R代码、反应性等实际事实，不能写推测或规则解释；"
    "优先引用source_records中的source_id；没有编号时保留实际URL。多个不连续位置分条引用，不用省略号或自行拼写链接，不混用其他试剂。"
    "程序将按实体CAS核对各来源，直接提取已核对原文中的危险代码。没有原文不填；不重复查询已有资料。"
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
    from workbuddy_name_policy import name_rule_decision
    for item in state["items"]:
        name_decision = name_rule_decision(engine, item["input"])
        item["name_rule_plan"] = ({**name_decision, "identity_check_exempt": True} if name_decision else
            engine.classify({"reagent_name": item["input"]["试剂名称"],
                "cas": item["input"].get("CAS号", ""), "ordinary_evidence_complete": False}))


def _source_text(url: str, trace: list[dict]) -> str:
    from workbuddy_sources import source_index, resolve_source
    return "\n".join(s["text"] for s in resolve_source(source_index(trace), {"source_url":url}))


def _compact(value: str) -> str:
    from workbuddy_sources import normalize_text
    return normalize_text(value)


def classify(engine: RuleEngine, item: dict, row: dict, trace: list[dict], settings: dict,
             *, source_records: list[dict] | None = None) -> tuple[dict, dict]:
    from workbuddy_sources import source_index, resolve_source, source_cas, bind_identity, segments, locate, rule_atoms
    index = source_records if source_records is not None else source_index(trace)
    raw_name = item["input"]["试剂名称"]
    raw_cas = item["input"].get("CAS号", "")
    local = item.get("identity_evidence") or {}
    source, source_binding = bind_identity(parse_identity_assessment(row["判断依据"]) or {}, item["input"], local, index)
    primary = resolve_source(index, source)
    page_text = "\n".join(str(s.get("title") or "") + "\n" + s["text"] for s in primary)
    identity_ok = source.get("status") == "verified" and bool(primary or local or
        source.get("source_ref") == "input.desc" and str(item["input"].get("desc") or "").strip())
    name, cas = raw_name, raw_cas
    binding = "erp_name"
    if local.get("name_normalization"):
        name = local["name_normalization"]["query_name"]
    if ReagentIdentityResolver.is_valid_cas(raw_cas):
        verified_cas = str(source.get("verified_cas") or local.get("cas") or "")
        verified_name = str(source.get("verified_name") or local.get("standard_name") or "")
        bound = verified_cas == raw_cas and bool(verified_name) and bool(
            local.get("cas") == raw_cas and local.get("standard_name") == verified_name or
            _compact(verified_name) in _compact(page_text) and raw_cas in page_text)
        name = verified_name if bound else ""
        binding = "verified_cas_name" if bound else "cas_name_unbound"
    entity_cas = raw_cas if ReagentIdentityResolver.is_valid_cas(raw_cas) else str(source.get("verified_cas") or local.get("cas") or "")
    entity_sources = [s for s in index if entity_cas and source_cas(s) == entity_cas] if identity_ok else []
    accepted, rejected, rejection_details = [], [], []
    facts = source.get("rule_facts") or []
    if not isinstance(facts, list): facts = []
    for fact in facts[:20]:
        if not isinstance(fact, dict):
            rejected.append("invalid_fact")
            continue
        requested = resolve_source(index,fact)
        if (fact.get("entity_cas") and fact["entity_cas"] != entity_cas) or (
                requested and any(source_cas(s) != entity_cas for s in requested)):
            rejected.append("fact_entity_conflict")
            rejection_details.append({"fact":fact,"reason":"fact_entity_conflict"})
            continue
        candidates = [s for s in requested if s in entity_sources]
        if not candidates:
            candidates = entity_sources
        pieces = segments(fact)
        resolved = next(([locate(s, part) for part in pieces] for s in candidates
                         if pieces and all(locate(s, part) for part in pieces)), None)
        if resolved:
            accepted.extend(resolved)
        else:
            rejected.append("fact_not_in_verified_entity_source")
            rejection_details.append({"fact":fact,"reason":"no_single_entity_source_contains_all_fragments"})
    # Extract only actual, entity-bound source atoms. A model's explanatory
    # sentence is never part of this evidence input.
    for s in entity_sources[:10]:
        for atom in rule_atoms(s):
            if atom["basis"] == "source_numeric_context" and any(
                    any(token in atom["quote"].casefold() for token in group)
                    and not any(token in raw_name.casefold() for token in group)
                    for group in [("thf","四氢呋喃"),("toluene","甲苯"),("methanol","甲醇"),("ethanol","乙醇")]):
                rejected.append("numeric_formulation_mismatch")
                rejection_details.append({"fact":atom,"reason":"numeric_formulation_mismatch"})
                continue
            accepted.append(atom)
    accepted = list({(v["source_id"],v["start"],v["end"]):v for v in accepted}.values())
    quotes = [v["quote"] for v in accepted]
    from workbuddy_name_policy import name_rule_decision, name_rule_assessment
    name_decision = name_rule_decision(engine, item["input"], "\n".join(quotes))
    info = {"reagent_name": name, "cas": cas, "evidence": "\n".join(quotes),
            "ordinary_evidence_complete": False}
    if local.get("name_normalization", {}).get("purity"):
        # Identity lookup may drop the grade suffix, but its percentage must
        # remain available to concentration-specific acid rules.
        info["concentration"] = local["name_normalization"]["purity"]
    decision = engine.classify(info)
    if name_decision:
        decision = name_decision
    pre = item.get("name_rule_plan") or engine.classify({"reagent_name": raw_name, "ordinary_evidence_complete": False})
    local_only = "BUS-HMT-ELEMENT-FORM-001" in pre.get("matched_rule_ids", [])
    explicit_unknown = bool(direct_unknown_name_reason(raw_name))
    if explicit_unknown:
        decision = engine.classify({"reagent_name": raw_name})
    elif local_only and not ReagentIdentityResolver.is_valid_cas(raw_cas):
        decision = pre
    identity_eligible = bool(explicit_unknown or local_only or identity_ok or name_decision)
    eligible = identity_eligible and not decision.get("need_manual_review", True)
    category = str(decision.get("final_category") or "")
    result = deepcopy(row)
    if name_decision and not identity_ok:
        source = name_rule_assessment(name_decision)
        source_binding = "local_name_rule"
        tail = row["判断依据"].split("\n", 1)
        result["判断依据"] = "身份核验：" + json.dumps(source, ensure_ascii=False) + "\n" + (tail[1] if len(tail)>1 else "")
    if source_binding in {"actual_source_receipt","verified_local"}:
        tail = row["判断依据"].split("\n",1)
        result["判断依据"] = "身份核验："+json.dumps(source,ensure_ascii=False)+"\n"+(tail[1] if len(tail)>1 else "")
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
    if accepted or rejected:
        result["判断依据"] += f"\n程序证据核对：采用{len(accepted)}项，未采用候选{len(rejected)}项。"
        for fact in accepted[:8]:
            result["判断依据"] += f"\n事实[{fact['source_id']}]：{fact['quote'][:140]}；来源：{fact['source_url']}"
        labels={"fact_not_in_verified_entity_source":"候选引文未能完整定位，未作为原文采用",
                "fact_entity_conflict":"候选引用物质不一致，未采用", "numeric_formulation_mismatch":"数值适用于其他溶剂/配方，未采用"}
        for code in dict.fromkeys(rejected):
            result["判断依据"] += "\n未采用说明："+labels.get(code,code)
    return result, {"record_id": item["key"], "model_category": row["物化特性类别"],
        "final_category": result["物化特性类别"], "decision_origin": origin, "identity_binding": binding,
        "rule_result": decision, "accepted_facts": accepted, "rejected_facts": rejected, "fact_rejections": rejection_details, "source_binding": source_binding}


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
    from workbuddy_sources import source_index
    records = source_index(trace or [])
    final, audit = [], []
    for row in rows:
        resolved, entry = classify(engine, items[row["记录ID"]], row, trace or [], bridge.settings, source_records=records)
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
