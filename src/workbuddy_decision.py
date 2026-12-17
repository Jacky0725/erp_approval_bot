"""Rule-first classification, before result freezing/import and before any ERP IO."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import hashlib
import json
import re
from typing import Any

from category_mapper import to_erp_property
from reagent_identity import ReagentIdentityResolver
from rule_engine import RuleEngine
from workbuddy_identity import parse_identity_assessment, explicit_unknown_name_rule

VERSION = "rule-first-20261208-v2-sources"
INSTRUCTIONS = (
    "【模型主判、规则校验】输入的本地名称规则命中是预判，须先确认身份；不可漏用巯基/硫醇/吡啶等规则。"
    "汇总全部命中按本批类别优先级判定，不能直接以普通类兜底。"
    "在身份JSON补充verified_name、verified_cas（来源实际确认的物质名/CAS，无则空）。"
    "若为名称明确的多组分混合物（如酚氯仿），顶层verified_cas与source_url留空，填写components:[{name,verified_cas,source_id,source_url}]逐组分提供独立来源，并在rule_facts按entity_cas分别附原文；程序将逐组分核验并按优先级汇总。"
    "需要物化事实的规则，请在同一身份JSON中附rule_facts:[{source_id:已提供来源编号,source_url:实际来源URL,quotes:[连续原文片段1,连续原文片段2],entity_cas:该实体CAS}]。"
    "quote应包含闪点及状态、LD50/LC50及途径/单位/介质、H/R代码、反应性等实际事实，不能写推测或规则解释；"
    "优先引用source_records中的source_id；没有编号时保留实际URL。多个不连续位置分条引用，不用省略号或自行拼写链接，不混用其他试剂。"
    "程序将按实体CAS核对各来源，直接提取已核对原文中的危险代码。没有原文不填；不重复查询已有资料。"
    "优先给出有证据支持的判定。与本地预判不同时说明身份、原文与适用条件。遵守明确业务规则、阈值和优先级。"
)


def digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def rows_digest(rows: list[dict]) -> str:
    return digest(sorted(({k: row[k] for k in ("记录ID", "物化特性类别", "判断依据")} for row in rows),
                         key=lambda row: row["记录ID"]))


@lru_cache(maxsize=4)
def _compiled_engine(payload: bytes) -> RuleEngine:
    return RuleEngine.from_structured_excel(payload)


def engine_for(bridge: Any, state: dict) -> RuleEngine:
    path = bridge.batch_path(state) / "rules.xlsx"
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != state["rules_sha256"]:
        raise ValueError("规则优先判定：规则快照摘要不一致。")
    return _compiled_engine(payload)


def prepare(bridge: Any, state: dict) -> None:
    if not (bridge.config.get("rule_first") or {}).get("enabled", False):
        return
    engine = engine_for(bridge, state)
    state["rule_first_version"] = VERSION
    from workbuddy_name_policy import name_rule_decision
    from reagent_name_catalog import load_catalog
    from workbuddy_aqueous import explicit_nonwater_solvent, needs_aqueous_candidate, plan_aqueous, plan_named_pure
    from workbuddy_pure_lookup import PureEvidenceLookup
    catalog = load_catalog(bridge.root_dir, bridge.settings)
    profiles = catalog.get("workbuddy_pure_evidence", [])
    pure_lookup = PureEvidenceLookup(bridge.directory / "pure_evidence", catalog)
    model_mode = (state.get("require_query_verification") is False
                  and bridge.config.get("dispatch_mode") == "headless"
                  and bridge.config["headless"].get("model_solution_judgment") is True)
    if model_mode:
        state["model_solution_judgment"] = True
    for item in state["items"]:
        if model_mode:
            item["model_solution_judgment"] = True
        solvent = explicit_nonwater_solvent(item["input"])
        if solvent:
            item["nonwater_solvent"] = solvent
        aqueous = plan_aqueous(engine, item["input"], profiles,
                               lambda solute, cas: pure_lookup.lookup(solute, cas, cache_only=True))
        if aqueous:
            decision = aqueous.get("decision") or {}
            # A percentage alone doesn't establish a solvent. Keep confirmed
            # component facts visible without asserting an aqueous formulation.
            if not model_mode or aqueous.get("mode") == "concentration" or aqueous.get("blocking_conflict"):
                item["aqueous_plan"] = aqueous
            elif decision.get("final_category") and not decision.get("need_manual_review", True):
                if "溶液" in item["input"]["试剂名称"]:
                    item["aqueous_plan"] = aqueous
                elif aqueous.get("pure"):
                    item["component_hint"] = aqueous["pure"]
        named_pure = plan_named_pure(engine, item["input"], profiles)
        if named_pure:
            item["named_pure_plan"] = named_pure
        if not model_mode and needs_aqueous_candidate(item["input"], aqueous):
            item["aqueous_candidate_requested"] = True
        name_decision = name_rule_decision(engine, item["input"])
        item["name_rule_plan"] = ({**name_decision, "identity_check_exempt": True} if name_decision else
            engine.classify({"reagent_name": item["input"]["试剂名称"],
                "cas": item["input"].get("CAS号", ""), "ordinary_evidence_complete": False}))


def complete_aqueous_candidates(bridge: Any, state: dict, rows: list[dict]) -> None:
    if state.get("model_solution_judgment"):
        return
    targets = [item for item in state["items"] if not item.get("aqueous_candidate_outcome") and (
        item.get("aqueous_candidate_requested") or (item.get("aqueous_plan") or {}).get("lookup_pending"))]
    if not targets:
        return
    from reagent_name_catalog import load_catalog
    from workbuddy_aqueous import plan_aqueous, plan_model_aqueous
    from workbuddy_evidence import raw_assessment
    from workbuddy_pure_lookup import PureEvidenceLookup

    engine = engine_for(bridge, state)
    catalog = load_catalog(bridge.root_dir, bridge.settings)
    lookup = PureEvidenceLookup(bridge.directory / "pure_evidence", catalog)
    profiles = catalog.get("workbuddy_pure_evidence", [])
    rows_by_key = {row["记录ID"]: row for row in rows}
    for item in targets:
        prior = item.get("aqueous_plan") or {}
        if prior.get("lookup_pending"):
            plan = plan_aqueous(engine, item["input"], profiles, lookup.lookup)
        else:
            row = rows_by_key[item["key"]]
            candidate = raw_assessment(row["判断依据"]).get("aqueous_candidate")
            plan = plan_model_aqueous(engine, item["input"], candidate, profiles, lookup.lookup) if isinstance(candidate, dict) else None
        if plan:
            item["aqueous_plan"] = plan
        elif not item.get("aqueous_plan"):
            item["aqueous_plan"] = {"solute": "", "mode": "review", "reason": "溶液名称未能确认单一溶质并取得可用证据。"}
        decision = (plan or {}).get("decision") or {}
        item["aqueous_candidate_outcome"] = "unresolved" if decision.get("need_manual_review", True) else "verified"
    bridge.save(state)


def _source_text(url: str, trace: list[dict]) -> str:
    from workbuddy_sources import source_index, resolve_source
    return "\n".join(s["text"] for s in resolve_source(source_index(trace), {"source_url":url}))


def _compact(value: str) -> str:
    from workbuddy_sources import normalize_text
    return normalize_text(value)


def candidate_rule_categories(engine: RuleEngine) -> dict[str, str]:
    return {r.rule_id: r.category for r in engine.rules if r.rule_id} | {
        t.threshold_id: t.category for t in engine.thresholds if t.threshold_id}


def _rank_category(engine: RuleEngine, value: str, settings: dict) -> int:
    mapped = to_erp_property(value, settings)
    return next((i for i, c in enumerate(engine.priority) if c == value or
                 mapped and to_erp_property(c, settings) == mapped), 999)


def _classify_mixture(engine: RuleEngine, item: dict, row: dict, source: dict, source_binding: str,
                      index: list[dict], settings: dict) -> tuple[dict, dict]:
    from workbuddy_sources import resolve_source, source_cas, segments, locate, rule_atoms

    raw_name = item["input"]["试剂名称"]
    components = source.get("components") or []
    facts = source.get("rule_facts") or []
    if not isinstance(facts, list):
        facts = []

    comp_cas_set = {str(c.get("verified_cas") or "").strip() for c in components if isinstance(c, dict)}
    all_accepted, all_rejected, rejection_details = [], [], []
    component_audits = []
    all_bound = len(components) >= 2

    # Track facts whose entity_cas does not belong to any verified component.
    for fact in facts[:20]:
        if not isinstance(fact, dict):
            all_rejected.append("invalid_fact")
            continue
        fcas = str(fact.get("entity_cas") or "").strip()
        if fcas and fcas not in comp_cas_set:
            all_rejected.append("fact_entity_conflict")
            rejection_details.append({"fact": fact, "reason": "fact_entity_conflict"})

    for comp in components:
        comp_cas = str(comp.get("verified_cas") or "").strip()
        comp_name = str(comp.get("name") or "").strip()
        resolved_primary = [s for s in resolve_source(index, comp) if source_cas(s) == comp_cas]
        if not resolved_primary:
            all_bound = False
            break
        comp_sources = [s for s in index if source_cas(s) == comp_cas]
        comp_accepted = []
        for fact in facts[:20]:
            if not isinstance(fact, dict):
                continue
            fcas = str(fact.get("entity_cas") or "").strip()
            requested = resolve_source(index, fact)
            if fcas:
                if fcas != comp_cas:
                    continue
                if requested and any(source_cas(s) != comp_cas for s in requested):
                    all_rejected.append("fact_entity_conflict")
                    rejection_details.append({"fact": fact, "reason": "fact_entity_conflict"})
                    continue
            else:
                if not requested or not any(source_cas(s) == comp_cas for s in requested):
                    continue
            candidates = [s for s in requested if s in comp_sources] or comp_sources
            pieces = segments(fact)
            located = next(([locate(s, part) for part in pieces] for s in candidates
                            if pieces and all(locate(s, part) for part in pieces)), None)
            if located:
                comp_accepted.extend(located)
            else:
                all_rejected.append("fact_not_in_verified_entity_source")
                rejection_details.append({"fact": fact, "reason": "no_single_entity_source_contains_all_fragments"})

        name_context = f"{raw_name} {comp_name}".casefold()
        for s in comp_sources[:10]:
            for atom in rule_atoms(s):
                if atom["basis"] == "source_numeric_context" and any(
                        any(token in atom["quote"].casefold() for token in group)
                        and not any(token in name_context for token in group)
                        for group in [("thf", "四氢呋喃"), ("toluene", "甲苯"), ("methanol", "甲醇"), ("ethanol", "乙醇")]):
                    all_rejected.append("numeric_formulation_mismatch")
                    rejection_details.append({"fact": atom, "reason": "numeric_formulation_mismatch"})
                    continue
                comp_accepted.append(atom)

        comp_accepted = list({(v["source_id"], v["start"], v["end"]): v for v in comp_accepted}.values())
        all_accepted.extend(comp_accepted)
        comp_quotes = [v["quote"] for v in comp_accepted]
        comp_decision = engine.classify({
            "reagent_name": comp_name,
            "cas": comp_cas,
            "evidence": "\n".join(comp_quotes),
            "ordinary_evidence_complete": False,
        })
        pure_plan = item.get("aqueous_plan") or {}
        pure = pure_plan.get("pure") or {}
        pure_decision = pure_plan.get("decision") or {}
        if (pure.get("cas") == comp_cas and pure_decision.get("final_category")
                and not pure_decision.get("need_manual_review", True)
                and _rank_category(engine, pure_decision["final_category"], settings)
                < _rank_category(engine, comp_decision.get("final_category", ""), settings)):
            comp_decision = {**pure_decision, "reason": f"复用纯品依据 {pure['source_url']}。{pure_decision['reason']}"}
        component_audits.append({
            "name": comp_name,
            "verified_cas": comp_cas,
            "source_id": comp.get("source_id", ""),
            "source_url": comp.get("source_url", ""),
            "final_category": str(comp_decision.get("final_category") or ""),
            "need_manual_review": bool(comp_decision.get("need_manual_review", True)),
            "matched_rule_ids": list(comp_decision.get("matched_rule_ids") or []),
            "reason": str(comp_decision.get("reason") or ""),
        })

    all_accepted = list({(v["source_id"], v["start"], v["end"]): v for v in all_accepted}.values())
    matched_comps = [c for c in component_audits if c["final_category"]]
    matched_comps.sort(key=lambda c: _rank_category(engine, c["final_category"], settings))

    if all_bound and matched_comps:
        best = matched_comps[0]
        best_rank = _rank_category(engine, best["final_category"], settings)
        needs_review = any(
            c["need_manual_review"] and _rank_category(engine, c["final_category"], settings) <= best_rank
            for c in matched_comps
        )
        matched_rule_ids = list(dict.fromkeys(rid for c in matched_comps for rid in c["matched_rule_ids"]))
        summary = "；".join(
            f"{c['name']}({c['verified_cas']})→{c['final_category'] or '未命中高危规则'}"
            for c in component_audits
        )
        decision = {
            "final_category": best["final_category"],
            "matched_categories": list(dict.fromkeys(c["final_category"] for c in matched_comps)),
            "matched_rule_ids": matched_rule_ids,
            "reason": f"多组分逐组分规则汇总：{summary}",
            "confidence": 0.95 if not needs_review else 0.5,
            "need_manual_review": needs_review,
            "rule_version": engine.rule_version,
        }
    else:
        summary = "；".join(
            f"{c['name']}({c['verified_cas']})→未命中高危规则" for c in component_audits
        )
        decision = {
            "final_category": "",
            "matched_categories": [],
            "matched_rule_ids": [],
            "reason": f"多组分逐组分规则检查完成，无高危规则命中：{summary}" if all_bound else "多组分来源回执未完整绑定。",
            "confidence": 0.0,
            "need_manual_review": True,
            "rule_version": engine.rule_version,
        }

    result = deepcopy(row)
    if source_binding == "mixture_component_receipts":
        tail = row["判断依据"].split("\n", 1)
        result["判断依据"] = "身份核验：" + json.dumps(source, ensure_ascii=False) + "\n" + (tail[1] if len(tail) > 1 else "")

    category = str(decision.get("final_category") or "")
    origin = "llm_fallback"
    if not all_bound:
        result["物化特性类别"] = "需人工复核"
        origin = "mixture_unbound_review"
        result["判断依据"] += "\n多组分来源回执未完整绑定，保留人工复核。"
    elif category and decision.get("need_manual_review", True):
        result["物化特性类别"] = "需人工复核"
        origin = "rule_engine_review"
        result["判断依据"] += "\n本地规则已有命中但要求复核，不允许模型兜底清除复核标记。" + str(decision.get("reason") or "")
    elif category and (category != "普通类" or decision.get("matched_rule_ids")):
        model = row["物化特性类别"]
        if _rank_category(engine, model, settings) < _rank_category(engine, category, settings) and model not in {"未知类", "需人工复核"}:
            result["物化特性类别"] = "需人工复核"
            origin = "higher_model_hazard_without_rule_proof"
            result["判断依据"] += "\n模型提出更高危险类别，但尚无可核对原文支持，不能自动降级，保留人工复核。"
        else:
            result["物化特性类别"] = category
            origin = "rule_engine"
        result["判断依据"] += (
            f"\n本地正式规则判定：{category}；采用方式：{origin}；"
            f"规则ID：{','.join(decision.get('matched_rule_ids', []))}；规则版本：{engine.rule_version}。"
            + str(decision.get("reason") or "")
        )

    if all_accepted or all_rejected:
        result["判断依据"] += f"\n程序证据核对：采用{len(all_accepted)}项，未采用候选{len(all_rejected)}项。"
        for fact in all_accepted[:8]:
            result["判断依据"] += f"\n事实[{fact['source_id']}]：{fact['quote'][:140]}；来源：{fact['source_url']}"
        labels = {
            "fact_not_in_verified_entity_source": "候选引文未能完整定位，未作为原文采用",
            "fact_entity_conflict": "候选引用物质不一致，未采用",
            "numeric_formulation_mismatch": "数值适用于其他溶剂/配方，未采用",
        }
        for code in dict.fromkeys(all_rejected):
            result["判断依据"] += "\n未采用说明：" + labels.get(code, code)

    return result, {
        "record_id": item["key"],
        "model_category": row["物化特性类别"],
        "final_category": result["物化特性类别"],
        "decision_origin": origin,
        "identity_binding": "mixture_components",
        "rule_result": decision,
        "component_decisions": component_audits,
        "accepted_facts": all_accepted,
        "rejected_facts": all_rejected,
        "fact_rejections": rejection_details,
        "source_binding": source_binding,
    }


def classify(engine: RuleEngine, item: dict, row: dict, trace: list[dict], settings: dict,
             *, source_records: list[dict] | None = None) -> tuple[dict, dict]:
    from workbuddy_sources import source_index, resolve_source, source_cas, bind_identity, segments, locate, rule_atoms
    from workbuddy_aqueous import (RULE_ID as AQUEOUS_RULE, aqueous_assessment, explicit_nonwater_solvent,
                                   named_pure_assessment, purity_only_label)
    index = source_records if source_records is not None else source_index(trace)
    raw_name = item["input"]["试剂名称"]
    raw_cas = str(item["input"].get("CAS号") or "").strip()
    local = item.get("identity_evidence") or {}
    parsed = parse_identity_assessment(row["判断依据"]) or {}
    if parsed.get("status") == "invalid":
        from workbuddy_evidence import raw_assessment
        raw = raw_assessment(row["判断依据"])
        if raw.get("status") == "verified" and raw.get("searched") is True and not str(raw.get("source_url") or "").strip():
            parsed = raw
    if (parsed.get("status") in {"category_consensus", "ambiguous"} and ReagentIdentityResolver.is_valid_cas(raw_cas)
            and isinstance(parsed.get("candidates"), list)):
        matches = [c for c in parsed["candidates"] if isinstance(c, dict) and c.get("cas") == raw_cas]
        if len(matches) == 1 and isinstance(matches[0].get("name"), str) and matches[0]["name"].strip():
            c = matches[0]
            from workbuddy_sources import _identity_name_match
            if any(source_cas(s) == raw_cas and _identity_name_match(s, _compact(c["name"]))
                   for s in resolve_source(index, {"source_url": c.get("source_url")})):
                parsed = dict(status="verified", verified_cas=raw_cas, verified_name=c["name"],
                              searched=True, source_url=c["source_url"], reason="按有效ERP CAS匹配候选来源。")
                ids = c.get("rule_ids")
                target = to_erp_property(c["category"], settings) if isinstance(c.get("category"), str) else ""
                rules = candidate_rule_categories(engine)
                checked = (target and c.get("all_rules_checked") is True and isinstance(ids, list) and ids
                           and all(isinstance(r, str) and r in rules and to_erp_property(rules[r], settings) == target for r in ids))
                row = {**row, "物化特性类别": c["category"] if checked else "需人工复核",
                       "判断依据": "身份核验：" + json.dumps(parsed, ensure_ascii=False) + "\n按ERP CAS重新执行规则。"}
    if (parsed.get("status") in {"category_consensus", "ambiguous"} and parsed.get("candidates")
            and not local and not ReagentIdentityResolver.is_valid_cas(raw_cas)):
        from workbuddy_identity import consensus_result_issue
        from workbuddy_sources import _identity_name_match
        candidates = parsed["candidates"]
        categories = {to_erp_property(c["category"], settings) for c in candidates
                      if isinstance(c, dict) and isinstance(c.get("category"), str)} if isinstance(candidates, list) else set()
        target = next(iter(categories)) if len(categories) == 1 else "未知类"
        issue = consensus_result_issue(item["input"], target, parsed, settings,
                                       candidate_rule_categories(engine))
        if not issue and parsed["candidate_scope"]["basis"] == "identity_alternatives":
            for c in candidates:
                if not any(source_cas(s) == c["cas"] and _identity_name_match(s, _compact(c["name"]))
                           for s in resolve_source(index, {"source_url": c["source_url"]})):
                    issue = "候选名称和CAS未在对应来源中共同核实。"
                    break
        result = deepcopy(row)
        result["物化特性类别"] = "需人工复核" if issue else target
        assessment = {**parsed, "status": "category_consensus"}
        for field in ("verified_cas", "verified_name", "spelling_correction", "source_ref"):
            assessment.pop(field, None)
        reason = issue or ("候选类别不同，归未知类。" if target == "未知类" else f"所有已核实候选均为{target}。")
        result["判断依据"] = "身份核验：" + json.dumps(assessment, ensure_ascii=False) + "\n" + reason
        return result, {"record_id": item["key"], "model_category": row["物化特性类别"],
                        "final_category": result["物化特性类别"], "decision_origin": "candidate_categories",
                        "rule_result": {}, "accepted_facts": [], "rejected_facts": [issue] if issue else []}
    source, source_binding = bind_identity(parsed, item["input"], local, index)
    spelling = None
    if source_binding == "actual_source_receipt" and not local and parsed.get("spelling_correction"):
        from workbuddy_sources import verified_spelling
        spelling = verified_spelling(item["input"], source, index)
    if (source.get("source_ref") == "mixture_components" and not local
            and not ReagentIdentityResolver.is_valid_cas(raw_cas)):
        result, audit = _classify_mixture(engine, item, row, source, source_binding, index, settings)
        if not item.get("model_solution_judgment") and item.get("aqueous_plan") and result["物化特性类别"] == "普通类" and audit["decision_origin"] == "llm_fallback":
            result["物化特性类别"] = audit["final_category"] = "需人工复核"
            result["判断依据"] += "\n水溶液缺少纯品或组分的正式分类依据，须补证。"
            audit["decision_origin"] = "aqueous_proof_missing"
        return result, audit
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
    if spelling:
        name, cas = spelling["name"], spelling["cas"]
        binding = "verified_spelling"
    entity_cas = raw_cas if ReagentIdentityResolver.is_valid_cas(raw_cas) else str(source.get("verified_cas") or local.get("cas") or "")
    entity_sources = [s for s in index if entity_cas and source_cas(s) == entity_cas] if identity_ok else []
    # A single-product primary page can substantiate a fact by exact name.
    # Never use this exception to establish a CAS, learn a typo or join other pages.
    named_source = None
    if (identity_ok and len(primary) == 1 and not primary[0].get("cas_numbers")
            and not raw_cas and not spelling and not local and entity_sources
            and ReagentIdentityResolver.is_valid_cas(entity_cas)
            and _compact(primary[0].get("title") or "") == _compact(raw_name) == _compact(source.get("verified_name") or "")
            and len(_compact(raw_name)) >= 3):
        named_source = primary[0]
    accepted, rejected, rejection_details = [], [], []
    facts = source.get("rule_facts") or []
    if not isinstance(facts, list): facts = []
    for fact in facts[:20]:
        if not isinstance(fact, dict):
            rejected.append("invalid_fact")
            continue
        requested = resolve_source(index,fact)
        if (fact.get("entity_cas") and fact["entity_cas"] != entity_cas) or any(
                s.get("cas_numbers") and source_cas(s) != entity_cas for s in requested):
            rejected.append("fact_entity_conflict")
            rejection_details.append({"fact":fact,"reason":"fact_entity_conflict"})
            continue
        if any(not s.get("cas_numbers") and s is not named_source for s in requested):
            rejected.append("fact_source_cas_missing")
            rejection_details.append({"fact":fact,"reason":"fact_source_cas_missing"})
            continue
        candidates = [s for s in requested if s in entity_sources]
        if named_source is not None and requested == [named_source]:
            candidates = [named_source]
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
    name_decision = None if spelling else name_rule_decision(engine, item["input"], "\n".join(quotes))
    info = {"reagent_name": name, "cas": cas, "evidence": "\n".join(quotes),
            "ordinary_evidence_complete": False}
    if local.get("name_normalization", {}).get("purity"):
        # Identity lookup may drop the grade suffix, but its percentage must
        # remain available to concentration-specific acid rules.
        info["concentration"] = local["name_normalization"]["purity"]
    decision = engine.classify(info)
    if name_decision:
        decision = name_decision
    named = item.get("named_pure_plan") or {}
    named_decision = named.get("decision") or {}
    named_applied = bool(named_decision.get("final_category") and not named_decision.get("need_manual_review", True)
                         and _rank_category(engine, named_decision["final_category"], settings)
                         <= _rank_category(engine, decision.get("final_category", ""), settings))
    if named_applied:
        decision = named_decision
    pre = item.get("name_rule_plan") or engine.classify({"reagent_name": raw_name, "ordinary_evidence_complete": False})
    local_only = "BUS-HMT-ELEMENT-FORM-001" in pre.get("matched_rule_ids", [])
    explicit_unknown = bool(explicit_unknown_name_rule(item["input"]))
    nonwater = item.get("nonwater_solvent") or explicit_nonwater_solvent(item["input"])
    aqueous_excluded = nonwater or purity_only_label(item["input"])
    aqueous = None if aqueous_excluded else item.get("aqueous_plan")
    if (not item.get("model_solution_judgment") and not aqueous and not aqueous_excluded
            and not explicit_unknown and AQUEOUS_RULE in row["判断依据"]
            and any(token in raw_name for token in ("溶液", "%", "％"))
            and any(rule.rule_id == AQUEOUS_RULE for rule in engine.rules)):
        aqueous = {"mode": "review", "reason": "模型引用水溶液规则，但程序尚未确认配方及纯品依据。"}
    aqueous_applied = False
    aqueous_hold = False
    if aqueous and not explicit_unknown:
        pure_decision = aqueous.get("decision") or {}
        pure_category = pure_decision.get("final_category")
        if pure_category and not pure_decision.get("need_manual_review", True):
            raw_category = decision.get("final_category") if identity_ok else ""
            if aqueous["mode"] == "concentration" or not raw_category or (
                    _rank_category(engine, pure_category, settings) <= _rank_category(engine, raw_category, settings)):
                decision = pure_decision
                aqueous_applied = True
        else:
            aqueous_hold = True
    if explicit_unknown:
        decision = engine.classify({"reagent_name": raw_name})
    elif local_only and not ReagentIdentityResolver.is_valid_cas(raw_cas):
        decision = pre
    identity_eligible = bool(explicit_unknown or local_only or identity_ok or name_decision or aqueous_applied or named_applied)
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
    if named_applied:
        pure = named["pure"]
        result["判断依据"] = ("身份核验：" + json.dumps(named_pure_assessment(named, engine), ensure_ascii=False)
                          + "\n" + result["判断依据"].partition("\n")[2]
                          + f"\n已审阅成分依据：{pure['cas']} {pure['evidence']}；来源：{pure['source_url']}")
        source_binding = "local_named_pure_rule"
    if aqueous_applied:
        result["判断依据"] = "身份核验：" + json.dumps(aqueous_assessment(aqueous, engine), ensure_ascii=False) + "\n" + result["判断依据"].partition("\n")[2]
        pure = aqueous.get("pure") or {}
        result["判断依据"] += f"\n{AQUEOUS_RULE}；ERP 原名：{raw_name}；溶质：{aqueous['solute']}；判定方式：{aqueous['mode']}。"
        if aqueous.get("concentrations"):
            result["判断依据"] += f"\n识别浓度：{', '.join(aqueous['concentrations'])}。"
        if pure:
            result["判断依据"] += f"\n纯品依据：{pure['cas']} {pure['evidence']}；来源：{pure['source_url']}"
            if pure.get("supporting_url"):
                result["判断依据"] += f"；补充来源：{pure['supporting_url']}"
            if pure.get("evidence_note"):
                result["判断依据"] += f"\n证据适用范围：{pure['evidence_note']}"
                if pure.get("evidence_note_url"):
                    result["判断依据"] += f" {pure['evidence_note_url']}"
        source_binding = "local_aqueous_rule"
    origin = "llm_fallback"
    if identity_eligible and category and decision.get("need_manual_review", True):
        result["物化特性类别"] = "需人工复核"
        origin = "rule_engine_review"
        result["判断依据"] += "\n本地规则已有命中但要求复核，不允许模型兜底清除复核标记。" + str(decision.get("reason") or "")
    if eligible and category and (category != "普通类" or decision.get("matched_rule_ids") or named_applied):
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
        labels={"fact_source_cas_missing":"来源缺少CAS且未能按完整品名绑定",
                "fact_not_in_verified_entity_source":"候选引文未能完整定位，未作为原文采用",
                "fact_entity_conflict":"候选引用物质不一致，未采用", "numeric_formulation_mismatch":"数值适用于其他溶剂/配方，未采用"}
        for code in dict.fromkeys(rejected):
            result["判断依据"] += "\n未采用说明："+labels.get(code,code)
    if aqueous_hold and (origin == "llm_fallback" or result["物化特性类别"] == "普通类"):
        result["物化特性类别"] = "需人工复核"
        origin = "aqueous_proof_missing"
        result["判断依据"] += "\n" + (aqueous.get("reason") or "缺少有效纯品分类结果，须针对该溶质补证。")
    if nonwater:
        result["判断依据"] += f"\nERP 标注溶剂：{nonwater}。按 BUS-MIXTURE-SOLVENT-001 评估成品或主要溶剂体系。"
    if spelling and source_binding == "actual_source_receipt" and not explicit_unknown:
        result["判断依据"] += f"\n已核实名称纠错：{raw_name} → {name}；CAS {cas}；来源：{spelling['url']}"
    else:
        spelling = None
    return result, {"record_id": item["key"], "model_category": row["物化特性类别"],
        **({"verified_spelling": spelling} if spelling else {}),
        "final_category": result["物化特性类别"], "decision_origin": origin, "identity_binding": binding,
        "rule_result": decision, "accepted_facts": accepted, "rejected_facts": rejected, "fact_rejections": rejection_details, "source_binding": source_binding,
        **({"aqueous_plan": aqueous} if aqueous else {}), **({"nonwater_solvent": nonwater} if nonwater else {})}


def publish_local_aqueous_result(bridge: Any, state: dict) -> None:
    from workbuddy_headless import freeze_and_publish_headless_result

    if (state.get("rule_first_version") != VERSION or state.get("require_query_verification") is not False
            or not state.get("items") or state.get("headless_pid")):
        raise ValueError("批次不满足受控本地水溶液判定条件。")
    engine = engine_for(bridge, state)
    rows = []
    for item in state["items"]:
        plan = item.get("aqueous_plan") or item.get("named_pure_plan") or {}
        expected = plan.get("decision") or {}
        row = {"记录ID": item["key"], "物化特性类别": "需人工复核",
               "判断依据": "受控重跑使用本批冻结的本地纯品证据和规则。"}
        result, audit = classify(engine, item, row, [], bridge.settings)
        if (expected.get("need_manual_review", True) or audit["source_binding"] not in {"local_aqueous_rule", "local_named_pure_rule"}
                or audit["decision_origin"] != "rule_engine" or result["物化特性类别"] != expected.get("final_category")):
            raise ValueError("存在无完整本地水溶液规则结论的明细，未发布结果。")
        rows.append(row)
    judgments = finalize(bridge, state, rows)
    freeze_and_publish_headless_result(bridge, state, judgments)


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
        if entry.get("verified_spelling"):
            items[row["记录ID"]]["verified_spelling"] = entry["verified_spelling"]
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
