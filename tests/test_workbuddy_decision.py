from copy import deepcopy
import json
from pathlib import Path
import shutil
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from workbuddy_bridge import WorkBuddyBridge
from workbuddy_decision import classify, engine_for, finalize, VERSION
from workbuddy_headless import build_headless_prompt, freeze_and_publish_headless_result


NAME = "4-氨基-3-肼基-5-巯基-1,2,4-三唑"
URL = "https://example.test/1750-12-5"
SPELLING_URL = "https://example.test/compound"


@pytest.fixture
def prepared(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config/rules_structured.xlsx", tmp_path / "config/rules_structured.xlsx")
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True}}})
    state = bridge.prepare([{"清单号":"SJ001", "_erp_record_id":"1", "试剂名称":NAME,
                             "CAS号":"", "序号":"1", "物化特性":"-"}])
    return bridge, state, engine_for(bridge, state)


def model_row(state, category="普通类", **fields):
    a = {"status":"verified", "reason":"来源确认身份", "source_url":URL, "searched":True, **fields}
    return {"记录ID":state["items"][0]["key"], "物化特性类别":category,
            "判断依据":"身份核验："+json.dumps(a,ensure_ascii=False)+"\n未命中危险类别，模型判断普通类。"}


def trace(text=""):
    return [{"tool":"WebFetch", "output": URL+" "+NAME+" CAS 1750-12-5 "+text}]


def test_name_rules_are_executed_before_model_prompt(prepared):
    bridge, state, engine = prepared
    assert state["rule_first_version"] == VERSION
    assert state["items"][0]["name_rule_plan"]["final_category"] == "异味"
    prompt = build_headless_prompt(state, bridge.batch_path(state))
    assert "LEGACY-ODO-0058" in prompt and "本地名称规则预判" in prompt and "rule_facts" in prompt


def test_learn_spelling_after_verified_write_only(tmp_path):
    from types import SimpleNamespace
    from reagent_memory import ReagentMemory
    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config/rules_structured.xlsx", tmp_path / "config/rules_structured.xlsx")
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True}}})
    memory = ReagentMemory(bridge.root_dir)
    raw, fixed = "硫带乙酰铵", "硫代乙酰胺"
    record = {"试剂清单号":"SJ001", "_erp_record_id":"1", "试剂名称":raw, "CAS号":"62-55-5",
              "_erp_parent_state": "wait", "物化特性": "-"}
    state = bridge.prepare([record])
    item = state["items"][0]
    state["dispatch_mode"] = "headless"
    assert "spelling_correction" in build_headless_prompt(state, bridge.batch_path(state))
    row = model_row(state, category="高毒类", spelling_correction=fixed, verified_name=fixed,
                    verified_cas="62-55-5", source_url=SPELLING_URL)
    receipts = [{"tool": "WebFetch", "output": SPELLING_URL+" "+fixed+" CAS 62-55-5"}]
    rows = finalize(bridge, state, [row], receipts)
    assert raw+" → "+fixed in rows[0]["判断依据"]
    freeze_and_publish_headless_result(bridge, state, rows)
    writes = []
    def save(key, category, identity, current):
        writes.append(identity["试剂名称"])
        return SimpleNamespace(saved=True, verified=True, detail="ok")
    client = SimpleNamespace(fetch_reagent_detail=lambda _: [record], save_physicochemical_property_by_id=save)
    bridge.process(state, client, memory, dry_run=True)
    assert not memory.spelling_hints([raw]) and not writes
    bridge.process(state, client, memory, dry_run=False)
    assert writes == [raw] and item["status"] == "saved"
    assert memory.spelling_hints([raw])[raw]["standard_name"] == fixed
    memory.record_workbuddy_result(state["batch_id"], item["key"], item["input"], item["result"],
                                  synced=True, verified_spelling=item["verified_spelling"])
    later = bridge.prepare([{**record, "试剂清单号": "SJ002", "_erp_record_id": "2", "CAS号": ""}])
    hint = later["items"][0]["name_search_hints"]
    assert hint["advisory_only"] and hint["candidate_names"] == [fixed]
    assert later["items"][0]["input"]["试剂名称"] == raw and not later["items"][0]["input"]["CAS号"]
    memory.remember_verified_identity(raw_name=raw, standard_name="其他", cas="64-17-5", source="test")
    assert not memory.spelling_hints([raw])


@pytest.mark.parametrize("cas,text,learn", [
    ("", "硫代乙酰胺 CAS 62-55-5", False),
    ("", "硫代乙酰胺（硫带乙酰铵） CAS 62-55-5", True),
    ("64-17-5", "硫代乙酰胺 CAS 62-55-5", False),
    ("62-55-5", "硫代乙酰胺 CAS 62-55-5 / 64-17-5", False),
    ("62-55-5", "甲基硫代乙酰胺 CAS 62-55-5", False),
    ("62-55-5", "", False),
])
def test_spelling_needs_independent_identity_link(prepared, cas, text, learn):
    bridge, state, engine = prepared
    item = {"key":"a", "input":{"试剂名称":"硫带乙酰铵", "CAS号":cas}}
    row = model_row(state, spelling_correction="硫代乙酰胺", verified_name="硫代乙酰胺",
                    verified_cas="62-55-5", source_url=SPELLING_URL)
    receipts = [{"tool":"WebFetch","output":SPELLING_URL+" "+text}] if text else []
    _, audit = classify(engine, item, row, receipts, bridge.settings)
    assert bool(audit.get("verified_spelling")) is learn


@pytest.mark.parametrize("raw,fixed", [
    ("1-甲基", "2-甲基"), ("硫带乙酰铵溶液", "硫代乙酰胺溶液"),
    ("盐酸甲胺", "甲胺"), ("乙酸纳三水合物", "乙酸钠三水合物"),
])
def test_preserve_formulation_in_spelling_memory(raw, fixed):
    from workbuddy_sources import source_index, verified_spelling
    index = source_index([{"tool":"WebFetch","output":SPELLING_URL+" "+fixed+" CAS 62-55-5"}])
    source = dict(verified_cas="62-55-5", verified_name=fixed,
                  spelling_correction=fixed, source_url=SPELLING_URL)
    assert verified_spelling({"试剂名称":raw,"CAS号":"62-55-5"}, source, index) is None


def test_compiled_rules_are_reused_but_changed_snapshot_is_rejected(prepared):
    bridge, state, engine = prepared
    assert engine_for(bridge, state) is engine
    snapshot = bridge.batch_path(state) / "rules.xlsx"
    snapshot.write_bytes(snapshot.read_bytes() + b"modified")
    with pytest.raises(ValueError, match="快照摘要不一致"):
        engine_for(bridge, state)


def test_verified_name_in_source_title_remains_available_to_name_rules(prepared):
    bridge, state, engine = prepared
    item = deepcopy(state["items"][0])
    item["input"]["CAS号"] = "1750-12-5"
    row = model_row(state, verified_name=NAME, verified_cas="1750-12-5")
    receipt = [{"tool": "WebSearch", "output": {"type": "text", "text":
        f"## 1. [{NAME}]({URL})\n\nCAS 1750-12-5\n\n"}}]
    result, audit = classify(engine, item, row, receipt, bridge.settings)
    assert audit["identity_binding"] == "verified_cas_name"
    assert result["物化特性类别"] == "异味"
    assert audit["decision_origin"] == "rule_engine"


def test_missed_mercapto_rule_is_resolved_before_freezing_or_erp(prepared):
    bridge, state, engine = prepared
    rows = [model_row(state)]
    result = finalize(bridge,state,rows,trace())
    assert result[0]["物化特性类别"] == "异味"
    audit = json.loads((bridge.batch_path(state)/"rule_decisions.json").read_text(encoding="utf-8"))
    assert audit["model_rows"][0]["物化特性类别"] == "普通类"
    assert audit["decisions"][0]["decision_origin"] == "rule_engine"
    assert audit["decisions"][0]["rule_result"]["matched_rule_ids"] == ["LEGACY-ODO-0058"]
    freeze_and_publish_headless_result(bridge,state,result)
    bridge.load_results(state)
    assert state["items"][0]["result"]["物化特性类别"] == "异味"
    assert state["items"][0]["result"]["试剂名称"] == NAME
    assert not state["items"][0].get("write_started")


def test_real_quote_drives_higher_toxicity_without_changing_priority(prepared):
    bridge,state,engine=prepared
    quote="oral LD50 20 mg/kg"
    row=model_row(state,rule_facts=[{"source_url":URL,"quote":quote}])
    final,audit=classify(engine,state["items"][0],row,trace(quote),bridge.settings)
    assert final["物化特性类别"] == "高毒类"
    assert audit["accepted_facts"] and not audit["rejected_facts"]


@pytest.mark.parametrize("title,cas,expected", [
    (NAME, [], None),
    ("多种物质", [], "fact_source_cas_missing"),
    (NAME, ["64-17-5"], "fact_entity_conflict"),
    (NAME, ["1750-12-5", "64-17-5"], "fact_entity_conflict"),
])
def test_primary_fact_name_requires_exact_title_and_no_conflict(prepared, title, cas, expected):
    from workbuddy_sources import _record
    bridge, state, engine = prepared
    row = model_row(state, "高毒类", verified_name=NAME, verified_cas="1750-12-5",
                    rule_facts=[{"source_url": URL, "quote": "Acute Tox. 1 Inhalation"}])
    primary = _record(URL, title, "Acute Tox. 1 Inhalation " + " ".join(cas))
    other = _record("https://second.test/info", "identity", "CAS 1750-12-5")
    final, audit = classify(engine, state["items"][0], row, [], bridge.settings, source_records=[primary, other])
    if expected:
        assert expected in audit["rejected_facts"]
        assert not audit["accepted_facts"]
    else:
        assert audit["accepted_facts"] and audit["decision_origin"] == "rule_engine"
        assert final["物化特性类别"] == "高毒类"


@pytest.mark.parametrize("fragment,category", [
    ("闪点:> 150℃ (开杯) 爆炸上限:未确定 自燃\nH319", "普通类"),
    ("自燃温度 400℃", "普通类"), ("自燃点：未知", "普通类"),
    ("不会自燃", "普通类"), ("空气中会自燃", "强反应性"),
    ("自燃", "强反应性"), ("闪点 100℃，接触空气时自燃", "强反应性"),
    ("在潮湿空气中发烟。H226", "发烟类"), ("遇湿气发烟", "发烟类"),
    ("在潮湿空气中不发烟", "普通类"),
])
def test_property_statements(prepared, fragment, category):
    _, _, engine = prepared
    decision = engine.classify({"reagent_name": "测试物", "evidence": fragment, "allow_default_normal": True})
    assert decision["final_category"] == category


def test_second_source_requires_same_cas_in_actual_quote(prepared):
    bridge,state,engine=prepared
    quote="CAS 1750-12-5; oral LD50 20 mg/kg"
    second="https://second.test/sds"
    row=model_row(state,verified_cas="1750-12-5",rule_facts=[{
        "source_url":second,"quote":quote,"entity_cas":"1750-12-5"}])
    final,audit=classify(engine,state["items"][0],row,trace()+[{"tool":"WebFetch","output":second+" "+quote}],bridge.settings)
    assert final["物化特性类别"] == "高毒类" and audit["accepted_facts"]


@pytest.mark.parametrize("kind", ["invented", "other_entity", "reason_only"])
def test_model_reason_or_other_entity_is_not_web_evidence(prepared,kind):
    bridge,state,engine=prepared
    row=model_row(state,rule_facts=[{"source_url":URL if kind!="other_entity" else "https://other.test", "quote":"oral LD50 20 mg/kg"}])
    if kind=="reason_only": row["判断依据"] += "\noral LD50 20 mg/kg"
    final,audit=classify(engine,state["items"][0],row,trace(),bridge.settings)
    assert final["物化特性类别"] == "异味"
    assert not audit["accepted_facts"] and audit["rejected_facts"]


def test_higher_model_hazard_without_rule_facts_is_not_silently_downgraded(prepared):
    bridge,state,engine=prepared
    final,audit=classify(engine,state["items"][0],model_row(state,"高毒类"),trace(),bridge.settings)
    assert final["物化特性类别"] == "需人工复核"
    assert audit["decision_origin"] == "higher_model_hazard_without_rule_proof"


def test_rule_manual_review_cannot_be_cleared_by_model_ordinary(prepared):
    bridge,state,engine=prepared
    engine.manual_review_categories.add("异味")
    final,audit=classify(engine,state["items"][0],model_row(state),trace(),bridge.settings)
    assert final["物化特性类别"] == "需人工复核"
    assert audit["decision_origin"] == "rule_engine_review"


def test_valid_cas_does_not_inherit_conflicting_erp_name_rules(prepared):
    bridge,state,engine=prepared
    item=deepcopy(state["items"][0]);item["input"]["CAS号"]="64-17-5"
    row=model_row(state,verified_name="乙醇",verified_cas="64-17-5")
    final,audit=classify(engine,item,row,[{"tool":"WebFetch","output":URL+" 乙醇 CAS 64-17-5"}],bridge.settings)
    assert audit["identity_binding"] == "verified_cas_name"
    assert final["物化特性类别"] != "异味"


@pytest.mark.parametrize("cas,different,missing,expected", [
    ("", False, False, "普通类"), ("", True, False, "未知类"),
    ("无", True, False, "未知类"), ("", False, True, "需人工复核"),
    ("64-17-5", True, False, "易燃液体"), ("67-64-1", True, False, "普通类"),
])
def test_identity_alternatives(prepared, cas, different, missing, expected):
    from workbuddy_sources import _record
    bridge, state, engine = prepared
    item = deepcopy(state["items"][0])
    item["input"].update({"CAS号": cas, "试剂名称": "甲样品"})
    normal = "BUS-NOR-KNOWN-NOMATCH-001"
    candidates = [
        dict(name="样品甲", cas="64-17-5", source_url=URL, all_rules_checked=True,
             category="易燃液体" if different else "普通类",
             rule_ids=["T-FLA-001" if different else normal]),
        dict(name="样品乙", cas="67-64-1", source_url=SPELLING_URL, all_rules_checked=True,
             category="普通类", rule_ids=[normal]),
    ]
    sources = [_record(URL, "样品甲", "64-17-5"), _record(SPELLING_URL, "样品乙", "67-64-1")]
    row = model_row(state, "需人工复核", status="category_consensus", candidates=candidates,
                    candidate_scope={"basis": "identity_alternatives", "complete": True})
    final, audit = classify(engine, item, row, [], bridge.settings, source_records=sources[:1] if missing else sources)
    assert final["物化特性类别"] == expected, final["判断依据"]
    assert not audit.get("verified_spelling")
    if not missing:
        from workbuddy_decision import candidate_rule_categories
        from workbuddy_identity import identity_result_issue
        assert not identity_result_issue(item["input"], expected, final["判断依据"],
                                         rule_ids=candidate_rule_categories(engine))


def test_unknown_identity_fragments_do_not_inherit_mercapto_hazard(prepared):
    bridge,state,engine=prepared
    row=model_row(state,"未知类",status="unresolved",source_url="",searched=False)
    final,audit=classify(engine,state["items"][0],row,[],bridge.settings)
    assert final["物化特性类别"] == "未知类"
    assert audit["decision_origin"] == "llm_fallback"


def test_unknown_label_is_decided_locally_without_source(prepared):
    bridge,state,engine=prepared
    item=deepcopy(state["items"][0]);item["input"]["试剂名称"]="标签不清"
    result,_=classify(engine,item,model_row(state),[],bridge.settings)
    assert result["物化特性类别"] == "未知类"


def test_grade_normalization_retains_percentage_for_acid_rules(prepared):
    from workbuddy_identity import identity_query_name
    bridge,state,engine=prepared
    item=deepcopy(state['items'][0])
    item['input']['试剂名称']='硫酸,AR,68%'
    item['identity_evidence']={'standard_name':'硫酸','cas':'7664-93-9','source_url':URL,
                               'name_normalization':identity_query_name(item['input']['试剂名称'])}
    row=model_row(state,'常规酸',source_ref='local_identity',searched=False)
    result,_=classify(engine,item,row,[],bridge.settings)
    assert result['物化特性类别']=='常规酸'


def test_historical_batches_and_frozen_decisions_are_protected(prepared):
    bridge,state,engine=prepared
    old=deepcopy(state);old.pop("rule_first_version")
    rows=[model_row(state)]
    assert finalize(bridge,old,rows,trace())==rows
    final=finalize(bridge,state,rows,trace())
    assert finalize(bridge,state,[{**final[0],"批次ID":state["batch_id"],"试剂名称":NAME}],[])==final
    path=bridge.batch_path(state)/"rule_decisions.json"
    path.write_text("changed",encoding="utf-8")
    with pytest.raises(ValueError,match="检查点已变化"):
        finalize(bridge,state,rows,trace())


@pytest.mark.parametrize("matched_category", ["普通类", "异味"])
def test_erp_match_result_is_trusted_without_library_rule_comparison(prepared, matched_category):
    bridge,state,engine=prepared
    records=[{"清单号":"SJ001","_erp_record_id":"2","试剂名称":"乙醇","CAS号":"64-17-5",
              "_erp_parent_state":"wait","物化特性":"-"},
             {"清单号":"SJ001","_erp_record_id":"1","试剂名称":NAME,"CAS号":"",
              "_erp_parent_state":"wait","物化特性":"-"}]
    from types import SimpleNamespace
    calls=[]
    matched = deepcopy(records)
    for row in matched:
        row["物化特性"] = matched_category
    def match(number):
        calls.append(number)
        return {"changes": [], "records": matched}
    client=SimpleNamespace(protocol="odoo_jsonrpc",fetch_reagent_detail=lambda _:records,
        _rpc_call=lambda *args: pytest.fail("must not compare ERP library with local rules"),
        match_reagent_list=match)
    selected=bridge.matched_records(client,"SJ001",dry_run=False)
    assert selected == matched
    assert calls == ["SJ001"]
    assert (bridge.directory/"erp_matches.json").exists()
    state["status"] = "completed"
    bridge.save(state)
    assert bridge.prepare(selected) is None


def test_mixture_components_verified_per_component_shared_evidence_and_independent_writes(tmp_path):
    from types import SimpleNamespace
    from reagent_memory import ReagentMemory
    from workbuddy_evidence import complete_evidence
    from workbuddy_identity import identity_result_issue

    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config/rules_structured.xlsx", tmp_path / "config/rules_structured.xlsx")
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True}}})
    state = bridge.prepare([
        {"试剂清单号": "SJ9", "_erp_record_id": "900001", "试剂名称": "酚氯仿", "CAS号": "", "序号": "50", "物化特性": "-"},
        {"试剂清单号": "SJ9", "_erp_record_id": "900002", "试剂名称": "酚氯仿", "CAS号": "", "序号": "51", "物化特性": "-"},
    ])
    engine = engine_for(bridge, state)
    phenol_url = "https://example.test/phenol"
    chloroform_url = "https://example.test/chloroform"
    web_trace = [
        {"tool": "WebSearch", "output": (
            f"## 1. [PHENOL]({phenol_url})\n\nSubstance Phenol CAS 108-95-2 LD50 oral (rat) 317 mg/kg\n\n"
            f"## 2. [三氯甲烷]({chloroform_url})\n\n中文名:三氯甲烷;氯仿 CAS 号:67-66-3 LD50 908mg/kg(大鼠经口)\n"
        )}
    ]
    rows = []
    for item in state["items"]:
        assessment = {
            "status": "verified",
            "reason": "酚氯仿为苯酚-氯仿混合液，两组分分别查证",
            "source_url": "",
            "searched": True,
            "verification_basis": "verified_web",
            "verified_name": "苯酚-氯仿混合液",
            "verified_cas": "",
            "rule_facts": [
                {"source_url": phenol_url, "quotes": ["Substance Phenol CAS 108-95-2", "LD50 oral (rat) 317 mg/kg"], "entity_cas": "108-95-2"},
                {"source_url": chloroform_url, "quotes": ["中文名:三氯甲烷;氯仿 CAS 号:67-66-3", "LD50 908mg/kg(大鼠经口)"], "entity_cas": "67-66-3"},
            ],
        }
        rows.append({
            "记录ID": item["key"],
            "物化特性类别": "刺激性",
            "判断依据": "身份核验：" + json.dumps(assessment, ensure_ascii=False) + "\n苯酚命中刺激性。",
        })

    completed, meta = complete_evidence(bridge, state, rows, web_trace, lambda *args: pytest.fail("mixture already evidenced"))
    assert meta["evidence_repair_count"] == 0
    final_rows = finalize(bridge, state, completed, web_trace)
    audit = json.loads((bridge.batch_path(state) / "rule_decisions.json").read_text(encoding="utf-8"))
    for item, row, entry in zip(state["items"], final_rows, audit["decisions"]):
        assert row["物化特性类别"] == "刺激性"
        assert entry["decision_origin"] == "rule_engine"
        assert entry["identity_binding"] == "mixture_components"
        assert {c["verified_cas"] for c in entry["component_decisions"]} == {"108-95-2", "67-66-3"}
        assert identity_result_issue(item["input"], row["物化特性类别"], row["判断依据"], name_rule_engine=engine) == ""

    freeze_and_publish_headless_result(bridge, state, final_rows)
    erp_records = [{**i["input"], "_erp_parent_state": "wait", "物化特性": "-"} for i in state["items"]]
    writes = []
    def save(key, category, *args):
        writes.append((key, category))
        next(r for r in erp_records if r["_erp_record_id"] == key)["物化特性"] = category
        return SimpleNamespace(saved=True, verified=True, detail="saved and verified")
    client = SimpleNamespace(fetch_reagent_detail=lambda number: deepcopy(erp_records),
                             save_physicochemical_property_by_id=save)
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False)
    assert writes == [("900001", "刺激性"), ("900002", "刺激性")]
    assert all(i["status"] == "saved" for i in state["items"])
    found = memory.lookup(raw_name="酚氯仿")
    assert found["cas"] == ""


def test_mixture_missing_component_receipt_is_rejected_and_priority_aggregates(tmp_path):
    from workbuddy_evidence import complete_evidence, raw_assessment
    from workbuddy_identity import identity_result_issue

    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config/rules_structured.xlsx", tmp_path / "config/rules_structured.xlsx")
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True}}})
    state = bridge.prepare([
        {"试剂清单号": "SJ10", "_erp_record_id": "1", "试剂名称": "酚氯仿", "CAS号": "", "序号": "1", "物化特性": "-"},
    ])
    engine = engine_for(bridge, state)
    phenol_url = "https://example.test/phenol"
    missing_url = "https://fabricated.test/chloroform"
    web_trace = [{"tool": "WebSearch", "output": f"## 1. [PHENOL]({phenol_url})\n\nPhenol CAS 108-95-2\n"}]
    row = {
        "记录ID": state["items"][0]["key"],
        "物化特性类别": "刺激性",
        "判断依据": "身份核验：" + json.dumps({
            "status": "verified", "reason": "苯酚与氯仿混合", "source_url": "", "searched": True,
            "verification_basis": "verified_web", "verified_cas": "",
            "rule_facts": [
                {"source_url": phenol_url, "quotes": ["Phenol CAS 108-95-2"], "entity_cas": "108-95-2"},
                {"source_url": missing_url, "quotes": ["Chloroform CAS 67-66-3"], "entity_cas": "67-66-3"},
            ],
        }, ensure_ascii=False) + "\n刺激性。",
    }
    completed, meta = complete_evidence(bridge, state, [row], web_trace, lambda *args: ([row], {}, []))
    assert meta["evidence_repair_count"] == 1
    assert completed[0]["物化特性类别"] == "需人工复核"
    assert raw_assessment(completed[0]["判断依据"])["evidence_issue_code"] == "untraced_search_evidence"

    # Priority aggregation: a higher-hazard component (高毒类) wins over 刺激性.
    toxic_url = "https://example.test/toxic"
    high_trace = [{"tool": "WebSearch", "output": (
        f"## 1. [PHENOL]({phenol_url})\n\nPhenol CAS 108-95-2\n\n"
        f"## 2. [Mitomycin C]({toxic_url})\n\nMitomycin C CAS 50-07-7 oral LD50 30 mg/kg\n"
    )}]
    high_row = {
        "记录ID": state["items"][0]["key"],
        "物化特性类别": "刺激性",
        "判断依据": "身份核验：" + json.dumps({
            "status": "verified", "reason": "双组分", "source_url": "", "searched": True,
            "verification_basis": "verified_web", "verified_cas": "",
            "rule_facts": [
                {"source_url": phenol_url, "quotes": ["Phenol CAS 108-95-2"], "entity_cas": "108-95-2"},
                {"source_url": toxic_url, "quotes": ["oral LD50 30 mg/kg"], "entity_cas": "50-07-7"},
            ],
        }, ensure_ascii=False) + "\n刺激性。",
    }
    final, audit = classify(engine, state["items"][0], high_row, high_trace, bridge.settings)
    assert final["物化特性类别"] == "高毒类"
    assert audit["decision_origin"] == "rule_engine"
    # ERP valid single CAS must not use mixture_components path.
    assert identity_result_issue({"试剂名称": "酚氯仿", "CAS号": "108-95-2"}, "高毒类", final["判断依据"], name_rule_engine=engine)
