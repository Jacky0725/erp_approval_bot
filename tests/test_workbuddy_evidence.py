from copy import deepcopy
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from workbuddy_evidence import complete_evidence, initial_checkpoint, evidence_issue, web_trace
from workbuddy_identity import identity_result_issue
from task_control import SafeStop


def basis(*, status="verified", searched=False, url="", **extra):
    return "身份核验：" + json.dumps(dict(status=status, searched=searched, source_url=url,
        reason="仅ERP名称和CAS，未查询网页", **extra), ensure_ascii=False) + "\n原分类待核查。"


@pytest.fixture
def setup(tmp_path):
    state = {"batch_id": "test", "items": [{"key": str(n), "input": {"试剂名称": "乙醇", "CAS号": "64-17-5"}}
                                             for n in range(2)]}
    rows = [{"记录ID": item["key"], "物化特性类别": "普通类", "判断依据": basis()} for item in state["items"]]
    saves = []
    bridge = SimpleNamespace(batch_path=lambda state: tmp_path, save=lambda state: saves.append(deepcopy(state)),
                             _replace_checkpoint=lambda a, b: a.replace(b), audit=SimpleNamespace(info=lambda text: None))
    return bridge, state, rows


def test_missing_input_evidence_gets_one_group_but_individual_reclassification(setup):
    bridge, state, rows = setup
    calls = []
    def query(subset, extra):
        calls.append(extra)
        assert len(subset["items"]) == 2 and extra.count('CAS:64-17-5') == 1
        result = [{**row, "物化特性类别": "易燃类", "判断依据": basis(searched=True, url="https://source.test/ethanol")}
                  for row in rows]
        return result, {"duration_ms": 10}, [{"tool": "WebSearch", "output": "CAS 64-17-5 https://source.test/ethanol"}]
    result, metadata = complete_evidence(bridge, state, rows, [], query)
    assert all(row["物化特性类别"] == "易燃类" for row in result)
    assert state["evidence_repair"]["attempts"] == 1
    assert initial_checkpoint(bridge, state)[0] == rows
    again, _ = complete_evidence(bridge, state, rows, [], query)
    assert result == again and len(calls) == 1


def test_existing_real_evidence_never_causes_repeated_query(setup):
    bridge, state, rows = setup
    for row in rows:
        row["判断依据"] = basis(searched=True, url="https://source.test/ethanol")
    trace = [{"tool": "WebSearch", "output": "https://source.test/ethanol CAS64-17-5"}]
    result, metadata = complete_evidence(bridge, state, rows, trace, lambda *args: pytest.fail("already evidenced"))
    assert result == rows and metadata["evidence_repair_count"] == 0


def test_rule_first_unknown_label_is_not_sent_for_extra_lookup_even_if_model_misses_it(setup):
    bridge, state, rows = setup
    state["rule_first_version"] = "rule-first-20261204-v1"
    for item in state["items"]:
        item["input"]["试剂名称"] = "标签不清"
    result, meta = complete_evidence(bridge, state, rows, [], lambda *args: pytest.fail("local unknown needs no query"))
    assert result == rows and meta["evidence_repair_count"] == 0


def test_explicit_unknown_names_do_not_trigger_evidence_search(setup):
    bridge, state, rows = setup
    for item, row, name in zip(state["items"], rows, ["未知白色粉末(可能是某种盐类)", "未知绿色固体粉末"]):
        item["input"].update({"试剂名称": name, "CAS号": ""})
        row.update({"物化特性类别": "未知类", "判断依据": basis(status="input_only", verification_basis="erp_input")})
    result, metadata = complete_evidence(bridge, state, rows, [], lambda *args: pytest.fail("local unknown-name rule needs no search"))
    assert result == rows and metadata["evidence_repair_count"] == 0
    assert all(identity_result_issue(item["input"], row["物化特性类别"], row["判断依据"]) == ""
               for item, row in zip(state["items"], result))


def test_first_pass_web_results_are_forwarded_to_recover_missing_link(setup):
    bridge, state, rows = setup
    trace = [{"tool": "WebSearch", "output": "https://source.test/ethanol CAS64-17-5"}]
    def query(subset, extra):
        assert "previous_web_trace" in extra and trace[0]["output"] in extra
        return [{**row, "判断依据": basis(searched=True, url="https://source.test/ethanol")} for row in rows], {}, []
    result, _ = complete_evidence(bridge, state, rows, trace, query)
    assert all(row["物化特性类别"] == "普通类" for row in result)


@pytest.mark.parametrize("failure", ["timeout", "missing", "fake_search", "bad_range"])
def test_repair_failures_do_not_become_erp_candidates(setup, failure):
    bridge, state, rows = setup
    def query(subset, extra):
        if failure == "timeout": raise TimeoutError("source unavailable")
        if failure == "bad_range": return rows[:1], {}, []
        if failure == "fake_search":
            return [{**row, "判断依据": basis(searched=True, url="https://fabricated.test/ethanol")} for row in rows], {}, []
        return rows, {}, []
    result, _ = complete_evidence(bridge, state, rows, [], query)
    assert all(row["物化特性类别"] == "需人工复核" for row in result)
    assert state["evidence_repair"]["result_sha256"]
    assert all(identity_result_issue(state["items"][0]["input"], row["物化特性类别"], row["判断依据"]) for row in result)


def test_stopping_repair_preserves_intent_and_never_replays_automatically(setup):
    bridge, state, rows = setup
    def query(*args): raise SafeStop("user stopped")
    with pytest.raises(SafeStop): complete_evidence(bridge, state, rows, [], query)
    assert state["evidence_repair"]["phase"] == "running"
    result, _ = complete_evidence(bridge, state, rows, [], lambda *args: pytest.fail("no replay"))
    assert state["evidence_repair"]["phase"] == "interrupted"
    assert all(row["物化特性类别"] == "需人工复核" for row in result)


def test_local_reference_needs_actual_local_identity():
    text = basis(source_ref="local_identity", verification_basis="verified_local")
    assert evidence_issue(text, {"source_url": "https://source.test/ethanol"}) == ""
    assert identity_result_issue({}, "普通类", text)
    assert not identity_result_issue({}, "普通类", text, {"source_url": "https://source.test/ethanol"})


def test_web_trace_does_not_capture_read_or_credentials_outputs():
    events = [{"type": "function_call_result", "name": "Read", "status": "completed", "output": "secret-placeholder"},
              {"type": "function_call_result", "name": "WebSearch", "status": "completed", "output": "https://source.test/ethanol"}]
    trace = web_trace(events)
    assert "secret-placeholder" not in json.dumps(trace)
    assert "https://source.test/ethanol" in json.dumps(trace)


def test_untraced_initial_search_claim_is_not_accepted_without_completion(setup):
    bridge, state, rows = setup
    for row in rows:
        row["判断依据"] = basis(searched=True, url="https://fabricated.test/ethanol")
    calls = []
    def query(subset, extra):
        calls.append(subset)
        return rows, {}, []
    result, _ = complete_evidence(bridge, state, rows, [], query)
    assert len(calls) == 1
    assert all(row["物化特性类别"] == "需人工复核" for row in result)


def test_disabling_completion_does_not_disable_evidence_validation(setup):
    bridge, state, rows = setup
    result, _ = complete_evidence(bridge, state, rows, [], lambda *args: pytest.fail("disabled"), enabled=False)
    assert all(row["物化特性类别"] == "需人工复核" for row in result)
