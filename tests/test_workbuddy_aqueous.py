import json
import shutil
from pathlib import Path

import pytest

from reagent_name_catalog import load_catalog
from rule_engine import RuleEngine
from workbuddy_aqueous import plan_aqueous
from workbuddy_decision import classify
from workbuddy_identity import identity_result_issue


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def rules_and_profiles():
    return (RuleEngine.from_structured_excel(ROOT / "config/rules_structured.xlsx"),
            load_catalog(ROOT)["workbuddy_pure_evidence"])


@pytest.mark.parametrize("name,desc,cas,expected", [
    ("戊二醛(50%水溶液)", "", "", "高毒类"),
    ("羟胺50%水溶液", "", "", "易爆类"),
    ("四氧化锇水溶液", "", "", "不建议接收类"),
    ("4%甲醛水溶液", "", "", "高毒类"),
    ("4%甲醛", "4%甲醛水溶液", "", "高毒类"),
    ("4%甲醛", "", "", "高毒类"),
    ("甲醛（4%）", "", "", "高毒类"),
    ("甲醛溶液", "", "", "高毒类"),
    ("85%甘油", "", "", "普通类"),
    ("邻苯二甲酸氢钾溶液", "", "", "普通类"),
    ("四氟硼酸(45%水溶液)", "", "", "刺激性"),
    ("四氟硼酸（45％水溶液）", "四氟硼酸45%水溶液", "", "刺激性"),
    ("四氟硼酸（45%水溶液）", "四氟硼酸（48%水溶液）", "", "需人工复核"),
    ("四氟硼酸（45%水溶液，另含甲醇）", "", "", "需人工复核"),
    ("磷酸(50%)", "", "", "常规酸"),
    ("4%甲醛", "另含甲醇作为稳定剂", "", "需人工复核"),
    ("4%甲醛", "8%甲醛水溶液", "", "需人工复核"),
    ("4%甲醛水溶液", "8%甲醛水溶液", "", "需人工复核"),
    ("4%甲醛水溶液", "另含甲醇作为稳定剂", "", "需人工复核"),
    ("4%甲醛水溶液", "", "64-17-5", "需人工复核"),
    ("20%乙醇水溶液", "", "", "易燃液体"),
    ("20%乙醇", "", "", "易燃液体"),
    ("10%硫酸水溶液", "", "", "常规酸"),
    ("10%硫酸水溶液", "", "64-17-5", "需人工复核"),
    ("氯化钾水溶液", "", "", "需人工复核"),
    ("乙二醛溶液", "", "", "需人工复核"),
    ("蔗糖", "", "", "普通类"),
])
def test_aqueous_model_fallback_and_verified_pure_evidence(rules_and_profiles, name, desc, cas, expected):
    engine, profiles = rules_and_profiles
    record = {"试剂名称": name, "CAS号": cas, "desc": desc}
    plan = plan_aqueous(engine, record, profiles)
    row = {"物化特性类别": "普通类", "判断依据": "身份核验：" + json.dumps({
        "status": "input_only", "searched": False, "source_url": "", "reason": "模型知识", "verification_basis": "model_knowledge"})}
    if name == "乙二醛溶液":
        row["判断依据"] += "\n按 BUS-AQUEOUS-PURE-001 判定为普通类。"
    result, audit = classify(engine, {"key": "row", "input": record, "aqueous_plan": plan}, row, [], {})
    assert result["物化特性类别"] == expected
    if name == "四氧化锇水溶液":
        assert {"不建议接收类", "氧化剂"} <= set(plan["decision"]["matched_categories"])
        assert "REG-CN-ACUTE-2015-2087" in plan["decision"]["matched_rule_ids"]
    if expected in {"不建议接收类", "高毒类", "易燃液体", "常规酸", "刺激性", "易爆类", "氧化剂"} or name in {"85%甘油", "邻苯二甲酸氢钾溶液"}:
        assert audit["source_binding"] == "local_aqueous_rule"
        assert not identity_result_issue(record, expected, result["判断依据"], name_rule_engine=engine, aqueous_plan=plan)
        assert identity_result_issue(record, expected, result["判断依据"], name_rule_engine=engine)


@pytest.mark.parametrize("name", ["70%硫酸", "71%硫酸", "20%硝酸", "70%硝酸", "10%高氯酸", "70%高氯酸"])
def test_default_water_preserves_concentration_acid_rules(rules_and_profiles, name):
    engine, profiles = rules_and_profiles
    plan = plan_aqueous(engine, {"试剂名称": name}, profiles, lambda *_: pytest.fail("酸类专项规则不需要纯品补查"))
    direct = engine.classify({"reagent_name": name})
    assert plan["mode"] == "concentration"
    assert plan["decision"]["final_category"] == direct["final_category"]
    assert plan["decision"]["matched_rule_ids"] == direct["matched_rule_ids"]


@pytest.mark.parametrize("concentration,category", [(70, "常规酸"), (71, "特殊酸")])
def test_parenthesized_sulfuric_acid_still_uses_concentration_policy(rules_and_profiles, concentration, category):
    engine, profiles = rules_and_profiles
    plan = plan_aqueous(engine, {"试剂名称": f"硫酸（{concentration}%水溶液）"}, profiles,
                        lambda *_: pytest.fail("浓度专项优先"))
    assert plan["mode"] == "concentration"
    assert plan["decision"]["final_category"] == category


@pytest.mark.parametrize("name", ["4%甲醛+甲醇", "甲醛乙醇溶液", "4%甲醛溶于甲醇", "甲醛纯度99%", "甲醛"])
def test_default_water_requires_one_solute_with_no_explicit_conflict(rules_and_profiles, name):
    engine, profiles = rules_and_profiles
    assert plan_aqueous(engine, {"试剂名称": name}, profiles) is None


@pytest.mark.parametrize("name,solvent", [
    ("柠檬酸(98%)", ""),
    ("柠檬酸98%", ""),
    ("2,2-双(羟甲基)丙酸(99%)", ""),
    ("4-二甲氨基吡啶(DMAP)(99%)", ""),
    ("硫氢化钠(70%+)", ""),
    ("八羰基二钴(1.5%正己烷溶液)", "正己烷"),
    ("某试剂溶于乙腈", "乙腈"),
    ("甲醛乙醇溶液", "乙醇"),
])
def test_purity_and_explicit_nonwater_bypass_aqueous_repair(rules_and_profiles, name, solvent):
    from workbuddy_aqueous import explicit_nonwater_solvent, needs_aqueous_candidate

    engine, profiles = rules_and_profiles
    record = {"试剂名称": name}
    assert explicit_nonwater_solvent(record) == solvent
    assert plan_aqueous(engine, record, profiles, lambda *_: pytest.fail("不查纯品水溶液证据")) is None
    assert not needs_aqueous_candidate(record, None)
    category = "易燃类" if solvent else "普通类"
    row = {"物化特性类别": category, "判断依据": "本批已考虑 BUS-AQUEOUS-PURE-001 的适用范围。"}
    result, audit = classify(engine, {"key": "r", "input": record}, row, [], {})
    assert result["物化特性类别"] == category
    assert "aqueous_plan" not in audit
    if solvent:
        assert audit["nonwater_solvent"] == solvent
        assert "BUS-MIXTURE-SOLVENT-001" in result["判断依据"]


def test_percentage_before_ethanol_and_explicit_water_are_not_solvent_markers(rules_and_profiles):
    from workbuddy_aqueous import explicit_nonwater_solvent

    engine, profiles = rules_and_profiles
    for name in ("4%乙醇溶液", "乙醇(99%水溶液)", "硫酸(98%)"):
        record = {"试剂名称": name}
        assert not explicit_nonwater_solvent(record)
        assert plan_aqueous(engine, record, profiles)


@pytest.mark.parametrize("name,desc,solute,strengths", [
    ("氢氧化钠标准溶液（1 mol/L）", "", "氢氧化钠", ["1mol/l"]),
    ("0.1 N 氢氧化钠标准溶液", "", "氢氧化钠", ["0.1n"]),
    ("5 mg/mL 氯化钠水溶液", "", "氯化钠", ["5mg/ml"]),
    ("1,2-丙二醇水溶液", "", "1,2-丙二醇", []),
    ("二乙醇胺水溶液", "", "二乙醇胺", []),
    ("4%甲醛水溶液", "100 mL/瓶", "甲醛", ["4%"]),
    ("氯化钠水溶液（500 mL）", "", "氯化钠", []),
    ("硫酸（70% w/w 水溶液）", "", "硫酸", ["70%w/w"]),
])
def test_extracts_only_solute_and_concentration(rules_and_profiles, name, desc, solute, strengths):
    engine, profiles = rules_and_profiles
    plan = plan_aqueous(engine, {"试剂名称": name, "desc": desc}, profiles)
    assert plan["solute"] == solute
    assert plan["concentrations"] == strengths
    if solute == "硫酸":
        assert plan["mode"] == "concentration"
        assert plan["decision"]["final_category"] == "常规酸"


def test_mass_percent_is_not_inferred_from_volume_percent(rules_and_profiles):
    engine, profiles = rules_and_profiles
    plan = plan_aqueous(engine, {"试剂名称": "硫酸（70% v/v 水溶液）"}, profiles)
    assert plan["solute"] == "硫酸"
    assert plan["mode"] == "review"
    assert "质量百分浓度" in plan["reason"]


def test_acid_uses_relevant_spec_and_rejects_conflicting_concentration(rules_and_profiles):
    engine, profiles = rules_and_profiles
    fields = {"spec": 70, "spec_unit_id": [1, "%"]}
    plan = plan_aqueous(engine, {"试剂名称": "硫酸水溶液", **fields}, profiles)
    assert plan["decision"]["final_category"] == "常规酸"
    conflict = plan_aqueous(engine, {"试剂名称": "硫酸（75%水溶液）", **fields}, profiles)
    assert conflict["mode"] == "review"


def test_batch_freezes_verified_pure_evidence_before_headless_dispatch(tmp_path):
    from workbuddy_bridge import WorkBuddyBridge
    from workbuddy_decision import finalize

    (tmp_path / "config").mkdir()
    for name in ("rules_structured.xlsx", "reagent_name_catalog.yaml"):
        shutil.copy2(ROOT / "config" / name, tmp_path / "config" / name)
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True},
                                                      "headless": {"require_query_verification": False}}})
    state = bridge.prepare([{"试剂清单号": "SJ001", "_erp_record_id": "1", "试剂名称": "4%甲醛",
                             "物化特性": "-"}])
    item = state["items"][0]
    assert state["require_query_verification"] is False
    assert item["aqueous_plan"]["pure"]["evidence"] == "H330"
    (tmp_path / "config/reagent_name_catalog.yaml").write_text("{}", encoding="utf8")
    [result] = finalize(bridge, state, [{"记录ID": item["key"], "物化特性类别": "普通类", "判断依据": "模型建议"}])
    assert result["物化特性类别"] == "高毒类"
    assert '"formulation_basis": "erp_single_solute_default"' in result["判断依据"]


def test_targeted_cas_lookup_saves_source_and_reuses_it_in_later_batch(tmp_path, monkeypatch, rules_and_profiles):
    from workbuddy_pure_lookup import PureEvidenceLookup

    requests = []

    def fetch(_self, path, **params):
        requests.append(path)
        if "synonyms" in path:
            return {"InformationList": {"Information": [{"CID": 887, "Synonym": ["67-56-1", "甲醇", "Methanol"]}]}}
        assert params == {"heading": "GHS Classification"}
        return {"Record": {"RecordNumber": 887, "RecordTitle": "Methanol", "Section": [{
            "TOCHeading": "GHS Classification", "Information": [{"Name": "GHS Hazard Statements",
                "Value": {"StringWithMarkup": [{"String": "H225: Highly flammable liquid and vapor"}]}}]}]}}

    monkeypatch.setattr(PureEvidenceLookup, "_json", fetch)
    catalog = load_catalog(ROOT)
    lookup = PureEvidenceLookup(tmp_path, catalog)
    engine, profiles = rules_and_profiles
    for strength in ("5%", "10%"):
        plan = plan_aqueous(engine, {"试剂名称": f"{strength}甲醇"}, profiles, lookup.lookup)
        assert plan["decision"]["final_category"] == "易燃液体"
        assert plan["pure"]["source_url"].endswith("887#section=GHS-Classification")
    assert len(requests) == 2 and "/67-56-1/" in requests[0]
    assert PureEvidenceLookup(tmp_path, catalog).lookup("甲醇", "")["cas"] == "67-56-1"
    assert lookup.lookup("甲醇", "64-17-5") is None
    assert lookup.lookup("不明原料", "67-56-1") is None
    assert len(requests) == 2


def test_targeted_cas_lookup_does_not_treat_missing_ghs_as_ordinary(tmp_path, monkeypatch):
    from workbuddy_pure_lookup import PureEvidenceLookup

    def fetch(_self, path, **params):
        if "synonyms" in path:
            return {"InformationList": {"Information": [{"CID": 887, "Synonym": ["67-56-1", "Methanol"]}]}}
        return {"Record": {"RecordNumber": 887, "RecordTitle": "Methanol", "Section": []}}

    monkeypatch.setattr(PureEvidenceLookup, "_json", fetch)
    assert PureEvidenceLookup(tmp_path, load_catalog(ROOT)).lookup("甲醇", "") is None
    assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("suffix", ["标准溶液", "标准水溶液"])
def test_standard_solution_modifier_is_not_part_of_solute(rules_and_profiles, suffix):
    engine, profiles = rules_and_profiles

    def lookup(solute, cas):
        assert (solute, cas) == ("氢氧化钠", "")
        return {"name": solute, "aliases": [solute], "cas": "1310-73-2", "evidence": "H314",
                "source_url": "https://pubchem.ncbi.nlm.nih.gov/compound/14798"}

    name = f"1mol/L氢氧化钠{suffix}"
    plan = plan_aqueous(engine, {"试剂名称": name, "desc": name}, profiles, lookup)
    assert plan["solute"] == "氢氧化钠"
    assert plan["decision"]["final_category"] == "常规碱"


@pytest.mark.parametrize("identity_status", ["exact", "different_name", "multiple_hits"])
def test_targeted_lookup_by_name_without_cas(tmp_path, monkeypatch, rules_and_profiles, identity_status):
    from urllib.parse import quote
    from workbuddy_pure_lookup import PureEvidenceLookup

    calls = []
    name = "甲醇"

    def fetch(_self, path, **params):
        calls.append(path)
        if "synonyms" in path:
            assert f"/{quote(name)}/" in path
            hit = {"CID": 887, "Synonym": [name] if identity_status == "exact" else ["丙醇"]}
            return {"InformationList": {"Information": [hit, hit] if identity_status == "multiple_hits" else [hit]}}
        return {"Record": {"RecordNumber": 887, "RecordTitle": "Methanol", "Section": [{
            "TOCHeading": "GHS Classification", "Information": [{"Name": "GHS Hazard Statements",
                "Value": {"StringWithMarkup": [{"String": "H225: Highly flammable liquid and vapor"}]}}]}]}}

    monkeypatch.setattr(PureEvidenceLookup, "_json", fetch)
    engine, _ = rules_and_profiles
    lookup = PureEvidenceLookup(tmp_path, {})
    plan = plan_aqueous(engine, {"试剂名称": f"5%{name}"}, [], lookup.lookup)
    if identity_status == "exact":
        assert plan["decision"]["final_category"] == "易燃液体"
        assert plan["pure"]["cas"] == ""
        assert plan["pure"]["lookup_basis"] == "name"
        assert PureEvidenceLookup(tmp_path, {}).lookup(name, "") == plan["pure"]
        assert len(calls) == 2
    else:
        assert plan["mode"] == "review"
        assert not list(tmp_path.glob("*.json"))


@pytest.mark.parametrize("unresolved", [False, True])
def test_controlled_local_result_requires_proof_for_all_rows(tmp_path, unresolved):
    from workbuddy_bridge import WorkBuddyBridge
    from workbuddy_decision import publish_local_aqueous_result

    (tmp_path / "config").mkdir()
    for name in ("rules_structured.xlsx", "reagent_name_catalog.yaml"):
        shutil.copy2(ROOT / "config" / name, tmp_path / "config" / name)
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True},
                                                      "headless": {"require_query_verification": False}}})
    state = bridge.prepare([{"试剂清单号": "SJ001", "_erp_record_id": "1", "试剂名称": "85%甘油", "物化特性": "-"},
                            {"试剂清单号": "SJ001", "_erp_record_id": "2", "物化特性": "-",
                             "试剂名称": "乙二醛溶液" if unresolved else "邻苯二甲酸氢钾溶液"}])
    batch_dir = bridge.batch_path(state)
    if unresolved:
        with pytest.raises(ValueError, match="未发布结果"):
            publish_local_aqueous_result(bridge, state)
        assert not (batch_dir / "result.xlsx").exists()
    else:
        publish_local_aqueous_result(bridge, state)
        assert (batch_dir / "result.xlsx").is_file()
        judgments = json.loads((batch_dir / "judgments.json").read_text(encoding="utf-8"))
        assert {row["记录ID"] for row in judgments} == {item["key"] for item in state["items"]}
        assert {row["物化特性类别"] for row in judgments} == {"普通类"}


def test_reviewed_aliases_and_named_pure_evidence_through_local_replay(tmp_path):
    from workbuddy_bridge import WorkBuddyBridge
    from workbuddy_decision import engine_for, publish_local_aqueous_result

    (tmp_path / "config").mkdir()
    for name in ("rules_structured.xlsx", "reagent_name_catalog.yaml"):
        shutil.copy2(ROOT / "config" / name, tmp_path / "config" / name)
    names = {
        "四甲基氢氧化铵(TMAH,水溶液)": "高毒类",
        "甲醛溶液(福尔马林,40%)": "高毒类",
        "三羧乙基膦(TCEP,0.5M水溶液)": "普通类",
        "三羧乙基膦": "普通类",
        "三(2-氨基乙基)胺(Tris(2-Aminoethyl)Amine,99%+)": "高毒类",
    }
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True},
                                                      "headless": {"require_query_verification": False}}})
    state = bridge.prepare([{"试剂清单号": "SJ001", "_erp_record_id": str(idx), "试剂名称": name, "物化特性": "-"}
                            for idx, name in enumerate(names, 1)])
    publish_local_aqueous_result(bridge, state)
    bridge.load_results(state)
    for item in state["items"]:
        result = item["result"]
        assert result["物化特性类别"] == names[item["input"]["试剂名称"]]
        assert not identity_result_issue(
            item["input"], result["物化特性类别"], result["判断依据"], name_rule_engine=engine_for(bridge, state),
            aqueous_plan=item.get("aqueous_plan"), named_pure_plan=item.get("named_pure_plan"))


def test_ai_candidate_reaches_rules_only_for_source_anchored_single_solute(tmp_path):
    from workbuddy_bridge import WorkBuddyBridge
    from workbuddy_decision import complete_aqueous_candidates, finalize
    from workbuddy_headless import build_headless_prompt

    (tmp_path / "config").mkdir()
    for name in ("rules_structured.xlsx", "reagent_name_catalog.yaml"):
        shutil.copy2(ROOT / "config" / name, tmp_path / "config" / name)
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True},
                                                     "headless": {"require_query_verification": False}}})
    state = bridge.prepare([{"试剂清单号": "SJ001", "_erp_record_id": str(idx), "试剂名称": name, "物化特性": "-"}
                            for idx, name in enumerate(("甲醛（4%水基）", "甲醛（4%水基，含甲醇）", "乙醇（4%水基）"), 1)])
    assert "aqueous_candidate" in build_headless_prompt(state, bridge.batch_path(state))
    rows = [{"记录ID": item["key"], "物化特性类别": "需人工复核",
             "判断依据": "身份核验：" + json.dumps({"aqueous_candidate": {
                 "name_fragment": "甲醛", "solvent": "水", "other_components": []}})} for item in state["items"]]
    complete_aqueous_candidates(bridge, state, rows)
    assert [item["aqueous_candidate_outcome"] for item in state["items"]] == ["verified", "unresolved", "unresolved"]
    assert state["require_query_verification"] is False
    result = finalize(bridge, state, rows)
    assert [r["物化特性类别"] for r in result] == ["高毒类", "需人工复核", "需人工复核"]
