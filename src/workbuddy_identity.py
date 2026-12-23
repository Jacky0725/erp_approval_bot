"""Identity evidence and result contract for WorkBuddy (not V1/V2/V3 rules)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml
from reagent_name_catalog import exact_identity, load_catalog, name_key


def identity_query_name(raw_name: str) -> dict[str, str]:
    """Strip only an explicit grade/purity suffix; never strip solution metadata."""
    import unicodedata
    original = str(raw_name or "")
    name = unicodedata.normalize("NFKC", original).strip()
    match = re.fullmatch(r"(.+?)[,，\s]*(ACS|AR|GR|CP|HPLC|LC-MS|GC|分析纯|优级纯|化学纯)"
                         r"(?:[,，\s]+([≥>]?\s*\d+(?:\.\d+)?\s*%))?", name, re.I)
    query, grade, purity = name, "", ""
    if match:
        query, grade, purity = match[1].strip(" ,，"), match[2], match[3] or ""
    return {"original_name":original,"query_name":query,"grade":grade,"purity":purity}


def valid_source_url(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value)
        return parsed.scheme in {"http", "https"} and bool(parsed.hostname) and not parsed.username and not parsed.password
    except ValueError:
        return False


IDENTITY_POLICY_VERSION = "identity-20261208-v9-source-bindings"
IDENTITY_INSTRUCTIONS = (
    "本地name_rule_plan.identity_check_exempt=true时，程序已按本批启用的药品/生物材料/非试剂容器名称类别规则核对原名；"
    "无有效ERP CAS（或命中空瓶覆盖规则）且无更高优先级危险依据时，允许按该规则输出普通类，无需仅为取得CAS追加网页核验。"
    "此路径用status=input_only、searched=false、verification_basis=erp_input，不宣称唯一分子身份或猜测CAS；程序独立复核规则。"
    "整单ERP匹配结果直接采用，仅对匹配后空白项判定。名称缺失、残缺、明显错误或身份/组成无法确认可归未知类；"
    "接口失败、模型超时、格式损坏或查询不可用不是未知类依据，保留人工复核；仅缺CAS且名称明确正常判定。"
    "未知类业务例外：模型已明确判未知类的记录无需身份核验、网页证据或补查；仍须合法回复结构及原记录精确对应。"
    "标签不清、标签模糊、标签腐烂、无法辨识、无标签等无法识别物质的名称直接未知类。"
    "本地确定性例外：已确认且有正式族规则的物质仅品种、浓度或规格未知时优先执行族规则（如未知氨基酸）。其余原始试剂名称明确包含‘未知’，或仅描述颜色、形态、物质大类且未指明具体物质时，直接输出未知类；"
    "例如某种粉末、绿色固体、无色液体、有机物、某种盐类。镍粉、氯化钠固体、乙醇液体等具体物质不适用。"
    "无需网页核验或补查；status填input_only、searched=false、verification_basis=erp_input，"
    "注明名称规则依据，不宣称身份已核验。"
    "ERP名称与CAS只是查询输入；CAS格式/校验位合法不等于身份已核验。"
    "每条须复用已核验本地资料或实际网页查询证据，没有本地依据时按有效CAS核验，无可用CAS按名称核验。"
    "已有真实搜索记录须复用，不重复查询；不得用模型知识编造链接或宣称已搜索。"
    "身份JSON注明verification_basis=verified_web/verified_local/verified_label/erp_input/model_knowledge/insufficient。"
    "只有ERP输入或模型知识时status填input_only，不能标verified；本地资料复用可用source_ref=local_identity。"
    "先核对本批已核验本地身份资料；不认识的名称须检索可信化学来源、供应商或药品名称词典，"
    "核对全名、别名、俗称及缩写，不得仅凭模型记忆宣告名称不存在或化学上不成立。"
    "缩写必须结合CAS、厂家、货号、标签或用途消歧；存在多个含义时不得按最常见含义绑定CAS。"
    "名称缺失、关键部分截断、仅为取代基或结构片段、命名错误或存在多个可能物质，"
    "且无可靠CAS、完整标签、产品型号或其他可信资料唯一确认身份时，按"
    "BUS-UNK-IDENTITY-COMPOSITION-001归未知类。仅凭溴、硝基、酸等片段不推断完整物质及危险类别。"
    "名称修正并可靠确认后重新执行正式规则。仅缺CAS或单项物化数据不是未知类依据。"
    "网络不可用与检索后确认无法消歧应区分；检索失败不能宣告名称错误，应填需人工复核并说明故障。"
    "判断依据第一行必须为 身份核验： 后接单行JSON，字段status（verified/ambiguous/unresolved/unavailable/category_consensus/input_only）、"
    "reason（具体理由）、source_url（核验URL，无则为空）、searched（是否完成可信资料核查的布尔值）。"
    "后续写适用规则及事实来源。verified须有可追溯来源；若依据输入desc中的完整标签或产品型号，"
    "可增加source_ref=input.desc并说明对应内容，source_url为空，不得把瓶装等包装文字当作完整标签。"
    "ambiguous/unresolved完成核查且无可靠身份时"
    "输出未知类；unavailable输出需人工复核。不得把通用知识伪装成已完成的网页查询。"
    "身份已确认但产品关键配方不明时，可增加composition_status=unknown，按组成未知规则判定。"
    "仅搜索候选不是已核验身份，不得把名称检索建议提升为确定身份或候选CAS。"
    "名称与有效ERP CAS不一致按CAS核实判定。无有效CAS的错字多解或多来源身份冲突，逐一核查合理候选，"
    "同类采用共同类别，不同类归未知类，不选定CAS。可用candidate_scope={basis:identity_alternatives,complete:true}并提供每项来源。"
    "其他category_consensus情况须有厂家完整产品目录、完整标签或经核验的物质族目录，"
    "明确限定全部候选，不得以只搜到几个结果为穷尽。身份JSON的status填category_consensus，"
    "searched=true，candidate_scope填{basis:manufacturer_catalog/full_label/verified_family_catalog,"
    "complete:true,source_url:来源URL,evidence_text:能包含原名及全部候选名的原文}；"
    "candidates逐项填{name,cas,category,rule_ids:[本批启用规则ID],source_url,all_rules_checked:true}，"
    "2至5个不同CAS的候选必须全表检查、类别映射一致且与最终类别相同。任何候选缺证据、类别不同、"
    "查询失败或范围未证实均不使用该例外。保留歧义且不选定CAS；若范围不明按未知类处理。"
)


def batch_identity_lookup(root: Path, settings: dict[str, Any], catalog=None):
    """Read each local source once per batch, without stale process-wide identity data."""
    from functools import partial
    path = root / (settings.get("paths") or {}).get("name_aliases_yaml", "config/name_aliases.yaml")
    data = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
    return partial(_match_identity, data, catalog if catalog is not None else load_catalog(root, settings))


def verified_local_identity(root: Path, settings: dict[str, Any], record: dict[str, Any]) -> dict[str, Any] | None:
    return batch_identity_lookup(root, settings)(record)


def _match_identity(data: dict, catalog: dict, record: dict) -> dict[str, Any] | None:
    def normalize(value: Any) -> str:
        return re.sub(r"\s+", "", str(value or "")).casefold()
    normalized = identity_query_name(record.get("试剂名称", ""))
    name = normalize(normalized["query_name"])
    cas = str(record.get("CAS号") or "").strip()
    for key, entry in (data.get("aliases") or {}).items():
        if not isinstance(entry, dict) or entry.get("identity_verified") is not True:
            continue
        if not name or name not in {normalize(key), normalize(entry.get("standard_name")),
                                    normalize(entry.get("english_name"))}:
            continue
        if cas and cas != entry.get("cas"):
            continue  # A name alias must not replace an ERP CAS identity.
        if not valid_source_url(entry.get("source_url")):
            continue
        return {**{key: entry.get(key) for key in ("standard_name", "english_name", "cas", "source_url", "drug_dictionary_match")},
                "name_normalization": normalized}
    group = exact_identity(catalog, normalized["query_name"])
    if group and (not cas or cas == group["cas"]):
        return {**{key: group[key] for key in ("standard_name", "english_name", "cas", "source_url")},
                "catalog_version": catalog.get("version", ""), "name_normalization":normalized}
    return None


def valid_mixture_components(components: Any) -> bool:
    from reagent_identity import ReagentIdentityResolver

    if not isinstance(components, list) or not (2 <= len(components) <= 6):
        return False
    seen = set()
    for comp in components:
        if not isinstance(comp, dict):
            return False
        cas = str(comp.get("verified_cas") or "").strip()
        source_id = str(comp.get("source_id") or "").strip()
        if (not ReagentIdentityResolver.is_valid_cas(cas) or cas in seen
                or not source_id.startswith("src_") or not valid_source_url(comp.get("source_url"))):
            return False
        seen.add(cas)
    return True


def split_identity_assessment(basis: str) -> tuple[dict[str, Any], str] | None:
    """Read the leading identity object and leave the explanation below it."""
    prefix = "身份核验："
    content = basis.lstrip()
    if not content.startswith(prefix):
        return None
    content = content[len(prefix):].lstrip()
    try:
        result, end = json.JSONDecoder().raw_decode(content)
    except ValueError:
        return None
    tail = content[end:]
    if not isinstance(result, dict) or (tail and not tail[0].isspace()):
        return None
    return result, tail.lstrip()


def parse_identity_assessment(basis: str, *, require_source: bool = True) -> dict[str, Any] | None:
    if not basis.lstrip().startswith("身份核验："):
        return None
    parsed = split_identity_assessment(basis)
    if parsed is None:
        return {"status": "invalid"}
    result, _ = parsed
    if (result.get("status") not in {"verified", "ambiguous", "unresolved", "unavailable", "category_consensus", "input_only"}
            or not isinstance(result.get("searched"), bool) or not isinstance(result.get("reason"), str)
            or not result["reason"].strip() or not isinstance(result.get("source_url"), str)
            or require_source and result["status"] == "verified" and not (valid_source_url(result["source_url"])
                or result["source_url"] == "" and (result.get("source_ref") in {"input.desc", "local_identity"}
                    or result.get("source_ref") == "mixture_components" and valid_mixture_components(result.get("components"))))):
        return {"status": "invalid"}
    return result


def explicit_unknown_name_rule(record: dict[str, Any]) -> str:
    """Explicit unknown input is a classification rule, not a failed lookup."""
    from reagent_name_rules import direct_unknown_name_reason

    from reagent_identity import ReagentIdentityResolver
    if ReagentIdentityResolver.is_valid_cas(str(record.get("CAS号") or "").strip()):
        return ""
    return direct_unknown_name_reason(record.get("试剂名称", ""))


def identity_result_issue(record: dict[str, Any], category: str, basis: str,
                          local: dict[str, Any] | None = None, *,
                          settings: dict[str, Any] | None = None, rule_ids: set[str] | dict[str, str] | None = None,
                          name_rule_engine=None, require_query_verification: bool = True,
                          aqueous_plan: dict | None = None, named_pure_plan: dict | None = None) -> str:
    from reagent_name_rules import name_identity_hold_reason, unknown_reagent_name_reason

    assessment = parse_identity_assessment(basis, require_source=category != "未知类")
    from reagent_identity import ReagentIdentityResolver
    erp_cas = str(record.get("CAS号") or "").strip()
    if assessment and ReagentIdentityResolver.is_valid_cas(erp_cas):
        if assessment.get("status") == "category_consensus":
            return "有效ERP CAS优先，不能改用候选共同类别。"
        if assessment.get("verified_cas") and assessment["verified_cas"] != erp_cas:
            return "核验CAS与有效ERP CAS不一致，须按ERP CAS重新核实。"
    if assessment and assessment.get("source_ref") == "local_named_pure_rule":
        from workbuddy_aqueous import named_pure_assessment, plan_named_pure
        profile = (named_pure_plan or {}).get("pure")
        plan = plan_named_pure(name_rule_engine, record, [profile]) if name_rule_engine and profile else None
        decision = (plan or {}).get("decision") or {}
        return "" if (plan and decision.get("final_category") == category and not decision.get("need_manual_review", True)
                      and assessment == named_pure_assessment(plan, name_rule_engine)) else "纯品规则依据未通过核对。"
    if assessment and assessment.get("source_ref") == "local_aqueous_rule":
        from workbuddy_aqueous import valid_aqueous_assessment
        return "" if valid_aqueous_assessment(aqueous_plan, assessment, category, name_rule_engine) else "本批水溶液分类依据或结果未通过核对。"
    if assessment and assessment.get("source_ref") == "local_name_rule":
        from workbuddy_name_policy import name_rule_assessment_valid
        return "" if name_rule_assessment_valid(name_rule_engine, record, category, assessment) else "名称类别规则依据未通过本批规则及原名核对。"
    if assessment and assessment.get("status") == "unavailable":
        return f"可信资料查询未完成：{assessment['reason']}"
    if category == "未知类" and (assessment is None or assessment.get("status") != "invalid"):
        if (not explicit_unknown_name_rule(record)
                and re.search(r"试剂盒|试剂[-－]|裂解液|配方|混合液|复配|组分", str(record.get("试剂名称") or ""))):
            reason = str((assessment or {}).get("reason") or "")
            if (not assessment or re.search(r"超时|断网|无法联网|网络失败|查询失败|服务不可用", reason)
                    or not (assessment.get("composition_status") == "unknown"
                            or re.search(r"(?:成分|配方|组成|组分|身份).{0,15}(?:不明|不详|未知|不确定|缺失|无法确认)"
                                         r"|(?:无法|不能|未能|缺少|缺乏).{0,20}(?:成分|配方|组成|组分|身份)", reason))):
                return "配方试剂归未知类须明确说明身份或组成无法确认，不能仅因缺少数据或查询失败。"
        return ""  # Business classification, never a claim of verified chemical identity.
    if explicit_unknown_name_rule(record) and (assessment is None or assessment.get("status") != "invalid"):
        return "" if category == "未知类" else "名称命中明确未知名称规则，须输出未知类。"
    if assessment is not None:
        status = assessment["status"]
        if status in {"invalid", "unavailable"}:
            return ("身份核验结构无效；缺少来源或字段不符合协议。" if status == "invalid"
                    else f"可信资料查询未完成：{assessment['reason']}")
        # A combined label still carries no independent identity evidence.
        input_basis = assessment.get("verification_basis") in (
            "erp_input", "model_knowledge", "erp_input+model_knowledge", "model_knowledge+erp_input")
        if status == "input_only" or status == "verified" and (input_basis or assessment.get("verification_basis") == "insufficient"):
            if (not require_query_verification and status == "input_only"
                    and input_basis
                    and not assessment.get("source_url")
                    and not assessment.get("source_ref") and not assessment.get("verified_cas")
                    and not assessment.get("verified_name")):
                # A search attempt can end without a usable source. Keep the
                # reported attempt and accept the category without verifying identity.
                return ""
            return "仅ERP输入或模型知识，尚无独立核验依据。"
        if status == "category_consensus":
            if local:
                return "已有唯一核验身份，不能改用候选类别一致路径。"
            return consensus_result_issue(record, category, assessment, settings, rule_ids,
                                          priority=getattr(name_rule_engine, "priority", ()),
                                          require_query_verification=require_query_verification)
        if status == "verified" and assessment.get("source_ref") == "local_identity":
            if not local:
                return "未提供被引用的已核验本地身份资料。"
        elif status == "verified" and assessment.get("source_ref") == "mixture_components":
            from reagent_identity import ReagentIdentityResolver
            if ReagentIdentityResolver.is_valid_cas(str(record.get("CAS号") or "")):
                return "ERP已提供有效CAS，应按单一物质核验，不能使用多组分混合路径。"
            if local:
                return "已有唯一核验本地身份，不能改用多组分混合路径。"
            if not assessment.get("searched") or not valid_mixture_components(assessment.get("components")):
                return "多组分混合物缺少完整的逐组分独立来源回执。"
        elif (status == "verified" and not assessment["source_url"]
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


def consensus_result_issue(record: dict[str, Any], category: str, assessment: dict[str, Any],
                           settings: dict[str, Any] | None, rule_ids: set[str] | dict[str, str] | None, *,
                           require_query_verification: bool = True, priority=()) -> str:
    from category_mapper import to_erp_property

    scope = assessment.get("candidate_scope")
    candidates = assessment.get("candidates")
    target = to_erp_property(category, settings)
    alternatives = isinstance(scope, dict) and scope.get("basis") == "identity_alternatives"
    from reagent_identity import ReagentIdentityResolver
    erp_cas = str(record.get("CAS号") or "").strip()
    category_only = alternatives and not require_query_verification and not ReagentIdentityResolver.is_valid_cas(erp_cas)
    if (not category_only and not assessment.get("searched")) or not target:
        return "共同类别判定未完成可信资料核查或类别无效。"
    if (not isinstance(scope, dict) or scope.get("complete") is not True
            or not isinstance(candidates, list) or not 2 <= len(candidates) <= 5):
        return "缺少能够限定全部候选的来源、原文或完整候选集合。"
    if not alternatives and (scope.get("basis") not in {"manufacturer_catalog", "full_label", "verified_family_catalog"}
            or not isinstance(scope.get("evidence_text"), str) or not isinstance(scope.get("source_url"), str)):
        return "缺少候选范围证据。"
    if not alternatives and not valid_source_url(scope["source_url"]):
        label = name_key(record.get("desc", ""))
        if (scope.get("basis") != "full_label" or scope.get("source_ref") != "input.desc"
                or not label or name_key(scope["evidence_text"]) not in label):
            return "候选范围缺少来源URL或与输入完整标签对应的原文。"
    quote = name_key(scope.get("evidence_text", ""))
    original = name_key(record.get("试剂名称", ""))
    if not original or (not alternatives and original not in quote):
        return "范围证据未包含ERP原名，不能证明错别字或原名称属于该候选范围。"
    seen = set()
    categories = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            return "候选结构无效。"
        if not category_only:
            cas = candidate.get("cas")
            if not isinstance(cas, str) or not re.fullmatch(r"\d{2,7}-\d{2}-\d", cas):
                return "候选CAS格式无效。"
            digits = cas.replace("-", "")
            if cas in seen or sum(int(d) * i for i, d in enumerate(reversed(digits[:-1]), 1)) % 10 != int(digits[-1]):
                return "候选CAS重复或校验位无效。"
            seen.add(cas)
            name = candidate.get("name")
            if (not isinstance(name, str) or not name_key(name) or (not alternatives and name_key(name) not in quote)
                    or not valid_source_url(candidate.get("source_url"))):
                return "候选身份来源或范围对应关系不完整。"
        ids = candidate.get("rule_ids")
        if (candidate.get("all_rules_checked") is not True
                or not isinstance(ids, list) or not ids or not rule_ids
                or any(not isinstance(rule, str) or rule not in rule_ids for rule in ids)):
            return "候选身份来源、范围对应关系或启用规则审计不完整。"
        mapped = to_erp_property(candidate["category"], settings) if isinstance(candidate.get("category"), str) else ""
        if not mapped or mapped == "未知类":
            return "候选类别无效。"
        categories.add(mapped)
        if isinstance(rule_ids, dict):
            hits = {to_erp_property(rule_ids[rule], settings) for rule in ids}
            if hits != {mapped}:
                ordered = [to_erp_property(c, settings) for c in priority]
                if (not category_only or not all(hits) or not hits.issubset(ordered)
                        or min(hits, key=ordered.index) != mapped):
                    return "候选引用的规则类别与共同类别不一致。"
    if target != (next(iter(categories)) if len(categories) == 1 else "未知类"):
        return "候选类别不一致或与正式类别不一致。"
    if erp_cas in seen:
        return "ERP CAS已对应已核验候选，应优先按该CAS确认身份，而非采用身份歧义例外。"
    return ""
