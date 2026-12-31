from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sys
from types import SimpleNamespace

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


@pytest.mark.parametrize("code", ["H310", "H 310", "与皮肤接触致命", "Fatal in contact with skin"])
def test_h310_alone_cannot_authorize_rejection(prepared, code):
    bridge, state, engine = prepared
    state.update(dispatch_mode="headless", adopt_explicit_model_category=True)
    row = model_row(state, "不建议接收类", verified_name=NAME, verified_cas="1750-12-5")
    row["判断依据"] += f"\n依据{code}推断经皮毒性1类。"
    result, audit = classify(engine, state["items"][0], row, trace(code), bridge.settings)
    assert result["物化特性类别"] == "需人工复核"
    assert audit["decision_origin"] == "h310_missing_proof"
    assert finalize(bridge, state, [row], trace(code))[0]["物化特性类别"] == "需人工复核"


def test_h310_independent_dermal_dose(prepared):
    bridge, state, engine = prepared
    row = model_row(state, "剧毒品", verified_name=NAME, verified_cas="1750-12-5")
    row["判断依据"] += "\nH310。"
    result, audit = classify(engine, state["items"][0], row, trace("H310; dermal LD50 25 mg/kg"), bridge.settings)
    assert result["物化特性类别"] == "剧毒品"
    assert "T-ACU-DERM-001" in audit["rule_result"]["matched_rule_ids"]


def test_grouped_range_blocks_model_rejection_even_with_adoption(prepared):
    bridge, state, _ = prepared
    state.update(dispatch_mode="headless", adopt_explicit_model_category=True)
    row = model_row(state, "剧毒品", verified_name=NAME, verified_cas="1750-12-5")
    result = finalize(bridge, state, [row], trace("dermal LD50 1 000 - 2 000 mg/kg"))[0]
    assert result["物化特性类别"] == "需人工复核"
    assert "区间" in result["判断依据"]
    assert "ld50=0mg/kg" not in result["判断依据"]


@pytest.mark.parametrize("basis", ["H310推定经皮毒性1类", "经口LD50=0mg/kg"])
def test_unverified_original_cannot_override_toxicity_review(prepared, basis):
    from workbuddy_evidence import record_unverified_judgments
    bridge, state, _ = prepared
    state.update(dispatch_mode="headless", adopt_explicit_model_category=True)
    raw = model_row(state, "拒收类")
    raw["判断依据"] += "\n" + basis
    record_unverified_judgments(bridge, state, [raw], [])
    review = model_row(state, "需人工复核", status="ambiguous")
    assert finalize(bridge, state, [review])[0]["物化特性类别"] == "需人工复核"
    saved = json.loads((bridge.batch_path(state) / "rule_decisions.json").read_bytes())
    assert "model_adoption" not in saved["decisions"][0]


def test_h310_does_not_block_independent_h330(prepared):
    bridge, state, engine = prepared
    row = model_row(state, "高毒类", verified_name=NAME, verified_cas="1750-12-5")
    result, audit = classify(engine, state["items"][0], row, trace("H310 H330"), bridge.settings)
    assert result["物化特性类别"] == "高毒类"
    assert "BUS-TOX-INH-H330-001" in audit["rule_result"]["matched_rule_ids"]


@pytest.mark.parametrize(("policy", "suggestion", "followup", "current", "expected"), [
    (True, "刺激性", None, "", ["刺激性"]),
    (True, "刺激性", None, "普通类", []),
    (True, "需人工复核", None, "", []),
    (True, "需人工复核", "刺激性", "", ["刺激性"]),
    (True, "刺激性", "高毒类", "", ["高毒类"]),
    (True, "刺激性", "需人工复核", "", ["刺激性"]),
    (False, "刺激性", None, "", []),
])
def test_frozen_model_category_write_policy(prepared, policy, suggestion, followup, current, expected):
    from reagent_memory import ReagentMemory
    from workbuddy_evidence import record_unverified_judgments
    bridge, state, _ = prepared
    state.update(dispatch_mode="headless", adopt_explicit_model_category=policy)
    # Evidence processing already downgraded the raw reply to review.
    raw = model_row(state, suggestion)
    record_unverified_judgments(bridge, state, [raw], [])
    if followup:
        payload = json.dumps({"judgments": [model_row(state, followup)]}, ensure_ascii=False).encode()
        (bridge.batch_path(state) / "evidence_repair_raw.json").write_bytes(payload)
        state["evidence_repair"] = {"raw_result_sha256": sha256(payload).hexdigest()}
    review = model_row(state, "需人工复核", status="ambiguous")
    rows = finalize(bridge, state, [review])
    freeze_and_publish_headless_result(bridge, state, rows)
    writes = []
    record = dict(state["items"][0]["input"], _erp_parent_state="wait", 物化特性=current)

    def save(_key, category, _identity, _current):
        writes.append(category)
        return SimpleNamespace(saved=True, verified=True, detail="模拟回读")

    client = SimpleNamespace(
        fetch_reagent_detail=lambda _: [record],
        save_physicochemical_property_by_id=save,
        generate_reagent_library_by_id=lambda _rid, _ident, _cat: {"status": "created_verified", "detail": "模拟入库"},
    )
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False, generate_library=True)
    assert writes == expected
    if expected:
        assert state["items"][0]["status"] == "saved"
        assert state["items"][0]["model_adopted_unverified"]
        assert state["items"][0]["library"]["status"] == "created_verified"
        row = memory.find_any(raw_name=state["items"][0]["input"]["试剂名称"])
        assert row["reusable"] == 1 and row["need_manual_review"] == 0 and row["cas"] == ""


def test_grignard_name_plan_uses_strong_reactivity_before_halogen(tmp_path):
    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config/rules_structured.xlsx", tmp_path / "config/rules_structured.xlsx")
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": {"rule_first": {"enabled": True}}})
    state = bridge.prepare([{"清单号": "SJ001", "_erp_record_id": "2", "试剂名称": "4-氟苄基溴化镁",
                             "CAS号": "", "序号": "1", "物化特性": "-"}])
    item = state["items"][0]
    engine = engine_for(bridge, state)
    assert "BUS-REA-ORG-MG-001" in item["name_rule_plan"]["matched_rule_ids"]
    row = model_row(state, "溴碘类", status="input_only", searched=False, source_url="",
                    verification_basis="erp_input")
    result, entry = classify(engine, item, row, [], bridge.settings, require_query_verification=False)
    assert result["物化特性类别"] == "强反应性"
    assert entry["decision_origin"] == "rule_engine"


def test_cyclic_thioether_name_recheck_preserves_formulation_boundary(prepared):
    bridge, state, engine = prepared
    item = deepcopy(state["items"][0])
    item["input"]["试剂名称"] = "环己烯硫化物(7-硫杂双环[4.1.0]庚烷)"
    item["rejudges"] = [{"batch_id": "prior"}]
    row = model_row(state, "异味", status="input_only", searched=False, source_url="",
                    verification_basis="erp_input")
    result, entry = classify(engine, item, row, [], bridge.settings, require_query_verification=False)
    assert result["物化特性类别"] == "异味"
    assert entry["decision_origin"] == "rule_engine"
    item["input"]["desc"] = "复配溶液"
    result, _ = classify(engine, item, row, [], bridge.settings, require_query_verification=False)
    assert result["物化特性类别"] == "需人工复核"


def test_family_replay_needs_same_identity_and_untampered_source(prepared):
    from workbuddy_decision import replay_verified_family
    from workbuddy_evidence import record_unverified_judgments
    from workbuddy_bridge import record_key
    bridge, prior, _ = prepared
    prior.update(dispatch_mode="headless", dispatch_state="submitted", model_solution_judgment=True,
                 require_query_verification=False)
    old = prior["items"][0]
    old["input"]["试剂名称"] = "环己烯硫化物"
    old["key"] = record_key(old["input"])
    old.pop("name_rule_plan", None)
    url = "https://example.test/286-28-2"
    row = model_row(prior, "异味", source_url=url, verified_cas="286-28-2", verified_name="环己烯硫化物")
    receipts = [{"tool": "WebFetch", "output": url + " 环己烯硫化物 CAS 286-28-2 H226"}]
    rows = record_unverified_judgments(bridge, prior, [row], receipts)
    finalize(bridge, prior, rows, receipts)
    prior["status"] = "review_pending"
    old.update(status="review", error_code="MODEL_UNRESOLVED")
    state = deepcopy(prior)
    item = state["items"][0]
    item["rejudges"] = [{"batch_id": prior["batch_id"], "record_key": old["key"], "request_id": "test"}]
    parents = {prior["batch_id"]: prior}
    assert replay_verified_family(bridge, state, item, parents)[2] == prior["batch_id"]
    item["input"]["desc"] = "混合液"
    assert replay_verified_family(bridge, state, item, parents) is None
    item["input"]["desc"] = ""
    (bridge.batch_path(prior) / "evidence_model_initial.json").write_text("{}")
    with pytest.raises(ValueError, match="摘要"):
        replay_verified_family(bridge, state, item, parents)


def test_recheck_cannot_drop_incomplete_inhalation_endpoint(prepared):
    from workbuddy_decision import missing_prior_exposure
    bridge, parent, _ = prepared
    row = model_row(parent, "异味")
    finalize(bridge, parent, [row], trace("LC50 1920 mg/m3 (大鼠吸入 4h)"))
    item = deepcopy(parent["items"][0])
    item["rejudges"] = [{"batch_id": parent["batch_id"], "record_key": item["key"], "request_id": "test"}]
    assert missing_prior_exposure(bridge, item, "")
    assert missing_prior_exposure(bridge, item, "LC50 3 mg/L vapor 4 h")
    assert not missing_prior_exposure(bridge, item, "LC50 1.92 mg/L vapor 4 h")


def test_targeted_repair_once_and_no_category_change(prepared):
    from workbuddy_evidence import complete_evidence
    bridge, state, engine = prepared
    row = model_row(state, "高毒类", verified_name=NAME, verified_cas="1750-12-5")
    calls = []

    def repair(subset, extra):
        calls.append(len(subset["items"]))
        assert "吸入相态" in extra
        return [model_row(state, "异味", verified_name=NAME, verified_cas="1750-12-5")], {}, trace()

    rows, meta = complete_evidence(bridge, state, [row], trace(), repair, targeted=True)
    assert calls == [1] and meta["evidence_repair_rows"] == 1
    assert rows[0]["物化特性类别"] == "需人工复核"
    assert complete_evidence(bridge, state, [row], trace(), repair, targeted=True)[0] == rows
    assert calls == [1]
    assert finalize(bridge, state, rows, trace())[0]["物化特性类别"] == "需人工复核"


def test_targeted_repair_requires_rule_proof(prepared):
    from workbuddy_evidence import complete_evidence
    bridge, state, _ = prepared
    row = model_row(state, "高毒类", verified_name=NAME, verified_cas="1750-12-5")
    quote = "oral LD50 20 mg/kg"
    corrected = model_row(state, "高毒类", verified_name=NAME, verified_cas="1750-12-5",
                          rule_facts=[{"source_url": URL, "quote": quote}])
    rows, meta = complete_evidence(bridge, state, [row], trace(),
                                   lambda *_: ([corrected], {}, trace(quote)), targeted=True)
    assert meta["evidence_repair_rows"] == 1
    assert rows[0]["物化特性类别"] == "高毒类"
    assert finalize(bridge, state, rows, trace() + trace(quote))[0]["物化特性类别"] == "高毒类"


def enable_write_first(state):
    state.update(dispatch_mode="headless", require_query_verification=False, model_solution_judgment=True,
                 adopt_explicit_model_category=True, targeted_evidence_repair=True)
    state["items"][0]["model_solution_judgment"] = True


@pytest.mark.parametrize("proposal,expected,conflict,reusable", [
    ("刺激性", "刺激性", False, 1),
    ("需人工复核", "未知类", False, 0),
    ("高毒类", "高毒类", True, 0),
    ("普通类", "异味", True, 0),
])
def test_write_first_failed_repair_saves_but_holds_library(prepared, proposal, expected, conflict, reusable):
    from workbuddy_evidence import complete_evidence
    from reagent_memory import ReagentMemory
    bridge, state, _ = prepared
    enable_write_first(state)
    item = state["items"][0]
    row = model_row(state, proposal, status="input_only", searched=False, source_url="",
                    verification_basis="model_knowledge")
    if conflict:
        row = model_row(state, proposal, verified_name=NAME, verified_cas="1750-12-5")
    receipts = trace() if conflict else []
    calls = []

    def timeout(*args):
        calls.append(1)
        raise TimeoutError("模拟补查超时")

    for _ in range(2):
        rows, _ = complete_evidence(bridge, state, [row], receipts, timeout, targeted=True)
    assert calls == [1]
    final = finalize(bridge, state, rows, receipts)
    freeze_and_publish_headless_result(bridge, state, final)
    record = dict(item["input"], _erp_parent_state="wait", 物化特性="")
    writes = []

    def save(key, category, *args):
        writes.append((key, category))
        return SimpleNamespace(saved=True, verified=True, detail="模拟回读")

    memory = ReagentMemory(bridge.root_dir)
    client = SimpleNamespace(
        fetch_reagent_detail=lambda _: [record],
        save_physicochemical_property_by_id=save,
        generate_reagent_library_by_id=lambda _rid, _ident, _cat: {"status": "created_verified", "detail": "模拟入库"},
    )
    bridge.process(state, client, memory, dry_run=False, generate_library=True)
    assert writes == [("1", expected)]
    assert item["status"] == "saved" and item["model_adopted_unverified"] and item["library"]["status"] == "created_verified"
    saved = memory.find_any(raw_name=NAME)
    assert saved["reusable"] == reusable and bool(saved["conflict"]) == conflict


def test_write_first_repair_can_disprove_initial_proposal(prepared):
    from workbuddy_evidence import complete_evidence
    bridge, state, _ = prepared
    enable_write_first(state)
    fields = dict(verified_name=NAME, verified_cas="1750-12-5")
    row = model_row(state, "强反应性", **fields)
    quote = "oral LD50 20 mg/kg"
    corrected = model_row(state, "高毒类", **fields, rule_facts=[{"source_url": URL, "quote": quote}])
    rows, _ = complete_evidence(bridge, state, [row], trace(),
                                lambda *_: ([corrected], {}, trace(quote)), targeted=True)
    assert finalize(bridge, state, rows, trace() + trace(quote))[0]["物化特性类别"] == "高毒类"
    audit = json.loads((bridge.batch_path(state) / "rule_decisions.json").read_bytes())
    assert not audit["decisions"][0]["model_adoption"]["pending"]


def test_write_first_new_unverified_answer_replaces_placeholder(prepared):
    from workbuddy_evidence import complete_evidence
    bridge, state, _ = prepared
    enable_write_first(state)
    fields = dict(status="input_only", searched=False, source_url="", verification_basis="model_knowledge")
    initial = model_row(state, "需人工复核", **fields)
    corrected = model_row(state, "刺激性", **fields)
    rows, _ = complete_evidence(bridge, state, [initial], [], lambda *_: ([corrected], {}, []), targeted=True)
    assert finalize(bridge, state, rows)[0]["物化特性类别"] == "刺激性"
    audit = json.loads((bridge.batch_path(state) / "rule_decisions.json").read_bytes())
    assert audit["decisions"][0]["model_adoption"]["pending"]


def test_write_first_rule_fact_wins_without_repair(prepared):
    from workbuddy_evidence import complete_evidence
    bridge, state, _ = prepared
    enable_write_first(state)
    quote = "oral LD50 20 mg/kg"
    row = model_row(state, "普通类", verified_name=NAME, verified_cas="1750-12-5",
                    rule_facts=[{"source_url": URL, "quote": quote}])
    rows, _ = complete_evidence(bridge, state, [row], trace(quote), lambda *_: pytest.fail("unexpected repair"),
                                targeted=True)
    assert finalize(bridge, state, rows, trace(quote))[0]["物化特性类别"] == "高毒类"
    audit = json.loads((bridge.batch_path(state) / "rule_decisions.json").read_bytes())
    assert not audit["decisions"][0]["model_adoption"]["pending"]


def test_write_first_name_exemption_does_not_clear_higher_hazard(prepared):
    from workbuddy_decision import arbitrate
    bridge, state, engine = prepared
    item = state["items"][0]
    item["name_rule_plan"] = dict(identity_check_exempt=True, final_category="普通类")
    row = model_row(state, "刺激性")
    result = dict(row, 物化特性类别="需人工复核")
    entry = dict(decision_origin="higher_model_hazard_without_rule_proof",
                 rule_result={"final_category": "普通类"}, accepted_facts=[])
    arbitrate(engine, item, result, entry, row, bridge.settings)
    assert result["物化特性类别"] == "刺激性"
    assert entry["model_adoption"]["conflict"] and entry["model_adoption"]["pending"]


def test_saved_list_audit_checks_frozen_class_and_digest(prepared):
    from workbuddy_decision import saved_list_block
    bridge, state, _ = prepared
    finalize(bridge, state, [model_row(state)], trace())
    state["items"][0].update(status="saved", erp_category="普通类")
    assert saved_list_block(bridge, [state], "SJ001")
    assert not saved_list_block(bridge, [state], "SJ002")
    state["items"][0]["erp_category"] = "异味"
    assert not saved_list_block(bridge, [state], "SJ001")
    (bridge.batch_path(state) / "rule_decisions.json").write_text("{}")
    with pytest.raises(ValueError, match="摘要"):
        saved_list_block(bridge, [state], "SJ001")


def test_batch_reuses_only_identical_results_with_independent_ids(prepared, monkeypatch):
    import workbuddy_decision as wd
    bridge, state, _ = prepared
    state["model_solution_judgment"] = True
    rows = [model_row(state)]
    for k in ("2", "3", "4"):
        item = deepcopy(state["items"][0])
        item["key"] = k
        item["reused_model_record"] = rows[0]["记录ID"]
        item["input"].update({"序号": k, "_erp_record_id": k})
        if k == "3":
            item["input"]["desc"] = "浓度不同"
        state["items"].append(item)
        rows.append({**rows[0], "记录ID": k})
    rows[-1]["判断依据"] += "另一份证据"
    calls = []
    original = wd.classify
    def counted(engine, item, *args, **kwargs):
        calls.append(item["key"])
        return original(engine, item, *args, **kwargs)
    monkeypatch.setattr(wd, "classify", counted)
    final = finalize(bridge, state, rows, trace())
    assert calls == [rows[0]["记录ID"], "3", "4"]
    assert [r["记录ID"] for r in final] == [r["记录ID"] for r in rows]
    audit = json.loads((bridge.batch_path(state) / "rule_decisions.json").read_text(encoding="utf8"))
    assert [r["record_id"] for r in audit["decisions"]] == [r["记录ID"] for r in rows]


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


@pytest.mark.parametrize(("source_name", "accept_facts"), [
    ("样品五水合物", True),
    ("样品三水合物", False),
    ("无水样品", False),
])
def test_hydrate_policy_only_uses_facts_from_matching_form(prepared, source_name, accept_facts):
    from rule_engine import Rule
    from workbuddy_sources import _record

    bridge, state, engine = prepared
    if not any(r.rule_id == "BUS-HYDRATE-REFERENCE-001" for r in engine.rules):
        engine.rules.append(Rule("普通类", "", "", ("hydrate",), (),
                                 rule_id="BUS-HYDRATE-REFERENCE-001", match_type="business_policy"))
    item = state["items"][0]
    item["input"]["试剂名称"] = "样品五水合物"
    item["input"]["CAS号"] = ""
    row = model_row(state, "刺激性", verified_name=source_name, verified_cas="64-17-5")
    source = _record(URL, source_name, "CAS 64-17-5 大鼠经口 LD50:120mg/kg")
    _, audit = classify(engine, item, row, [], bridge.settings, source_records=[source],
                        require_query_verification=False)
    assert bool(audit["accepted_facts"]) is accept_facts


def test_higher_model_hazard_without_rule_facts_is_not_silently_downgraded(prepared):
    bridge,state,engine=prepared
    final,audit=classify(engine,state["items"][0],model_row(state,"高毒类"),trace(),bridge.settings)
    assert final["物化特性类别"] == "需人工复核"
    assert audit["decision_origin"] == "higher_model_hazard_without_rule_proof"


def test_rule_manual_review_cannot_be_cleared_by_model_ordinary(prepared, monkeypatch):
    bridge,state,engine=prepared
    monkeypatch.setattr(engine, "manual_review_categories", engine.manual_review_categories | {"异味"})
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


@pytest.mark.parametrize("mode,cas,rule,expected", [
    ("headless", "", "BUS-NOR-KNOWN-NOMATCH-001", "普通类"),
    ("headless", "", "T-FLA-001", "需人工复核"),
    ("headless", "64-17-5", "BUS-NOR-KNOWN-NOMATCH-001", "需人工复核"),
    ("desktop", "", "BUS-NOR-KNOWN-NOMATCH-001", "需人工复核"),
])
def test_candidate_categories_without_identity_checks(prepared, mode, cas, rule, expected):
    from workbuddy_decision import candidate_rule_categories
    from workbuddy_identity import identity_result_issue

    bridge, state, engine = prepared
    state.update(dispatch_mode=mode, require_query_verification=False)
    assert "名称、CAS和来源仅按实际掌握情况提供" in build_headless_prompt(state, bridge.batch_path(state))
    item = state["items"][0]
    item["input"].update({"试剂名称": "甲样品", "CAS号": cas})
    row = model_row(state, "需人工复核", status="category_consensus", searched=False, source_url="",
                    candidate_scope={"basis": "identity_alternatives", "complete": True},
                    candidates=[dict(category="普通类", all_rules_checked=True, rule_ids=[r])
                                for r in ["BUS-NOR-KNOWN-NOMATCH-001", rule]])
    [final] = finalize(bridge, state, [row])
    assert final["物化特性类别"] == expected
    if expected == "普通类":
        rules = candidate_rule_categories(engine)
        assert "未逐项核实身份" in final["判断依据"]
        assert not identity_result_issue(item["input"], expected, final["判断依据"],
                                         rule_ids=rules, require_query_verification=False)
        assert identity_result_issue(item["input"], expected, final["判断依据"], rule_ids=rules)


def test_unknown_identity_fragments_do_not_inherit_mercapto_hazard(prepared):
    bridge,state,engine=prepared
    row=model_row(state,"未知类",status="unresolved",source_url="",searched=False)
    final,audit=classify(engine,state["items"][0],row,[],bridge.settings)
    assert final["物化特性类别"] == "未知类"
    assert audit["decision_origin"] == "llm_fallback"


def test_model_primary_retry_can_keep_clear_model_category(prepared):
    bridge, state, engine = prepared
    item = state["items"][0]
    item["rejudges"] = [{"batch_id": "prior"}]
    row = model_row(state, "普通类", status="input_only", source_url="",
                    searched=False, verification_basis="model_knowledge")
    result, entry = classify(engine, item, row, [], bridge.settings,
                             require_query_verification=False)
    assert result["物化特性类别"] == "需人工复核"
    assert entry["decision_origin"] == "rejudgment_missing_proof"
    item["model_solution_judgment"] = True
    result, entry = classify(engine, item, row, [], bridge.settings,
                             require_query_verification=False)
    assert result["物化特性类别"] == "普通类"
    assert entry["decision_origin"] == "llm_fallback"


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
