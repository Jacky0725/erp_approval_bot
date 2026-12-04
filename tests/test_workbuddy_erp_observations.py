from copy import deepcopy
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from workbuddy_reconciliation import observe, reconcile, latest
from workbuddy_bridge import WorkBuddyBridge
from dingtalk_notifier import workbuddy_unapproved_items, format_unapproved_items_summary


class Client:
    protocol = "odoo_jsonrpc"
    def __init__(self, lines=None, parents=None):
        self.lines = lines or []
        self.parents = parents or []
        self.calls = []
    def _rpc_model(self, key, default):
        return default
    def _rpc_call(self, model, method, args, kwargs):
        assert method == "search_read" and not args
        assert kwargs["context"] == {"active_test": False}
        self.calls.append((model, kwargs))
        rows = self.lines if model == "reagent.list.line" else self.parents
        field, _, values = kwargs["domain"][0]
        return [row for row in rows if row[field] in values]


@pytest.fixture
def setup(tmp_path):
    (tmp_path / "config").mkdir()
    (tmp_path / "config/rules_structured.xlsx").write_bytes(b"rules")
    bridge = WorkBuddyBridge(tmp_path, {})
    records = [{"清单号": "SJ001", "_erp_record_id": str(i), "试剂名称": f"样品{i}", "CAS号": "", "序号": str(i),
                "物化特性": "-"} for i in range(1, 3)]
    state = bridge.prepare(records)
    state["status"] = "needs_attention"
    for item in state["items"]:
        item.update(status="failed", error_code="ERP_ERROR", detail="old failure")
    bridge.save(state)
    return bridge, state


def line(id=1, name="样品1", prop=None, parent=10):
    return {"id": id, "name": name, "cas_code": "", "reagent_list_id": [parent, "SJ001"],
            "phchproperty_id": prop if prop is not None else False}


def test_id_first_classified_is_not_attributed_to_this_writer(setup):
    bridge, state = setup
    client = Client([line(prop=[47, "未知类"])], [{"id": 10, "name": "SJ001", "state": "wait"}])
    before = (bridge.batch_path(state) / "state.json").read_bytes()
    result = reconcile(bridge, state, client)["items"]
    assert result[state["items"][0]["key"]]["status"] == "erp_classified"
    assert result[state["items"][1]["key"]]["status"] == "not_visible"
    assert client.calls[0][1]["domain"] == [["id", "in", [1, 2]]]
    assert (bridge.batch_path(state) / "state.json").read_bytes() == before
    assert state["items"][0]["status"] == "failed" and "write_started" not in state["items"][0]
    assert bridge.reconciled_batch(state)


def test_confirmed_approved_parent_is_distinct_from_missing(setup):
    bridge, state = setup
    result = observe(Client([], [{"id":10, "name":"SJ001", "state":"yes"}]), state["items"])
    assert all(v["status"] == "list_approved" for v in result.values())
    missing = observe(Client(), state["items"])
    assert all(v["status"] == "not_visible" for v in missing.values())


def test_pending_and_changed_identity_never_prove_completion(setup):
    bridge, state = setup
    result = observe(Client([line(), line(2, "另一物质", [47, "未知类"])],
                            [{"id":10, "name":"SJ001", "state":"wait"}]), state["items"])
    assert result[state["items"][0]["key"]]["status"] == "pending"
    assert result[state["items"][1]["key"]]["status"] == "identity_changed"


@pytest.mark.parametrize("problem", ["timeout", "malformed", "foreign"])
def test_failed_or_invalid_queries_are_uncertain_never_success(setup, problem):
    bridge, state = setup
    client = Client()
    def bad(*args):
        if problem == "timeout":
            raise TimeoutError("test timeout")
        return {} if problem == "malformed" else [line(999)]
    client._rpc_call = bad
    result = reconcile(bridge, state, client)["items"]
    assert {r["status"] for r in result.values()} == {"query_error"}


def test_notification_uses_fresh_observations_and_keeps_unknown_separate(setup):
    bridge, state = setup
    reconcile(bridge, state, Client([line(prop=[47,"未知类"])], [{"id":10,"name":"SJ001","state":"wait"}]))
    rows = workbuddy_unapproved_items(bridge.root_dir, [f"[workbuddy] 批次 {state['batch_id']}"])
    text = "\n".join(format_unapproved_items_summary(rows))
    assert "ERP已分类/清单已通过（不计入未审批）：1 条" in text
    assert "ERP状态无法核实（不计入确定未审批，不重写）：1 条" in text
    assert "未审批/异常试剂归类汇总" not in text
    assert len(rows) == 2


def test_snapshot_is_bound_to_exact_original_input_and_damage_is_not_success(setup):
    bridge, state = setup
    reconcile(bridge, state, Client())
    path = bridge.batch_path(state) / "erp_reconciliation.json"
    item = deepcopy(state["items"][0])
    item["input"]["试剂名称"] = "changed"
    assert latest(path, item) == {}
    path.write_text("broken", encoding="utf-8")
    assert latest(path, state["items"][0]) == {}
    assert not bridge.reconciled_batch(state)


def test_resolved_old_mixed_batch_does_not_block_new_scope(setup):
    bridge, state = setup
    reconcile(bridge, state, Client())
    assert bridge.reconciled_batch(state)
    bridge.require_safe_continuation(state, {"SJ001"})
    assert bridge.has_unsettled_batch() is False


def test_quarantined_or_done_records_never_trigger_another_write(setup):
    bridge, state = setup
    reconcile(bridge, state, Client())
    class NoIO:
        def __getattr__(self, name):
            pytest.fail(f"unexpected external IO: {name}")
    before = (bridge.batch_path(state)/"state.json").read_bytes()
    bridge.process(state, NoIO(), NoIO(), dry_run=False)
    assert (bridge.batch_path(state)/"state.json").read_bytes() == before


def test_notification_login_failure_becomes_uncertain_not_success(setup, monkeypatch):
    from workbuddy_reconciliation import refresh_notification
    from browser_bot import BrowserBot
    bridge, state = setup
    def fail(*args, **kwargs):
        raise RuntimeError("test login failure")
    monkeypatch.setattr(BrowserBot, "run_after_login_capture", fail)
    refresh_notification(bridge.root_dir, {}, {state["batch_id"]})
    assert all(bridge.erp_observation(state, item)["status"] == "query_error" for item in state["items"])


def test_completed_side_of_old_mixed_scope_is_not_a_partial_scope_error(setup):
    bridge, state = setup
    state["items"][1]["input"]["试剂清单号"] = "SJ002"
    bridge.save(state)
    reconcile(bridge, state, Client([line(), {**line(2,"样品2"),"reagent_list_id":[11,"SJ002"]}],
        [{"id":10,"name":"SJ001","state":"wait"},{"id":11,"name":"SJ002","state":"yes"}]))
    assert not bridge.reconciled_batch(state)
    assert bridge.unresolved_in_scope(state, {"SJ001"})
    assert not bridge.unresolved_in_scope(state, {"SJ002"})
