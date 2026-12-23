from unittest.mock import Mock

from dingtalk_readonly import lookup, record, UNAVAILABLE
from dingtalk_stream_bot import DingTalkCommandService
from task_control import TaskControl


ORIGIN = {"source": "dingtalk", "conversation_type": "2", "conversation_id": "origin", "user_id": "person"}
FIRST = "a" * 32
SECOND = "b" * 32


def add(control, identity, actor=ORIGIN, **details):
    control.register(identity, "workbuddy_loop", {}, actor, {})
    control.finish(identity, "completed")
    control.record_details(identity, scope=["SJ123"], **details)


def test_results_require_original_group_even_with_exact_id(tmp_path):
    control = TaskControl(tmp_path)
    add(control, FIRST, readonly_results={"submissions": {"SJ123": {"state": "blocked", "reason": "library"}}})
    add(control, SECOND, {**ORIGIN, "conversation_id": "another"})
    assert "试剂库生成或核对未完成" in lookup(control, ORIGIN, "查未通过原因", "SJ123")
    assert lookup(control, ORIGIN, "查任务", SECOND) == UNAVAILABLE
    assert lookup(control, {**ORIGIN, "conversation_type": "1"}, "查任务", FIRST) == UNAVAILABLE
    assert lookup(control, {**ORIGIN, "user_id": ""}, "查任务", FIRST) == UNAVAILABLE
    assert lookup(control, {**ORIGIN, "conversation_id": "another"}, "查任务", FIRST) == UNAVAILABLE
    add(control, "c" * 32, {**ORIGIN, "source": "web"})
    assert lookup(control, ORIGIN, "查任务", "c" * 32) == UNAVAILABLE


def test_receipts_use_exact_task_id_and_can_find_list_without_scope(tmp_path):
    control = TaskControl(tmp_path)
    add(control, FIRST)
    add(control, SECOND)
    with control.connect() as db:
        db.execute("CREATE TABLE workbuddy_submissions (task_id TEXT,list_number TEXT,state TEXT)")
        db.execute("INSERT INTO workbuddy_submissions VALUES(?, 'SJ456', 'submitted_verified')", (FIRST,))
    assert "提交已核对" in lookup(control, ORIGIN, "查清单", "SJ456")
    result = lookup(control, ORIGIN, "查任务", SECOND)
    assert "SJ456" not in result and "无可核实" in result


def test_multiple_runs_are_separate_and_prefix_collision_fails_closed(tmp_path):
    control = TaskControl(tmp_path)
    add(control, FIRST)
    add(control, FIRST[:12] + "b" * 20)
    assert "不唯一" in lookup(control, ORIGIN, "查任务", FIRST[:12])
    assert lookup(control, ORIGIN, "查清单", "SJ123").count("无可核实") == 2


def test_queries_do_not_create_database_or_call_chat_or_approval(tmp_path):
    manager = Mock()
    model = Mock()
    service = DingTalkCommandService(job_manager=manager, run_options_builder=Mock(),
        status_provider=Mock(), settings_loader=lambda: {}, intent_resolver=model, root_dir=tmp_path)
    payload = {"conversationId": "origin", "conversationType": "2", "senderId": "x", "msgId": "1"}
    def handle(text):
        return service.handle_message({**payload, "text": {"content": text}})
    assert "待办范围与批次" in handle("项目手册 A2")
    assert "暂不可查询" in handle("SJ123 为什么没通过？")
    assert "完整清单号" in handle("查清单")
    assert not (tmp_path / "data").exists()
    model.assert_not_called()
    manager.start.assert_not_called()


def test_same_message_id_never_reuses_authorized_reply_in_private_chat(tmp_path):
    control = TaskControl(tmp_path)
    add(control, FIRST)
    model = Mock()
    service = DingTalkCommandService(job_manager=Mock(), run_options_builder=Mock(),
        status_provider=Mock(), settings_loader=lambda: {}, intent_resolver=model, root_dir=tmp_path)
    payload = {"conversationId": "origin", "conversationType": "2", "senderId": "x", "msgId": "1",
               "text": {"content": "查任务 " + FIRST}}
    assert "任务已结束" in service.handle_message(payload)
    assert service.handle_message({**payload, "conversationType": "1"}) == UNAVAILABLE
    model.assert_not_called()


def test_structured_summary_keeps_latest_counts_in_each_batch(tmp_path, monkeypatch):
    control = TaskControl(tmp_path)
    add(control, FIRST)
    monkeypatch.setenv("AUTOMATION_TASK_ID", FIRST)
    record(tmp_path, "batches", "abc", {"SJ456": [1, 0, 0, 1]})
    record(tmp_path, "batches", "abc", {"SJ456": [1, 0, 1, 0]})
    record(tmp_path, "batches", "def", {"SJ456": [1, 1, 0, 1]})
    record(tmp_path, "submissions", "SJ456", {"state": "blocked", "reason": "library"})
    result = lookup(control, ORIGIN, "查清单", "SJ456")
    assert "分类已保存 2、待复核 1、入库已核对 1、入库待核对 1" in result
    assert "试剂库生成或核对未完成" in result
