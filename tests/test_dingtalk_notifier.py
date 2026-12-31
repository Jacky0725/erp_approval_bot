from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dingtalk_notifier import (  # noqa: E402
    workbuddy_notification_issues,
    workbuddy_unapproved_items,
    classify_unapproved_reason,
    format_unapproved_items_summary,
    build_task_result_message,
    dingtalk_notification_config,
    save_stream_binding,
    send_task_result_notification,
)


class DingTalkNotifierTests(unittest.TestCase):
    def test_task_notification_uses_own_log_and_original_group_binding(self) -> None:
        from web_runner import AutomationJobManager
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log = root / 'run.log'
            log.write_text('[workbuddy auto_pass] SJ001: blocked；冰烯酸需要修改确认\n', encoding='utf-8')
            manager = AutomationJobManager(root_dir=root)
            with patch('web_runner.load_settings', return_value={}), \
                 patch('web_runner.load_dotenv'), \
                 patch('web_runner.DingTalkState') as state, \
                 patch('web_runner.send_task_result_notification', return_value={'sent': True}) as send:
                state.return_value.load_target.return_value = {'open_conversation_id': 'original-test-group'}
                manager._notify_task_result(action='workbuddy_loop', success=True, error='', task_context={
                    'task_id': 'test-task', 'approval': {}, 'review_queue': {}, 'run_log_path': str(log)})
                send.assert_called_once()
                self.assertIn('冰烯酸', send.call_args.args[1].markdown)
                self.assertEqual(send.call_args.kwargs['binding']['open_conversation_id'], 'original-test-group')
                state.return_value.load_target.assert_called_once_with('test-task')

    def test_workbuddy_blocked_details_are_deduplicated_and_included(self) -> None:
        issue = '[workbuddy auto_pass] SJ001: blocked；试剂库尚未核对完成：冰烯酸；需要修改确认'
        issues = workbuddy_notification_issues([issue, issue,
            '[workbuddy auto_pass] SJ002: submitted_verified', 'unrelated secret text'])
        self.assertEqual(len(issues), 1)
        message = build_task_result_message(action='workbuddy_loop', success=True, workbuddy_issues=issues)
        self.assertIn('未自动通过的清单：1 项', message.markdown)
        self.assertIn('SJ001', message.markdown)
        self.assertIn('冰烯酸', message.markdown)
        self.assertNotIn('unrelated', message.markdown)

    def test_workbuddy_notification_limits_detail_length_and_count(self) -> None:
        message = build_task_result_message(action='workbuddy_loop', success=True,
            workbuddy_issues=[f'SJ{i:03}：' + '原因' * 300 for i in range(12)])
        self.assertIn('12 项', message.markdown)
        self.assertNotIn('SJ010', message.markdown)
        self.assertIn('其余原因请查看', message.markdown)
        self.assertLess(len(message.markdown), 3000)

    def test_config_defaults_to_disabled_with_at_all(self) -> None:
        config = dingtalk_notification_config({})

        self.assertFalse(config["enabled"])
        self.assertTrue(config["at_all"])

    def test_build_task_result_message_is_concise_summary(self) -> None:
        message = build_task_result_message(
            action="suggestions",
            success=False,
            started_at="2026-07-13T10:00:00",
            finished_at="2026-07-13T10:05:00",
            error="ERP timeout",
            approval={"exists": True, "rows": 12, "manual_review": 3},
            review_queue={"exists": True, "pending": 2},
        )

        self.assertIn("试剂审批任务失败", message.title)
        self.assertIn("任务：生成审批建议", message.markdown)
        self.assertIn("审批建议：12 条", message.markdown)
        self.assertIn("复核队列待处理：2 条", message.markdown)
        self.assertIn("ERP timeout", message.markdown)

    def test_send_notification_disabled_is_skipped(self) -> None:
        result = send_task_result_notification(
            {"notification": {"dingtalk": {"enabled": False}}},
            build_task_result_message(action="suggestions", success=True),
        )

        self.assertFalse(result["sent"])
        self.assertTrue(result["skipped"])

    def test_stream_notification_without_bound_group_returns_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = send_task_result_notification(
                {
                    "notification": {"dingtalk": {"enabled": True}},
                    "dingtalk_stream": {"enabled": True, "corp_id": "ding123"},
                },
                build_task_result_message(action="suggestions", success=True),
                root_dir=Path(tmp),
            )

        self.assertFalse(result["sent"])
        self.assertIn("openconversationid", result["error"].lower())

    def test_save_stream_binding_persists_latest_group(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            saved = save_stream_binding(
                {
                    "openConversationId": "cid123",
                    "sessionWebhook": "https://example.test/session",
                    "robotCode": "dingbot",
                },
                Path(tmp),
            )

            self.assertEqual(saved["openConversationId"], "cid123")
            self.assertTrue((Path(tmp) / "data" / "dingtalk_stream_binding.json").exists())

    def test_stream_notification_uses_original_markdown_summary(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            save_stream_binding(
                {
                    "sessionWebhook": "https://example.test/session",
                    "openConversationId": "cid123",
                    "robotCode": "dingbot",
                },
                Path(tmp),
            )
            message = build_task_result_message(action="suggestions", success=False, error="ERP timeout")
            with patch("dingtalk_notifier.post_json") as post_json:
                post_json.return_value = {"sent": True, "status": 200, "body": '{"errcode":0}'}

                result = send_task_result_notification(
                    {
                        "notification": {"dingtalk": {"enabled": True, "at_all": True}},
                        "dingtalk_stream": {"enabled": True, "corp_id": "ding123"},
                    },
                    message,
                    root_dir=Path(tmp),
                )

            self.assertTrue(result["sent"])
            payload = post_json.call_args.args[1]
            self.assertEqual(payload["markdown"]["title"], message.title)
            self.assertEqual(payload["markdown"]["text"], message.markdown)
            self.assertTrue(payload["at"]["isAtAll"])

    def test_classify_unapproved_reason_covers_key_buckets(self) -> None:
        self.assertEqual(classify_unapproved_reason("CAS号校验位错误")[0], "cas_invalid")
        self.assertEqual(classify_unapproved_reason("CAS号与试剂名称不符，该CAS对应乙醇")[0], "cas_name_mismatch")
        self.assertEqual(classify_unapproved_reason("命名不成立，无法唯一确认物质身份", error_code="MODEL_UNRESOLVED")[0], "name_invalid")
        self.assertEqual(classify_unapproved_reason("同单重复试剂判定冲突", error_code="DUPLICATE_CATEGORY_CONFLICT")[0], "duplicate_conflict")
        self.assertEqual(classify_unapproved_reason("需要修改确认", error_code="LIBRARY_CONFIRM")[0], "library_confirm")
        self.assertEqual(classify_unapproved_reason("缺少足够可信的物性证据", error_code="MODEL_UNRESOLVED")[0], "evidence_insufficient")
        self.assertEqual(classify_unapproved_reason("anything", reason_code="cas_name_mismatch")[0], "cas_name_mismatch")

    def test_format_unapproved_items_groups_by_list_and_similar_reason(self) -> None:
        items = [
            {"list_number": "SJ001", "sequence": "5", "reagent_name": "3,3-三甲基-1-丙炔", "cas": "", "reason": "按有机命名不成立，无法唯一确认物质身份"},
            {"list_number": "SJ001", "sequence": "11", "reagent_name": "4-苯基异丁炔", "cas": "", "reason": "名称残缺无法确认"},
            {"list_number": "SJ001", "sequence": "11", "reagent_name": "4-苯基异丁炔", "cas": "", "reason": "名称残缺无法确认"},
            {"list_number": "SJ001", "sequence": "35", "reagent_name": "甲醇", "cas": "64-17-5", "reason": "CAS号与试剂名称不符"},
            {"list_number": "SJ002", "sequence": "2", "reagent_name": "乙酸乙酯", "cas": "141-78-9", "reason": "CAS号错误"},
        ]
        summary = "\n".join(format_unapproved_items_summary(items))
        self.assertIn("共 4 条（2 张清单）", summary)
        self.assertIn("- **SJ001**（3 条）", summary)
        self.assertIn("CAS号与试剂名称不符（1 条）：序号35 甲醇(CAS:64-17-5)", summary)
        self.assertIn("试剂名称残缺或疑似有误（2 条）：序号5 3,3-三甲基-1-丙炔；序号11 4-苯基异丁炔", summary)
        self.assertIn("- **SJ002**（1 条）", summary)
        self.assertIn("CAS号错误或查无此号（1 条）：序号2 乙酸乙酯(CAS:141-78-9)", summary)

    def test_workbuddy_unapproved_items_only_reads_current_run_batches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            active_batch = root / "data" / "workbuddy" / "20261130_103710_102d54ce"
            stale_batch = root / "data" / "workbuddy" / "20261120_090000_deadbeef"
            active_batch.mkdir(parents=True)
            stale_batch.mkdir(parents=True)
            (active_batch / "state.json").write_text(json.dumps({
                "batch_id": "20261130_103710_102d54ce",
                "status": "review_pending",
                "items": [
                    {
                        "status": "saved",
                        "input": {"试剂清单号": "SJ202611300001", "序号": "1", "试剂名称": "乙醇", "CAS号": "64-17-5"},
                    },
                    {
                        "status": "review",
                        "stage": "判定",
                        "error_code": "MODEL_UNRESOLVED",
                        "detail": "名称残缺无法确认",
                        "input": {"试剂清单号": "SJ202611300001", "序号": "73", "试剂名称": "1-烯基高哌啶-2-酮", "CAS号": ""},
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            (stale_batch / "state.json").write_text(json.dumps({
                "batch_id": "20261120_090000_deadbeef",
                "status": "review_pending",
                "items": [
                    {
                        "status": "review",
                        "error_code": "MODEL_UNRESOLVED",
                        "detail": "旧批次",
                        "input": {"试剂清单号": "SJ202611200001", "序号": "1", "试剂名称": "旧试剂", "CAS号": ""},
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")

            items = workbuddy_unapproved_items(
                root,
                ["[workbuddy progress] 批次 20261130_103710_102d54ce：准备处理"],
            )
            self.assertEqual(len(items), 1)
            self.assertEqual(items[0]["reagent_name"], "1-烯基高哌啶-2-酮")
            self.assertEqual(items[0]["list_number"], "SJ202611300001")

    def test_web_runner_notification_includes_grouped_workbuddy_unapproved_items(self) -> None:
        from web_runner import AutomationJobManager
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batch_dir = root / "data" / "workbuddy" / "20261130_103710_102d54ce"
            batch_dir.mkdir(parents=True)
            (batch_dir / "state.json").write_text(json.dumps({
                "batch_id": "20261130_103710_102d54ce",
                "status": "review_pending",
                "items": [
                    {
                        "status": "review",
                        "stage": "判定",
                        "error_code": "MODEL_UNRESOLVED",
                        "detail": "按有机命名不成立，无法唯一确认物质身份",
                        "input": {"试剂清单号": "SJ202611270002", "序号": "5", "试剂名称": "3,3-三甲基-1-丙炔", "CAS号": ""},
                    },
                    {
                        "status": "review",
                        "stage": "判定",
                        "error_code": "MODEL_UNRESOLVED",
                        "detail": "名称残缺，无法唯一确认物质身份",
                        "input": {"试剂清单号": "SJ202611270002", "序号": "11", "试剂名称": "4-苯基异丁炔", "CAS号": ""},
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            log = root / "run.log"
            log.write_text("[workbuddy progress] 批次 20261130_103710_102d54ce：准备处理\n", encoding="utf-8")
            manager = AutomationJobManager(root_dir=root)
            with patch("web_runner.load_settings", return_value={}), \
                 patch("web_runner.load_dotenv"), \
                 patch("workbuddy_reconciliation.refresh_notification") as refresh, \
                 patch("web_runner.DingTalkState") as state, \
                 patch("web_runner.send_task_result_notification", return_value={"sent": True}) as send:
                state.return_value.load_target.return_value = {"open_conversation_id": "group-1"}
                manager._notify_task_result(action="workbuddy_loop", success=True, error="", task_context={
                    "task_id": "task-grouped", "approval": {}, "review_queue": {}, "run_log_path": str(log),
                })
                markdown = send.call_args.args[1].markdown
                refresh.assert_called_once()
                self.assertIn("未审批/异常试剂归类汇总：共 2 条（1 张清单）", markdown)
                self.assertIn("SJ202611270002", markdown)
                self.assertIn("试剂名称残缺或疑似有误（2 条）", markdown)
                self.assertIn("序号5 3,3-三甲基-1-丙炔；序号11 4-苯基异丁炔", markdown)


    def test_saved_unverified_with_library_still_reminds_for_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            batch_dir = root / "data" / "workbuddy" / "20261231_140000_abcd1234"
            batch_dir.mkdir(parents=True)
            (batch_dir / "state.json").write_text(json.dumps({
                "batch_id": "20261231_140000_abcd1234",
                "status": "completed",
                "generate_library": True,
                "items": [
                    {
                        "status": "saved",
                        "model_adopted_unverified": True,
                        "library": {"status": "created_verified", "detail": "试剂库新建成功"},
                        "input": {"试剂清单号": "SJ202612300022", "序号": "1315", "试剂名称": "1%氯金酸", "CAS号": ""},
                    },
                ],
            }, ensure_ascii=False), encoding="utf-8")
            items = workbuddy_unapproved_items(
                root,
                ["[workbuddy progress] 批次 20261231_140000_abcd1234：准备处理"],
            )
            self.assertEqual(len(items), 1)
            self.assertTrue(items[0]["maintenance_only"])
            self.assertEqual(items[0]["reason"], "已写入ERP及试剂库，待人工复核")


if __name__ == "__main__":
    unittest.main()
