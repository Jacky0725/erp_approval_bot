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
from rule_engine import ANILINE_RULE, CYCLIC_THIOETHER, GRIGNARD_RULE, ZERO_DOSE, RuleEngine, normalize_dose_groups
from workbuddy_identity import parse_identity_assessment, explicit_unknown_name_rule
from workbuddy_result_writer import valid_basis

VERSION = "rule-first-20261208-v2-sources"
INSTRUCTIONS = (
    "【模型主判、规则校验】输入的本地名称规则命中是预判，须先确认身份；不可漏用巯基/硫醇/吡啶等规则。"
    "汇总全部命中按本批类别优先级判定，不能直接以普通类兜底。"
    "适用BUS-REA-ORG-MG-001时，苄基、长链、杂芳基等格氏试剂和MeMgCl等缩写均按强反应性比较优先级，"
    "不能仅凭含溴碘或溶剂易燃改判。普通卤化镁、合成用途及未确认的分子式不能据此类推。"
    "H310（皮肤接触致命）适用于经皮急性毒性第1和第2类，不能单独推定第1类或经皮LD50≤50 mg/kg。"
    "不得把ATE、零值或区间端点当作实测LD50。缺少独立拒收依据时保留人工复核。"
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
        state["targeted_evidence_repair"] = (
            bridge.config["headless"].get("evidence_repair") or {}).get("enabled") is True
    from workbuddy_consistency import reagent_group_key
    plans = {}
    for item in state["items"]:
        if model_mode:
            item["model_solution_judgment"] = True
        group = reagent_group_key(item["input"])
        if group and group in plans:
            item.update(deepcopy(plans[group]))
            continue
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
        if group:
            plans[group] = {k: item[k] for k in ("nonwater_solvent", "aqueous_plan", "component_hint",
                            "named_pure_plan", "aqueous_candidate_requested", "name_rule_plan") if k in item}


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


def _compact(value: str) -> str:
    from workbuddy_sources import normalize_text
    return normalize_text(value)


def candidate_rule_categories(engine: RuleEngine) -> dict[str, str]:
    return {r.rule_id: r.category for r in engine.rules if r.rule_id} | {
        t.threshold_id: t.category for t in engine.thresholds if t.threshold_id}


def reusable_consensus(bridge, state, item, parents):
    """Re-evaluate a frozen candidate consensus, never a prior ERP write or failed delivery."""
    refs = item.get("rejudges") or []
    if (len(refs) != 1 or not refs[0].get("request_id") or refs[0]["record_key"] != item["key"]
            or state.get("rule_first_version") != VERSION or state.get("require_query_verification") is not False
            or not state.get("model_solution_judgment")):
        return None
    from workbuddy_bridge import review_can_be_rejudged
    from workbuddy_identity import identity_result_issue
    ref = refs[0]
    parent = parents[ref["batch_id"]]
    old = next(i for i in parent["items"] if i["key"] == item["key"])
    if (not review_can_be_rejudged(parent, old) or old["input"] != item["input"]
            or parent["rules_sha256"] != state["rules_sha256"] or not parent.get("rule_decisions_sha256")
            or parent.get("dispatch_state") != "submitted" or parent.get("dispatch_mode") != "headless"):
        return None
    payload = (bridge.batch_path(parent) / "rule_decisions.json").read_bytes()
    if hashlib.sha256(payload).hexdigest() != parent["rule_decisions_sha256"]:
        raise ValueError("原复判批次的判定记录已变化，禁止复用。")
    saved = json.loads(payload)
    if saved["inputs_sha256"] != digest([i["input"] for i in parent["items"]]):
        raise ValueError("原批次输入摘要不一致。")
    row = next(r for r in saved["model_rows"] if r["记录ID"] == item["key"])
    if (parse_identity_assessment(row["判断依据"]) or {}).get("status") != "category_consensus":
        return None
    engine = engine_for(bridge, state)
    result, audit = classify(engine, item, row, [], bridge.settings, require_query_verification=False)
    category = result["物化特性类别"]
    if (audit["decision_origin"] != "candidate_categories" or category in {"未知类", "需人工复核"}
            or category != to_erp_property(row["物化特性类别"], bridge.settings)
            or identity_result_issue(item["input"], category, result["判断依据"], item.get("identity_evidence"),
                                     settings=bridge.settings, rule_ids=candidate_rule_categories(engine), name_rule_engine=engine,
                                     require_query_verification=False)):
        return None
    return row


def replay_verified_family(bridge, state, item, parents):
    """Replay a complete immutable receipt for a single requested family-name review."""
    from workbuddy_bridge import review_can_be_rejudged
    from workbuddy_evidence import initial_checkpoint
    from workbuddy_identity import identity_result_issue

    original = item["input"]
    if (len(state["items"]) != 1 or state.get("rule_first_version") != VERSION
            or not state.get("model_solution_judgment") or state.get("require_query_verification") is not False
            or any(original.get(k) for k in ("desc", "CAS号", "_formulation_spec"))):
        return None
    engine = engine_for(bridge, state)
    plan = engine.classify({"reagent_name": original["试剂名称"], "ordinary_evidence_complete": False})
    expected = plan.get("final_category")
    family = {ANILINE_RULE}
    if CYCLIC_THIOETHER.fullmatch(original["试剂名称"]):
        family.add("LEGACY-ODO-0055")
    if (not expected or plan.get("need_manual_review", True)
            or not family.intersection(plan.get("matched_rule_ids", []))):
        return None
    refs = item.get("rejudges", [])
    visited = set()
    while len(refs) == 1 and refs[0].get("request_id") and refs[0]["record_key"] == item["key"]:
        parent = parents[refs[0]["batch_id"]]
        if parent["batch_id"] in visited:
            return None
        visited.add(parent["batch_id"])
        old = next(i for i in parent["items"] if i["key"] == item["key"])
        if (not review_can_be_rejudged(parent, old) or old["input"] != original
                or parent["rules_sha256"] != state["rules_sha256"] or parent.get("dispatch_mode") != "headless"
                or parent.get("dispatch_state") != "submitted" or not parent.get("rule_decisions_sha256")):
            return None
        payload = (bridge.batch_path(parent) / "rule_decisions.json").read_bytes()
        if hashlib.sha256(payload).hexdigest() != parent["rule_decisions_sha256"]:
            raise ValueError("历史规则判定摘要不一致，禁止复用。")
        saved = json.loads(payload)
        if saved["inputs_sha256"] != digest([i["input"] for i in parent["items"]]):
            raise ValueError("历史判定输入不一致，禁止复用。")
        row = next(r for r in saved["model_rows"] if r["记录ID"] == item["key"])
        if row["物化特性类别"] != expected:
            return None
        refs = old.get("rejudges", [])
        if (parse_identity_assessment(row["判断依据"]) or {}).get("status") != "verified":
            continue
        checkpoint = initial_checkpoint(bridge, parent)
        if not checkpoint:
            return None
        result, audit = classify(engine, item, row, checkpoint[1], bridge.settings)
        if (audit["decision_origin"] != "rule_engine" or not audit.get("identity_verified")
                or audit.get("source_binding") != "actual_source_receipt"
                or not family.intersection(audit["rule_result"].get("matched_rule_ids", []))
                or result["物化特性类别"] != row["物化特性类别"]
                or identity_result_issue(original, result["物化特性类别"], result["判断依据"],
                                         settings=bridge.settings, name_rule_engine=engine)):
            return None
        return row, checkpoint[1], parent["batch_id"]
    return None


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
            "ordinary_evidence_complete": source_binding == "verified_pure_components",
            "allow_default_normal": source_binding == "verified_pure_components" and bool(comp_accepted),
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
    if source_binding in {"mixture_component_receipts", "verified_pure_components"}:
        tail = row["判断依据"].split("\n", 1)
        reason = source["reason"] if source_binding == "verified_pure_components" else (tail[1] if len(tail) > 1 else "")
        result["判断依据"] = "身份核验：" + json.dumps(source, ensure_ascii=False) + "\n" + reason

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


H310_SIGNAL = re.compile(r"(?<![a-z])H\s*310(?!\d)|皮肤接触致命|接触皮肤致命|经皮致命|fatal\s+in\s+contact\s+with\s+skin", re.I)


def _guard_rejection(result: dict, audit: dict, model: dict, settings: dict) -> None:
    """Keep unsupported rejections on hold, including explicit model overrides."""
    target = to_erp_property("拒收类", settings)
    if not target or to_erp_property(model["物化特性类别"], settings) != target:
        return
    if audit["decision_origin"] == "rule_engine" and not audit["rule_result"].get("need_manual_review"):
        return
    facts = "\n".join(f["quote"] for f in audit["accepted_facts"])
    evidence = "\n".join([model["判断依据"], result["判断依据"], facts])
    if H310_SIGNAL.search(evidence):
        origin = "h310_missing_proof"
        issue = "H310涵盖经皮急性毒性第1、2类，不能单独推定经皮LD50≤50 mg/kg，须核实独立拒收依据。"
    elif ((audit.get("rule_result") or {}).get("dose_range_issue") or RuleEngine.dose_range_issue(facts)
          or ZERO_DOSE.search(normalize_dose_groups(evidence))):
        origin = "ld50_missing_proof"
        issue = "LD50含零值、区间或单侧限值，须核实独立拒收依据。"
    else:
        return
    result["物化特性类别"] = audit["final_category"] = "需人工复核"
    result["判断依据"] += "\n" + issue
    audit["decision_origin"] = origin
    audit.pop("model_adoption", None)


def classify(engine: RuleEngine, item: dict, row: dict, trace: list[dict], settings: dict,
             *, source_records: list[dict] | None = None,
             require_query_verification: bool = True) -> tuple[dict, dict]:
    result, audit = _classify(engine, item, row, trace, settings, source_records=source_records,
                              require_query_verification=require_query_verification)
    _guard_rejection(result, audit, row, settings)
    return result, audit


def _classify(engine: RuleEngine, item: dict, row: dict, trace: list[dict], settings: dict,
              *, source_records: list[dict] | None, require_query_verification: bool) -> tuple[dict, dict]:
    from workbuddy_sources import (source_index, resolve_source, source_cas, bind_identity, segments, locate,
                                   rule_atoms, hydrate_form, same_hydrate_sources)
    from workbuddy_aqueous import (RULE_ID as AQUEOUS_RULE, aqueous_assessment, explicit_nonwater_solvent,
                                   named_pure_assessment, purity_only_label)
    index = source_records if source_records is not None else source_index(trace)
    raw_name = item["input"]["试剂名称"]
    raw_cas = str(item["input"].get("CAS号") or "").strip()
    local = item.get("identity_evidence") or {}
    if any(rule.rule_id == "BUS-HYDRATE-REFERENCE-001" for rule in engine.rules):
        form = hydrate_form(raw_name)
        if form is not None:
            index = same_hydrate_sources(index, raw_name, raw_cas)
            local_form = hydrate_form(local.get("standard_name", ""))
            if form == "ambiguous" or (local_form != form and
                    not (local_form in {None, "hydrate"} and local.get("cas") == raw_cas
                         and ReagentIdentityResolver.is_valid_cas(raw_cas))):
                local = {}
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
        issue = consensus_result_issue(item["input"], target, parsed, settings, candidate_rule_categories(engine),
                                       require_query_verification=require_query_verification, priority=engine.priority)
        if not issue and require_query_verification and parsed["candidate_scope"]["basis"] == "identity_alternatives":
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
        reason = issue
        if not reason:
            if target == "未知类":
                reason = "候选类别不同，归未知类。"
            elif not require_query_verification and parsed["candidate_scope"]["basis"] == "identity_alternatives":
                reason = f"AI候选类别均为{target}；未逐项核实身份。"
            else:
                reason = f"所有已核实候选均为{target}。"
        result["判断依据"] = "身份核验：" + json.dumps(assessment, ensure_ascii=False) + "\n" + reason
        return result, {"record_id": item["key"], "model_category": row["物化特性类别"],
                        "final_category": result["物化特性类别"], "decision_origin": "candidate_categories",
                        "rule_result": {}, "accepted_facts": [], "rejected_facts": [issue] if issue else []}
    source, source_binding = bind_identity(parsed, item["input"], local, index)
    profiles = settings.get("pure_component_evidence", {}).get(raw_name)
    if profiles and not raw_cas and not local and not parsed.get("verified_cas") and not any(
            str(item["input"].get(k) or "").strip() for k in ("desc", "type", "spec")):
        from workbuddy_sources import _record, bind_mixture_components
        # Use only reviewed pure-substance extracts, never the solution's SDS
        # as a source for either pure substance.
        pages = [_record(p["source_url"], p["name"], p["cas"] + "\n" + p["quote"]) for p in profiles]
        components = [{"name": p["name"], "verified_cas": p["cas"], "source_url": p["source_url"]}
                      for p in profiles]
        facts = [{"entity_cas": p["cas"], "source_url": p["source_url"], "quotes": [p["quote"]]}
                 for p in profiles]
        pure, binding = bind_mixture_components(
            dict(status="verified", searched=True, components=components, rule_facts=facts),
            item["input"], [p for p in pages if p])
        if binding == "mixture_component_receipts":
            pure["reason"] = "原名明确两种组分，未标浓度。按核实的纯品资料分别判定，取最高优先级。"
            return _classify_mixture(engine, item, row, pure, "verified_pure_components", pages, settings)
    if source_binding == "shared_formulation_sds":
        result = deepcopy(row)
        result["物化特性类别"] = "需人工复核"
        result["判断依据"] = "身份核验：" + json.dumps(source, ensure_ascii=False) + "\n" + source["reason"]
        return result, {"record_id": item["key"], "model_category": row["物化特性类别"],
                        "final_category": "需人工复核", "decision_origin": source_binding,
                        "source_id": source["source_id"], "rule_result": {},
                        "accepted_facts": [], "rejected_facts": []}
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
    # Exact operator-confirmed short-chain diamines only, not a general amine suffix rule.
    diamines = {"N1,N1,N2-三甲基乙二胺": "142-25-6", "2-二甲胺基乙胺": "108-00-9",
                "N-甲基-1,3-丙二胺": "6291-84-5"}
    if (raw_name in diamines and identity_ok and entity_cas == diamines[raw_name] and raw_cas in {"", entity_cas}
            and not spelling and not any(item["input"].get(k) for k in ("type", "desc", "_formulation_spec"))
            and candidate_rule_categories(engine).get("LEGACY-ODO-0054") == "异味"):
        info["evidence"] += "\n低级烷烃的氨基取代物"
    if local.get("name_normalization", {}).get("purity"):
        # Identity lookup may drop the grade suffix, but its percentage must
        # remain available to concentration-specific acid rules.
        info["concentration"] = local["name_normalization"]["purity"]
    decision = name_decision or engine.classify(info)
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
    # Retain the original input_only assessment for the normal import checks.
    # Never substitute a name for a supplied CAS or a disputed identity.
    matched = decision.get("matched_rule_ids", [])
    family_input = (not raw_cas and not local and parsed.get("status") == "input_only"
                    and name == raw_name and (ANILINE_RULE in matched or (
                        GRIGNARD_RULE in matched and GRIGNARD_RULE in pre.get("matched_rule_ids", [])
                        and not any(item["input"].get(k) for k in ("desc", "_formulation_spec"))) or (
                        "LEGACY-ODO-0055" in matched and CYCLIC_THIOETHER.fullmatch(raw_name)
                        and not any(item["input"].get(k) for k in ("desc", "_formulation_spec")))))
    identity_eligible = bool(explicit_unknown or local_only or identity_ok or name_decision or aqueous_applied
                             or named_applied or family_input)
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
        model = row["物化特性类别"]
        if (not explicit_unknown and model not in {"未知类", "需人工复核"}
                and _rank_category(engine, model, settings) < _rank_category(engine, category, settings)):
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
    model_primary = item.get("model_solution_judgment") and not require_query_verification
    if item.get("rejudges") and origin == "llm_fallback" and not explicit_unknown and not model_primary:
        result["物化特性类别"] = "需人工复核"
        result["判断依据"] += "\n复判缺少可核实的本地规则依据，保留复核。"
        origin = "rejudgment_missing_proof"
    if parsed.get("status") == "unavailable":
        result = dict(row, 物化特性类别="需人工复核")
        origin = "query_unavailable"
    elif decision.get("dose_range_issue"):
        result["物化特性类别"] = "需人工复核"
        origin = "rule_engine_review"
        result["判断依据"] += "\n" + decision["dose_range_issue"]
    if nonwater:
        result["判断依据"] += f"\nERP 标注溶剂：{nonwater}。按 BUS-MIXTURE-SOLVENT-001 评估成品或主要溶剂体系。"
    if spelling and source_binding == "actual_source_receipt" and not explicit_unknown:
        result["判断依据"] += f"\n已核实名称纠错：{raw_name} → {name}；CAS {cas}；来源：{spelling['url']}"
    else:
        spelling = None
    return result, {"record_id": item["key"], "model_category": row["物化特性类别"],
        **({"verified_spelling": spelling} if spelling else {}),
        "final_category": result["物化特性类别"], "decision_origin": origin, "identity_binding": binding,
        "identity_verified": identity_ok,
        "rule_result": decision, "accepted_facts": accepted, "rejected_facts": rejected, "fact_rejections": rejection_details, "source_binding": source_binding,
        **({"aqueous_plan": aqueous} if aqueous else {}), **({"nonwater_solvent": nonwater} if nonwater else {})}


def missing_prior_exposure(bridge: Any, item: dict, evidence: str) -> bool:
    """Do not erase an unresolved inhalation endpoint by dropping the source on rejudgment."""
    if not item.get("rejudges"):
        return False
    for ref in item["rejudges"]:
        if not ref.get("request_id") or ref["record_key"] != item["key"]:
            continue
        folder = bridge.batch_path(ref)
        parent = json.loads((folder / "state.json").read_bytes())
        if not parent.get("rule_decisions_sha256"):
            continue
        payload = (folder / "rule_decisions.json").read_bytes()
        if hashlib.sha256(payload).hexdigest() != parent["rule_decisions_sha256"]:
            raise ValueError("原复判批次的证据摘要不一致。")
        old = next(d for d in json.loads(payload)["decisions"] if d["record_id"] == item["key"])
        if old["decision_origin"] != "rule_engine_review":
            continue
        quotes = "\n".join(f["quote"] for f in old["accepted_facts"])
        if not RuleEngine.inhalation_evidence_issue({"evidence": quotes}):
            continue
        previous = {(v, u) for v, u, _ in RuleEngine._inhalation_toxicity_values(quotes)}
        current = {(v, u) for v, u, _ in RuleEngine._inhalation_toxicity_values(evidence)}
        if not previous.issubset(current) or RuleEngine.inhalation_evidence_issue({"evidence": evidence}):
            return True
    return False


def saved_decision_issues(bridge: Any, state: dict, number: str = "") -> dict[str, str]:
    """Recheck machine-saved categories without replacing any original decisions."""
    saved = [i for i in state["items"] if i.get("status") == "saved"
             and not (i.get("operator_confirmed_category") or i.get("manual_save_only"))
             and (not number or i["input"]["试剂清单号"] == number)]
    if not saved or not state.get("rule_decisions_sha256"):
        return {}
    folder = bridge.batch_path(state)
    payload = (folder / "rule_decisions.json").read_bytes()
    if hashlib.sha256(payload).hexdigest() != state["rule_decisions_sha256"]:
        raise ValueError("保存后核查：原判定记录摘要不一致。")
    data = json.loads(payload)
    if data["inputs_sha256"] != digest([i["input"] for i in state["items"]]):
        raise ValueError("保存后核查：原始输入已变化。")
    final = {r["记录ID"]: r["物化特性类别"] for r in data["final_rows"]}
    decisions = {e["record_id"]: e for e in data["decisions"]}
    issues = {}
    engine = engine_for(bridge, state)
    trace = None
    for item in saved:
        key = item["key"]
        entry = decisions[key]
        if not item.get("erp_category") or to_erp_property(final[key], bridge.settings) != item["erp_category"]:
            issues[key] = "已保存类别与冻结判定不一致"
            continue
        if entry["decision_origin"] != "rule_engine":
            continue
        evidence = "\n".join(f["quote"] for f in entry["accepted_facts"])
        if missing_prior_exposure(bridge, item, evidence):
            issues[key] = "复判未补齐上一批吸入试验的相态或时长"
            continue
        if not re.search(r"(?:ld|lc)\s*50", evidence, re.I):
            continue
        # Replay the same pipeline so each ingredient keeps its own CAS, facts
        # and priorities. Never pool component LD50s under the product name.
        if trace is None:
            from workbuddy_evidence import initial_checkpoint
            from workbuddy_sources import source_index
            checkpoint = initial_checkpoint(bridge, state)
            trace = list(checkpoint[1]) if checkpoint else []
            repair = folder / "evidence_repair_web.json"
            if repair.exists():
                trace.extend(json.loads(repair.read_bytes()))
            index = source_index(trace)
            models = {r["记录ID"]: r for r in data["model_rows"]}
        check, replay = classify(engine, item, models[key], trace, bridge.settings, source_records=index,
                                 require_query_verification=(state.get("dispatch_mode") != "headless"
                                                             or state.get("require_query_verification") is not False))
        if (replay["decision_origin"] != "rule_engine"
                or to_erp_property(check["物化特性类别"], bridge.settings) != item["erp_category"]):
            issues[key] = "毒性证据按当前解析结果无法确认已保存类别"
    return issues


def saved_list_block(bridge: Any, batches: list[dict], number: str) -> str:
    for batch in batches:
        for item in batch["items"]:
            if (item["input"]["试剂清单号"] == number
                    and item.get("error_code") == "SAVED_DECISION_MISMATCH"):
                return "保存后核查未通过：" + item["detail"]
        problems = saved_decision_issues(bridge, batch, number)
        if problems:
            item = next(i for i in batch["items"] if i["key"] in problems)
            return f"保存后核查未通过：序号 {item['input'].get('序号', '')}，{problems[item['key']]}"
    return ""


def verified_memory_row(bridge, state, engine, item, source, cache):
    """Never reuse a category alone. Require a saved exact peer and its source receipts."""
    from workbuddy_consistency import classification_key
    from workbuddy_evidence import initial_checkpoint

    if not source or item.get("rejudges") or item.get("existing_peer_category"):
        return None
    match = re.fullmatch(r"workbuddy:([a-zA-Z0-9_-]+):([a-f0-9]{64})", source["source"])
    if not match or match[1] == state["batch_id"]:
        return None
    batch_id, old_key = match.groups()
    if batch_id not in cache:
        path = bridge.directory / batch_id / "state.json"
        if not path.is_file() or not path.resolve().is_relative_to(bridge.directory.resolve()):
            return None
        previous = json.loads(path.read_text(encoding="utf8"))
        if (previous.get("batch_id") != batch_id or previous.get("status") != "completed"
                or any(previous.get(k) != state.get(k) for k in
                       ("rules_sha256", "rule_first_version", "identity_policy_version", "require_query_verification"))):
            return None
        cache[batch_id] = previous, initial_checkpoint(bridge, previous)
    previous, checkpoint = cache[batch_id]
    peer = next((p for p in previous["items"] if p["key"] == old_key), None)
    if (not checkpoint or not peer or peer.get("status") != "saved"
            or classification_key(peer["input"]) != classification_key(item["input"])
            or peer.get("identity_evidence") != item.get("identity_evidence")):
        return None
    rows, trace = checkpoint
    old = next((r for r in rows if r["记录ID"] == old_key), None)
    if not old or (parse_identity_assessment(old["判断依据"]) or {}).get("status") != "verified":
        return None
    row = {**old, "记录ID": item["key"]}
    result, audit = classify(engine, item, row, trace, bridge.settings, require_query_verification=True)
    if (audit["decision_origin"] != "rule_engine" or audit["source_binding"] != "actual_source_receipt"
            or not audit["identity_verified"] or audit["rejected_facts"]
            or result["物化特性类别"] != source["final_category"]
            or result["物化特性类别"] != (peer.get("result") or {}).get("物化特性类别")):
        return None
    item["replayed_evidence_batch"] = batch_id
    return item, row, trace


def verified_local_row(engine, item, settings):
    """Only bypass the model when a frozen local decision passes normal adjudication."""
    from reagent_name_rules import known_family_rule
    if item.get("rejudges") or item.get("nonwater_solvent") or item.get("existing_peer_category"):
        return None
    plan = item.get("aqueous_plan") or item.get("named_pure_plan") or {}
    expected = plan.get("decision") or {}
    allowed = {"local_aqueous_rule", "local_named_pure_rule"}
    record = item["input"]
    family = known_family_rule(record["试剂名称"])
    if (not plan and family and not record.get("desc") and not record.get("_formulation_spec")
            and family in item.get("name_rule_plan", {}).get("name_rule_ids", ())):
        expected = item["name_rule_plan"]
        allowed = {"local_name_rule"}
    if not expected.get("final_category") or expected.get("need_manual_review", True):
        return None
    row = {"记录ID": item["key"], "物化特性类别": "需人工复核",
           "判断依据": "按本批冻结的名称、纯品或专项浓度规则复算。"}
    result, audit = classify(engine, item, row, [], settings)
    if (audit["source_binding"] in allowed
            and audit["decision_origin"] == "rule_engine"
            and result["物化特性类别"] == expected["final_category"]):
        return row
    return None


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


def write_first(state: dict) -> bool:
    return bool(state.get("model_solution_judgment") and state.get("adopt_explicit_model_category"))


def arbitrate(engine: RuleEngine, item: dict, result: dict, entry: dict, model: dict, settings: dict) -> None:
    """Resolve a writable category separately from permission to generate the library or approve."""
    origin = entry["decision_origin"]
    decision = entry.get("rule_result") or {}
    rule = result["物化特性类别"] if origin == "rule_engine" else ""
    if origin == "higher_model_hazard_without_rule_proof":
        rule = decision.get("final_category") or ""
    proposal = model["物化特性类别"]
    target = to_erp_property(proposal, settings)
    rule_target = to_erp_property(rule, settings)
    conflict = bool(rule_target and target and rule_target != target and target != "未知类")
    chosen = result["物化特性类别"]
    pending = False
    if rule_target:
        chosen = rule
        if conflict:
            plan = item.get("name_rule_plan") or {}
            ids = set(decision.get("matched_rule_ids") or [])
            exact = any(r.rule_id in ids and r.match_type in {"exact", "equals"} for r in engine.rules)
            # A name-only match does not become precise merely because unrelated facts were found.
            precise = (exact or (plan.get("identity_check_exempt") and plan.get("final_category") == rule)
                       or entry.get("source_binding") in {"local_named_pure_rule", "local_aqueous_rule"})
            fact_match = entry.get("accepted_facts") and ids - set(plan.get("matched_rule_ids") or [])
            # Even a confirmed name match cannot rule out a higher hazard in the actual formulation.
            if origin == "higher_model_hazard_without_rule_proof" or not (precise or fact_match):
                pending = True
                chosen = min((rule, proposal), key=lambda c: _rank_category(engine, c, settings))
    elif origin != "candidate_categories" or not to_erp_property(chosen, settings):
        if target:
            chosen = proposal
            pending = not (origin == "llm_fallback" and entry.get("identity_verified")
                           and entry.get("accepted_facts") and not entry.get("rejected_facts"))
        elif {chosen, proposal} <= {"需人工复核", "无法判定", "证据不足", ""}:
            chosen = "未知类"
            pending = True
    if not to_erp_property(chosen, settings):
        return  # Keep illegal or ambiguous mappings blocked.
    if chosen == proposal and target and target != rule_target:
        if chosen != result["物化特性类别"]:
            result["判断依据"] = model["判断依据"] + "\n" + result["判断依据"]
            entry["decision_origin"] = "explicit_model_category"
            entry.pop("verified_spelling", None)
        _guard_rejection(result, entry, model, settings)
        if entry["decision_origin"] in {"h310_missing_proof", "ld50_missing_proof"}:
            chosen = rule if rule_target else "未知类"
            pending = True
    placeholder = chosen == "未知类" and not rule_target and proposal != "未知类"
    pending = pending or chosen == "未知类"
    entry["model_adoption"] = {"rule_category": rule or "需人工复核", "model_category": proposal,
        "overrode_rule_category": bool(rule_target and chosen != rule and chosen == proposal),
        "pending": pending, "conflict": conflict and pending, "placeholder": placeholder}
    result["物化特性类别"] = entry["final_category"] = chosen
    if pending or conflict:
        result["判断依据"] += (f"\n规则：{rule or '未确定'}，模型：{proposal}，裁决：{chosen}。"
                           + ("暂定写入，待核验。" if pending else "采用已核实规则。"))


def adopted_model_decisions(bridge: Any, state: dict) -> dict[str, dict]:
    if not state.get("adopt_explicit_model_category") or not state.get("rule_decisions_sha256"):
        return {}
    payload = (bridge.batch_path(state) / "rule_decisions.json").read_bytes()
    if hashlib.sha256(payload).hexdigest() != state["rule_decisions_sha256"]:
        raise ValueError("本批 AI 判定审计发生变化，禁止写入。")
    saved = json.loads(payload)
    if (saved["inputs_sha256"] != digest([i["input"] for i in state["items"]])
            or saved["rules_sha256"] != state["rules_sha256"]):
        raise ValueError("本批 AI 判定审计与输入或规则不一致，禁止写入。")
    decisions = {entry["record_id"]: entry for entry in saved["decisions"] if "model_adoption" in entry}
    for item in state["items"]:
        if item["key"] in decisions and item["result"]["物化特性类别"] != decisions[item["key"]]["final_category"]:
            raise ValueError("本批 AI 判定与冻结结果的类别不一致，禁止写入。")
    return {key: entry["model_adoption"] for key, entry in decisions.items()}


def finalize(bridge: Any, state: dict, rows: list[dict], trace: list[dict] | None = None, *,
             preserved_rows: dict[str, dict[str, str]] | None = None) -> list[dict]:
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
    decisions = {}
    originals = {}
    if state.get("adopt_explicit_model_category"):
        from workbuddy_evidence import original_model_checkpoint, repair_model_judgments
        checkpoint = original_model_checkpoint(bridge, state)
        # Prefer a clear follow-up category, preserving a clear first answer if follow-up is inconclusive.
        followup = rows if write_first(state) else repair_model_judgments(bridge, state)
        for reply in [*(checkpoint[0] if checkpoint else rows), *followup]:
            target = to_erp_property(reply["物化特性类别"], bridge.settings)
            if target and valid_basis(reply["判断依据"]):
                originals[reply["记录ID"]] = (reply, target)
    for row in rows:
        item = items[row["记录ID"]]
        if preserved_rows and row["记录ID"] in preserved_rows:
            kept = dict(preserved_rows[row["记录ID"]], 记录ID=row["记录ID"])
            resolved = kept
            entry = {
                "record_id": row["记录ID"],
                "reagent_name": item["input"].get("试剂名称", ""),
                "final_category": kept["物化特性类别"],
                "decision_origin": "reused_saved_sibling",
                "accepted_facts": [],
            }
            final.append(resolved)
            audit.append(entry)
            continue
        # Reuse only identical evidence, formulation and model answers in this frozen batch.
        cache_key = None
        if state.get("model_solution_judgment") and not item.get("rejudges"):
            cache_key = digest([{k: v for k, v in item.items() if k not in ("input", "key", "reused_model_record")},
                                {k: v for k, v in item["input"].items() if k not in ("序号", "_erp_record_id")},
                                {k: v for k, v in row.items() if k != "记录ID"}])
        if cache_key in decisions:
            resolved, entry = deepcopy(decisions[cache_key])
            resolved["记录ID"] = entry["record_id"] = item["key"]
        else:
            resolved, entry = classify(engine, item, row, trace or [], bridge.settings, source_records=records,
                                       require_query_verification=(state.get("dispatch_mode") != "headless"
                                                                   or state.get("require_query_verification") is not False))
            if cache_key:
                decisions[cache_key] = deepcopy((resolved, entry))
        if (entry["decision_origin"] in {"rule_engine", "llm_fallback"}
                and missing_prior_exposure(bridge, item, "\n".join(f["quote"] for f in entry["accepted_facts"]))):
            resolved["物化特性类别"] = entry["final_category"] = "需人工复核"
            resolved["判断依据"] += "\n复判未补齐上一批吸入试验的相态或时长。"
            entry["decision_origin"] = "prior_exposure_unresolved"
        if write_first(state):
            original = originals[item["key"]][0] if item["key"] in originals else row
            arbitrate(engine, item, resolved, entry, original, bridge.settings)
        elif item["key"] in originals:
            original, model_target = originals[item["key"]]
            rule_category = resolved["物化特性类别"]
            overridden = model_target != to_erp_property(rule_category, bridge.settings)
            entry["model_adoption"] = {"rule_category": rule_category, "overrode_rule_category": overridden}
            if overridden:
                resolved["物化特性类别"] = entry["final_category"] = original["物化特性类别"]
                resolved["判断依据"] = original["判断依据"] + "\n按本批策略采纳模型的明确类别。"
                entry["decision_origin"] = "explicit_model_category"
                entry.pop("verified_spelling", None)
                _guard_rejection(resolved, entry, original, bridge.settings)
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
