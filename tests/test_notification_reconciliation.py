import json

import pytest

from dingtalk_notifier import format_unapproved_items_summary, workbuddy_unapproved_items
from dingtalk_notifier import build_task_result_message, classify_unapproved_reason
from workbuddy_reconciliation import fingerprint


BATCH = "20261208_122619_cc395fa7"


def test_workbuddy_batch_reviews_do_not_report_success_with_zero_page_queue():
    rows = [{'list_number': 'SJ1', 'sequence': str(i), 'reagent_name': name,
             'reconciliation_status': 'pending'} for i, name in enumerate(['肉汤琼脂', '过期胰岛素'])]
    message = build_task_result_message(action='workbuddy_loop', success=True,
        review_queue={'exists': True, 'pending': 0}, unapproved_items=rows)
    assert '仍有待处理项' in message.title
    assert '本次批次待处理：2 条' in message.markdown
    assert '人工复核页面队列：0 条（批次问题另计）' in message.markdown


def test_workbuddy_uncertain_and_classified_history_are_not_pending_counts():
    rows = [{'list_number': 'SJ1', 'sequence': str(i), 'reagent_name': 'sample',
             'reconciliation_status': s} for i, s in enumerate(['query_error', 'erp_classified', 'list_approved'])]
    message = build_task_result_message(action='workbuddy_loop', success=True, unapproved_items=rows)
    assert 'ERP状态待核实' in message.title
    assert '本次批次待处理：0 条' in message.markdown
    assert '本次ERP状态待核实：1 条' in message.markdown


def test_completed_run_is_not_claimed_as_all_lists_approved():
    message = build_task_result_message(action='workbuddy_loop', success=True)
    assert '执行完成' in message.title and '全部通过' not in message.markdown


def test_evidence_gate_failure_is_not_a_malformed_name():
    assert classify_unapproved_reason('一轮补全后仍未形成合格核验依据：model_not_searched',
        stage='名称核验', error_code='MODEL_UNRESOLVED')[0] == 'evidence_insufficient'


def snapshot(tmp_path, status, observed):
    path = tmp_path / "data" / "workbuddy" / BATCH
    path.mkdir(parents=True)
    item = {"key": "item-1", "status": status, "error_code": "" if status == "saved" else "MODEL_UNRESOLVED",
            "detail": "historical failure", "library": {"status": "needs_confirmation"},
            "input": {"试剂清单号": "SJ001", "序号": "1", "试剂名称": "sample", "CAS号": "", "_erp_record_id": "1"}}
    (path / "state.json").write_text(json.dumps({"batch_id": BATCH, "generate_library": True,
        "items": [item]}), encoding="utf-8")
    if observed:
        (path / "erp_reconciliation.json").write_text(json.dumps({"items": {item["key"]: {
            "status": observed, "reason": "current ERP observation", "input_sha256": fingerprint(item)}}}), encoding="utf-8")
    return workbuddy_unapproved_items(tmp_path, [f"batch {BATCH}"])


@pytest.mark.parametrize("status", ["saved", "review", "failed"])
def test_approved_list_drops_both_classification_and_library_history(tmp_path, status):
    assert snapshot(tmp_path, status, "list_approved") == []


def test_library_maintenance_is_not_an_unapproved_reagent(tmp_path):
    items = snapshot(tmp_path, "saved", "erp_classified")
    message = "\n".join(format_unapproved_items_summary(items))
    assert items[0]["maintenance_only"]
    assert "试剂库维护待确认（不计入未审批）：1 条" in message
    assert "未审批/异常试剂归类汇总" not in message


@pytest.mark.parametrize("status", ["saved", "review"])
@pytest.mark.parametrize("observed", ["query_error", "not_visible", "identity_changed"])
def test_uncertain_erp_state_never_claims_unapproved_or_success(tmp_path, status, observed):
    message = "\n".join(format_unapproved_items_summary(snapshot(tmp_path, status, observed)))
    assert "ERP状态无法核实" in message
    assert "未审批/异常试剂归类汇总" not in message
    assert "试剂库维护待确认" not in message


def test_erp_empty_overrides_historical_saved_state(tmp_path):
    items = snapshot(tmp_path, "saved", "pending")
    assert items[0]["reconciliation_status"] == "pending"
    assert "未审批/异常试剂归类汇总" in "\n".join(format_unapproved_items_summary(items))


def test_formatter_defensively_ignores_approved_items():
    assert format_unapproved_items_summary([{"list_number": "SJ001", "reconciliation_status": "list_approved"}]) == []


def test_missing_observation_does_not_hide_pending_work(tmp_path):
    items = snapshot(tmp_path, "review", "")
    assert "未审批/异常试剂归类汇总" in "\n".join(format_unapproved_items_summary(items))
