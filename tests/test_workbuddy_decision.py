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
