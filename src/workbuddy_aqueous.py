"""Program-owned proof for the confirmed aqueous-solute rule."""
from __future__ import annotations

import re

from aqueous_solution import concentration_acid_identity
from reagent_identity import ReagentIdentityResolver
from reagent_name_catalog import name_key
from reagent_name_rules import direct_unknown_name_reason
from workbuddy_identity import valid_source_url

RULE_ID = "BUS-AQUEOUS-PURE-001"
NUMBER = r"\d+(?:\.\d+)?"
PERCENT = rf"{NUMBER}%(?:\(?(?:w/w|v/v|w/v|m/m|m/v)\)?)?"
STRENGTH = rf"(?:{PERCENT}|{NUMBER}(?:mmol/l|mol/l|mg/ml|mg/l|g/l|ppm|ppb|m(?![a-z/])|n(?![a-z/])|mol·?l-1))"
CONCENTRATION_NAME = re.compile(rf"(?:{STRENGTH})(?P<prefix_solute>.+)|(?P<suffix_solute>.+?)(?:\({STRENGTH}\)|{STRENGTH})")
EXPLICIT_FORM = re.compile(r"溶液|水溶|溶于|溶剂|稳定|另含|添加|纯度|含量|试剂级|分析纯|优级纯|化学纯|(?:ar|gr|cp|acs)$")
SOLUTION = r"(?:标准)?(?:水)?溶液"
PARENTHESIZED_SOLUTION = re.compile(rf"\(((?:{STRENGTH})?{SOLUTION})\)$")
TRAILING_STRENGTH = re.compile(rf"(?P<form>{SOLUTION})[(:,，、]?(?P<strength>{STRENGTH})\)?$")
PACKAGING = re.compile(rf"(?:[（(,，;；/])?(?:每瓶)?{NUMBER}(?:ml|l|kg|g)(?:/(?:瓶|袋|盒)|装|/支)?[）)]?$")
LOCANTS = re.compile(r"\d+(?:,\d+)+(?=-)")
EXTRA_COMPONENT = re.compile(r"[+/、,，;；]|与|混合|复合|配方|稳定剂|添加剂|另含|缓冲|溶于|溶剂")
ADJACENT_SOLVENT = re.compile(r".+(?:乙醇|甲醇|丙酮|乙腈|四氢呋喃|二甲基亚砜|甲苯|氯仿)$")
SOLVENT_NAMES = (r"正己烷|己烷|庚烷|戊烷|环己烷|石油醚|乙醇|甲醇|异丙醇|丙酮|乙腈|"
                 r"四氢呋喃|二甲基亚砜|二甲基甲酰胺|甲苯|氯仿|二氯甲烷|乙醚|乙酸乙酯|"
                 r"n-hexane|hexane|heptane|pentane|cyclohexane|ethanol|methanol|"
                 r"isopropanol|acetone|acetonitrile|thf|dmso|dmf|toluene|chloroform")
NONWATER_SUFFIX = re.compile(rf"(?<!^)(?P<solvent>{SOLVENT_NAMES})(?:标准)?溶液")
NAMED_SOLVENT = re.compile(r"(?:溶于|溶剂[:：]|以)(?P<solvent>[^()，,；;:：]+?)(?:为溶剂|(?=[()，,；;]|$))")
ENGLISH_SOLVENT = re.compile(rf"(?:\(|[,，])in(?P<solvent>{SOLVENT_NAMES})(?=[),，]|$)")
WATER_NAMES = {"水", "纯水", "去离子水", "蒸馏水", "water", "h2o"}
PURITY_SUFFIX = re.compile(r"(?<![\d.])(?:\(|,)?(?:(?:ar|gr|cp|acs|hplc|试剂级),)?"
                           r"(?:>=|≥|>|~|约)?(?P<pct>\d+(?:\.\d+)?)%(?P<plus>\+)?\)?$")
MODEL_FORM = re.compile(r"水溶|溶液|水剂|水基|水中|(?:^|[(:,，])aq(?:$|[),，])")
MODEL_RESIDUE = re.compile(rf"(?:{STRENGTH}|(?:标准)?(?:水溶液|溶液)|水中|水基|水剂|溶于水|aqu(?:eous)?|aq|[()=:,，-])+")
FORMULATION_CONTEXT = re.compile(r"水溶|溶液|溶于|溶剂|水中|水基|混合|组分|成分|配方|缓冲|稳定剂|含有|含量|另含|添加|"
                                 r"乙醇|甲醇|丙酮|乙腈|四氢呋喃|甲苯|氯仿|cas|ld50|lc50|闪点|沸点|腐蚀|毒性|易燃|\bh\s*\d{3}\b", re.I)
CONCENTRATION_LABEL = re.compile(rf"(?:(?:浓度|分析纯|优级纯|化学纯|ar|gr|cp|acs)[:：]?)?{STRENGTH}")
TRAILING_PACKAGING = re.compile(rf"[,，]?\s*(?:包装\s*[:：]?\s*)?{NUMBER}\s*(?:mL|L|kg|g)"
                                r"\s*(?:/\s*(?:瓶|袋|盒|支)|装)\s*$", re.I)


def decision_metadata(value: object) -> str:
    parts = [TRAILING_PACKAGING.sub("", part).strip() for part in re.split(r"[;；\r\n]+", str(value or ""))]
    return "；".join(part for part in parts
                    if FORMULATION_CONTEXT.search(part) or re.search(STRENGTH, name_key(part)))


def formulation_spec(record: dict) -> str:
    saved = record.get("_formulation_spec")
    if saved:
        return str(saved)
    spec = record.get("spec") or record.get("规格") or record.get("规格单位") or ""
    unit = record.get("spec_unit_id") or record.get("规格单位") or ""
    if isinstance(unit, (tuple, list)) and len(unit) > 1:
        unit = unit[1]
    value = f"{spec} {unit}" if spec and unit and spec != unit else str(spec)
    return decision_metadata(value)


def _concentration_details(value: str) -> set[str]:
    return set(re.findall(STRENGTH, name_key(value)))


def _formulation_label(value: object) -> str:
    parts = re.split(r"[;；\r\n]+", str(value or ""))
    labels = [_solution_name(re.sub(r"^(?:包装(?:规格)?|净含量)[:：]", "", name_key(part))) for part in parts]
    return ";".join(label for label in labels if label and label not in {"瓶装", "袋装", "盒装"})


def _solution_name(name: str) -> str:
    name = PACKAGING.sub("", name).rstrip("，,；; ")
    normalized = PARENTHESIZED_SOLUTION.sub(r"\1", name)
    normalized = TRAILING_STRENGTH.sub(r"\g<strength>\g<form>", normalized)
    return re.sub(r"标准(?=(?:水)?溶液$)", "", normalized)


def explicit_nonwater_solvent(record: dict) -> str:
    """Return a solvent only where the label explicitly assigns its role."""
    for raw in (record.get("试剂名称"), record.get("desc"), formulation_spec(record)):
        value = name_key(raw or "")
        for match in NAMED_SOLVENT.finditer(value):
            solvent = match["solvent"]
            if solvent not in WATER_NAMES and (
                    match.group().startswith(("溶于", "溶剂")) or match.group().endswith("为溶剂")):
                return solvent
        english = ENGLISH_SOLVENT.search(value)
        if english:
            return english["solvent"]
        for match in NONWATER_SUFFIX.finditer(value):
            prefix = value[:match.start()]
            solute = re.sub(STRENGTH, "", prefix).strip("(,，:：")
            # Avoid treating the end of a solute name as a solvent, e.g. 苯甲醇.
            if len(solute) >= 2 and not solute.endswith(("苯", "二", "三")):
                return match["solvent"]
    return ""


def purity_only_label(record: dict) -> bool:
    values = [name_key(record.get(key) or "") for key in ("试剂名称", "desc")]
    values.append(name_key(formulation_spec(record)))
    if any(re.search(r"溶液|水溶|溶于|水基|浓度", value) for value in values):
        return False
    name = PACKAGING.sub("", values[0])
    if any(re.search(r"纯度|分析纯|优级纯|化学纯", value) for value in values):
        return True
    match = PURITY_SUFFIX.search(name)
    if not match or concentration_acid_identity(name[:match.start()]):
        return False
    percentage = float(match["pct"])
    return 0 < percentage <= 100 and bool(match["plus"] or percentage >= 95)


def _solute(name: str) -> str:
    short_name = re.sub(r"(?:水)?溶液$", "", name)
    concentration = CONCENTRATION_NAME.fullmatch(short_name)
    if concentration:
        short_name = concentration["prefix_solute"] or concentration["suffix_solute"]
    short_name = re.sub(r"\(?(?:ar|gr|cp|acs|分析纯|优级纯|化学纯)\)?$", "", short_name)
    if (len(short_name) < 2 or EXPLICIT_FORM.search(short_name) or re.search(STRENGTH, short_name)
            or EXTRA_COMPONENT.search(LOCANTS.sub("", short_name))
            or ADJACENT_SOLVENT.fullmatch(short_name) and short_name not in {"苯甲醇", "苄醇"}):
        return ""
    return short_name


def needs_aqueous_candidate(record: dict, plan: dict | None) -> bool:
    name = name_key(record.get("试剂名称", ""))
    return (not (plan or {}).get("solute") and not direct_unknown_name_reason(name)
            and not explicit_nonwater_solvent(record)
            and bool(MODEL_FORM.search(name)))


def plan_model_aqueous(engine, record: dict, candidate: dict, profiles: list[dict], lookup) -> dict | None:
    """Use the model only to locate an original fragment; the resolver supplies evidence."""
    fragment = candidate.get("name_fragment")
    if (not isinstance(fragment, str) or len(fragment) > 150
            or candidate.get("other_components") != [] or candidate.get("solvent") not in ("水", "water", "")):
        return None
    if explicit_nonwater_solvent(record):
        return None
    original = _solution_name(name_key(record.get("试剂名称", "")))
    solute = name_key(fragment)
    if not solute or _solute(solute) != solute or original.count(solute) != 1:
        return None
    remaining = original.replace(solute, "", 1)
    if not MODEL_RESIDUE.fullmatch(remaining) or not MODEL_FORM.search(original):
        return None
    strengths = re.findall(STRENGTH, remaining)
    if len(strengths) > 1:
        return None
    derived = {**record, "试剂名称": f"{''.join(strengths)}{solute}水溶液"}
    plan = plan_aqueous(engine, derived, profiles, lookup)
    if plan and plan.get("decision") and not plan["decision"].get("need_manual_review", True):
        return {**plan, "formulation_basis": "erp_model_located_solute"}
    return None


def plan_aqueous(engine, record: dict, profiles: list[dict], lookup=None) -> dict | None:
    if not any(rule.rule_id == RULE_ID for rule in engine.rules):
        return None
    if explicit_nonwater_solvent(record) or purity_only_label(record):
        return None
    name = name_key(record.get("试剂名称", ""))
    if direct_unknown_name_reason(name):
        return None
    name = re.sub(r"(?<=\d)wt%", "%", name)
    name = re.sub(r"[,，]第[一二三四五六七八九十\d]+瓶(?=\)$)", "", name)
    label = _formulation_label(record.get("desc"))
    spec = formulation_spec(record)
    for profile in profiles:
        for alias in profile.get("aqueous_label_aliases", []):
            alias = name_key(alias)
            if not alias:
                continue
            if alias == "tmah" and re.fullmatch(rf"(?:{STRENGTH})?tmah水溶液", name):
                name = name.replace(alias, name_key(profile["name"]))
            for primary in profile.get("aliases", []):
                primary = name_key(primary)
                pattern = rf"^{re.escape(primary)}(?P<form>溶液|水溶液)?\({re.escape(alias)}(?:[,，:：](?P<marker>(?:{STRENGTH})?(?:水溶液|溶液)?))?\)$"
                match = re.fullmatch(pattern, name)
                if match and (match["form"] or (match["marker"] or "").endswith("溶液")):
                    name = primary + (match["marker"] or "")
                    if not name.endswith("溶液"):
                        name += match["form"]
                    break
    name = _solution_name(name)
    label_solute = _solute(label) if label else ""
    spec_strengths = _concentration_details(spec)
    has_solution = name.endswith("溶液") or bool(CONCENTRATION_NAME.fullmatch(name)) or bool(spec_strengths)
    solute = _solute(name) if has_solution else ""
    explicit_water = name.endswith("水溶液") or label_solute == solute and label.endswith("水溶液")
    if not solute and not ("水溶" in name or "水溶" in label):
        return None
    strengths = set(re.findall(STRENGTH, name))
    label_strengths = _concentration_details(label)
    concentration_sources = {frozenset(values) for values in (strengths, label_strengths, spec_strengths) if values}
    concentration_only_label = bool(CONCENTRATION_LABEL.fullmatch(label))
    spec_solute = _solute(_solution_name(name_key(spec))) if spec else ""
    concentration_only_spec = bool(CONCENTRATION_LABEL.fullmatch(name_key(spec)))
    spec_describes_formulation = spec_strengths or re.search(r"溶液|溶剂|溶于|组分|成分|配方|稳定剂|含有|另含|添加", spec)
    if (not solute or len(concentration_sources) > 1
            or label and label != name and not concentration_only_label and label_solute != solute
            or spec_describes_formulation and not concentration_only_spec and spec_solute != solute):
        return {"solute": solute, "mode": "review", "reason": "ERP 名称和标签不足以确认单一溶质的水溶液配方。"}
    formulation_basis = "erp_explicit_aqueous" if explicit_water else "erp_single_solute_default"
    formulation = {"formulation_basis": formulation_basis, "concentrations": sorted(strengths or label_strengths or spec_strengths)}
    cas = str(record.get("CAS号") or "").strip()
    acid = concentration_acid_identity(solute)
    if acid:
        acid_cas = {"硫酸": "7664-93-9", "硝酸": "7697-37-2", "高氯酸": "7601-90-3"}[acid]
        if ReagentIdentityResolver.is_valid_cas(cas) and cas != acid_cas:
            return {"solute": solute, "mode": "review", "blocking_conflict": True, "reason": "ERP CAS 与浓度专项酸类名称不一致。"}
        acid_strengths = formulation["concentrations"]
        if acid_strengths and (len(acid_strengths) != 1 or not re.fullmatch(rf"{NUMBER}%(?:\(?(?:w/w|m/m)\)?)?", acid_strengths[0])):
            return {"solute": solute, "mode": "review", **formulation, "blocking_conflict": True, "reason": "浓度专项酸缺少可直接比较的质量百分浓度。"}
        rule_name = name
        if acid_strengths:
            rule_name = f"{acid_strengths[0].split('%')[0]}%{solute}水溶液"
        return {"solute": solute, "mode": "concentration", **formulation,
                "decision": engine.classify({"reagent_name": rule_name})}
    matches = [p for p in profiles if name_key(solute) in {name_key(a) for a in p.get("aliases", [])}]
    if not matches and lookup:
        profile = lookup(solute, cas)
        if profile:
            matches = [profile]
    if len(matches) != 1:
        return {"solute": solute, "mode": "review", "lookup_pending": True, **formulation,
                "reason": "缺少可复用的纯品分类依据，须针对该溶质补证。"}
    pure = matches[0]
    pure_cas = str(pure.get("cas") or "")
    if (not (ReagentIdentityResolver.is_valid_cas(pure_cas) or not pure_cas and pure.get("lookup_basis") == "name")
            or ReagentIdentityResolver.is_valid_cas(cas) and cas != pure_cas
            or not valid_source_url(pure.get("source_url")) or not pure.get("evidence")):
        return {"solute": solute, "mode": "review", "blocking_conflict": True, "reason": "纯品来源缺失，或 ERP CAS 与纯品记录不一致。"}
    decision = engine.classify({"reagent_name": pure["name"], "standard_name": solute, "cas": pure_cas, "evidence": pure["evidence"],
                                "ordinary_evidence_complete": pure.get("classification_evidence_complete") is True})
    reviewed_nonhazardous = (pure.get("reviewed_nonhazardous") is True
            and "not a hazardous substance or mixture" in pure["evidence"].casefold()
            and not re.search(r"\b(?:EUH|H|R)\s*\d+\b", pure["evidence"], re.I))
    ordinary_rule = "BUS-NOR-KNOWN-NOMATCH-001"
    reviewed_project_ordinary = (pure.get("classification_evidence_complete") is True and
                                 any(rule.rule_id == ordinary_rule for rule in engine.rules))
    if not decision.get("final_category") and (reviewed_nonhazardous or reviewed_project_ordinary):
        decision = {"final_category": "普通类", "matched_categories": ["普通类"],
                    "matched_rule_ids": [RULE_ID if reviewed_nonhazardous else ordinary_rule],
                    "rule_version": engine.rule_version, "need_manual_review": False,
                    "reason": ("已核验的纯品 SDS 明确无 GHS 危险分类，且项目危险类别均未命中。"
                               if reviewed_nonhazardous else "已核对明确纯品的来源分类资料，未命中项目的其他类别。")}
    return {"solute": solute, "mode": "pure", **formulation, "pure": pure, "decision": decision}


def plan_named_pure(engine, record: dict, profiles: list[dict]) -> dict | None:
    name = name_key(record.get("试剂名称", ""))
    cas = str(record.get("CAS号") or "").strip()
    def exact_name(p):
        aliases = {name_key(a) for a in p.get("aliases", [])}
        pair = re.fullmatch(r"([^()]+)\(([^()]+)\)", name)
        return name in aliases or bool(pair and set(pair.groups()) <= aliases)
    candidates = [p for p in profiles if exact_name(p) or
                  (purity_only_label(record) and name in {name_key(a) for a in p.get("named_grade_aliases", [])})]
    if len(candidates) != 1:
        return None
    p = candidates[0]
    if (not ReagentIdentityResolver.is_valid_cas(p.get("cas", "")) or (cas and cas not in {"-", "—", p["cas"]})
            or not valid_source_url(p.get("source_url")) or not p.get("evidence")
            or explicit_nonwater_solvent(record) or formulation_spec(record) or _formulation_label(record.get("desc"))):
        return None
    complete = p.get("classification_evidence_complete") is True and any(
        rule.rule_id == "BUS-NOR-KNOWN-NOMATCH-001" for rule in engine.rules)
    decision = engine.classify({"reagent_name": record["试剂名称"], "standard_name": p["name"],
                                "cas": p["cas"], "evidence": p["evidence"],
                                "ordinary_evidence_complete": complete, "allow_default_normal": complete})
    return {"pure": p, "decision": decision}


def named_pure_assessment(plan: dict, engine) -> dict:
    return {"status": "input_only", "searched": False, "source_url": "", "source_ref": "local_named_pure_rule",
            "verification_basis": "reviewed_named_pure", "rule_version": engine.rule_version,
            "reason": "ERP 原名精确匹配已审阅的物质名称和等级，用来源证据执行本批规则。"}


def aqueous_assessment(plan: dict, engine) -> dict:
    basis = plan.get("formulation_basis")
    reason = "按 ERP 标注的配方及本批规则判定水溶液类别。"
    if basis == "erp_single_solute_default":
        reason = "ERP 名称只列一个溶质，按业务规则默认为水溶液。"
    elif basis == "erp_model_located_solute":
        reason = "模型定位了 ERP 原名中的溶质片段，程序核对其余文字并依据可追溯资料重新判定。"
    return {"status": "input_only", "searched": False, "source_url": "", "source_ref": "local_aqueous_rule",
            "verification_basis": "aqueous_policy", "reason": reason, **({"formulation_basis": basis} if basis else {}),
            "solute": plan["solute"], "rule_version": engine.rule_version, "aqueous_mode": plan["mode"]}


def valid_aqueous_assessment(plan: dict | None, assessment: dict, category: str, engine) -> bool:
    decision = (plan or {}).get("decision") or {}
    return bool(engine and category and decision.get("final_category") == category and not decision.get("need_manual_review", True)
                and assessment == aqueous_assessment(plan, engine))
