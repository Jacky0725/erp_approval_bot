"""Name-only classification permissions, checked against the frozen rule engine.

These permissions establish a business category, never a molecular identity/CAS.
"""
from __future__ import annotations

import re
from typing import Any

from reagent_identity import ReagentIdentityResolver
from reagent_name_rules import direct_unknown_name_reason, known_family_rule
from rule_engine import RuleEngine

CONTAINER_RULE_IDS = frozenset({
    "BUS-NOR-EMPTY-BOTTLE-001",
    "BUS-NOR-NONREAGENT-CONTAINER-001",
})

NAME_RULE_IDS = frozenset({
    "BUS-NOR-AMINO-ACID-001",
    "BUS-NOR-BIO-CULTURE-001", "BUS-NOR-BIO-MACRO-001", "BUS-NOR-BIO-BUFFER-001",
    "BUS-NOR-DRUG-DICT-001", "BUS-NOR-DRUG-FORM-KEYWORDS-001",
    "BUS-NOR-DRUG-KW-ANTIINFECT-001", "BUS-NOR-DRUG-KW-CARDIO-001",
    "BUS-NOR-DRUG-KW-CNS-001", "BUS-NOR-DRUG-KW-ONCO-001",
    "BUS-NOR-DRUG-KW-ENDOCRINE-001", "BUS-NOR-DRUG-KW-GI-RESP-001",
    "BUS-NOR-DRUG-KW-ANALGESIC-001", "BUS-NOR-DRUG-KW-OTHER-001",
})


def name_rule_decision(engine: RuleEngine, record: dict[str, Any], evidence: str = "") -> dict | None:
    name = str(record.get("试剂名称") or "").strip()
    cas = str(record.get("CAS号") or "").strip()
    if not name or direct_unknown_name_reason(name):
        return None
    family = known_family_rule(name)
    if family and (record.get("desc") or record.get("_formulation_spec")):
        metadata = str(record.get("desc") or "") + str(record.get("_formulation_spec") or "")
        if re.search("疑似|可能|另含|添加|配方|成分|组分|衍生物|溶剂|混有|复配", metadata):
            return None
    # Enabled non-reagent container overrides (for example, empty bottles)
    # classify the vessel directly without verifying former contents.
    container = engine._explicit_non_reagent_container_rule({"reagent_name": name, "cas": cas})
    if container and container.get("final_category") == "普通类" and not container.get("need_manual_review", True):
        matched = sorted(set(container.get("matched_rule_ids") or []) & CONTAINER_RULE_IDS)
        if matched:
            return {**container, "name_rule_ids": matched}
    # A valid ERP CAS retains its independent source-verification path.
    if ReagentIdentityResolver.is_valid_cas(cas):
        return None
    info = {"reagent_name": name, "evidence": evidence, "ordinary_evidence_complete": True}
    hits = sorted({rule.rule_id for rule in engine.rules
                   if (rule.rule_id in NAME_RULE_IDS or rule.rule_id == family) and rule.category == "普通类"
                   and engine._structured_rule_hits(rule, {"reagent_name": name})})
    if not hits:
        return None
    decision = engine.classify(info)
    if decision.get("final_category") != "普通类" or decision.get("need_manual_review", True):
        return None  # All existing category priorities and hazard rules still run.
    if not set(hits).intersection(decision.get("matched_rule_ids", [])):
        return None
    return {**decision, "name_rule_ids": hits}


def name_rule_assessment(decision: dict) -> dict:
    return {"status": "input_only", "searched": False, "source_url": "",
            "source_ref": "local_name_rule", "verification_basis": "name_rule",
            "reason": "程序按ERP原名匹配本批启用的名称类别规则；无需网页身份核验，不代表唯一化学身份已确认。",
            "name_rule_ids": decision["name_rule_ids"], "rule_version": decision["rule_version"],
            "verified_name": "", "verified_cas": ""}


def name_rule_assessment_valid(engine: RuleEngine | None, record: dict, category: str, assessment: dict) -> bool:
    if engine is None or category != "普通类" or assessment.get("status") != "input_only":
        return False
    decision = name_rule_decision(engine, record)
    return bool(decision and assessment.get("source_ref") == "local_name_rule"
                and assessment.get("verification_basis") == "name_rule"
                and assessment.get("rule_version") == engine.rule_version
                and assessment.get("name_rule_ids") == decision["name_rule_ids"])
