from pathlib import Path
from tempfile import TemporaryDirectory
import sys
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from web_runner import (
    AutomationJobManager,
    automation_failure_reason,
    atomic_write_text,
    artifact_summary,
    build_review_queue_payload,
    current_approval_list_number,
    current_run_lines,
    new_run_log_path,
    normalize_web_write_mode,
    parse_target_list_numbers,
    repair_display_text,
    light_run_summary,
    run_summary,
    run_health,
    todo_tasks_summary,
    workflow_summary,
)
import web_app
from memory_sync import MemorySyncError
from web_app import artifact_path_for_download, run_options, web_ui_restart_command


class WorkflowSummaryTest(unittest.TestCase):
    def test_cockpit_includes_today_and_previous_fourteen_calendar_days(self):
        import sqlite3
        from datetime import datetime
        from web_runner import cockpit_metrics_summary

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = root / "memory.sqlite"
            conn = sqlite3.connect(db)
            try:
                conn.execute("""CREATE TABLE reagent_memory (
                    updated_at TEXT, last_used_at TEXT, need_manual_review INTEGER, final_category TEXT,
                    reusable INTEGER, conflict INTEGER, manual_verified INTEGER, use_count INTEGER)""")
                conn.executemany("INSERT INTO reagent_memory VALUES (?, '', ?, '', 0, 0, 0, 0)",
                                 [("2025-12-23", 0), ("2025-12-24", 0), ("2026-01-07", 1), ("2026-01-08", 1)])
                conn.commit()
            finally:
                conn.close()
            with (patch("web_runner.datetime") as clock, patch("web_runner.ReagentMemory.from_settings") as memory,
                  patch("web_runner.manager.status", return_value={}), patch("web_runner.load_settings", return_value={})):
                clock.now.return_value = datetime(2026, 1, 7)
                memory.return_value.path = db
                metrics = cockpit_metrics_summary(root)
            days = metrics["trend_15d"]
            self.assertEqual(len(days), 15)
            self.assertEqual((days[0]["iso"], days[0]["approved"]), ("2025-12-24", 1))
            self.assertEqual((days[-1]["iso"], days[-1]["review"]), ("2026-01-07", 1))
            self.assertEqual(sum(day["approved"] + day["review"] for day in days), 2)
            self.assertEqual(metrics["trend_7d"], days[-7:])
            self.assertEqual(metrics["trend_180d"][0]["iso"], "2025-08-01")
            self.assertEqual(metrics["trend_180d"][-15:], days)

    def test_cockpit_erp_written_metrics_dedup_and_month_today_counts(self):
        import json
        from datetime import datetime
        from web_runner import cockpit_metrics_summary

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wb = root / "data" / "workbuddy"
            batches = {
                "20261128_100000_b1": {
                    "updated_at": "2026-12-05T09:00:00",
                    "items": [
                        {"key": "k1", "status": "saved", "input": {"试剂清单号": "SJ11", "_erp_record_id": "101", "序号": "7"}},
                        {"key": "k2", "status": "review", "input": {"试剂清单号": "SJ11", "_erp_record_id": "102"}},
                    ],
                },
                "20261215_100000_b2": {
                    "updated_at": "2026-12-15T10:00:00",
                    "items": [
                        # Duplicate of (SJ11, 101) from Nov should not double-count or shift into Dec
                        {"key": "k1_dup", "status": "saved", "input": {"试剂清单号": "SJ11", "_erp_record_id": "101"}},
                        {"key": "k3", "status": "saved", "input": {"试剂清单号": "SJ12", "_erp_record_id": "201"}},
                        {"key": "k4", "status": "pending", "input": {"试剂清单号": "SJ12", "_erp_record_id": "202"}},
                    ],
                },
                "20261231_090000_b3": {
                    "updated_at": "2026-12-31T09:00:00",
                    "items": [
                        {"key": "k5", "status": "saved", "input": {"试剂清单号": "SJ12", "_erp_record_id": "203"}},
                        {"key": "k6", "status": "saved", "input": {"试剂清单号": "SJ12", "_erp_record_id": "204"}},
                        {"key": "k7", "status": "failed", "input": {"试剂清单号": "SJ12", "_erp_record_id": "205"}},
                    ],
                },
            }
            for bname, payload in batches.items():
                bdir = wb / bname
                bdir.mkdir(parents=True)
                (bdir / "state.json").write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

            logs = root / "data" / "logs" / "runs"
            logs.mkdir(parents=True)
            (logs / "20260811_120000_suggestions.log").write_text(
                "2026-08-11T12:00:00 START suggestions\n当前清单号: SJ11\n"
                "Save verified for sequence 7: True (clicked_save=True)\n"
                "Save verified for sequence 7: True (clicked_save=True)\n"
                "Save verified for sequence 9: False (clicked_save=True)\n"
                "Save result for sequence 10: True\n", encoding="utf-8")
            (logs / "20261030_120000_suggestions.log").write_text(
                "2026-10-30T12:00:00 START suggestions\n当前清单号: SJ11\n"
                "[api_property_confirmed] sequence=7 record_id=101 category=普通类\n"
                "当前清单号: SJ12\n"
                "[api_property_confirmed] sequence=7 record_id=251 category=普通类\n", encoding="utf-8")
            (logs / "20260810_120000_suggestions.log").write_text(
                "2026-08-10T12:00:00 START suggestions\n当前清单号: SJ11\n"
                "Save verified for sequence 8: True (clicked_save=True)\n", encoding="utf-8")

            with (patch("web_runner.datetime") as clock, patch("web_runner.ReagentMemory.from_settings") as memory,
                  patch("web_runner.manager.status", return_value={}), patch("web_runner.load_settings", return_value={})):
                clock.now.return_value = datetime(2026, 12, 31, 13, 45)
                memory.return_value.path = root / "missing_memory.sqlite"
                metrics = cockpit_metrics_summary(root)

            self.assertEqual(metrics["erp_written_total"], 5)
            self.assertEqual(metrics["erp_written_by_month"], {"2026-08": 1, "2026-10": 1, "2026-12": 3})
            self.assertEqual(sum(day["approved"] for day in metrics["erp_written_trend_180d"]), 5)
            self.assertEqual(metrics["erp_written_month"], 3)
            self.assertEqual(metrics["erp_written_today"], 2)
            self.assertEqual(len(metrics["erp_written_trend_7d"]), 7)
            self.assertEqual(metrics["erp_written_trend_7d"][-1]["iso"], "2026-12-31")
            self.assertEqual(metrics["erp_written_trend_7d"][-1]["approved"], 2)

    def test_legacy_write_failure_row_is_exposed_as_write_verification(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-09-12T23:49:59",
                        "试剂清单号": "SJ1",
                        "序号": "231",
                        "试剂名称": "pH计电极保护液",
                        "cas": "-",
                        "standard_name": "氯化钾",
                        "status": "pending",
                        "suggested_category": "普通类",
                        "reason": "试剂名称、来源证据或规则判定存在不确定性，需要人工核对物化特性。",
                        "reason_raw": "网页写入失败：ERP API verified, but webpage row shows -。",
                        "display_reason": "缺少可信网站资料或可用的辅助判断，需人工核对。",
                        "evidence_status": "证据不足",
                    }
                ]
            ).to_excel(path, index=False)

            row = build_review_queue_payload(path)["pending_rows"][0]

        self.assertEqual(row["review_kind"], "erp_write_verification")
        self.assertEqual(row["display_suggestion"], "已判定：普通类")
        self.assertEqual(row["evidence_status"], "写入待核验")
        self.assertIn("ERP 接口结果与网页显示不一致", row["reason"])
        self.assertEqual(row["allow_suggestion_preselect"], "True")

    def test_repeated_reagent_pipeline_marks_current_stage_active(self) -> None:
        lines = [
            "2026-06-22 12:39:48 [FLOW] START chemical_search - page 1 1/20 A",
            "2026-06-22 12:40:19 [FLOW] END   chemical_search (30.6s)",
            "2026-06-22 12:40:19 [FLOW] START llm_extract - page 1 1/20 A",
            "2026-06-22 12:40:31 [FLOW] END   llm_extract (12.2s)",
            "2026-06-22 12:40:31 [FLOW] START rule_classify - A",
            "2026-06-22 12:40:31 [FLOW] END   rule_classify (0.0s)",
            "2026-06-22 12:40:59 [FLOW] START chemical_search - page 1 2/20 B",
        ]

        result = workflow_summary(lines, running=True, success=None, error="")
        states = {step["id"]: step["state"] for step in result["steps"]}

        self.assertEqual(result["current_step"], "search")
        self.assertEqual(states["search"], "active")
        self.assertEqual(states["llm"], "waiting")
        self.assertEqual(states["rule"], "waiting")
        self.assertEqual(states["write"], "waiting")

    def test_manager_status_reports_finished_result(self) -> None:
        with TemporaryDirectory() as tmp:
            manager = AutomationJobManager(root_dir=Path(tmp))
            manager.action = "suggestions"
            manager.started_at = "2026-06-22T12:00:00"
            manager.finished_at = "2026-06-22T12:02:00"
            manager.success = True
            manager.error = ""

            status = manager.status()

            self.assertEqual(status["result_label"], "审批流程完成")
            self.assertEqual(status["action"], "suggestions")

    def test_workbuddy_dashboard_counts_verified_saves_outside_log_tail(self) -> None:
        from task_control import TaskControl

        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            control = TaskControl(root)
            task_id = "workbuddy-test"
            control.register(task_id, "workbuddy_loop", {}, {"source": "web"}, {})
            control.record_details(task_id, verified_saved_keys=["batch1:first", "batch2:second"], saved=2)
            control.finish(task_id, "completed")
            manager = AutomationJobManager(root_dir=root)
            manager.action = "workbuddy_loop"
            manager._task_id = task_id
            manager.success = True
            manager.lines = ["[workbuddy] earlier saved: confirmed", *(["diagnostic"] * 160),
                             "[workbuddy] later saved: confirmed", "[workbuddy review_pending] 1"]
            manager._persist_state()
            for instance in (manager, AutomationJobManager(root_dir=root)):
                summary = instance.status(light=True)["summary"]
                self.assertEqual(summary["write_success_count"], 2)
                self.assertEqual(summary["api_write_success_count"], 2)
                self.assertEqual(summary["api_write_attempt_count"], 2)
                self.assertEqual(summary["suggestion_count"], 2)
                self.assertEqual(summary["manual_review_count"], 1)

    def test_manager_persists_state_and_run_paths_under_its_root(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            manager = AutomationJobManager(root_dir=root)
            manager.running = True
            manager.action = "suggestions"
            manager._run_log_path = str(new_run_log_path("suggestions", root))

            manager._persist_state()

            self.assertTrue((root / "data" / "logs" / "web_run_state.yaml").exists())
            self.assertTrue(Path(manager._run_log_path).is_relative_to(root))

    def test_todo_export_status_uses_business_label(self) -> None:
        with TemporaryDirectory() as tmp:
            manager = AutomationJobManager(root_dir=Path(tmp))
            manager.action = "todo_export"
            manager.started_at = "2026-08-05T08:38:49"
            manager.finished_at = "2026-08-05T08:39:09"
            manager.success = True
            manager.error = ""

            status = manager.status()

            self.assertEqual(status["action_label"], "待办清单刷新")
            self.assertEqual(status["result_label"], "待办清单刷新成功")
            self.assertEqual(status["summary"]["outcome"], "待办清单刷新成功")

    def test_erp_smoke_action_has_read_only_label(self) -> None:
        with TemporaryDirectory() as tmp:
            manager = AutomationJobManager(root_dir=Path(tmp))
            manager.action = "erp_smoke"
            manager.started_at = "2026-08-25T09:00:00"
            manager.finished_at = "2026-08-25T09:00:20"
            manager.success = True
            manager.error = ""

            status = manager.status()

            self.assertEqual(status["action_label"], "ERP 只读冒烟测试")
            self.assertEqual(status["summary"]["outcome"], "ERP 只读冒烟测试成功")

    def test_run_summary_counts_write_outcome_and_targets(self) -> None:
        with TemporaryDirectory() as tmp:
            lines = [
                "Read reagent page 1: 20 row(s).",
                "Opening target task detail: SJ202608040001",
                'Page suggestion summary: {"total": 3, "writable": 2, "manual_review": 1, "low_confidence": 0, "search_failure": 1, "memory_hit": 1, "llm_knowledge_fallback": 0, "skipped": 1, "skip_reasons": {"manual_review": 1}}',
                "Chemical source success: Chemsrc",
                "Chemical source no trusted result: Chemsrc reason=no_result_or_relevance; circuit counter unchanged",
                "Chemical source failure: ChemicalBook reason=timeout failures=1/5",
                "Chemical source failure: ChemicalBook reason=http_error_503 failures=2/5",
                "Chemical source circuit opened: ChemicalBook reason=timeout failures=5/5 cooldown_seconds=600",
                "[parallel search] END page 1 2/3 B -> PubChem",
                "Reusing run search result for duplicate reagent: page 1 3/3 B",
                "Reusing run llm result for duplicate reagent: page 1 3/3 B",
                "[parallel llm] SKIP page 1 3/3 B -> manual_review_no_trusted_evidence",
                "2026-06-22 12:40:31 [FLOW] END   llm_extract (12.2s)",
                "Save verified for sequence 1",
                "Could not select physicochemical property 强反应 for sequence 2",
            ]

            summary = run_summary(
                lines,
                action="suggestions",
                options={"TARGET_LIST_NUMBERS": "SJ202608040001"},
                running=False,
                success=True,
                error="",
                root_dir=Path(tmp),
            )

            self.assertEqual(summary["target_list_numbers"], ["SJ202608040001"])
            self.assertEqual(summary["write_success_count"], 1)
            self.assertEqual(summary["write_failure_count"], 1)
            self.assertEqual(summary["page_suggestion_count"], 3)
            self.assertEqual(summary["writable_candidate_count"], 2)
            self.assertEqual(summary["manual_review_candidate_count"], 1)
            self.assertEqual(summary["search_failure_count"], 1)
            self.assertEqual(summary["memory_hit_count"], 1)
            self.assertEqual(summary["chemsrc_success_count"], 1)
            self.assertEqual(summary["chemsrc_no_trusted_count"], 1)
            self.assertEqual(summary["chemicalbook_failure_count"], 2)
            self.assertEqual(summary["chemicalbook_503_count"], 1)
            self.assertEqual(summary["chemicalbook_circuit_open_count"], 1)
            self.assertEqual(summary["pubchem_result_count"], 1)
            self.assertEqual(summary["duplicate_search_reuse_count"], 1)
            self.assertEqual(summary["duplicate_llm_reuse_count"], 1)
            self.assertEqual(summary["llm_skip_count"], 1)
            self.assertEqual(summary["llm_batch_count"], 1)
            self.assertEqual(summary["llm_seconds"], 12.2)
            self.assertTrue(summary["has_write_warning"])

    def test_run_summary_can_count_full_log_beyond_tail(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            lines = ["Save verified for sequence 1: True (clicked_save=True)"]
            lines.extend(f"noise line {index}" for index in range(200))
            lines.append("Could not select physicochemical property 易燃类 for sequence: 14")

            summary = run_summary(
                lines,
                action="suggestions",
                options={"TARGET_LIST_NUMBERS": "SJ202608170010"},
                running=False,
                success=True,
                error="",
                root_dir=root,
            )

            self.assertEqual(summary["write_success_count"], 1)
            self.assertEqual(summary["write_failure_count"], 1)
            self.assertEqual(summary["dropdown_failure_count"], 1)
            self.assertEqual(summary["dropdown_failures"][0]["sequence"], "14")
            self.assertIn("易燃类", summary["dropdown_failures"][0]["category"])

    def test_run_summary_counts_deferred_and_not_found_pending_writes(self) -> None:
        with TemporaryDirectory() as tmp:
            lines = [
                "Page suggestion summary: {\"total\": 20, \"writable\": 20, \"manual_review\": 0}",
                "Deferred pending write candidate until a later page/read: 6|-|reagent-6|",
                "Deferred pending write candidate until a later page/read: 7|-|reagent-7|",
                "Multi-page mode reached the last reagent page with 9 pending write candidate(s) not found after re-read.",
            ]

            summary = run_summary(
                lines,
                action="suggestions",
                options={"TARGET_LIST_NUMBERS": "SJ202608170010"},
                running=False,
                success=True,
                error="",
                root_dir=Path(tmp),
            )

            self.assertEqual(summary["page_suggestion_count"], 20)
            self.assertEqual(summary["deferred_write_count"], 2)
            self.assertEqual(summary["not_found_after_reread_count"], 1)

    def test_light_run_summary_includes_dropdown_failure_details(self) -> None:
        lines = [
            "Save verified for sequence 35: True (clicked_save=True)",
            "Could not select physicochemical property 未知类 for sequence: 36",
        ]

        summary = light_run_summary(
            lines,
            action="suggestions",
            options={"TARGET_LIST_NUMBERS": "SJ202608180001"},
            running=True,
            success=None,
            error="",
        )

        self.assertEqual(summary["write_success_count"], 1)
        self.assertEqual(summary["write_failure_count"], 1)
        self.assertEqual(summary["dropdown_failure_count"], 1)
        self.assertEqual(summary["dropdown_failures"][0]["sequence"], "36")
        self.assertIn("未知类", summary["dropdown_failures"][0]["category"])

    def test_current_run_lines_reads_complete_log_file(self) -> None:
        with TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "run.log"
            log_path.write_text("\n".join(f"line {index}" for index in range(220)), encoding="utf-8")

            lines = current_run_lines(log_path, fallback=["tail"])

            self.assertEqual(len(lines), 220)
            self.assertEqual(lines[0], "line 0")
            self.assertEqual(lines[-1], "line 219")

    def test_api_log_tail_reads_persisted_run_log_when_idle(self) -> None:
        with TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "run.log"
            log_path.write_text("\n".join(f"run line {index}" for index in range(170)), encoding="utf-8")

            with patch(
                "web_app.manager.status",
                return_value={"run_log_path": str(log_path), "log_tail": ["stale memory line"]},
            ):
                response = web_app.api_log_tail()

            payload = response.body.decode("utf-8")

        self.assertIn("run line 10", payload)
        self.assertIn("run line 169", payload)
        self.assertNotIn("stale memory line", payload)

    def test_todo_tasks_summary_prefers_utf8_json(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "data" / "logs"
            log_dir.mkdir(parents=True)
            (log_dir / "todo_tasks.json").write_text(
                '[{"试剂清单号":"SJ202608040001 加急","客户名称":"上海交通大学","申请人":"戚明燕"}]',
                encoding="utf-8",
            )

            summary = todo_tasks_summary(root)

            self.assertEqual(summary["rows"], 1)
            self.assertEqual(summary["tasks"][0]["list_number"], "SJ202608040001")
            self.assertEqual(summary["tasks"][0]["customer_name"], "上海交通大学")

    def test_parse_target_list_numbers_deduplicates_values(self) -> None:
        result = parse_target_list_numbers("SJ1, SJ2;SJ1\nSJ3")

        self.assertEqual(result, ["SJ1", "SJ2", "SJ3"])

    def test_run_options_normalizes_stale_urgent_todo_labels(self) -> None:
        options = run_options(
            target_list_numbers="SJ1 加急, SJ1;SJ2\nOTHER-SJ3",
            process_all_todos="false",
            process_all_todos_max="50",
            approval_write_mode="generate_library",
            approval_write_min_confidence="0.8",
            approval_write_batch_size="20",
            erp_write_backend="api_write_with_web_verify",
            auto_pass="false",
        )

        self.assertEqual(options["TARGET_LIST_NUMBERS"], "SJ1,SJ2,OTHER-SJ3")
        self.assertEqual(options["PROCESS_ALL_TODOS"], "false")

    def test_current_approval_list_number_uses_latest_processing_log(self) -> None:
        lines = [
            "Processing todo detail 1: SJ202609090001",
            "2026-09-09 10:00:01 [FLOW] START perform_auto_match",
            "Processing todo detail 2: SJ202609090002",
        ]

        self.assertEqual(current_approval_list_number(lines, {}), "SJ202609090002")

    def test_current_approval_list_number_falls_back_to_single_target_option(self) -> None:
        self.assertEqual(
            current_approval_list_number([], {"TARGET_LIST_NUMBERS": "SJ202609090003"}),
            "SJ202609090003",
        )

    def test_repair_display_text_keeps_valid_chinese(self) -> None:
        self.assertEqual(repair_display_text("成功"), "成功")

    def test_repair_display_text_restores_gbk_decoded_utf8(self) -> None:
        mojibake = "成功".encode("utf-8").decode("gbk")

        self.assertEqual(repair_display_text(mojibake), "成功")

    def test_repair_display_text_handles_common_gbk_replacement_mojibake(self) -> None:
        mojibake = "燃料及油品".encode("utf-8").decode("gbk", errors="replace")

        self.assertIn("燃料及油", repair_display_text(mojibake))

    def test_run_health_warns_on_business_failures(self) -> None:
        health = run_health(["Failed save operation(s): reagent_save_1"], True, "")

        self.assertEqual(health, "warning")

    def test_automation_failure_reason_detects_web_write_failure(self) -> None:
        reason = automation_failure_reason(
            [
                "Could not select physicochemical property 强反应 for sequence: 9",
                "2026-07-14T13:11:53 END suggestions",
            ]
        )

        self.assertIn("物化特性", reason)

    def test_stop_reports_not_stopped_when_idle(self) -> None:
        with TemporaryDirectory() as tmp:
            manager = AutomationJobManager(root_dir=Path(tmp))

            result = manager.stop()

            self.assertFalse(result["stopped"])

    def test_worker_process_not_started_after_stop_requested(self) -> None:
        with TemporaryDirectory() as tmp:
            src_dir = Path(tmp) / "src"
            src_dir.mkdir(parents=True)
            manager = AutomationJobManager(root_dir=Path(tmp), running=True)
            manager._stop_requested = True

            result = manager._run_worker_process("suggestions", {}, writer=None)  # type: ignore[arg-type]

            self.assertEqual(result, 130)
            self.assertIsNone(manager._process)

    def test_source_restart_command_uses_configured_port(self) -> None:
        with patch.dict("os.environ", {"WEB_UI_HOST": "127.0.0.1", "WEB_UI_PORT": "8123"}):
            command, cwd = web_ui_restart_command(frozen=False)

        self.assertIn("web_server_control", command)
        self.assertEqual(command[-1], "8123")
        self.assertTrue(cwd.endswith("src"))

    def test_frozen_restart_command_restarts_current_executable(self) -> None:
        command, cwd = web_ui_restart_command(frozen=True)

        self.assertEqual(command, [sys.executable])
        self.assertFalse(cwd.endswith("src"))

    def test_artifact_download_path_stays_inside_log_dir(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "data" / "logs"
            log_dir.mkdir(parents=True)
            artifact = log_dir / "ok.txt"
            artifact.write_text("ok", encoding="utf-8")
            outside = root / "data" / "logs_evil.txt"
            outside.write_text("no", encoding="utf-8")

            original = web_app.LOG_DIR
            web_app.LOG_DIR = log_dir
            try:
                self.assertEqual(artifact_path_for_download("ok.txt"), artifact.resolve())
                self.assertIsNone(artifact_path_for_download("../logs_evil.txt"))
            finally:
                web_app.LOG_DIR = original

    def test_artifact_summary_excludes_noisy_large_runtime_files(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "data" / "logs"
            log_dir.mkdir(parents=True)
            (log_dir / "approval_suggestions.xlsx").write_text("ok", encoding="utf-8")
            (log_dir / "web_run_stdout.txt").write_text("large aggregate log", encoding="utf-8")
            (log_dir / "reagent_memory_backup_20260817.sqlite").write_text("backup", encoding="utf-8")

            names = {item["name"] for item in artifact_summary(root)}

        self.assertIn("approval_suggestions.xlsx", names)
        self.assertNotIn("web_run_stdout.txt", names)
        self.assertNotIn("reagent_memory_backup_20260817.sqlite", names)

    def test_write_mode_options_expose_only_production_modes(self) -> None:
        template_text = (Path(__file__).resolve().parents[1] / "src" / "templates" / "partials" / "run.html").read_text(
            encoding="utf-8"
        )
        settings_text = (
            Path(__file__).resolve().parents[1] / "src" / "templates" / "partials" / "settings.html"
        ).read_text(encoding="utf-8")
        combined = template_text + settings_text

        self.assertIn('value="disabled"', combined)
        self.assertIn('value="multi_page"', combined)
        self.assertIn('value="generate_library"', combined)
        self.assertIn('name="erp_write_backend"', combined)
        self.assertIn('value="api_read_web_write"', combined)
        self.assertIn('value="api_write_with_web_verify"', combined)
        for retired in ["test_one", "save_one", "single_page"]:
            self.assertNotIn(f'<option value="{retired}"', combined)

    def test_logs_page_forces_log_refresh_while_running(self) -> None:
        script_text = (Path(__file__).resolve().parents[1] / "src" / "static" / "dashboard.js").read_text(
            encoding="utf-8"
        )

        self.assertIn("refreshLogTail({force: true})", script_text)
        self.assertIn("refreshLogTail({force: status.running || runJustFinished})", script_text)

    def test_run_summary_counts_api_write_lifecycle_events(self) -> None:
        summary = run_summary(
            [
                "[api_read_detail] list=SJ1 records=20",
                "[api_record_resolve] sequence=1 record_id=r1",
                "[api_record_resolve] sequence=2 failed=missing id",
                "[api_property_save] sequence=1 record_id=r1 saved=True verified=True detail=ok",
                "[api_property_confirmed] sequence=1 record_id=r1 category=易燃类",
                "[api_property_verify] sequence=1 warning=stable_id_confirmed_page_stale page_value=-; no duplicate save",
                "[api_property_verify] sequence=3 failed=stable record ID double read failed",
                "[api_fallback_web_write] sequence=2 reason=ERP API save_property endpoint is not configured.",
            ],
            action="suggestions",
            options={},
            running=False,
            success=True,
            error="",
        )

        self.assertEqual(summary["api_read_detail_count"], 1)
        self.assertEqual(summary["api_record_resolve_count"], 1)
        self.assertEqual(summary["api_record_resolve_failure_count"], 1)
        self.assertEqual(summary["api_write_attempt_count"], 1)
        self.assertEqual(summary["api_write_success_count"], 1)
        self.assertEqual(summary["write_success_count"], 1)
        self.assertEqual(summary["api_verify_failure_count"], 1)
        self.assertEqual(summary["api_page_stale_warning_count"], 1)
        self.assertEqual(summary["api_fallback_web_write_count"], 1)

    def test_api_confirmations_count_once_in_full_and_light_summaries(self) -> None:
        lines = [
            "[api_property_confirmed] sequence=1 record_id=667610 category=氧化剂",
            "[api_property_confirmed] sequence=1 record_id=667610 category=氧化剂",
            "[api_property_confirmed] sequence=2 record_id=667611 category=普通类",
            "Save verified for sequence 3: False (clicked_save=True)",
        ]
        options = dict(action="suggestions", options={}, running=False, success=True, error="")
        self.assertEqual(run_summary(lines, **options)["write_success_count"], 2)
        self.assertEqual(light_run_summary(lines, **options)["write_success_count"], 2)

    def test_api_page_warning_categories_are_distinct(self) -> None:
        lines = [
            "[api_property_verify] sequence=1 warning=stable_id_confirmed_page_not_located page_value=<not located>; no duplicate save",
            "[api_property_verify] sequence=2 warning=stable_id_confirmed_page_mismatch page_value=普通类; no duplicate save",
        ]
        options = dict(action="suggestions", options={}, running=False, success=True, error="")
        summary = light_run_summary(lines, **options)
        self.assertEqual(summary["api_page_not_located_warning_count"], 1)
        self.assertEqual(summary["api_page_mismatch_warning_count"], 1)
        self.assertEqual(summary["api_page_stale_warning_count"], 2)

    def test_run_summary_counts_search_time_and_batched_review_writes(self) -> None:
        summary = run_summary(
            [
                "2026-09-11 16:06:36 [FLOW] END   chemical_search (12.5s)",
                "Queued search-failure item for manual review: SJ1 / 1",
                "Queued manual review update: SJ1 / 2",
                "Flushed 2 total manual review row(s) in one batch write: queue.xlsx",
            ],
            action="suggestions",
            options={},
            running=False,
            success=True,
            error="",
        )

        self.assertEqual(summary["chemical_search_seconds"], 12.5)
        self.assertEqual(summary["manual_review_queued_count"], 1)
        self.assertEqual(summary["manual_review_updated_count"], 1)
        self.assertEqual(summary["manual_review_batch_flush_count"], 1)

    def test_run_summary_counts_missing_cas_identity_enrichment(self) -> None:
        summary = run_summary(
            [
                "Chemical identity enrichment: status=resolved english_candidate=true cas_candidates=2 elapsed_ms=422",
                "Chemical identity enrichment: status=failure english_candidate=false cas_candidates=0 elapsed_ms=10000",
                "Chemical identity enrichment verified: source=PubChem candidate_cas=64-17-5",
            ],
            action="suggestions",
            options={},
            running=False,
            success=True,
            error="",
        )

        self.assertEqual(summary["identity_enrichment_call_count"], 2)
        self.assertEqual(summary["identity_enrichment_english_candidate_count"], 1)
        self.assertEqual(summary["identity_enrichment_cas_candidate_count"], 2)
        self.assertEqual(summary["identity_enrichment_failure_count"], 1)
        self.assertEqual(summary["identity_enrichment_verified_count"], 1)

    def test_run_summary_counts_legacy_llm_seconds(self) -> None:
        summary = run_summary(
            ["LLM extraction completed in 3.5s"],
            action="suggestions",
            options={},
            running=False,
            success=True,
            error="",
        )

        self.assertEqual(summary["llm_batch_count"], 1)
        self.assertEqual(summary["llm_seconds"], 3.5)

    def test_dry_run_safety_gate_is_visible_in_web_ui(self) -> None:
        root = Path(__file__).resolve().parents[1]
        layout_text = (root / "src" / "templates" / "layout.html").read_text(encoding="utf-8")
        run_text = (root / "src" / "templates" / "partials" / "run.html").read_text(encoding="utf-8")
        settings_text = (root / "src" / "templates" / "partials" / "settings.html").read_text(encoding="utf-8")
        dashboard_js = (root / "src" / "static" / "dashboard.js").read_text(encoding="utf-8")

        self.assertIn("dryRunText", layout_text)
        self.assertIn("dryRunWarning", run_text)
        self.assertIn('name="app_dry_run"', settings_text)
        self.assertIn("updateDryRunUi", dashboard_js)
        self.assertIn('setCheckbox(settingsForm, "app_dry_run"', dashboard_js)

    def test_memory_sync_controls_are_visible_in_settings_ui(self) -> None:
        root = Path(__file__).resolve().parents[1]
        settings_text = (root / "src" / "templates" / "partials" / "settings.html").read_text(encoding="utf-8")
        dashboard_js = (root / "src" / "static" / "dashboard.js").read_text(encoding="utf-8")

        self.assertIn("试剂库同步", settings_text)
        self.assertIn('class="settings-section memory-sync-section"', settings_text)
        self.assertIn('name="memory_sync_enabled"', settings_text)
        self.assertIn('name="memory_sync_base_url"', settings_text)
        self.assertIn('id="uploadMemorySyncButton"', settings_text)
        memory_sync_section = settings_text.split("试剂库同步", 1)[0].rsplit("<section", 1)[-1]
        self.assertNotIn("update-section", memory_sync_section)
        self.assertIn("/api/memory/sync/upload", dashboard_js)
        self.assertIn("/api/memory/sync/download", dashboard_js)
        self.assertIn('setCheckbox(settingsForm, "memory_sync_enabled"', dashboard_js)

    def test_memory_sync_api_surfaces_clear_configuration_errors(self) -> None:
        with patch("web_app.test_memory_sync_connection", side_effect=MemorySyncError("WebDAV 用户名或应用密码未配置。")):
            with self.assertRaises(web_app.HTTPException) as context:
                web_app.api_memory_sync_test()

        self.assertEqual(context.exception.status_code, 400)
        self.assertIn("应用密码", str(context.exception.detail))

    def test_memory_sync_download_conflict_uses_409_response(self) -> None:
        with patch(
            "web_app.download_memory_sync",
            side_effect=MemorySyncError(
                "本地和云端试剂库可能存在冲突，未自动覆盖本地库。",
                status_code=409,
                payload={"conflict": True},
            ),
        ):
            with self.assertRaises(web_app.HTTPException) as context:
                web_app.api_memory_sync_download()

        self.assertEqual(context.exception.status_code, 409)
        self.assertTrue(context.exception.detail["conflict"])

    def test_web_write_mode_normalizes_retired_values(self) -> None:
        self.assertEqual(normalize_web_write_mode("save_one"), "disabled")
        self.assertEqual(normalize_web_write_mode("unknown"), "disabled")
        self.assertEqual(normalize_web_write_mode("disabled"), "disabled")
        self.assertEqual(normalize_web_write_mode("generate_library"), "generate_library")

        options = run_options(
            target_list_numbers="SJ1",
            process_all_todos="",
            process_all_todos_max="50",
            approval_write_mode="disabled",
            approval_write_min_confidence="0.8",
            approval_write_batch_size="3",
            erp_write_backend="unknown",
            auto_pass="",
        )

        self.assertEqual(options["APPROVAL_WRITE_MODE"], "disabled")
        self.assertEqual(options["ERP_WRITE_BACKEND"], "web_ui")
        self.assertEqual(options["APPROVAL_WRITE_BATCH_SIZE"], "3")

    def test_atomic_write_text_replaces_existing_file(self) -> None:
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.yaml"
            path.write_text("old: true\n", encoding="utf-8")

            atomic_write_text(path, "new: true\n")

            self.assertEqual(path.read_text(encoding="utf-8"), "new: true\n")
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_api_status_does_not_call_heavy_dashboard_summaries(self) -> None:
        with (
            patch("web_app.approval_summary", side_effect=AssertionError("approval should be lazy")),
            patch("web_app.review_queue_summary", side_effect=AssertionError("review should be lazy")),
            patch("web_app.artifact_summary", side_effect=AssertionError("artifacts should be lazy")),
        ):
            response = web_app.api_status()

        self.assertEqual(response.status_code, 200)


if __name__ == "__main__":
    unittest.main()
