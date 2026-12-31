from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pandas as pd
from openpyxl import load_workbook
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from workbuddy_bridge import RESULT_COLUMNS, WorkBuddyBridge
from reagent_memory import ReagentMemory
from reagent_name_rules import name_identity_hold_reason


@pytest.fixture
def bridge(tmp_path):
    (tmp_path / "config").mkdir()
    # Rule payload is opaque to the bridge, not parsed as decision logic.
    (tmp_path / "config" / "rules_structured.xlsx").write_bytes(b"rule snapshot")
    return WorkBuddyBridge(tmp_path, {})


def records(count=2):
    return [{"清单号": "SJ001", "_erp_record_id": str(i), "_erp_parent_state": "wait", "试剂名称": f"样品{i}", "CAS号": "", "序号": str(i), "物化特性": "-"} for i in range(1, count + 1)]


def test_category_conflict_requires_explicit_request_under_a_new_rule_version(bridge):
    state = bridge.prepare(records(1))
    state["status"] = "review_pending"
    item = state["items"][0]
    item.update(status="review", error_code="REJUDGMENT_CATEGORY_CONFLICT")
    bridge.save(state)
    with pytest.raises(ValueError, match="同版规则"):
        bridge.request_review_rejudgment(state["batch_id"], [item["key"]], "复核")
    bridge.rules_path().write_bytes(b"updated rule snapshot")
    assert bridge.prepare(records(1)) is None
    bridge.request_review_rejudgment(state["batch_id"], [item["key"]], "按新版规则复核")
    new = bridge.prepare(records(1))
    assert new["items"][0]["rejudges"][0]["batch_id"] == state["batch_id"]


def results(bridge, state, category="普通类"):
    rows = [{"批次ID": state["batch_id"], "记录ID": i["key"], "试剂名称": i["input"]["试剂名称"], "物化特性类别": category, "判断依据": "依据本批规则"} for i in state["items"]]
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    return rows


class Client:
    def __init__(self, source):
        self.records = deepcopy(source)
        self.writes = []
        self.fail = False
        self.unknown = False

    def fetch_reagent_detail(self, number):
        return deepcopy(self.records)

    def save_physicochemical_property_by_id(self, key, target, identity, record):
        self.writes.append(key)
        if self.fail:
            return SimpleNamespace(saved=False, verified=False, detail="ERP category is not available through JSON-RPC: 普通类")
        next(i for i in self.records if i["_erp_record_id"] == key)["物化特性"] = target
        if self.unknown:
            raise TimeoutError("response lost")
        return SimpleNamespace(saved=True, verified=True, detail="saved and verified")


@pytest.mark.parametrize("basis", ["model_knowledge", "erp_input+model_knowledge", "model_knowledge+erp_input"])
@pytest.mark.parametrize("mode,allow_write", [("headless", True), ("desktop", False)])
@pytest.mark.parametrize("searched", [False, True])
def test_query_verification_switch_only_applies_to_new_headless_batches(bridge, mode, allow_write, basis, searched):
    bridge.config["headless"] = {"require_query_verification": False}
    source = records(1)
    state = bridge.prepare(source)
    assert state["require_query_verification"] is False
    state["dispatch_mode"] = mode
    rows = results(bridge, state)
    rows[0]["判断依据"] = "身份核验：" + json.dumps({"status": "input_only", "reason": "仅依据模型知识",
        "searched": searched, "source_url": "", "verification_basis": basis}, ensure_ascii=False)
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert client.writes == (["1"] if allow_write else [])
    assert state["items"][0]["status"] == ("saved" if allow_write else "review")


@pytest.mark.parametrize("extra", [
    {"source_url": "https://example.org/ref"}, {"verified_name": "样品"},
    {"verified_cas": "64-17-5"}, {"source_ref": "local_identity"},
    {"verification_basis": "erp_input+insufficient"},
    {"status": "verified", "source_url": "https://example.org/ref"},
])
def test_combined_input_basis_cannot_claim_verification(extra):
    from workbuddy_identity import identity_result_issue
    assessment = {"status": "input_only", "reason": "仅按输入和模型知识判定", "searched": False,
                  "source_url": "", "verification_basis": "erp_input+model_knowledge", **extra}
    assert identity_result_issue(records(1)[0], "普通类", "身份核验：" + json.dumps(assessment),
                                 require_query_verification=False)


@pytest.mark.parametrize("peer, conflict", [("刺激性", True), ("普通类", False)])
def test_preview_peer_category_matches_write_guard(bridge, capsys, peer, conflict):
    source = records(1)
    source[0]["_workbuddy_existing_peer_category"] = peer
    state = bridge.prepare(source)
    results(bridge, state)
    bridge.process(state, None, None, dry_run=True)
    assert ("冲突未解除则不写 ERP" in capsys.readouterr().out) == conflict
    client = Client(source + [{**source[0], "_erp_record_id": "2", "序号": "2", "物化特性": peer}])
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert client.writes == ([] if conflict else ["1"])
    if conflict:
        assert state["items"][0]["error_code"] == "DUPLICATE_CATEGORY_CONFLICT"


def test_prepare_limit_resume_and_duplicate_names(bridge):
    source = records(25)
    source[1]["试剂名称"] = source[0]["试剂名称"]
    state = bridge.prepare(source)
    assert len(state["items"]) == 20
    assert state["items"][0]["key"] != state["items"][1]["key"]
    assert bridge.prepare(source)["batch_id"] == state["batch_id"]
    assert (bridge.batch_path(state) / "rules.xlsx").read_bytes() == b"rule snapshot"


@pytest.mark.parametrize("library", [True, False])
def test_manual_choices_scoped_and_not_repeatable(bridge, monkeypatch, library):
    from workbuddy_manual import choices, save_choices
    from unittest.mock import Mock
    source = records(2)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    client.verify_physicochemical_property = Mock(return_value=True)
    client.generate_reagent_library_by_id = Mock(return_value={"status": "created_verified"})
    monkeypatch.setattr("workbuddy_manual.reconcile", Mock())
    row = dict(batch=state["batch_id"], key=state["items"][0]["key"], category="普通类")
    with pytest.raises(ValueError):
        choices(bridge, [row, row])
    with pytest.raises(ValueError):
        choices(bridge, [{**row, "category": "无效类别"}])
    client.records[0]["物化特性"] = "刺激性"
    save_choices(bridge, client, [row], library)
    assert not client.writes
    assert not client.generate_reagent_library_by_id.called
    client.records[0]["物化特性"] = "-"
    save_choices(bridge, client, [row], library)
    assert client.writes == ["1"]
    assert client.generate_reagent_library_by_id.call_count == int(library)
    with pytest.raises(ValueError):
        save_choices(bridge, client, [row], library)
    assert client.writes == ["1"]


def test_manual_save_skips_existing_category_and_continues_other_rows(bridge):
    from workbuddy_manual import save_choices

    source = records(2)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    bridge.process(state, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    client = Client(source)
    client.verify_physicochemical_property = lambda *_: True
    client.records[0]["物化特性"] = "普通类"
    rows = [dict(batch=state["batch_id"], key=i["key"], category="刺激性") for i in state["items"]]
    save_choices(bridge, client, rows, False)
    assert client.writes == ["2"]
    assert client.records[0]["物化特性"] == "普通类"
    assert client.records[1]["物化特性"] == "刺激性"


def test_manual_web_ticket_binds_library_and_selection(bridge, local_web_client, monkeypatch):
    import web_app
    from unittest.mock import Mock
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    bridge.process(state, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    monkeypatch.setattr(web_app, "ROOT_DIR", bridge.root_dir)
    settings = {"app": {"dry_run": True}, "workbuddy": {**bridge.config, "write_enabled": True}}
    monkeypatch.setattr(web_app, "load_settings", lambda: settings)
    monkeypatch.setenv("APP_DRY_RUN", "false")
    manager = Mock(running=False)
    manager.start.return_value = {"started": True}
    monkeypatch.setattr(web_app, "manager", manager)
    path = "/api/workbuddy/manual"
    row = dict(batch=state["batch_id"], key=state["items"][0]["key"], category="普通类")
    payload = {"rows": [row], "library": False}
    post = local_web_client.post
    assert post(path + "/prepare", json=payload).status_code == 403
    settings["app"]["dry_run"] = False
    ticket = post(path + "/prepare", json=payload).json()["ticket"]
    assert post(path, json={**payload, "ticket": ticket, "library": True}).status_code == 403
    payload["ticket"] = post(path + "/prepare", json=payload).json()["ticket"]
    assert post(path, json=payload).status_code == 200
    assert post(path, json=payload).status_code == 403
    manager.start.assert_called_once()
    assert manager.start.call_args.args[1]["AUTO_PASS"] == "false"


def test_manual_refresh_is_read_only_and_keeps_only_confirmed_pending(bridge, monkeypatch, local_web_client):
    import web_app
    import workbuddy_manual
    from browser_bot import BrowserBot
    from unittest.mock import Mock
    source = records(6)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    bridge.process(state, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    path = bridge.batch_path(state)
    original = (path / "state.json").read_bytes()
    monkeypatch.setattr(web_app, "ROOT_DIR", bridge.root_dir)
    monkeypatch.setattr(web_app, "load_settings", lambda: {})
    monkeypatch.setattr(web_app, "manager", SimpleNamespace(running=True))
    monkeypatch.setattr(BrowserBot, "run_after_login_capture", lambda self, png, html, callback: callback(None))
    statuses = [{"status": "list_approved"}, {"status": "erp_classified"},
                {"status": "identity_changed", "parent_state": "yes", "same_list": True},
                {"status": "query_error"}, {"status": "pending"},
                {"status": "identity_changed", "parent_state": "yes", "same_list": False}]
    observe = Mock(return_value={i["key"]: status for i, status in zip(state["items"], statuses)})
    monkeypatch.setattr(workbuddy_manual, "observe", observe)
    url = "/api/workbuddy/manual"
    initial = local_web_client.get(url).json()
    assert not initial["rows"] and len(initial["unchecked"]) == 6
    observe.assert_not_called()
    data = local_web_client.post(url + "/refresh").json()
    assert data["running"] and data["checked"] == 6
    assert [r["seq"] for r in data["rows"]] == ["5"]
    assert [r["seq"] for r in data["unchecked"]] == ["4", "6"]
    observe.assert_called_once()
    assert not (path / "erp_reconciliation.json").exists()
    assert (path / "state.json").read_bytes() == original
    assert local_web_client.post(url + "/prepare", json={"library": False, "rows": []}).status_code == 409
    observe.side_effect = RuntimeError("test")
    assert local_web_client.post(url + "/refresh").status_code == 503
    assert local_web_client.get(url).json()["rows"] == data["rows"]
    bridge.request_review_rejudgment(state["batch_id"], [state["items"][4]["key"]], "核对资料")
    queued = local_web_client.get(url).json()
    assert queued["queued"] == 1 and not queued["rows"]


def test_manual_unknown_write_blocks_retry(bridge):
    from workbuddy_manual import save_choices
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    client.unknown = True
    row = dict(batch=state["batch_id"], key=state["items"][0]["key"], category="普通类")
    with pytest.raises(TimeoutError):
        save_choices(bridge, client, [row], False)
    with pytest.raises(ValueError):
        save_choices(bridge, client, [row], False)
    assert client.writes == ["1"]


def test_web_batch_default_respects_accepted_sizes(monkeypatch):
    import web_app
    cfg = dict(batch_size=50, fixed_result_writer=True, accepted_batch_sizes=[20, 30, 50])
    monkeypatch.setattr(web_app, "load_settings", lambda: {"workbuddy": cfg})
    assert web_app.workbuddy_run_size({"action": "workbuddy_loop"}) == {
        "WORKBUDDY_BATCH_SIZE": "50", "WORKBUDDY_RESULT_TIMEOUT_SECONDS": "1500"}
    cfg["accepted_batch_sizes"] = [20, 30]
    assert web_app.workbuddy_run_size({"action": "workbuddy_loop"})["WORKBUDDY_BATCH_SIZE"] == "20"


def test_prepare_stops_reading_after_twenty_records(bridge):
    def source():
        yield from records(20)
        pytest.fail("prepared a batch but continued fetching later ERP records")
    assert len(bridge.prepare(source())["items"]) == 20


@pytest.mark.parametrize("corruption", ["missing", "duplicate", "foreign", "name", "formula", "headers"])
def test_corrupt_result_never_imported(bridge, corruption):
    state = bridge.prepare(records())
    rows = results(bridge, state)
    if corruption == "missing":
        rows.pop()
    elif corruption == "duplicate":
        rows[1] = rows[0]
    elif corruption == "foreign":
        rows[0]["批次ID"] = "another batch"
    elif corruption == "name":
        rows[0]["试剂名称"] = "changed"
    elif corruption == "formula":
        rows[0]["判断依据"] = "=1+1"
    columns = RESULT_COLUMNS if corruption != "headers" else RESULT_COLUMNS[::-1]
    pd.DataFrame(rows, columns=columns).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    with pytest.raises(ValueError):
        bridge.load_results(state)
    assert all("result" not in i for i in state["items"])


def test_reviewed_row_only_reconciles_after_explicit_confirmation_and_erp_readback(bridge):
    source = records(2)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    client = Client(source)
    library_calls = []
    client.generate_reagent_library_by_id = lambda key, *_: (
        library_calls.append(key) or {"status": "created_verified", "detail": "模拟回读"}
    )
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False, generate_library=True)
    assert state["status"] == "review_pending"
    item = state["items"][0]
    path = bridge.root_dir / "data" / "workbuddy_review_confirmations" / f"{state['batch_id']}.json"
    path.parent.mkdir()
    path.write_text(json.dumps({item["key"]: "普通类"}, ensure_ascii=False), encoding="utf-8")
    bridge.process(state, client, memory, dry_run=False)
    with pytest.raises(ValueError, match="人工保存类别未核对"):
        bridge.process(state, client, memory, dry_run=False, confirm_reviews=True)
    assert not client.writes and not library_calls
    bridge.rules_path().write_bytes(b"new formal rules")
    client.records[0]["物化特性"] = "普通类"
    bridge.process(state, client, memory, dry_run=False, confirm_reviews=True)
    bridge.process(state, client, memory, dry_run=False, confirm_reviews=True)
    assert state["status"] == "review_pending"
    assert item["result"]["物化特性类别"] == "需人工复核"
    assert item["operator_confirmed_category"] == "普通类"
    assert state["items"][1]["status"] == "review"
    assert library_calls == ["1"] and not client.writes


def test_unchanged_review_is_not_rebatched_after_rule_change(bridge):
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    bridge.process(state, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    bridge.rules_path().write_bytes(b"new rules")
    assert bridge.prepare(source) is None


@pytest.mark.parametrize("field,value", [("试剂名称", "1-溴-4-异丁基苯"), ("CAS号", "2051-99-2"),
                                        ("type", "40%"), ("desc", "水溶液")])
def test_corrected_review_is_rejudged_once_with_original_audit_preserved(bridge, field, value, capsys):
    source = records(2)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    bridge.process(state, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    original = (bridge.batch_path(state) / "state.json").read_bytes()
    source[0][field] = value
    updated = bridge.prepare(source)
    assert len(updated["items"]) == 1
    item = updated["items"][0]
    assert item["input"][field] == value
    assert item["rejudges"] == [{"batch_id": state["batch_id"], "record_key": state["items"][0]["key"]}]
    assert (bridge.batch_path(state) / "state.json").read_bytes() == original
    assert bridge.prepare(source)["batch_id"] == updated["batch_id"]
    bridge.report_pending_reviews({"SJ001"})
    assert "[workbuddy review_pending] 1" in capsys.readouterr().out
    client = Client(source)
    results(bridge, updated)
    bridge.process(updated, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert client.writes == ["1"]
    assert bridge.prepare(client.records) is None


@pytest.mark.parametrize("change", ["sequence", "classified", "attempted", "library", "conflict", "held"])
def test_review_rejudgment_does_not_bypass_other_guards(bridge, change):
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    bridge.process(state, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    source[0]["试剂名称"] = "修正名称"
    if change == "sequence":
        source[0]["试剂名称"] = state["items"][0]["input"]["试剂名称"]
        source[0]["序号"] = "99"
    elif change == "classified": source[0]["物化特性"] = "普通类"
    elif change == "attempted": state["items"][0]["attempts"] = 1
    elif change == "library": state["items"][0]["library"] = {"status": "sending"}
    elif change == "conflict": state["items"][0]["error_code"] = "DUPLICATE_CATEGORY_CONFLICT"
    elif change == "held":
        state["status"] = "superseded_failed"
        state["operator_disposition"] = {"reason": "operator_closed_uncertain_dispatch_without_replay"}
    bridge.save(state)
    assert bridge.prepare(source) is None


def test_rejudgment_blocks_submission_until_new_result_is_saved(bridge):
    from workbuddy_autopass import WorkBuddyAutoPass

    source = records(1)
    old = bridge.prepare(source)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    source[0]["试剂名称"] = "2,4,6-三硝基苯甲酸"
    updated = bridge.prepare(source)
    client = Client(source)
    bot = SimpleNamespace(root_dir=bridge.root_dir, settings={}, approval_write_mode=lambda: "multi_page",
                          current_list_has_manual_review_item=lambda number: (False, ""))
    service = WorkBuddyAutoPass(bot, bridge, client, None)
    assert service.local_block("SJ001")
    results(bridge, updated)
    bridge.process(updated, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert service.local_block("SJ001") == ""
    saved_old = next(batch for batch in bridge.batches() if batch["batch_id"] == old["batch_id"])
    assert saved_old["items"][0]["status"] == "review"


def test_new_review_after_correction_is_not_reissued_unchanged(bridge, capsys):
    source = records(1)
    memory = ReagentMemory(bridge.root_dir)
    old = bridge.prepare(source)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), memory, dry_run=False)
    source[0]["试剂名称"] = "修正后仍需核实的名称"
    updated = bridge.prepare(source)
    results(bridge, updated, "需人工复核")
    bridge.process(updated, Client(source), memory, dry_run=False)
    assert bridge.prepare(source) is None
    bridge.report_pending_reviews({"SJ001"})
    assert "[workbuddy review_pending] 1" in capsys.readouterr().out


def test_corrected_review_cannot_bypass_an_inflight_batch_on_other_rule_version(bridge):
    source = records(1)
    old = bridge.prepare(source)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    source[0]["试剂名称"] = "修正一次"
    inflight = bridge.prepare(source)
    inflight["dispatch_state"] = "submitted"
    bridge.save(inflight)
    bridge.rules_path().write_bytes(b"updated rules")
    source[0]["试剂名称"] = "再次修正"
    assert bridge.prepare(source) is None


def test_model_review_does_not_hide_an_uncertain_library_write(bridge):
    source = records(2)
    state = bridge.prepare(source)
    rows = results(bridge, state)
    rows[1]["物化特性类别"] = "需人工复核"
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    client = Client(source)
    calls = []

    def generate(key, *_):
        calls.append(key)
        raise TimeoutError("试剂库请求响应丢失")

    client.generate_reagent_library_by_id = generate
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False, generate_library=True)
    bridge.process(state, client, memory, dry_run=False)
    assert state["status"] == "needs_attention"
    assert state["items"][0]["library"]["status"] == "failed"
    assert state["items"][1]["status"] == "review"
    assert calls == client.writes == ["1"]
    with pytest.raises(RuntimeError, match="1 条写入或入库待核对"):
        bridge.require_safe_continuation(state, {"SJ001"})


def test_dry_run_never_writes_memory_or_erp(bridge):
    source = records()
    state = bridge.prepare(source)
    results(bridge, state)
    client = Client(source)
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory)
    assert not client.writes
    assert not memory.path.exists()
    assert (bridge.batch_path(state) / "result.xlsx").exists()


def test_success_stores_provenance_and_cleans_only_result(bridge):
    source = records()
    state = bridge.prepare(source)
    results(bridge, state)
    memory = ReagentMemory(bridge.root_dir)
    client = Client(source)
    bridge.process(state, client, memory, dry_run=False)
    assert state["status"] == "completed"
    assert client.writes == ["1", "2"]
    assert not (bridge.batch_path(state) / "result.xlsx").exists()
    assert (bridge.batch_path(state) / "input.xlsx").exists()
    with sqlite3.connect(memory.path) as conn:
        rows = conn.execute("SELECT reusable, manual_verified, reason FROM reagent_memory").fetchall()
    assert len(rows) == 2
    assert all(r[0] == 1 and r[1] == 0 and "ERP同步=成功" in r[2] for r in rows)
    bridge.process(state, client, memory, dry_run=False)
    assert client.writes == ["1", "2"]


def test_unmapped_category_preserved_and_no_erp_write(bridge):
    source = records()
    state = bridge.prepare(source)
    results(bridge, state, "not an ERP category")
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert not client.writes
    assert all(i["error_code"] == "CATEGORY_MAPPING" for i in state["items"])
    assert (bridge.batch_path(state) / "result.xlsx").exists()


def test_response_lost_reconciles_without_duplicate_write(bridge):
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state)
    client = Client(source)
    client.unknown = True
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False)
    assert state["items"][0]["status"] == "failed"
    # Reload persisted state, as after worker/process restart.
    state = bridge.batches()[0]
    bridge.process(state, client, memory, dry_run=False)
    assert state["status"] == "completed"
    assert client.writes == ["1"]


def test_changed_erp_identity_or_property_never_overwritten(bridge):
    source = records()
    state = bridge.prepare(source)
    results(bridge, state)
    client = Client(source)
    client.records[0]["CAS号"] = "changed"
    client.records[1]["物化特性"] = "高毒类"
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert not client.writes
    assert {i["error_code"] for i in state["items"]} == {"IDENTITY_CHANGED", "PROPERTY_CHANGED"}


def test_retry_limit_and_erp_category_error(bridge):
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state)
    client = Client(source)
    client.fail = True
    memory = ReagentMemory(bridge.root_dir)
    for _ in range(3):
        bridge.process(state, client, memory, dry_run=False)
    assert len(client.writes) == 2
    assert state["items"][0]["error_code"] == "ERP_CATEGORY_UNAVAILABLE"
    assert (bridge.batch_path(state) / "result.xlsx").exists()


def test_result_mutation_after_import_blocked(bridge):
    state = bridge.prepare(records())
    results(bridge, state)
    bridge.load_results(state)
    path = bridge.batch_path(state) / "result.xlsx"
    workbook = load_workbook(path)
    workbook.active["D2"] = "高毒类"
    workbook.save(path)
    workbook.close()
    with pytest.raises(ValueError, match="发生变化"):
        bridge.load_results(state)


def test_model_memory_flags_conflict_without_overwriting_verified_decision(bridge):
    memory = ReagentMemory(bridge.root_dir)
    memory.add_record(raw_name="样品1", final_category="普通类", source="manual", manual_verified=True)
    old = memory.find_any(raw_name="样品1")
    state = bridge.prepare(records(1))
    results(bridge, state, "高毒类")
    bridge.load_results(state)
    item = state["items"][0]
    memory.record_workbuddy_result(state["batch_id"], item["key"], item["input"], item["result"])
    preserved = memory.find_by_id(old["id"])
    assert preserved["source"] == "manual"
    assert preserved["manual_verified"] == preserved["conflict"] == preserved["need_manual_review"] == 1
    assert preserved["reusable"] == 0
    assert preserved["final_category"] == "普通类"


def test_workbuddy_memory_reuses_decision_before_sync_and_preserves_conflicts(bridge):
    memory = ReagentMemory(bridge.root_dir)
    identity = {"试剂名称": "测试溶剂", "CAS号": ""}
    result = {"物化特性类别": "易燃类", "判断依据": "已核对"}
    memory.record_workbuddy_result("batch-a", "row-1", identity, result)
    pending = memory.find_any(raw_name="测试溶剂")
    assert pending["reusable"] == 1 and pending["need_manual_review"] == 0
    assert not memory.verified_batch_sources(["测试溶剂"])
    memory.record_workbuddy_result("batch-a", "row-1", identity, result, synced=True)
    saved = memory.find_any(raw_name="测试溶剂")
    assert saved["reusable"] == 1
    assert memory.lookup(raw_name="测试溶剂")["id"] == saved["id"]
    memory.record_workbuddy_result("batch-a", "row-1", identity, result)
    assert memory.find_by_id(saved["id"])["reusable"] == 1

    memory.record_workbuddy_result(
        "batch-b", "row-2", identity,
        {"物化特性类别": "普通类", "判断依据": "另一判定"}, synced=True,
    )
    assert memory.lookup(raw_name="测试溶剂") is None
    assert all(row["conflict"] == 1 and row["reusable"] == 0 and row["need_manual_review"] == 1
               for row in memory.list_records(limit=10))
    memory.record_workbuddy_result("batch-c", "row-3", identity, result, synced=True)
    assert memory.lookup(raw_name="测试溶剂") is None
    assert all(row["conflict"] == 1 and row["reusable"] == 0 for row in memory.list_records(limit=10))
    memory.deduplicate_conflicting_records()
    assert memory.count_records(conflict="1", reusable="0") == 2


def test_blocked_mapping_can_be_retried_after_mapping_fix(bridge):
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state, "测试别名")
    client = Client(source)
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False)
    assert state["items"][0]["status"] == "blocked"
    bridge.settings["reagent"] = {"physicochemical_property_aliases": {"测试别名": ["普通类"]}}
    bridge.process(state, client, memory, dry_run=False)
    assert state["status"] == "completed"
    assert client.writes == ["1"]


@pytest.mark.parametrize("parent_state", ["done", "", None])
def test_finished_or_unreadable_parent_cannot_be_written(bridge, parent_state):
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state)
    client = Client(source)
    if parent_state is None:
        client.records[0].pop("_erp_parent_state")
    else:
        client.records[0]["_erp_parent_state"] = parent_state
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert not client.writes
    assert state["items"][0]["error_code"] == "TASK_NOT_PENDING"


def test_modified_rules_rejected(bridge):
    state = bridge.prepare(records(1))
    results(bridge, state)
    (bridge.batch_path(state) / "rules.xlsx").write_bytes(b"changed")
    with pytest.raises(ValueError, match="规则快照"):
        bridge.load_results(state)


def test_os_lock_rejects_overlapping_worker(bridge):
    with bridge.exclusive():
        with pytest.raises(RuntimeError, match="另一个"):
            with bridge.exclusive():
                pytest.fail("concurrent worker acquired lock")
    with bridge.exclusive():
        pass


def test_project_prompt_only_sends_batch_directory(bridge):
    bridge.config["prompt_mode"] = "project"
    state = bridge.prepare(records(1))
    prompt = (bridge.batch_path(state) / "prompt.txt").read_text(encoding="utf-8")
    assert "WB-EXCEL-v1" in prompt and str(bridge.batch_path(state)) in prompt
    assert "判断依据" not in prompt and "rules.xlsx" not in prompt


def test_new_official_rules_block_old_results_before_memory_or_write(bridge):
    state = bridge.prepare(records(1))
    results(bridge, state)
    bridge.rules_path().write_bytes(b"new reviewed rules")
    with pytest.raises(ValueError, match="正式规则已更新"):
        bridge.process(state, object(), object(), dry_run=False)
    assert state["items"][0]["attempts"] == 0


def test_new_rules_allow_reclassification_without_deleting_old_batch(bridge):
    old = bridge.prepare(records(1))
    bridge.rules_path().write_bytes(b"new reviewed rules")
    new = bridge.prepare(records(1))
    assert new["batch_id"] != old["batch_id"]
    assert new["items"][0]["key"] == old["items"][0]["key"]
    assert (bridge.batch_path(old) / "state.json").exists()

@pytest.mark.parametrize('library_status',['created_verified','existing_unchanged','needs_confirmation','skipped_list_approved','unverified','failed'])
def test_library_state_is_separate_and_never_repeated(bridge,library_status):
    source=records(1)
    state=bridge.prepare(source)
    results(bridge,state)
    client=Client(source)
    calls=[]
    def generate(key,identity,category):
        calls.append(key)
        assert client.records[0]['物化特性']==category
        if library_status=='failed':raise TimeoutError('library response lost')
        return {'status':library_status,'detail':'business reason'}
    client.generate_reagent_library_by_id=generate
    memory=ReagentMemory(bridge.root_dir)
    bridge.process(state,client,memory,dry_run=False,generate_library=True)
    assert state['items'][0]['status']=='saved'
    assert state['items'][0]['library']['status']==library_status
    complete=library_status in {'created_verified','existing_unchanged','needs_confirmation','skipped_list_approved'}
    assert (state['status']=='completed')==complete
    assert (bridge.batch_path(state)/'result.xlsx').exists() == (not complete or library_status == 'skipped_list_approved')
    bridge.process(bridge.batches()[0],client,memory,dry_run=False,generate_library=False)
    assert calls==['1'] and client.writes==['1']
    if complete:
        bridge.require_safe_continuation(state, {"SJ001"})
    else:
        with pytest.raises(RuntimeError, match="待核对"):
            bridge.require_safe_continuation(state, {"SJ001"})


def test_saved_overwrite_prompt_from_old_run_can_continue_without_erp_calls(bridge):
    state = bridge.prepare(records(1))
    results(bridge, state)
    bridge.load_results(state)
    state.update(status="needs_attention", generate_library=True, pending_verification_count=1)
    state["items"][0].update(status="saved", library={"status": "needs_confirmation", "library_id": 8})
    bridge.save(state)
    bridge.process(state, object(), object(), dry_run=False, generate_library=True)
    bridge.require_safe_continuation(state, {"SJ001"})
    assert state["status"] == "completed"
    assert state["items"][0]["library"]["library_id"] == 8


def test_library_is_not_generated_when_category_save_fails(bridge):
    source=records(1);state=bridge.prepare(source);results(bridge,state)
    client=Client(source);client.fail=True
    client.generate_reagent_library_by_id=lambda *args:pytest.fail('not saved')
    bridge.process(state,client,ReagentMemory(bridge.root_dir),dry_run=False,generate_library=True)
    assert 'library' not in state['items'][0]


def test_match_checkpoint_prevents_repeat_and_dry_run_is_read_only(bridge):
    source=records(1);client=Client(source);calls=[]
    client.match_reagent_list=lambda number:calls.append(number) or {'changes':[],'records':deepcopy(source)}
    assert bridge.matched_records(client,'SJ001',dry_run=True)==source
    assert not calls
    bridge.matched_records(client,'SJ001',dry_run=False)
    bridge.matched_records(client,'SJ001',dry_run=False)
    assert calls==['SJ001']


@pytest.mark.parametrize("uncertain", [False, True])
def test_changed_line_ids_do_not_repeat_or_bypass_list_match(bridge, uncertain):
    source = records(1)
    client = Client(source)
    calls = []
    def match(number):
        calls.append(number)
        if uncertain:
            raise TimeoutError("response lost")
        return {"changes": [], "records": deepcopy(source)}
    client.match_reagent_list = match
    if uncertain:
        with pytest.raises(TimeoutError):
            bridge.matched_records(client, "SJ001", dry_run=False)
    else:
        bridge.matched_records(client, "SJ001", dry_run=False)
    client.records = records(2)
    if uncertain:
        with pytest.raises(RuntimeError, match="待核对"):
            bridge.matched_records(client, "SJ001", dry_run=False)
    else:
        assert len(bridge.matched_records(client, "SJ001", dry_run=False)) == 2
    assert calls == ["SJ001"]


@pytest.mark.parametrize("name", ["", "没写", "自制溶液"])
def test_invalid_name_does_not_skip_list_wide_match(bridge, name):
    source = records(2)
    source[0]["试剂名称"] = name
    client = Client(source)
    calls = []
    client.match_reagent_list = lambda number: calls.append(number) or {"changes": [], "records": deepcopy(source)}
    assert bridge.matched_records(client, "SJ001", dry_run=False) == source
    assert calls == ["SJ001"]


def test_clear_name_without_cas_can_still_match(bridge):
    source = records(1)
    source[0]["试剂名称"] = "乙醇"
    client = Client(source)
    client.match_reagent_list = lambda number: {"changes": [], "records": deepcopy(source)}
    assert bridge.matched_records(client, "SJ001", dry_run=False) == source


def test_prior_manual_review_does_not_skip_first_match(bridge):
    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    bridge.process(state, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    client = Client(source)
    calls = []
    client.match_reagent_list = lambda number: calls.append(number) or {"changes": [], "records": deepcopy(source)}
    bridge.matched_records(client, "SJ001", dry_run=False)
    bridge.matched_records(client, "SJ001", dry_run=False)
    assert calls == ["SJ001"]


@pytest.mark.parametrize("name", ["", "没写", "未知药品（白瓶红盖）", "名称残片"])
def test_unknown_sync_enables_category_reuse_without_cas(bridge, name):
    memory = ReagentMemory(bridge.root_dir)
    identity = {"试剂名称": name, "CAS号": "64-17-5"}
    result = {"物化特性类别": "未知类", "判断依据": "无法确认物质身份"}
    memory.record_workbuddy_result("unknown-batch", "1", identity, result, synced=True)
    memory.record_workbuddy_result("unknown-batch", "1", identity, result, synced=True)
    rows = memory.list_records(limit=10)
    assert len(rows) == 1 and rows[0]["reusable"] == 1 and rows[0]["need_manual_review"] == 0
    assert rows[0]["cas"] == ""
    assert memory.lookup(cas="64-17-5") is None


@pytest.mark.parametrize("name", ["未知药品（白瓶红盖）", "Lot#L2107277"])
def test_explicit_unknown_names_are_not_held_and_can_match(bridge, name):
    assert name_identity_hold_reason(name) == ""
    source = records(1)
    source[0]["试剂名称"] = name
    client = Client(source)
    calls = []
    client.match_reagent_list = lambda number: calls.append(number) or {"changes": [], "records": deepcopy(source)}
    bridge.matched_records(client, "SJ001", dry_run=False)
    assert calls == ["SJ001"]


def test_explicit_unknown_result_can_save_despite_identity_rule_in_basis(bridge):
    source = records(1)
    source[0]["试剂名称"] = "未知药品（白瓶红盖）"
    state = bridge.prepare(source)
    rows = results(bridge, state, "未知类")
    rows[0]["判断依据"] = "BUS-UNK-IDENTITY-COMPOSITION-001：无法确认物质身份，命中未知物名称规则。"
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert client.writes == ["1"]
    assert state["items"][0]["status"] == "saved"


@pytest.mark.parametrize("name", ["", "没写", "自制溶液", "不明溶液"])
def test_missing_or_unresolved_names_remain_held(name):
    assert name_identity_hold_reason(name)


@pytest.mark.parametrize("category,basis", [
    ("未知类", "名称残缺，无法唯一确认物质身份。"),
    ("普通类", "名称残缺，无法唯一确认物质身份。"),
    ("未知类", "按 BUS-UNK-IDENTITY-COMPOSITION-001 处理。"),
])
def test_model_unknown_is_exempt_while_ordinary_identity_doubts_stay_held(bridge, category, basis):
    source = records(2)
    source[0]["试剂名称"] = "3,3-三甲基-1-丙炔"
    state = bridge.prepare(source)
    rows = results(bridge, state)
    rows[0]["物化特性类别"] = category
    rows[0]["判断依据"] = basis
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert client.writes == (["1", "2"] if category == "未知类" else ["2"])
    assert state["items"][0]["status"] == ("saved" if category == "未知类" else "review")
    assert state["items"][1]["status"] == "saved"


def test_match_response_lost_is_not_repeated(bridge):
    client=Client(records(1));calls=[]
    def match(number):
        calls.append(number)
        raise TimeoutError('response lost')
    client.match_reagent_list=match
    with pytest.raises(TimeoutError):bridge.matched_records(client,'SJ001',dry_run=False)
    with pytest.raises(RuntimeError,match='待核对'):bridge.matched_records(client,'SJ001',dry_run=False)
    assert len(calls)==1


@pytest.mark.parametrize('state', ['reject', 'refuse', 'cancel', 'done'])
def test_returned_list_is_skipped_and_next_list_can_match(bridge, state):
    returned = records(1)
    returned[0]['_erp_parent_state'] = state
    pending = records(1)
    client = SimpleNamespace(fetch_reagent_detail=lambda n: returned if n == 'RETURNED' else pending)
    calls = []
    client.match_reagent_list = lambda n: calls.append(n) or {'changes': [], 'records': pending}
    assert bridge.matched_records(client, 'RETURNED', dry_run=False) == []
    assert bridge.matched_records(client, 'SJ001', dry_run=False) == pending
    assert calls == ['SJ001']


def test_return_between_reads_does_not_leave_unknown_match_checkpoint(bridge):
    from erp_api_client import ErpListNotPending
    client = Client(records(1))
    def match(number):
        raise ErpListNotPending('returned before RPC')
    client.match_reagent_list = match
    assert bridge.matched_records(client, 'SJ001', dry_run=False) == []
    assert json.loads((bridge.directory / 'erp_matches.json').read_text(encoding='utf-8')) == {}


@pytest.mark.parametrize('source', [[], [{}], [{'_erp_parent_state': 'wait'}, {'_erp_parent_state': 'reject'}]])
def test_invalid_list_state_still_stops_without_match_checkpoint(bridge, source):
    from erp_api_client import ErpApiUnsupported
    client = Client(source)
    client.match_reagent_list = lambda n: pytest.fail('must not match')
    with pytest.raises(ErpApiUnsupported):
        bridge.matched_records(client, 'SJ001', dry_run=False)
    assert not (bridge.directory / 'erp_matches.json').exists()


def test_match_read_failure_is_not_treated_as_finished_list(bridge):
    def fetch(number):
        raise TimeoutError('ERP unavailable')
    client = SimpleNamespace(fetch_reagent_detail=fetch)
    with pytest.raises(TimeoutError, match='ERP unavailable'):
        bridge.matched_records(client, 'SJ001', dry_run=False)
    assert not (bridge.directory / 'erp_matches.json').exists()


def test_unsent_stale_batch_retains_evidence_and_requeues_only_empty(bridge):
    source=records(2);state=bridge.prepare(source);client=Client(source)
    client.records[0]['物化特性']='普通类'
    assert bridge.reconcile_unsent_batch(state,client)
    assert state['status']=='superseded_before_dispatch'
    assert (bridge.batch_path(state)/'input.xlsx').exists()
    new=bridge.prepare(client.records)
    assert [i['input']['_erp_record_id'] for i in new['items']]==['2']


@pytest.mark.parametrize('dispatch',['sending','submitted'])
def test_sent_batch_is_never_superseded(bridge,dispatch):
    source=records(1);state=bridge.prepare(source);state['dispatch_state']=dispatch
    client=Client(source);client.records[0]['物化特性']='普通类'
    assert bridge.reconcile_unsent_batch(state,client) is False
    assert state['status']=='waiting_result'


def test_unsent_reconciliation_and_dispatch_share_one_erp_read(bridge):
    source = records(2)
    state = bridge.prepare(source)
    calls = []

    def fetch(number):
        calls.append(number)
        return source

    client = SimpleNamespace(fetch_reagent_detail=fetch)
    details = {}
    assert not bridge.reconcile_unsent_batch(state, client, details=details)
    assert bridge.check_before_dispatch(state, client, details=details) == []
    assert calls == ["SJ001"]

    state["dispatch_state"] = "sending"
    retry_details = {}
    assert not bridge.reconcile_unsent_batch(state, client, details=retry_details)
    assert bridge.check_before_dispatch(state, client, details=retry_details) == []
    assert calls == ["SJ001", "SJ001"]


def test_checkpoint_sharing_violation_retries_only_local_replace(bridge,monkeypatch):
    original=Path.replace;calls=[]
    def replace(path,target):
        calls.append(str(path))
        if len(calls)<3:raise PermissionError('sharing violation')
        return original(path,target)
    monkeypatch.setattr(Path,'replace',replace)
    monkeypatch.setattr('workbuddy_bridge.time.sleep',lambda duration:None)
    state=bridge.prepare(records(1))
    assert len(calls)==3 and bridge.batches()[0]['batch_id']==state['batch_id']


def test_checkpoint_permanent_access_error_is_bounded(bridge,monkeypatch):
    calls=[]
    def replace(path,target):
        calls.append(str(path));raise PermissionError('denied')
    monkeypatch.setattr(Path,'replace',replace)
    monkeypatch.setattr('workbuddy_bridge.time.sleep',lambda duration:None)
    with pytest.raises(PermissionError):bridge.prepare(records(1))
    assert len(calls)==6


@pytest.mark.parametrize('size',[30,40,50,100])
def test_larger_batches_round_trip_and_stop_at_configured_size(bridge,size):
    bridge.config['batch_size']=size
    def source():
        yield from records(size)
        pytest.fail('batch consumed more than the configured limit')
    state=bridge.prepare(source())
    assert len(state['items'])==size and state['batch_size_limit']==size
    results(bridge,state)
    bridge.config['batch_size']=20
    bridge.process(state,Client(records(size)),ReagentMemory(bridge.root_dir),dry_run=False)
    assert state['status']=='completed' and state['cleaned']
    assert len(state['items'])==size


@pytest.mark.parametrize('size',[0,-1,101,True,None,'30.5','bad'])
def test_invalid_batch_sizes_fail_explicitly(bridge,size):
    bridge.config['batch_size']=size
    with pytest.raises(ValueError,match='batch_size'):
        bridge.prepare(records(1))


def test_larger_batch_rejects_foreign_extra_row_before_any_write(bridge):
    bridge.config['batch_size']=30
    state=bridge.prepare(records(30));rows=results(bridge,state)
    rows.append({**rows[-1],'记录ID':'foreign'})
    pd.DataFrame(rows,columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state)/'result.xlsx',index=False)
    client=Client(records(30))
    with pytest.raises(ValueError):bridge.process(state,client,ReagentMemory(bridge.root_dir),dry_run=False)
    assert not client.writes


def test_changed_rejudgment_holds_only_conflicting_row(bridge):
    import hashlib
    source = records(2)
    old = bridge.prepare(source)
    memory = ReagentMemory(bridge.root_dir)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), memory, dry_run=False)
    keys = [i["key"] for i in old["items"]]
    payload = json.dumps({"model_rows": [{"记录ID": key, "物化特性类别": category}
                                        for key, category in zip(keys, ["常规酸", "普通类"])]}).encode()
    (bridge.batch_path(old) / "rule_decisions.json").write_bytes(payload)
    old["rule_decisions_sha256"] = hashlib.sha256(payload).hexdigest()
    bridge.save(old)
    bridge.request_review_rejudgment(old["batch_id"], keys, "复核分类")
    updated = bridge.prepare(source)
    results(bridge, updated, "普通类")
    client = Client(source)
    bridge.process(updated, client, memory, dry_run=False)
    assert client.writes == ["2"]
    assert updated["items"][0]["status"] == "review"
    assert "原模型建议" in updated["items"][0]["detail"]
    assert updated["status"] == "review_pending"
    with pytest.raises(ValueError):
        bridge.request_review_rejudgment(updated["batch_id"], keys[:1], "重复复判")


def test_explicit_rejudgment_of_unchanged_review_is_once_and_preserves_old_state(bridge):
    from workbuddy_autopass import WorkBuddyAutoPass

    source = records(1)
    source[0]["试剂名称"] = "EB"
    old = bridge.prepare(source)
    memory = ReagentMemory(bridge.root_dir)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), memory, dry_run=False)
    original = (bridge.batch_path(old) / "state.json").read_bytes()
    keys = [old["items"][0]["key"]]
    request = bridge.request_review_rejudgment(old["batch_id"], keys, "按新身份策略核查")
    assert bridge.request_review_rejudgment(old["batch_id"], keys, "按新身份策略核查") == request
    updated = bridge.prepare(source)
    assert updated["batch_id"] != old["batch_id"]
    assert updated["items"][0]["rejudges"][0]["request_id"] == request["request_id"]
    assert (bridge.batch_path(old) / "state.json").read_bytes() == original
    assert bridge.prepare(source)["batch_id"] == updated["batch_id"]
    rows = results(bridge, updated, "未知类")
    rows[0]["判断依据"] = '身份核验：{"status":"ambiguous","reason":"EB存在多个含义，无厂家或货号","source_url":"","searched":true}\nBUS-UNK-IDENTITY-COMPOSITION-001。'
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(updated) / "result.xlsx", index=False)
    client = Client(source)
    bridge.process(updated, client, memory, dry_run=False)
    assert client.writes == ["1"]
    assert updated["items"][0]["erp_category"] == "未知类"
    assert bridge.prepare(client.records) is None
    bot = SimpleNamespace(root_dir=bridge.root_dir, settings={}, approval_write_mode=lambda: "multi_page",
                          current_list_has_manual_review_item=lambda number: (False, ""))
    assert WorkBuddyAutoPass(bot, bridge, client, None).local_block("SJ001") == ""


@pytest.mark.parametrize("field,value", [("attempts", 1), ("write_started", True), ("library", {"status":"sending"})])
def test_rejudgment_request_cannot_release_uncertain_writes(bridge, field, value):
    source = records(1)
    old = bridge.prepare(source)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    old["items"][0][field] = value
    bridge.save(old)
    with pytest.raises(ValueError):
        bridge.request_review_rejudgment(old["batch_id"], [old["items"][0]["key"]], "重新核查")


def test_new_batch_freezes_verified_local_identity_in_both_protocols(bridge):
    import shutil
    (bridge.root_dir / "config").mkdir(exist_ok=True)
    shutil.copy2(Path(__file__).resolve().parents[1] / "config/name_aliases.yaml",
                 bridge.root_dir / "config/name_aliases.yaml")
    source = records(1)
    source[0]["试剂名称"] = "三甲沙林"
    state = bridge.prepare(source)
    evidence = state["items"][0]["identity_evidence"]
    assert evidence["cas"] == "3902-71-4"
    assert "3902-71-4" in pd.read_excel(bridge.batch_path(state) / "input.xlsx").iloc[0]["本地身份核验"]
    from workbuddy_headless import build_headless_prompt
    prompt = build_headless_prompt(state, bridge.batch_path(state))
    assert "3902-71-4" in prompt and "不得仅凭模型记忆" in prompt


def test_missing_name_with_stable_erp_id_can_be_classified_unknown(bridge):
    source = records(1)
    source[0]["试剂名称"] = ""
    state = bridge.prepare(source)
    rows = results(bridge, state, "未知类")
    rows[0]["判断依据"] = '身份核验：{"status":"unresolved","reason":"名称为空且无CAS或标签资料","source_url":"","searched":true}\n按身份未知规则处理。'
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    client = Client(source)
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False)
    assert state["items"][0]["status"] == "saved"
    [row] = memory.list_records(limit=10)
    assert row["reusable"] == 1 and row["need_manual_review"] == 0
    assert memory.lookup(raw_name="") is None


def test_explicit_unknown_names_write_unknown_without_independent_identity(bridge):
    source = records(2)
    for record, name in zip(source, ["未知白色粉末(可能是某种盐类)", "未知绿色固体粉末"]):
        record["试剂名称"] = name
    state = bridge.prepare(source)
    rows = results(bridge, state, "未知类")
    for row in rows:
        row["判断依据"] = '身份核验：{"status":"input_only","reason":"名称明确含未知，按本地规则归未知类","source_url":"","searched":false,"verification_basis":"erp_input"}'
    pd.DataFrame(rows, columns=RESULT_COLUMNS).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    assert client.writes == ["1", "2"]
    assert all(item["status"] == "saved" and item["erp_category"] == "未知类" for item in state["items"])


def test_controlled_review_allowlist_excludes_other_rows_and_never_matches_whole_list(bridge):
    source = records(3)
    old = bridge.prepare(source)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    keys = [item["key"] for item in old["items"][:2]]
    request = bridge.request_review_rejudgment(old["batch_id"], keys, "只重跑选定两项")
    frozen = bridge.controlled_review_request(request["request_id"])
    selected = bridge.controlled_review_records(frozen, source)
    assert [row["_erp_record_id"] for row in selected] == ["1", "2"]
    updated = bridge.prepare(selected, record_keys=set(keys))
    assert {item["key"] for item in updated["items"]} == set(keys)
    source[0]["物化特性"] = "普通类"
    assert [row["_erp_record_id"] for row in bridge.controlled_review_records(frozen, source)] == ["2"]
    source[1]["试剂名称"] = "ERP名称已变化"
    with pytest.raises(ValueError, match="已变化"):
        bridge.controlled_review_records(frozen, source)


def test_controlled_request_does_not_take_over_unrelated_waiting_batch(bridge):
    source = records(1)
    old = bridge.prepare(source)
    results(bridge, old, "需人工复核")
    bridge.process(old, Client(source), ReagentMemory(bridge.root_dir), dry_run=False)
    keys = [old["items"][0]["key"]]
    request = bridge.request_review_rejudgment(old["batch_id"], keys, "选定一项")
    foreign = records(1)
    foreign[0]["_erp_record_id"] = "foreign"
    bridge.prepare(foreign)
    with pytest.raises(ValueError, match="范围外"):
        bridge.prepare(source, record_keys=set(keys))


@pytest.mark.parametrize("running", [False, True])
def test_web_rejudgment_endpoint_is_local_and_rejects_active_tasks(bridge, monkeypatch, running):
    import asyncio
    import threading
    from unittest.mock import AsyncMock
    import web_app
    from fastapi import HTTPException

    source = records(1)
    state = bridge.prepare(source)
    results(bridge, state, "需人工复核")
    client = Client(source)
    bridge.process(state, client, ReagentMemory(bridge.root_dir), dry_run=False)
    monkeypatch.setattr(web_app, "ROOT_DIR", bridge.root_dir)
    monkeypatch.setattr(web_app, "load_settings", lambda: {})
    monkeypatch.setattr(web_app, "manager", SimpleNamespace(_lock=threading.RLock(), running=running))
    monkeypatch.setattr(web_app, "TaskControl", lambda root: SimpleNamespace(has_unsettled_recovery=lambda: False))
    request = SimpleNamespace(json=AsyncMock(return_value={"batch_id": state["batch_id"],
        "record_keys": [state["items"][0]["key"]], "reason": "核对新身份策略"}))
    if running:
        with pytest.raises(HTTPException) as error:
            asyncio.run(web_app.api_workbuddy_rejudge_review(request))
        assert error.value.status_code == 409
        assert not (bridge.directory / "review_rejudgments").exists()
    else:
        response = asyncio.run(web_app.api_workbuddy_rejudge_review(request))
        assert json.loads(response.body)["erp_written"] is False
        assert bridge.prepare(source)["items"][0]["rejudges"]
    assert not client.writes


def test_release_safe_isolated_batches_only_when_erp_empty_and_no_results(bridge):
    from workbuddy_bridge import DISCARDED_FOR_REJUDGMENT, ISOLATED_RESPONSE_FAILURE, SUPERSEDED_FAILURE

    source = records(2)
    safe_batch = bridge.prepare(source)
    bridge.isolate_response_failure(safe_batch, code="protocol_error", reason="空记录ID")

    # Keeps isolated when any ERP row already has a category
    classified = [{**source[0], "物化特性": "普通类"}, source[1]]
    assert bridge.release_safe_isolated_batches(Client(classified), {"SJ001"}) == []
    assert bridge.batches()[0]["status"] == ISOLATED_RESPONSE_FAILURE

    # Releases when all ERP rows are empty and wait
    released = bridge.release_safe_isolated_batches(Client(source), {"SJ001"})
    assert released == [safe_batch["batch_id"]]
    updated = bridge.batches()[0]
    assert updated["status"] == SUPERSEDED_FAILURE
    assert updated["operator_disposition"]["reason"] == DISCARDED_FOR_REJUDGMENT
    assert bridge.prepare(source)["batch_id"] != safe_batch["batch_id"]
