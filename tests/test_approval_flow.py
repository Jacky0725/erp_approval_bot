from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd


ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))

from approval_flow import ApprovalFlowMixin  # noqa: E402
from approval_writer import ApprovalWriter  # noqa: E402
from excel_exports import ExcelExportsMixin  # noqa: E402
from reagent_memory import ReagentMemory  # noqa: E402
from reagent_page import ReagentPageMixin  # noqa: E402
from review_queue import ReviewQueueMixin  # noqa: E402
from rule_engine import RuleEngine  # noqa: E402
from stage_logger import StageLogger  # noqa: E402


class Bot(ApprovalFlowMixin, ReagentPageMixin):
    pass


class V1NoEvidenceBusinessPolicyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.engine = RuleEngine.from_structured_excel(ROOT_DIR / "config" / "rules_structured.xlsx")

    def test_primary_component_concentration_and_formulation(self) -> None:
        for name, component in (("4%次氯酸钠水溶液", "次氯酸钠"),
                                ("氢氧化钾1mol/L水溶液", "氢氧化钾"),
                                ("稀释10倍石墨烯量子点", "石墨烯量子点")):
            with self.subTest(name=name):
                profile = Bot.v1_primary_component_profile(name)
                self.assertEqual(profile["primary_component"], component)
        for name in ("乙醇/丙酮混合溶液", "某品牌复合溶液", "石墨烯乙醇分散液", "50%硫酸"):
            with self.subTest(name=name):
                self.assertIsNone(Bot.v1_primary_component_profile(name))

    def test_higher_priority_primary_component_wins(self) -> None:
        bot = Bot()
        result, _ = bot.v1_primary_component_classification(
            {"试剂名称": "4%次氯酸钠水溶液"}, {}, {},
            {"final_category": "刺激性", "need_manual_review": False}, self.engine,
        )
        self.assertEqual(result["final_category"], "氧化剂")

    def test_explicit_chemical_names_use_local_rules_then_ordinary(self) -> None:
        bot = Bot()
        bot.settings = {"approval": {"pipeline_version": "v1", "v1": {"formal_rule_direct_write": True}}}
        bot.root_dir = ROOT_DIR
        search = {"source": "", "identity_status": "unresolved", "need_manual_review": True,
                  "relevance_passed": False, "evidence_quality": "none"}
        for name in ("赤藓糖醇", "钼酸钠二水合物", "三氧化钼(Molybdenum(VI)oxide)"):
            with self.subTest(name=name):
                reagent = {"试剂名称": name, "CAS号": "", "序号": "1"}
                name_result = {"standard_name": name, "cleaned_name": name, "suspected_invalid_name": False}
                initial = self.engine.classify({"reagent_name": name, "ordinary_evidence_complete": False})
                decision, result = bot.v1_classify_without_web_evidence(
                    reagent, name_result, search, initial, self.engine,
                )
                self.assertEqual(decision["final_category"], "普通类")
                self.assertFalse(decision["need_manual_review"])
                self.assertEqual(result["v1_no_web_evidence_policy"], "clear_name_without_evidence")
                suggestion = bot._approval_suggestion_row(reagent, name_result, result, {}, decision)
                self.assertFalse(suggestion["需人工复核"])
                self.assertEqual(suggestion["V1无网页证据业务口径"], "clear_name_without_evidence")
                self.assertIn("不表示已证明无危险性", str(suggestion))
                self.assertEqual(len(bot.high_confidence_write_candidates([suggestion])), 1)

    def test_local_hazard_name_rule_precedes_ordinary(self) -> None:
        bot = Bot()
        bot.settings = {"approval": {"pipeline_version": "v1"}}
        result, _ = bot.v1_classify_without_web_evidence(
            {"试剂名称": "硝酸锂"}, {"standard_name": "硝酸锂"},
            {"source": "", "identity_status": "unresolved", "need_manual_review": True},
            {"final_category": "", "need_manual_review": True}, self.engine,
        )
        self.assertEqual(result["final_category"], "氧化剂")
        self.assertEqual(result["v1_no_web_evidence_policy"], "local_name_rule")
        self.assertIn("本地名称规则", result["reason"])

    def test_invalid_and_incomplete_formulation_do_not_use_clear_name_fallback(self) -> None:
        bot = Bot()
        bot.settings = {}
        initial = {"final_category": "", "need_manual_review": True}
        for reagent, name_result, search in (
            ({"试剂名称": "未知配方溶液"}, {}, {}),
            ({"试剂名称": "偶联剂TM-P"}, {}, {}),
            ({"试剂名称": "某化学酸"}, {"suspected_invalid_name": True}, {}),
            ({"试剂名称": "乙醇混合液"}, {}, {"is_mixture": True, "composition_complete": False}),
        ):
            with self.subTest(name=reagent["试剂名称"]):
                result, details = bot.v1_classify_without_web_evidence(reagent, name_result, search, initial, self.engine)
                self.assertEqual(result, initial)
                self.assertNotIn("v1_no_web_evidence_policy", details)

    def test_batch_worker_skip_branch_still_applies_no_evidence_policy(self) -> None:
        bot = Bot()
        bot.settings = {"approval": {"pipeline_version": "v1", "enable_llm_manual_review_advice": False}}
        item = {
            "index": 0, "progress": "test 1/1", "reagent": {"试剂名称": "赤藓糖醇", "CAS号": ""},
            "name_result": {"standard_name": "赤藓糖醇", "cleaned_name": "赤藓糖醇"},
            "search_result": {"source": "", "identity_status": "unresolved", "need_manual_review": True,
                              "relevance_passed": False, "evidence_quality": "none"},
        }
        with patch.object(Bot, "search_result_should_skip_llm", return_value=True):
            extracted, decision = bot.extract_and_classify_worker(item, self.engine)
        self.assertEqual(decision["final_category"], "普通类")
        self.assertFalse(decision["need_manual_review"])
        self.assertEqual(item["search_result"]["identity_status"], "v1_local_clear_name")

    def test_retired_pipeline_settings_cannot_disable_v1_fallback(self) -> None:
        empty = {"final_category": "", "need_manual_review": True}
        for pipeline in ("v1", "v2", "v3"):
            with self.subTest(pipeline=pipeline):
                bot = Bot()
                bot.settings = {"approval": {"pipeline_version": pipeline}}
                selected, _ = bot.v1_classify_without_web_evidence(
                    {"试剂名称": "赤藓糖醇"}, {"standard_name": "赤藓糖醇"},
                    {"source": "", "identity_status": "unresolved"}, empty, self.engine,
                )
                self.assertEqual(selected["final_category"], "普通类")

    def test_unclear_product_name_still_does_not_use_name_fallback(self) -> None:
        empty = {"final_category": "", "need_manual_review": True}
        bot = Bot()
        bot.settings = {"approval": {"pipeline_version": "v3"}}
        selected, _ = bot.v1_classify_without_web_evidence(
            {"试剂名称": "偶联剂TM-P"}, {"standard_name": "偶联剂TM-P"},
            {"source": "", "identity_status": "unresolved"}, empty, self.engine,
        )
        self.assertEqual(selected, empty)


class ApprovalFlowPropertyMatchTest(unittest.TestCase):
    def test_api_webpage_verification_samples_but_always_checks_canary(self) -> None:
        settings = {"web_verify_after_api_write": True, "web_verify_sample_every": 5}
        self.assertTrue(Bot.should_verify_api_page(1, True, settings))
        self.assertFalse(Bot.should_verify_api_page(1, False, settings))
        self.assertTrue(Bot.should_verify_api_page(5, False, settings))
        self.assertTrue(Bot.should_verify_api_page(1, True, {"web_verify_after_api_write": False}))

    def test_property_value_matches_duplicate_fixed_column_text(self) -> None:
        writer = ApprovalWriter()

        self.assertTrue(Bot.property_value_matches("\u666e\u901a\u7c7b \u666e\u901a\u7c7b", "\u666e\u901a\u7c7b", writer))

    def test_property_value_rejects_conflicting_duplicate_text(self) -> None:
        writer = ApprovalWriter()

        self.assertFalse(Bot.property_value_matches("\u666e\u901a\u7c7b \u6613\u71c3\u7c7b", "\u666e\u901a\u7c7b", writer))

    def test_local_only_successful_save_allows_auto_pass_precheck(self) -> None:
        bot = Bot()
        bot.save_results = [{"name": "local_approval_suggestions", "success": True, "detail": "xlsx"}]

        self.assertTrue(bot.all_save_operations_successful())

    def test_no_save_result_still_blocks_auto_pass_precheck(self) -> None:
        bot = Bot()
        bot.save_results = []

        self.assertFalse(bot.all_save_operations_successful())

    def test_auto_pass_disabled_skips_page_precheck(self) -> None:
        class AutoPassBot(Bot):
            def read_detail_info(self, page: object) -> dict[str, str]:
                raise AssertionError("AUTO_PASS=false should not read page detail info")

            def find_unmatched_reagents_across_all_pages(self, page: object) -> list[dict[str, str]]:
                raise AssertionError("AUTO_PASS=false should not inspect reagent pages")

        with patch.dict(os.environ, {"AUTO_PASS": "false"}, clear=False):
            AutoPassBot().try_auto_pass_current_task(object())

    def test_dry_run_skips_auto_pass_even_when_enabled(self) -> None:
        class AutoPassBot(Bot):
            def __init__(self) -> None:
                self.settings = {"app": {"dry_run": True}}

            def read_detail_info(self, page: object) -> dict[str, str]:
                raise AssertionError("dry-run should not read page detail info for auto-pass")

            def click_top_approve_button(self, page: object) -> None:
                raise AssertionError("dry-run should not click approve")

        with patch.dict(os.environ, {"AUTO_PASS": "true"}, clear=False):
            AutoPassBot().try_auto_pass_current_task(object())

    def test_auto_pass_page_precheck_failure_blocks_without_raising(self) -> None:
        class AutoPassBot(Bot):
            def __init__(self) -> None:
                self.auto_match_succeeded = True
                self.save_results = [{"name": "reagent_save_1", "success": True, "detail": ""}]

            def read_detail_info(self, page: object) -> dict[str, str]:
                return {"\u5f53\u524d\u6e05\u5355\u53f7": "SJ202607020001"}

            def find_unmatched_reagents_across_all_pages(self, page: object) -> list[dict[str, str]]:
                raise RuntimeError("header missing")

            def current_list_has_manual_review_item(self, list_number: str) -> tuple[bool, str]:
                return False, ""

            def click_top_approve_button(self, page: object) -> None:
                raise AssertionError("Auto-pass should be blocked when page verification fails")

        with patch.dict(os.environ, {"AUTO_PASS": "true"}, clear=False):
            AutoPassBot().try_auto_pass_current_task(object())

    def test_dry_run_blocks_webpage_write_candidates(self) -> None:
        class DryRunBot(Bot):
            def __init__(self) -> None:
                self.settings = {
                    "app": {"dry_run": True},
                    "approval": {"write_mode": "multi_page", "write_min_confidence": 0.7},
                    "reagent": {"physicochemical_property_options": ["\u666e\u901a\u7c7b"]},
                }

            def find_reagent_row_by_sequence(self, page: object, sequence: str, reagent_name: str, cas: str) -> object:
                raise AssertionError("dry-run should not look up editable rows")

        suggestion = {
            "\u5e8f\u53f7": "1",
            "\u8bd5\u5242\u540d\u79f0": "\u53ef\u5199\u5165\u8bd5\u5242",
            "CAS\u53f7": "64-17-5",
            "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
            "\u7f6e\u4fe1\u5ea6": 0.95,
            "\u9700\u4eba\u5de5\u590d\u6838": False,
        }

        with patch.dict(os.environ, {}, clear=True):
            result = DryRunBot().apply_approval_write_mode(object(), [suggestion])

        self.assertEqual(result["attempted"], set())
        self.assertEqual(result["failed"], set())
        self.assertEqual(len(result["handled"]), 1)

    def test_approval_write_mode_unknown_values_fail_closed(self) -> None:
        bot = Bot()
        bot.settings = {"approval": {"write_mode": "single_page"}}

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot.approval_write_mode(), "disabled")

        with patch.dict(os.environ, {"APPROVAL_WRITE_MODE": "surprise"}, clear=True):
            self.assertEqual(bot.approval_write_mode(), "disabled")

    def test_duplicate_same_reagent_suggestions_use_highest_risk_category(self) -> None:
        bot = Bot()
        suggestions = [
            {
                "序号": "13",
                "试剂名称": "2-甲基-1-丙烯基氯化镁0.5M四氢呋喃溶液",
                "CAS号": "5674-01-01",
                "最终建议类别": "强反应",
                "规则原因": "有格氏试剂证据",
                "置信度": 0.9,
                "需人工复核": False,
            },
            {
                "序号": "14",
                "试剂名称": "2-甲基-1-丙烯基氯化镁0.5M四氢呋喃溶液",
                "CAS号": "5674-01-01",
                "最终建议类别": "普通类",
                "规则原因": "网站资料不足",
                "置信度": 0.9,
                "需人工复核": False,
            },
        ]

        normalized = bot.enforce_duplicate_suggestion_consistency(suggestions)

        self.assertEqual([item["最终建议类别"] for item in normalized], ["强反应", "强反应"])
        self.assertIn("相同试剂出现不同判定", normalized[1]["规则原因"])

    def test_verified_approval_suggestion_is_stored_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = Bot()
            bot.root_dir = Path(tmp)
            bot.settings = {
                "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                "memory": {"min_confidence": 0.8},
                "reagent": {"physicochemical_property_options": ["强反应"]},
            }
            suggestion = {
                "序号": "13",
                "试剂名称": "2-甲基-1-丙烯基氯化镁0.5M四氢呋喃溶液",
                "CAS号": "5674-01-01",
                "清洗后名称": "2-甲基-1-丙烯基氯化镁四氢呋喃溶液",
                "标准化名称": "2-甲基-1-丙烯基氯化镁四氢呋喃溶液",
                "最终建议类别": "强反应",
                "规则原因": "有格氏试剂证据",
                "置信度": 0.92,
                "需人工复核": False,
                "查询来源": "Chemsrc",
            }

            self.assertTrue(bot.remember_verified_approval_suggestion(suggestion, "强反应"))

            memory = ReagentMemory.from_settings(bot.settings, bot.root_dir)
            row = memory.lookup(raw_name="2-甲基-1-丙烯基氯化镁0.5M四氢呋喃溶液")
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["final_category"], "强反应")

    def test_verified_erp_write_is_stored_despite_prewrite_manual_review_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = Bot()
            bot.root_dir = Path(tmp)
            bot.settings = {
                "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                "memory": {"min_confidence": 0.8},
            }
            suggestion = {
                "试剂名称": "低置信试剂",
                "最终建议类别": "普通类",
                "规则原因": "需要人工判断",
                "置信度": 0.9,
                "需人工复核": True,
            }

            self.assertTrue(bot.remember_verified_approval_suggestion(suggestion, "普通类"))

            memory = ReagentMemory.from_settings(bot.settings, bot.root_dir)
            row = memory.lookup(raw_name="低置信试剂")
            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["final_category"], "普通类")
            self.assertEqual(row["source"], "verified_erp_write")

    def test_verified_clear_name_fallback_preserves_provenance_in_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = Bot()
            bot.root_dir = Path(tmp)
            bot.settings = {"paths": {"reagent_memory_sqlite": "data/memory.sqlite"}, "memory": {"min_confidence": 0.8}}
            suggestion = {
                "试剂名称": "赤藓糖醇", "最终建议类别": "普通类",
                "规则原因": "未取得可用的本地危险性或网页证据；按无证据业务兜底归普通类。此结论不表示已证明无危险性。",
                "命中规则ID": "BUS-NOR-CLEAR-NAME-NO-EVIDENCE-001",
                "V1无网页证据业务口径": "clear_name_without_evidence", "_erp_record_id": "123",
            }
            self.assertTrue(bot.remember_verified_approval_suggestion(suggestion, "普通类"))
            row = ReagentMemory.from_settings(bot.settings, bot.root_dir).lookup(raw_name="赤藓糖醇")
            self.assertIsNotNone(row)
            self.assertIn("无证据业务兜底", row["reason"])
            self.assertIn("BUS-NOR-CLEAR-NAME-NO-EVIDENCE-001", row["reason"])

    def test_verified_v3_write_promotes_reliable_cas_only_to_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bot = Bot()
            bot.root_dir = Path(tmp)
            bot.settings = {
                "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                "memory": {"min_confidence": 0.8},
            }
            suggestion = {
                "序号": "7", "试剂名称": "乙醇", "清洗后名称": "乙醇",
                "标准化名称": "乙醇", "CAS号": "-", "网页候选CAS": "64-17-5",
                "V3候选CAS可靠": True, "V3可核验直写": True,
                "最终建议类别": "易燃类", "规则原因": "液体闪点 13℃",
                "置信度": 0.9, "需人工复核": False,
                "查询来源": "aliyun_bailian_v3_web_search",
                "查询URL": "https://source.example", "_erp_record_id": "123",
            }
            self.assertTrue(bot.remember_verified_approval_suggestion(suggestion, "易燃类"))
            self.assertEqual(suggestion["CAS号"], "-")
            memory = ReagentMemory.from_settings(bot.settings, bot.root_dir)
            row = memory.lookup(raw_name="乙醇")
            assert row is not None
            self.assertEqual(row["cas"], "64-17-5")
            self.assertIn('"erp_cas": "-"', (bot.root_dir / "data/logs/v3_candidate_cas_audit.jsonl").read_text(encoding="utf-8"))

    def test_api_saved_but_uncertain_never_repeats_via_webpage(self) -> None:
        from erp_api_client import ApiWriteResult

        class ApiClient:
            def configuration_status(self) -> dict[str, object]:
                return {"configured": True, "write_enabled": True}

            def fetch_reagent_detail(self, list_number: str) -> list[dict[str, str]]:
                return [{"序号": "7", "试剂名称": "乙醇", "_erp_record_id": "123"}]

            def resolve_reagent_record_id(self, suggestion: dict[str, object], records: list[dict[str, str]]):
                return "123", records[0]

            def save_physicochemical_property(self, suggestion: dict[str, object], category: str, *, allow_canary: bool):
                return ApiWriteResult(True, True, False, "API saved but initial read-back was old", True, "123")

            def confirm_property_twice_by_id(self, record_id: str, category: str, identity: dict[str, object]) -> bool:
                return False

        class ApiBot(Bot):
            def __init__(self, root_dir: Path):
                self.root_dir = root_dir
                self.settings = {"app": {"dry_run": False}, "approval": {"write_mode": "multi_page", "write_min_confidence": 0.7},
                                 "reagent": {"physicochemical_property_options": ["易燃类"]}}
                self.save_results = []
                self.manual_failures = []

            def high_confidence_write_candidates(self, rows):
                return rows

            def queue_low_confidence_write_skips(self, rows, *, min_confidence: float) -> None:
                return None

            def erp_write_backend(self):
                return "api_write_with_web_verify"

            def erp_api_discovery_settings(self):
                return {"enabled": False, "status": "verified"}

            def current_detail_list_number(self):
                return "SJ1"

            def add_manual_review_item_from_write_failure(self, suggestion, reason):
                self.manual_failures.append(reason)

        suggestion = {"试剂清单号": "SJ1", "序号": "7", "试剂名称": "乙醇", "CAS号": "-",
                      "最终建议类别": "易燃类", "置信度": 0.9, "需人工复核": False}
        with tempfile.TemporaryDirectory() as tmp:
            bot = ApiBot(Path(tmp))
            with patch.dict(os.environ, {}, clear=True), patch("approval_flow.ErpApiClient", return_value=ApiClient()):
                result = bot.apply_approval_write_mode(object(), [suggestion])
        self.assertEqual(result["failed"], {bot.suggestion_work_key(suggestion)})
        self.assertEqual(result["handled"], set())
        self.assertEqual(len(bot.manual_failures), 1)


class ApprovalSuggestionExportTest(unittest.TestCase):
    def test_save_outputs_keep_latest_list_specific_and_aggregate_files(self) -> None:
        class ExportBot(ApprovalFlowMixin, ExcelExportsMixin):
            pass

        with tempfile.TemporaryDirectory() as temp_dir:
            bot = ExportBot()
            bot.root_dir = Path(temp_dir)
            bot.settings = {"paths": {"audit_log_dir": "logs"}}
            bot._current_detail_info = {"当前清单号": "SJ202606300009"}

            saved_paths = bot.save_approval_suggestions_outputs(
                [
                    {
                        "序号": "3",
                        "试剂名称": "测试试剂",
                        "CAS号": "-",
                        "最终建议类别": "普通类",
                    }
                ]
            )

            log_dir = Path(temp_dir) / "logs"
            self.assertEqual(
                {path.name for path in saved_paths},
                {
                    "approval_suggestions.xlsx",
                    "approval_suggestions_SJ202606300009.xlsx",
                    "approval_suggestions_all.xlsx",
                },
            )
            aggregate = pd.read_excel(log_dir / "approval_suggestions_all.xlsx")
            self.assertEqual(aggregate.loc[0, "试剂清单号"], "SJ202606300009")

            bot._current_detail_info = {"当前清单号": "SJ202606300010"}
            bot.save_approval_suggestions_outputs(
                [
                    {
                        "序号": "1",
                        "试剂名称": "第二清单试剂",
                        "CAS号": "-",
                        "最终建议类别": "普通类",
                    }
                ]
            )
            aggregate = pd.read_excel(log_dir / "approval_suggestions_all.xlsx")
            self.assertEqual(set(aggregate["试剂清单号"].astype(str)), {"SJ202606300009", "SJ202606300010"})

    def test_web_write_failures_are_exported_with_natural_reason(self) -> None:
        class ExportBot(ApprovalFlowMixin, ExcelExportsMixin):
            pass

        with tempfile.TemporaryDirectory() as temp_dir:
            bot = ExportBot()
            bot.root_dir = Path(temp_dir)
            bot.settings = {"paths": {"audit_log_dir": "logs"}}
            bot._current_detail_info = {"当前清单号": "SJ202607200001", "客户名称": "测试客户", "申请人": "tester"}
            bot.web_write_failures = []

            bot.record_web_write_failure(
                {
                    "序号": "9",
                    "试剂名称": "测试试剂",
                    "CAS号": "64-17-5",
                    "清洗后名称": "乙醇",
                    "标准化名称": "乙醇",
                    "规则判定类别": "易燃液体",
                    "最终建议类别": "易燃类",
                    "置信度": 0.92,
                    "需人工复核": False,
                },
                "易燃类",
                "could not select 易燃类",
            )
            output_path = bot.write_web_write_failures()

            self.assertIsNotNone(output_path)
            assert output_path is not None
            frame = pd.read_excel(output_path)
            self.assertEqual(frame.loc[0, "试剂清单号"], "SJ202607200001")
            self.assertIn("没有在物化特性下拉框中成功选中 易燃类", frame.loc[0, "写入失败原因"])

    def test_web_write_failure_is_cleared_after_later_success(self) -> None:
        class ExportBot(ApprovalFlowMixin, ExcelExportsMixin):
            pass

        bot = ExportBot()
        bot._current_detail_info = {"当前清单号": "SJ202607200001"}
        suggestion = {
            "序号": "9",
            "试剂名称": "测试试剂",
            "CAS号": "64-17-5",
        }
        bot.web_write_failures = []

        bot.record_web_write_failure(suggestion, "易燃类", "could not select 易燃类")
        self.assertEqual(len(bot.web_write_failures), 1)
        bot.clear_web_write_failure(suggestion)

        self.assertEqual(bot.web_write_failures, [])

    def test_empty_web_write_failures_removes_stale_file(self) -> None:
        class ExportBot(ApprovalFlowMixin, ExcelExportsMixin):
            pass

        with tempfile.TemporaryDirectory() as temp_dir:
            bot = ExportBot()
            bot.root_dir = Path(temp_dir)
            bot.settings = {"paths": {"audit_log_dir": "logs"}}
            log_dir = Path(temp_dir) / "logs"
            log_dir.mkdir(parents=True)
            stale_path = log_dir / "web_write_failures.xlsx"
            stale_path.write_text("stale", encoding="utf-8")
            bot.web_write_failures = []

            result = bot.write_web_write_failures()

            self.assertIsNone(result)
            self.assertFalse(stale_path.exists())


class ApprovalFlowTodoLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self._manual_advice_env = patch.dict(
            os.environ,
            {"ENABLE_LLM_MANUAL_REVIEW_ADVICE": "false"},
            clear=False,
        )
        self._manual_advice_env.start()

    def tearDown(self) -> None:
        self._manual_advice_env.stop()

    def test_todo_list_numbers_strip_urgent_suffix(self) -> None:
        bot = Bot()

        result = bot.todo_list_numbers(
            [
                {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170001 \u52a0\u6025"},
                {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170002"},
                {"\u8bd5\u5242\u6e05\u5355\u53f7": ""},
            ]
        )

        self.assertEqual(result, ["SJ202606170001", "SJ202606170002"])

    def test_next_unprocessed_list_number_skips_current_run_processed_items(self) -> None:
        bot = Bot()
        tasks = [
            {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170001"},
            {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170002"},
        ]

        result = bot.next_unprocessed_list_number(tasks, {"SJ202606170001"})

        self.assertEqual(result, "SJ202606170002")

    def test_next_unprocessed_list_number_returns_empty_when_all_visible_tasks_processed(self) -> None:
        bot = Bot()
        tasks = [{"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170001"}]

        result = bot.next_unprocessed_list_number(tasks, {"SJ202606170001"})

        self.assertEqual(result, "")

    def test_selected_todos_are_processed_even_when_not_on_current_page(self) -> None:
        class SelectedBot(Bot):
            def __init__(self) -> None:
                self.target_list_numbers = ["SJ202606170001", "SJ202606170002"]
                self.processed: list[str] = []

            def enter_reagent_judgement_page(self, page: object) -> None:
                return None

            def read_all_todo_tasks(self, page: object) -> list[dict[str, str]]:
                return [
                    {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170001"},
                    {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170002"},
                ]

            def generate_approval_suggestions(self, page: object) -> None:
                self.processed.append(self.target_list_number)

        bot = SelectedBot()

        bot.generate_selected_todo_approval_suggestions(object())

        self.assertEqual(bot.processed, ["SJ202606170001", "SJ202606170002"])

    def test_selected_todos_skip_items_no_longer_in_refreshed_todo_list(self) -> None:
        class SelectedBot(Bot):
            def __init__(self) -> None:
                self.target_list_numbers = ["SJ202606170001", "SJ202606170002"]
                self.processed: list[str] = []

            def enter_reagent_judgement_page(self, page: object) -> None:
                return None

            def read_all_todo_tasks(self, page: object) -> list[dict[str, str]]:
                return [{"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170002"}]

            def generate_approval_suggestions(self, page: object) -> None:
                self.processed.append(self.target_list_number)

        bot = SelectedBot()

        bot.generate_selected_todo_approval_suggestions(object())

        self.assertEqual(bot.processed, ["SJ202606170002"])

    def test_selected_todo_with_urgent_suffix_matches_refreshed_list_number(self) -> None:
        class SelectedBot(Bot):
            def __init__(self) -> None:
                self.target_list_numbers = ["SJ202607200002 加急"]
                self.processed: list[str] = []

            def enter_reagent_judgement_page(self, page: object) -> None:
                return None

            def read_all_todo_tasks(self, page: object) -> list[dict[str, str]]:
                return [{"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202607200002"}]

            def generate_approval_suggestions(self, page: object) -> None:
                self.processed.append(self.target_list_number)

        bot = SelectedBot()

        bot.generate_selected_todo_approval_suggestions(object())

        self.assertEqual(bot.processed, ["SJ202607200002"])

    def test_all_todos_uses_all_pages_snapshot(self) -> None:
        class AllTodoBot(Bot):
            def __init__(self) -> None:
                self.processed: list[str] = []

            def enter_reagent_judgement_page(self, page: object) -> None:
                return None

            def read_all_todo_tasks(self, page: object) -> list[dict[str, str]]:
                return [
                    {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170001"},
                    {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170002"},
                ]

            def generate_approval_suggestions(self, page: object) -> None:
                self.processed.append(self.target_list_number)

        bot = AllTodoBot()

        with patch.dict(os.environ, {"PROCESS_ALL_TODOS_MAX": "50"}, clear=True):
            bot.generate_all_todo_approval_suggestions(object())

        self.assertEqual(bot.processed, ["SJ202606170001", "SJ202606170002"])

    def test_scheduled_all_todos_skips_pending_manual_review_lists(self) -> None:
        class ScheduledTodoBot(Bot):
            def __init__(self) -> None:
                self.processed: list[str] = []

            def enter_reagent_judgement_page(self, page: object) -> None:
                return None

            def read_all_todo_tasks(self, page: object) -> list[dict[str, str]]:
                return [
                    {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170001"},
                    {"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170002"},
                ]

            def current_list_has_manual_review_item(self, list_number: str) -> tuple[bool, str]:
                return list_number == "SJ202606170001", "pending manual review"

            def generate_approval_suggestions(self, page: object) -> None:
                self.processed.append(self.target_list_number)

        bot = ScheduledTodoBot()

        with patch.dict(
            os.environ,
            {
                "PROCESS_ALL_TODOS_MAX": "50",
                "SCHEDULED_RUN": "true",
                "SCHEDULED_SKIP_MANUAL_REVIEW_LISTS": "true",
            },
            clear=True,
        ):
            bot.generate_all_todo_approval_suggestions(object())

        self.assertEqual(bot.processed, ["SJ202606170002"])

    def test_manual_all_todos_does_not_apply_scheduled_review_filter(self) -> None:
        class ManualTodoBot(Bot):
            def __init__(self) -> None:
                self.processed: list[str] = []

            def enter_reagent_judgement_page(self, page: object) -> None:
                return None

            def read_all_todo_tasks(self, page: object) -> list[dict[str, str]]:
                return [{"\u8bd5\u5242\u6e05\u5355\u53f7": "SJ202606170001"}]

            def current_list_has_manual_review_item(self, list_number: str) -> tuple[bool, str]:
                raise AssertionError("Manual runs should not apply scheduled skip filtering")

            def generate_approval_suggestions(self, page: object) -> None:
                self.processed.append(self.target_list_number)

        bot = ManualTodoBot()

        with patch.dict(os.environ, {"PROCESS_ALL_TODOS_MAX": "50"}, clear=True):
            bot.generate_all_todo_approval_suggestions(object())

        self.assertEqual(bot.processed, ["SJ202606170001"])

    def test_max_process_all_todos_count_has_safe_default_and_minimum(self) -> None:
        bot = Bot()

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot.max_process_all_todos_count(), 50)

        with patch.dict(os.environ, {"PROCESS_ALL_TODOS_MAX": "0"}, clear=True):
            self.assertEqual(bot.max_process_all_todos_count(), 1)

        with patch.dict(os.environ, {"PROCESS_ALL_TODOS_MAX": "abc"}, clear=True):
            self.assertEqual(bot.max_process_all_todos_count(), 50)

    def test_parallel_worker_count_defaults_to_three_and_clamps(self) -> None:
        bot = Bot()
        bot.settings = {}

        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(bot.parallel_worker_count(), 3)

        with patch.dict(os.environ, {"APPROVAL_PARALLEL_WORKERS": "0"}, clear=True):
            self.assertEqual(bot.parallel_worker_count(), 1)

        with patch.dict(os.environ, {"APPROVAL_PARALLEL_WORKERS": "99"}, clear=True):
            self.assertEqual(bot.parallel_worker_count(), 8)

        with patch.dict(os.environ, {"APPROVAL_PARALLEL_WORKERS": "abc"}, clear=True):
            self.assertEqual(bot.parallel_worker_count(), 3)

    def test_empty_extracted_evidence_does_not_force_manual_review(self) -> None:
        bot = Bot()

        result = bot._suggestion_needs_manual_review(
            search_result={"need_manual_review": False, "relevance_passed": True},
            name_result={"need_manual_review": False},
            extracted={"confidence": 0.0, "evidence": []},
            classification={"need_manual_review": False, "final_category": "\u666e\u901a\u7c7b"},
        )

        self.assertFalse(result)

    def test_trusted_search_resolution_can_clear_name_manual_review(self) -> None:
        bot = Bot()

        result = bot._suggestion_needs_manual_review(
            search_result={
                "source": "Chemsrc",
                "need_manual_review": False,
                "relevance_passed": True,
                "source_confidence": 0.92,
                "cas": "1310-73-2",
            },
            name_result={
                "standard_name": "氢氧化钠",
                "cas": "1310-73-2",
                "confidence": 0.92,
                "need_manual_review": True,
                "web_verified_alias": True,
            },
            extracted={"confidence": 0.8, "evidence": []},
            classification={"need_manual_review": False, "final_category": "\u666e\u901a\u7c7b"},
        )

        self.assertFalse(result)

    def test_classification_manual_review_still_blocks_verified_name(self) -> None:
        bot = Bot()

        result = bot._suggestion_needs_manual_review(
            search_result={
                "source": "Chemsrc",
                "need_manual_review": False,
                "relevance_passed": True,
                "source_confidence": 0.92,
                "cas": "1310-73-2",
            },
            name_result={
                "standard_name": "氢氧化钠",
                "cas": "1310-73-2",
                "confidence": 0.92,
                "need_manual_review": True,
                "web_verified_alias": True,
            },
            extracted={"confidence": 0.8, "evidence": []},
            classification={"need_manual_review": True, "final_category": "\u666e\u901a\u7c7b"},
        )

        self.assertTrue(result)

    def test_approval_suggestion_keeps_existing_valid_cas_and_records_candidate(self) -> None:
        bot = Bot()
        row = bot._approval_suggestion_row(
            reagent={
                "\u5e8f\u53f7": "1",
                "\u8bd5\u5242\u540d\u79f0": "\u6c22\u6c27\u5316\u94a0",
                "CAS\u53f7": "64-17-5",
            },
            name_result={
                "standard_name": "\u6c22\u6c27\u5316\u94a0",
                "cas": "1310-73-2",
                "corrected_cas": "1310-73-2",
                "original_erp_cas": "64-17-5",
                "confidence": 0.95,
                "need_manual_review": False,
            },
            search_result={
                "source": "Chemsrc",
                "cas": "1310-73-2",
                "corrected_cas": "1310-73-2",
                "original_erp_cas": "64-17-5",
                "cas_name_conflict": True,
                "cas_correction_applied": True,
                "cas_correction_reason": "corrected by trusted name search",
                "cas_correction_source": "Chemsrc",
                "cas_correction_url": "https://example.test/naoh",
                "need_manual_review": False,
                "relevance_passed": True,
                "source_confidence": 0.92,
            },
            extracted={"evidence": [], "confidence": 0.8},
            classification={"need_manual_review": False, "final_category": "\u666e\u901a\u7c7b", "confidence": 0.8},
        )

        self.assertEqual(row["CAS\u53f7"], "64-17-5")
        self.assertEqual(row["\u539fERP CAS\u53f7"], "64-17-5")
        # An unverified name-search CAS stays audit-only and is not shown or remembered.
        self.assertEqual(row["\u7f51\u9875\u5019\u9009CAS"], "")
        self.assertEqual(row["\u4fee\u6b63CAS\u53f7"], "")
        self.assertTrue(row["CAS\u540d\u79f0\u51b2\u7a81"])
        self.assertFalse(row["CAS\u4fee\u6b63\u5df2\u5e94\u7528"])
        self.assertFalse(row["\u5019\u9009CAS\u53ef\u5199\u5165\u8bb0\u5fc6\u5e93"])

    def test_trusted_exact_example_raises_confidence_to_write_threshold(self) -> None:
        bot = Bot()
        row = bot._approval_suggestion_row(
            reagent={
                "\u5e8f\u53f7": "36",
                "\u8bd5\u5242\u540d\u79f0": "\u4e09\u6c1f\u4e59\u9178",
                "CAS\u53f7": "76-05-1",
            },
            name_result={
                "standard_name": "\u4e09\u6c1f\u4e59\u9178",
                "cleaned_name": "\u4e09\u6c1f\u4e59\u9178",
                "english_name": "Trifluoroacetic acid",
                "cas": "76-05-1",
                "confidence": 0.95,
                "need_manual_review": False,
            },
            search_result={
                "source": "Chemsrc",
                "url": "https://www.chemsrc.com/en/baike/1151411.html",
                "cas": "76-05-1",
                "matched_site_name": "trifluoroacetic acid",
                "name_similarity": 1.0,
                "relevance_passed": True,
                "source_confidence": 0.92,
                "evidence_quality": "high",
                "need_manual_review": False,
            },
            extracted={"evidence": [], "confidence": 0.8},
            classification={
                "need_manual_review": False,
                "final_category": "\u7279\u6b8a\u9178",
                "matched_categories": ["\u7279\u6b8a\u9178", "\u6613\u71c3\u6db2\u4f53"],
                "reason": "\u7279\u6b8a\u9178(\u4e3e\u4f8b\u5217\u8f85\u52a9\u547d\u4e2d: \u4e09\u6c1f\u4e59\u9178)",
                "confidence": 0.63,
            },
        )

        self.assertEqual(row["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u7279\u6b8a\u9178")
        self.assertGreaterEqual(row["\u7f6e\u4fe1\u5ea6"], 0.7)
        self.assertFalse(row["\u9700\u4eba\u5de5\u590d\u6838"])

    def test_high_confidence_candidate_allows_empty_evidence_when_not_manual_review(self) -> None:
        bot = Bot()
        bot.settings = {"approval": {"write_min_confidence": 0.8}}
        suggestion = {
            "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
            "\u9700\u4eba\u5de5\u590d\u6838": False,
            "\u7f6e\u4fe1\u5ea6": 0.8,
            "\u8bc1\u636e": "",
        }

        with patch.dict(os.environ, {}, clear=True):
            result = bot.high_confidence_write_candidates([suggestion])

        self.assertEqual(result, [suggestion])

    def test_unknown_candidate_overrides_stale_review_and_confidence_flags(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {"write_min_confidence": 0.8},
            "reagent": {"physicochemical_property_options": ["未知类"]},
        }
        suggestion = {
            "最终建议类别": "未知类",
            "需人工复核": True,
            "置信度": 0.0,
            "LLM辅助意见仅供复核": True,
            "V3模型未核实": True,
            "身份验证状态": "unresolved",
        }

        with patch.dict(os.environ, {}, clear=True):
            result = bot.high_confidence_write_candidates([suggestion])

        self.assertEqual(len(result), 1)
        self.assertFalse(suggestion["需人工复核"])
        self.assertEqual(suggestion["置信度"], 1.0)

    def test_adopted_llm_second_opinion_is_an_erp_write_candidate(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {
                "write_min_confidence": 0.8,
                "adopt_llm_second_opinion_when_rule_unresolved": True,
            },
            "reagent": {"physicochemical_property_options": ["易燃类"]},
        }
        classification, search_result = bot._adopt_llm_rule_gap_opinion(
            classification={"final_category": "", "need_manual_review": True},
            search_result={"need_manual_review": True, "llm_advisory_only": True},
            advice={
                "used_llm": True,
                "candidate_category": "易燃液体",
                "advisory_confidence": 0.3,
                "reason_cn": "模型识别为低闪点液体。",
                "matched_rule_summary_cn": "闪点规则候选。",
            },
        )

        self.assertEqual(classification["final_category"], "易燃液体")
        self.assertFalse(classification["need_manual_review"])
        self.assertTrue(search_result["llm_second_opinion_adopted"])
        candidates = bot.high_confidence_write_candidates([{
            "最终建议类别": classification["final_category"],
            "需人工复核": classification["need_manual_review"],
            "置信度": classification["confidence"],
            "llm_second_opinion_adopted": True,
        }])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["最终建议类别"], "易燃类")

    def test_llm_second_opinion_does_not_override_a_rule_category(self) -> None:
        bot = Bot()
        bot.settings = {"reagent": {"physicochemical_property_options": ["易燃类", "普通类"]}}
        classification, search_result = bot._adopt_llm_rule_gap_opinion(
            classification={"final_category": "普通类", "need_manual_review": False},
            search_result={},
            advice={"used_llm": True, "candidate_category": "易燃液体"},
        )
        self.assertEqual(classification["final_category"], "普通类")
        self.assertNotIn("llm_second_opinion_adopted", search_result)

    def test_formal_rule_category_wins_over_llm_second_opinion_for_erp_candidate(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {"write_min_confidence": 0.7},
            "reagent": {"physicochemical_property_options": ["易燃类", "普通类"]},
        }
        candidates = bot.high_confidence_write_candidates([{
            "最终建议类别": "易燃液体",
            "命中规则ID": "STRUCT-FLA-FP-001",
            "需人工复核": False,
            "置信度": 0.9,
            "身份状态": "name_verified",
            "LLM辅助意见仅供复核": True,
            "LLM辅助建议类别": "普通类",
        }])
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["最终建议类别"], "易燃类")

    def test_unresolved_v1_formal_rule_is_writable_unless_product_model_protected(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {"write_min_confidence": 0.7, "v1": {"formal_rule_direct_write": True}},
            "reagent": {"physicochemical_property_options": ["刺激性"]},
        }
        base = {
            "最终建议类别": "刺激性", "命中规则ID": "BUS-IRR-TOX-HCODES-001",
            "需人工复核": True, "置信度": 0.88, "身份状态": "unresolved",
        }
        self.assertEqual(len(bot.high_confidence_write_candidates([dict(base)])), 1)
        blocked = dict(base, **{"商品型号身份保护": True})
        self.assertEqual(bot.high_confidence_write_candidates([blocked]), [])

    def test_unknown_suggestion_is_not_added_to_manual_review_queue(self) -> None:
        class ReviewGuardBot(Bot):
            def add_manual_review_item_from_suggestion(self, *_args: object, **_kwargs: object) -> None:
                raise AssertionError("unknown category must not enter the manual review queue")

        suggestion = {
            "最终建议类别": "未知类",
            "需人工复核": True,
            "置信度": 0.0,
        }
        ReviewGuardBot().queue_manual_review_if_suggestion_requires_it(
            {"试剂名称": "未知样品"},
            suggestion,
        )

        self.assertFalse(suggestion["需人工复核"])
        self.assertEqual(suggestion["置信度"], 1.0)

    def test_unknown_without_explicit_name_evidence_is_auto_write(self) -> None:
        suggestion = {
            "最终建议类别": "未知类",
            "需人工复核": False,
            "置信度": 1.0,
            "查询来源": "",
            "证据质量": "none",
        }

        Bot().apply_unknown_auto_write_policy(suggestion)

        self.assertFalse(suggestion["需人工复核"])
        self.assertEqual(suggestion["置信度"], 1.0)
        self.assertEqual(suggestion["未知类判定状态"], "统一自动写入")

    def test_unresolved_product_without_valid_cas_becomes_unknown_auto_write(self) -> None:
        suggestion = {
            "试剂名称": "FTGX-B-0019",
            "CAS号": "",
            "最终建议类别": "",
            "需人工复核": True,
        }
        result = Bot.apply_unresolved_product_unknown_policy(
            suggestion,
            {
                "identity_status": "unresolved",
                "is_mixture": False,
                "composition_complete": False,
                "component_categories": [],
                "mixture_risk_categories": [],
                "sds_categories": [],
            },
            {"raw_name": "FTGX-B-0019"},
            {"need_manual_review": True, "matched_rule_ids": []},
        )

        self.assertEqual(result["最终建议类别"], "未知类")
        self.assertFalse(result["需人工复核"])
        self.assertEqual(result["未知类判定状态"], "统一自动写入")

    def test_named_chemical_with_failed_lookup_is_not_unknown_product(self) -> None:
        for name in ("赤藓糖醇", "钼酸钠二水合物", "三氧化钼(Molybdenum(VI)oxide)"):
            with self.subTest(name=name):
                suggestion = {"试剂名称": name, "CAS号": "-", "最终建议类别": "", "需人工复核": True}
                result = Bot.apply_unresolved_product_unknown_policy(
                    suggestion,
                    {"identity_status": "unresolved", "lookup_status": "unavailable",
                     "identity_enrichment": {"name_type": "unresolved"}, "is_mixture": False},
                    {"raw_name": name},
                    {"need_manual_review": True, "matched_rule_ids": []},
                )
                self.assertEqual(result["最终建议类别"], "")
                self.assertTrue(result["需人工复核"])

    def test_unknown_memory_requires_fresh_classification(self) -> None:
        self.assertFalse(Bot().memory_match_is_safe(
            {"试剂名称": "赤藓糖醇"},
            {"final_category": "未知类", "source": "verified_erp_write", "reason": "BUS-UNKNOWN-UNRESOLVED-PRODUCT"},
        ))

    def test_unresolved_mixture_with_confirmed_risk_component_stays_manual(self) -> None:
        suggestion = {
            "试剂名称": "未知混合溶液",
            "CAS号": "",
            "最终建议类别": "",
            "需人工复核": True,
        }
        result = Bot.apply_unresolved_product_unknown_policy(
            suggestion,
            {
                "identity_status": "unresolved",
                "is_mixture": True,
                "composition_complete": False,
                "component_categories": ["易燃液体"],
            },
            {"raw_name": "未知混合溶液"},
            {"need_manual_review": True, "matched_rule_ids": []},
        )

        self.assertEqual(result["最终建议类别"], "")
        self.assertTrue(result["需人工复核"])

    def test_valid_cas_unresolved_product_does_not_become_unknown(self) -> None:
        suggestion = {
            "试剂名称": "FTGX-B-0019",
            "CAS号": "64-17-5",
            "最终建议类别": "",
            "需人工复核": True,
        }
        result = Bot.apply_unresolved_product_unknown_policy(
            suggestion,
            {"identity_status": "unresolved"},
            {"raw_name": "FTGX-B-0019"},
            {"need_manual_review": True, "matched_rule_ids": []},
        )

        self.assertEqual(result["最终建议类别"], "")
        self.assertTrue(result["需人工复核"])

    def test_high_confidence_candidate_maps_rule_category_to_erp_property(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {"write_min_confidence": 0.7},
            "reagent": {
                "physicochemical_property_options": ["\u6613\u71c3\u7c7b"],
                "physicochemical_property_aliases": {"\u6613\u71c3\u6db2\u4f53": ["\u6613\u71c3\u7c7b"]},
            },
        }
        suggestion = {
            "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u6613\u71c3\u6db2\u4f53",
            "\u9700\u4eba\u5de5\u590d\u6838": False,
            "\u7f6e\u4fe1\u5ea6": 0.76,
        }

        with patch.dict(os.environ, {}, clear=True):
            result = bot.high_confidence_write_candidates([suggestion])

        self.assertEqual(result[0]["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u6613\u71c3\u7c7b")
        self.assertEqual(result[0]["\u89c4\u5219\u5224\u5b9a\u7c7b\u522b"], "\u6613\u71c3\u6db2\u4f53")

    def test_not_recommended_category_maps_to_reject_property_for_direct_write(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {"write_min_confidence": 0.7},
            "reagent": {
                "physicochemical_property_options": ["\u62d2\u6536\u7c7b"],
                "physicochemical_property_aliases": {
                    "\u4e0d\u5efa\u8bae\u63a5\u6536\u7c7b": ["\u62d2\u6536\u7c7b"],
                },
            },
        }
        suggestion = {
            "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u4e0d\u5efa\u8bae\u63a5\u6536\u7c7b",
            "\u9700\u4eba\u5de5\u590d\u6838": True,
            "\u7f6e\u4fe1\u5ea6": 0.95,
            "\u8eab\u4efd\u72b6\u6001": "verified",
            "\u547d\u4e2d\u89c4\u5219ID": "BUS-REJECT-TEST-001",
        }

        with patch.dict(os.environ, {}, clear=True):
            result = bot.high_confidence_write_candidates([suggestion])

        self.assertEqual(result[0]["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u62d2\u6536\u7c7b")
        self.assertEqual(result[0]["\u89c4\u5219\u5224\u5b9a\u7c7b\u522b"], "\u4e0d\u5efa\u8bae\u63a5\u6536\u7c7b")

    def test_not_recommended_category_bypasses_manual_review_despite_missing_evidence(self) -> None:
        result = Bot()._suggestion_needs_manual_review(
            search_result={"need_manual_review": True},
            name_result={"need_manual_review": True},
            extracted={"evidence": ["LLM extraction failed"]},
            classification={"final_category": "不建议接收类", "need_manual_review": True},
        )

        self.assertFalse(result)

    def test_rule_based_reject_writes_despite_unresolved_identity(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {"write_min_confidence": 0.7},
            "reagent": {"physicochemical_property_options": ["拒收类"]},
        }
        suggestion = {
            "最终建议类别": "不建议接收类",
            "需人工复核": True,
            "置信度": 0.1,
            "身份状态": "unresolved",
            "命中规则ID": "BUS-REJECT-DETERMINISTIC-001",
        }
        result = bot.high_confidence_write_candidates([suggestion])
        self.assertEqual(result[0]["最终建议类别"], "拒收类")

    def test_advisory_only_reject_is_not_auto_written(self) -> None:
        suggestion = {
            "最终建议类别": "不建议接收类",
            "需人工复核": False,
            "置信度": 1.0,
            "命中规则ID": "BUS-REJECT-DETERMINISTIC-001",
            "LLM辅助意见仅供复核": True,
        }
        bot = Bot()
        bot.settings = {"reagent": {"physicochemical_property_options": ["拒收类"]}}
        self.assertEqual(bot.high_confidence_write_candidates([suggestion]), [])

    def test_not_recommended_category_is_not_added_to_manual_review_queue(self) -> None:
        class ReviewGuardBot(Bot):
            def add_manual_review_item_from_suggestion(self, *_args: object, **_kwargs: object) -> None:
                raise AssertionError("terminal reject must not enter the manual review queue")

        suggestion = {
            "最终建议类别": "不建议接收类",
            "需人工复核": True,
            "身份状态": "verified",
            "命中规则ID": "BUS-REJECT-TEST-001",
        }
        ReviewGuardBot().queue_manual_review_if_suggestion_requires_it({"试剂名称": "爆炸物"}, suggestion)

        self.assertFalse(suggestion["需人工复核"])
        self.assertEqual(suggestion["ERP写入状态"], "eligible_for_auto_write")

    def test_not_recommended_low_confidence_result_is_not_queued_for_review(self) -> None:
        class ReviewGuardBot(Bot):
            def add_manual_review_item_from_low_confidence_suggestion(self, *_args: object, **_kwargs: object) -> None:
                raise AssertionError("terminal reject must not be queued as a low-confidence write skip")

        bot = ReviewGuardBot()
        bot.settings = {"reagent": {"physicochemical_property_options": ["拒收类"]}}
        bot.queue_low_confidence_write_skips(
            [{"最终建议类别": "不建议接收类", "需人工复核": False, "置信度": 0.0}],
            min_confidence=0.8,
        )

    def test_trusted_name_preferred_identity_conflict_can_be_written(self) -> None:
        bot = Bot()
        bot.settings = {
            "approval": {"write_min_confidence": 0.7},
            "reagent": {"physicochemical_property_options": ["易燃类"]},
        }
        suggestion = {
            "最终建议类别": "易燃类",
            "需人工复核": False,
            "置信度": 0.92,
            "身份验证状态": "conflict",
            "身份判定依据": "名称身份",
            "原ERP CAS号": "67-64-1",
            "修正CAS号": "64-17-5",
            "LLM辅助意见仅供复核": True,
        }
        self.assertEqual(bot.high_confidence_write_candidates([suggestion]), [suggestion])

    def test_low_confidence_non_manual_write_skip_is_queued_once_for_review(self) -> None:
        class LowConfidenceBot(ApprovalFlowMixin, ReviewQueueMixin, ExcelExportsMixin):
            def __init__(self, root_dir: Path) -> None:
                self.root_dir = root_dir
                self.settings = {
                    "paths": {"review_queue_excel": "data/review_queue.xlsx"},
                    "approval": {"write_mode": "multi_page", "write_min_confidence": 0.7},
                    "reagent": {"physicochemical_property_options": ["\u7279\u6b8a\u9178"]},
                    "app": {"dry_run": False},
                }
                self._current_detail_info = {
                    "\u5f53\u524d\u6e05\u5355\u53f7": "SJ1",
                    "\u7533\u8bf7\u4eba": "tester",
                }

        suggestion = {
            "\u8bd5\u5242\u6e05\u5355\u53f7": "SJ1",
            "\u5e8f\u53f7": "36",
            "\u8bd5\u5242\u540d\u79f0": "\u4f4e\u7f6e\u4fe1\u7279\u6b8a\u9178",
            "CAS\u53f7": "76-05-1",
            "\u6807\u51c6\u5316\u540d\u79f0": "\u4f4e\u7f6e\u4fe1\u7279\u6b8a\u9178",
            "\u6e05\u6d17\u540e\u540d\u79f0": "\u4f4e\u7f6e\u4fe1\u7279\u6b8a\u9178",
            "\u67e5\u8be2\u6765\u6e90": "Chemsrc",
            "\u67e5\u8be2URL": "https://example.test/tfa",
            "\u8d44\u6599\u53ef\u4fe1\u5ea6": 0.92,
            "\u8bc1\u636e\u8d28\u91cf": "high",
            "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u7279\u6b8a\u9178",
            "\u547d\u4e2d\u7c7b\u522b": "\u7279\u6b8a\u9178",
            "\u89c4\u5219\u539f\u56e0": "\u4f4e\u7f6e\u4fe1\u6d4b\u8bd5",
            "\u7f6e\u4fe1\u5ea6": 0.63,
            "\u9700\u4eba\u5de5\u590d\u6838": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            bot = LowConfidenceBot(Path(tmp))
            with patch.dict(os.environ, {}, clear=True):
                first = bot.apply_approval_write_mode(object(), [suggestion])
                second = bot.apply_approval_write_mode(object(), [suggestion])

            queue = pd.read_excel(Path(tmp) / "data" / "review_queue.xlsx").fillna("")

        self.assertEqual(first["eligible"], set())
        self.assertEqual(second["eligible"], set())
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue.iloc[0]["chemical_name"], "\u4f4e\u7f6e\u4fe1\u7279\u6b8a\u9178")
        self.assertIn("\u4f4e\u4e8e\u81ea\u52a8\u5199\u5165\u9608\u503c", queue.iloc[0]["reason"])
        self.assertEqual(queue.iloc[0]["suggested_category"], "\u7279\u6b8a\u9178")

    def test_verified_save_remains_terminal_when_page_settlement_fails(self) -> None:
        class FakeRow:
            def scroll_into_view_if_needed(self, **kwargs: object) -> None:
                return None

            def evaluate(self, script: str) -> None:
                return None

        class FakePage:
            def wait_for_timeout(self, timeout: int) -> None:
                return None

            def screenshot(self, **kwargs: object) -> None:
                return None

        class FakeWriter:
            _last_property_failure_stage = ""

            def dismiss_open_dropdown(self, page: object) -> None:
                return None

            def row_is_editing(self, page: object, row: object) -> bool:
                return False

            def open_technical_judgement(self, row: object, page: object) -> bool:
                return True

            def choose_property(self, page: object, category: str, row: object) -> bool:
                return True

            def save(self, page: object, row: object) -> bool:
                return True

            def property_name_candidates(self, category: str) -> list[str]:
                return [category]

        class SettlementBot(Bot):
            def __init__(self, root_dir: Path) -> None:
                self.root_dir = root_dir
                self.settings = {
                    "app": {"dry_run": False},
                    "approval": {"write_mode": "multi_page", "write_min_confidence": 0.7},
                    "reagent": {"physicochemical_property_options": ["\u666e\u901a\u7c7b"]},
                }
                self.save_results = []
                self.web_write_failures = []
                self.manual_failures: list[str] = []

            def high_confidence_write_candidates(self, suggestions: list[dict[str, object]]) -> list[dict[str, object]]:
                return suggestions

            def queue_low_confidence_write_skips(self, suggestions: list[dict[str, object]], *, min_confidence: float) -> None:
                return None

            def clear_existing_edit_state(self, page: object, writer: object, sequence: str) -> bool:
                return True

            def find_reagent_row_by_sequence(self, page: object, sequence: str, reagent_name: str, cas: str) -> object:
                return FakeRow()

            def read_reagent_property_by_sequence(self, page: object, sequence: str) -> str:
                return "\u666e\u901a\u7c7b"

            def clear_web_write_failure(self, suggestion: dict[str, object]) -> None:
                return None

            def remember_verified_approval_suggestion(self, suggestion: dict[str, object], category: str) -> bool:
                return False

            def settle_after_successful_write(self, page: object, writer: object, sequence: str) -> bool:
                return False

            def capture_write_failure(self, *args: object, **kwargs: object) -> None:
                return None

            def add_manual_review_item_from_write_failure(self, suggestion: dict[str, object], reason: str) -> None:
                self.manual_failures.append(reason)

            def _log_dir(self) -> Path:
                return self.root_dir

        suggestion = {
            "\u8bd5\u5242\u6e05\u5355\u53f7": "SJ1",
            "\u5e8f\u53f7": "1",
            "\u8bd5\u5242\u540d\u79f0": "\u6d4b\u8bd5\u8bd5\u5242",
            "CAS\u53f7": "64-17-5",
            "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
            "\u7f6e\u4fe1\u5ea6": 0.9,
            "\u9700\u4eba\u5de5\u590d\u6838": False,
        }
        with tempfile.TemporaryDirectory() as tmp:
            bot = SettlementBot(Path(tmp))
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("approval_flow.ApprovalWriter", return_value=FakeWriter()),
                patch("approval_flow.wait_until_spinner_hidden"),
                patch("approval_flow.wait_until_row_value", return_value="\u666e\u901a\u7c7b"),
            ):
                result = bot.apply_approval_write_mode(FakePage(), [suggestion])

        key = bot.suggestion_work_key(suggestion)
        self.assertEqual(result["handled"], {key})
        self.assertEqual(result["failed"], set())
        self.assertTrue(any(item["name"] == "page_settle_1" and not item["success"] for item in bot.save_results))

        with tempfile.TemporaryDirectory() as tmp:
            unknown_bot = SettlementBot(Path(tmp))
            with (
                patch.dict(os.environ, {}, clear=True),
                patch("approval_flow.ApprovalWriter", return_value=FakeWriter()),
                patch("approval_flow.wait_until_spinner_hidden"),
                patch(
                    "approval_flow.wait_until_row_value",
                    side_effect=["\u666e\u901a\u7c7b", RuntimeError("read-back failed")],
                ),
            ):
                unknown_result = unknown_bot.apply_approval_write_mode(FakePage(), [suggestion])

        self.assertEqual(unknown_result["handled"], {key})
        self.assertEqual(unknown_result["failed"], set())
        self.assertEqual(len(unknown_bot.manual_failures), 1)
        self.assertIn("save outcome unknown", unknown_bot.manual_failures[0])

    def test_write_failure_recovery_reopens_target_detail_without_old_page_number(self) -> None:
        class RecoveryBot(Bot):
            def __init__(self) -> None:
                self._current_detail_info = {"\u5f53\u524d\u6e05\u5355\u53f7": "SJ202607020001"}
                self.reopened: list[str] = []

            def current_reagent_page_number(self, page: object) -> str:
                return "7"

            def goto_reagent_page_number(self, page: object, target_page: object) -> bool:
                raise AssertionError("write recovery should not restore an old reagent page number")

            def read_detail_info(self, page: object) -> dict[str, str]:
                return {}

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return []

            def open_task_detail_by_list_number(self, page: object, target_list_number: str) -> bool:
                self.reopened.append(target_list_number)
                return True

            def wait_for_reagent_table_ready(self, page: object) -> None:
                return None

        class FakePage:
            def reload(self, **kwargs: object) -> None:
                return None

            def wait_for_timeout(self, timeout: int) -> None:
                return None

        bot = RecoveryBot()

        self.assertTrue(bot.recover_reagent_detail_page_after_write_failure(FakePage(), "unit test"))
        self.assertEqual(bot.reopened, ["SJ202607020001"])

    def test_write_failure_recovery_tries_browser_back_after_reopen_failure(self) -> None:
        class RecoveryBot(Bot):
            def __init__(self) -> None:
                self._current_detail_info = {"\u5f53\u524d\u6e05\u5355\u53f7": "SJ202607020002"}
                self.open_attempts = 0

            def force_close_editing_overlays(self, page: object) -> None:
                return None

            def current_page_is_target_detail(self, page: object, target_list_number: str = "") -> bool:
                return False

            def open_task_detail_by_list_number(self, page: object, target_list_number: str) -> bool:
                self.open_attempts += 1
                if self.open_attempts == 1:
                    raise RuntimeError("menu temporarily hidden")
                return True

            def wait_for_reagent_table_ready(self, page: object) -> None:
                return None

            def read_detail_info(self, page: object) -> dict[str, str]:
                return {"\u5f53\u524d\u6e05\u5355\u53f7": "SJ202607020002"}

        class FakePage:
            def __init__(self) -> None:
                self.back_calls = 0

            def reload(self, **kwargs: object) -> None:
                return None

            def wait_for_timeout(self, timeout: int) -> None:
                return None

            def go_back(self, **kwargs: object) -> None:
                self.back_calls += 1

        page = FakePage()
        bot = RecoveryBot()

        self.assertTrue(bot.recover_reagent_detail_page_after_write_failure(page, "unit test"))
        self.assertEqual(bot.open_attempts, 2)
        self.assertEqual(page.back_calls, 1)

    def test_direct_business_rule_suggestion_allows_color_standard_without_search(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestion = bot.direct_business_rule_suggestion(
            {
                "\u5e8f\u53f7": "7",
                "\u8bd5\u5242\u540d\u79f0": "\u836f\u5178\u8272\u5ea6\u6807\u51c6\u54c1GY\u7cfb\u7528\u4e8e\u68c0\u6d4b\u989c\u8272\u5bc6\u5ea6",
                "CAS\u53f7": "-",
            },
            engine,
        )

        self.assertIsNotNone(suggestion)
        assert suggestion is not None
        self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
        self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "business_rule")

    def test_direct_business_rule_suggestion_maps_ambiguous_sulfuric_or_phosphoric_acid(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestion = bot.direct_business_rule_suggestion(
            {
                "\u5e8f\u53f7": "87",
                "\u8bd5\u5242\u540d\u79f0": "\u7591\u4f3c\u786b\u9178\u6216\u78f7\u9178",
                "CAS\u53f7": "7664-93-9/7664-38-2",
            },
            engine,
        )

        self.assertIsNotNone(suggestion)
        assert suggestion is not None
        self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u5e38\u89c4\u9178")
        self.assertEqual(suggestion["\u7f6e\u4fe1\u5ea6"], 1.0)
        self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertIn("\u786b\u9178\u6216\u78f7\u9178", suggestion["\u89c4\u5219\u539f\u56e0"])

    def test_direct_business_rule_suggestion_short_circuits_acetone_by_cas(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestion = bot.direct_business_rule_suggestion(
            {
                "\u5e8f\u53f7": "25",
                "\u8bd5\u5242\u540d\u79f0": "\u6ca1\u5199",
                "CAS\u53f7": "67-64-1\u200b",
                "\u89c4\u683c": "1",
                "\u89c4\u683c\u5355\u4f4d": "kg",
            },
            engine,
        )

        self.assertIsNotNone(suggestion)
        assert suggestion is not None
        self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u6613\u71c3\u7c7b")
        self.assertEqual(suggestion["\u6807\u51c6\u5316\u540d\u79f0"], "\u4e19\u916e")
        self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "local_basic_reagent_rule")
        self.assertEqual(suggestion["\u7f6e\u4fe1\u5ea6"], 1.0)
        self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])

    def test_direct_business_rule_suggestion_uses_clear_name_when_cas_conflicts(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestion = bot.direct_business_rule_suggestion(
            {
                "\u5e8f\u53f7": "26",
                "\u8bd5\u5242\u540d\u79f0": "\u6c22\u6c27\u5316\u94a0",
                "CAS\u53f7": "64-17-5",
            },
            engine,
        )

        self.assertIsNotNone(suggestion)
        assert suggestion is not None
        self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u5e38\u89c4\u78b1")
        self.assertEqual(suggestion["CAS\u53f7"], "1310-73-2")
        self.assertEqual(suggestion["\u539fERP CAS\u53f7"], "64-17-5")
        self.assertEqual(suggestion["\u4fee\u6b63CAS\u53f7"], "1310-73-2")
        self.assertTrue(suggestion["CAS\u540d\u79f0\u51b2\u7a81"])
        self.assertTrue(suggestion["CAS\u4fee\u6b63\u5df2\u5e94\u7528"])
        self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])

    def test_direct_business_rule_does_not_downgrade_hazardous_drug_name(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_structured_excel(ROOT_DIR / "config" / "rules_structured.xlsx")
        suggestion = bot.direct_business_rule_suggestion(
            {"序号": "27", "试剂名称": "某药物叠氮化物", "CAS号": ""},
            engine,
        )
        self.assertIsNone(suggestion)

    def test_reagent_work_key_normalizes_zero_width_cas(self) -> None:
        left = Bot.reagent_work_key(
            {
                "\u5e8f\u53f7": "25",
                "\u8bd5\u5242\u540d\u79f0": "\u4e19\u916e",
                "CAS\u53f7": "67-64-1\u200b",
                "\u89c4\u683c": "1",
                "\u89c4\u683c\u5355\u4f4d": "kg",
            }
        )
        right = Bot.reagent_work_key(
            {
                "\u5e8f\u53f7": "25",
                "\u8bd5\u5242\u540d\u79f0": "\u4e19\u916e",
                "CAS\u53f7": "67-64-1",
                "\u89c4\u683c": "1",
                "\u89c4\u683c\u5355\u4f4d": "kg",
            }
        )

        self.assertEqual(left, right)

    def test_direct_business_rule_suggestion_allows_product_kit_without_search(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestion = bot.direct_business_rule_suggestion(
            {
                "\u5e8f\u53f7": "13",
                "\u8bd5\u5242\u540d\u79f0": "L47 Geneclean SPIN DNA \u7eaf\u5316\u8bd5\u5242\u76d2(\u79bb\u5fc3\u67f1\u5f0f)",
                "CAS\u53f7": "-",
            },
            engine,
        )

        self.assertIsNotNone(suggestion)
        assert suggestion is not None
        self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
        self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "business_rule")

    def test_direct_business_rule_suggestion_allows_buffer_strip_product_without_search(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestion = bot.direct_business_rule_suggestion(
            {
                "\u5e8f\u53f7": "17",
                "\u8bd5\u5242\u540d\u79f0": "BUFFER STRIPS SDS EXCELGEL",
                "CAS\u53f7": "-",
            },
            engine,
        )

        self.assertIsNotNone(suggestion)
        assert suggestion is not None
        self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
        self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "business_rule")

    def test_direct_business_rule_suggestion_allows_standard_solution_products_without_search(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        for name in ("HYDRANAL WATER-STD 0.100mL", "TMB\u5e95\u7269", "\u7f8e\u56fd\u836f\u5178\u6bd4\u8272\u6db2\u5355\u8272-H", "PDMINITRAPG-10"):
            with self.subTest(name=name):
                suggestion = bot.direct_business_rule_suggestion(
                    {
                        "\u5e8f\u53f7": "17",
                        "\u8bd5\u5242\u540d\u79f0": name,
                        "CAS\u53f7": "-",
                    },
                    engine,
                )

                self.assertIsNotNone(suggestion)
                assert suggestion is not None
                self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
                self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])
                self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "business_rule")

    def test_direct_business_rule_suggestion_skips_broad_normal_keywords_with_risk_terms(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        for name in (
            "砷标准液",
            "铅ICP标准溶液",
            "镉ICP标准液",
            "铅标准品",
            "氯化镉标定溶液",
            "吲哚标准溶液",
        ):
            with self.subTest(name=name):
                suggestion = bot.direct_business_rule_suggestion(
                    {
                        "\u5e8f\u53f7": "27",
                        "\u8bd5\u5242\u540d\u79f0": name,
                        "CAS\u53f7": "-",
                    },
                    engine,
                )

                self.assertIsNone(suggestion)

    def test_direct_business_rule_suggestion_allows_high_priority_business_normal_keywords(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        for name in (
            "砷试剂",
            "二乙基二硫代氨基甲酸银",
            "AgDDC",
            "\u86cb\u767d\u514d\u75ab\u6297\u4f53\u8bd5\u5242",
            "\u4e00\u6b21\u6027\u75c5\u6bd2\u91c7\u6837\u7ba1",
            "\u75c5\u6bd2\u4fdd\u5b58\u6db2",
            "\u82cf\u6728\u7d20\u67d3\u8272\u6db2",
            "\u5361\u9a6c\u897f\u5e73\u836f\u7269\u5bf9\u7167\u54c1",
            "\u76d0\u9178\u6587\u62c9\u6cd5\u8f9b",
        ):
            with self.subTest(name=name):
                suggestion = bot.direct_business_rule_suggestion(
                    {
                        "\u5e8f\u53f7": "27",
                        "\u8bd5\u5242\u540d\u79f0": name,
                        "CAS\u53f7": "-",
                    },
                    engine,
                )

                self.assertIsNotNone(suggestion)
                assert suggestion is not None
                self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
                self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])
                self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "business_rule")

    def test_unknown_keyword_skips_business_normal_direct_suggestion(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        for name in (
            "\u672a\u77e5\u7ec6\u80de\u57f9\u517b\u6db2",
            "\u8bd5\u5242\uff08\u672a\u77e5\uff09",
            "\u672a\u77e5\u4e00\u6b21\u6027\u75c5\u6bd2\u91c7\u6837\u7ba1",
        ):
            with self.subTest(name=name):
                suggestion = bot.direct_business_rule_suggestion(
                    {
                        "\u5e8f\u53f7": "27",
                        "\u8bd5\u5242\u540d\u79f0": name,
                        "CAS\u53f7": "-",
                    },
                    engine,
                )

                self.assertIsNone(suggestion)

    def test_non_reagent_item_skips_web_search_and_is_normal(self) -> None:
        class NonReagentBot(Bot):
            def __init__(self) -> None:
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/test_non_reagent_memory.sqlite"},
                    "approval": {"parallel_workers": 3},
                }
                self.root_dir = Path(tempfile.mkdtemp())

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "15ml\u79bb\u5fc3\u7ba1",
                        "CAS\u53f7": "-",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def search_reagents_parallel(self, pending_reagents: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                raise AssertionError("non-reagent items should not reach website search")

        bot = NonReagentBot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestions = bot.process_current_unmatched_reagent_page(
            object(),
            engine,
            rule_maintainer=object(),
            seen_search_urls={},
        )

        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
        self.assertFalse(suggestions[0]["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertEqual(suggestions[0]["\u67e5\u8be2\u6765\u6e90"], "business_rule")

    def test_explicit_unknown_trade_name_uses_rule_without_web_search(self) -> None:
        class UnknownBot(Bot):
            def __init__(self) -> None:
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/test_unknown_memory.sqlite"},
                    "approval": {"parallel_workers": 3},
                }
                self.root_dir = Path(tempfile.mkdtemp())
                self.review_items = []

            def add_manual_review_item(self, reagent, name_result, *, reason: str) -> None:
                self.review_items.append((reagent, reason))

            def current_detail_list_number(self) -> str:
                return "SJ-TEST"

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "\u672a\u77e5\u836f\u54c1\uff08\u767d\u74f6\u7ea2\u76d6\uff09",
                        "CAS\u53f7": "-",
                        "\u7269\u5316\u7279\u6027": "-",
                    },
                    {
                        "\u5e8f\u53f7": "2",
                        "\u8bd5\u5242\u540d\u79f0": "Lot#L2107277",
                        "CAS\u53f7": "-",
                        "\u7269\u5316\u7279\u6027": "-",
                    },
                ]

            def search_reagents_parallel(self, pending_reagents: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                raise AssertionError("unknown trade names should not reach website search")

        bot = UnknownBot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestions = bot.process_current_unmatched_reagent_page(
            object(),
            engine,
            rule_maintainer=object(),
            seen_search_urls={},
        )

        self.assertEqual(len(suggestions), 2)
        self.assertEqual({item["最终建议类别"] for item in suggestions}, {"未知类"})
        self.assertTrue(all(not item["需人工复核"] for item in suggestions))
        self.assertTrue(all(item["查询来源"] == "business_rule_unknown_name" for item in suggestions))
        self.assertEqual(len(bot.review_items), 0)

    def test_missing_name_becomes_unknown_without_search_or_reusable_memory(self) -> None:
        class MissingNameBot(Bot):
            def current_detail_list_number(self):
                return "SJ-MISSING"

            def read_current_page_reagents(self, page):
                return [{"序号": "1", "试剂名称": "没写", "CAS号": "-", "物化特性": "-"}]

            def search_reagents_parallel(self, items):
                raise AssertionError("missing name must not trigger website search")

        with tempfile.TemporaryDirectory() as tmp:
            bot = MissingNameBot()
            bot.root_dir = Path(tmp)
            bot.settings = {"paths": {"reagent_memory_sqlite": "data/memory.sqlite"}}
            engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")
            suggestions = bot.process_current_unmatched_reagent_page(object(), engine, None, {})
            self.assertEqual(suggestions[0]["最终建议类别"], "未知类")
            self.assertFalse(suggestions[0]["需人工复核"])
            memory = ReagentMemory.from_settings(bot.settings, bot.root_dir)
            self.assertFalse(memory.remember_suggestion(suggestions[0]))
            self.assertIsNone(memory.lookup(raw_name="没写"))

    def test_duplicate_reagents_share_search_result_within_run(self) -> None:
        class DuplicateSearchBot(Bot):
            def __init__(self) -> None:
                self.settings = {"approval": {"parallel_workers": 3}}
                self.calls = 0

            def search_reagent_worker(self, item: dict[str, object]) -> dict[str, object]:
                self.calls += 1
                return self.search_failure_result(item["reagent"], "no trusted result")

        bot = DuplicateSearchBot()
        items = [
            {
                "index": 1,
                "progress": "1/2",
                "reagent": {"\u8bd5\u5242\u540d\u79f0": "\u6da6\u6e7f\u5206\u6563\u5242", "CAS\u53f7": "-", "\u89c4\u683c": "", "\u89c4\u683c\u5355\u4f4d": ""},
            },
            {
                "index": 2,
                "progress": "2/2",
                "reagent": {"\u8bd5\u5242\u540d\u79f0": "\u6da6\u6e7f\u5206\u6563\u5242", "CAS\u53f7": "-", "\u89c4\u683c": "", "\u89c4\u683c\u5355\u4f4d": ""},
            },
        ]

        results = bot.search_reagents_parallel(items)

        self.assertEqual(bot.calls, 1)
        self.assertEqual(set(results), {1, 2})
        self.assertEqual(results[1]["failure_reason"], results[2]["failure_reason"])

    def test_obvious_product_manual_review_skips_llm(self) -> None:
        bot = Bot()
        search_result = bot.search_failure_result(
            {"\u8bd5\u5242\u540d\u79f0": "\u6da6\u6e7f\u5206\u6563\u5242", "CAS\u53f7": "-"},
            "Chemsrc 和 ChemicalBook 均查询失败或无有效结果。",
        )

        self.assertTrue(
            bot.search_result_should_skip_llm(
                search_result,
                search_result["name_normalization"],
                "\u6da6\u6e7f\u5206\u6563\u5242",
            )
        )

    def test_direct_business_rule_suggestion_allows_low_priority_normal_keywords(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        for name in (
            "\u7eb3\u7c73\u6750\u6599",
            "\u4e19\u70ef\u9178\u5355\u4f53",
            "\u7845\u80f6\u62c5\u4f53",
            "\u52a9\u6ee4\u5242",
            "\u8131\u8272\u5242",
            "\u6a21\u62df\u6837\u54c1",
            "\u50ac\u5316\u5242",
            "\u4eba\u5de5\u6d77\u6c34",
        ):
            with self.subTest(name=name):
                suggestion = bot.direct_business_rule_suggestion(
                    {
                        "\u5e8f\u53f7": "28",
                        "\u8bd5\u5242\u540d\u79f0": name,
                        "CAS\u53f7": "-",
                    },
                    engine,
                )

                self.assertIsNotNone(suggestion)
                assert suggestion is not None
                self.assertEqual(suggestion["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
                self.assertFalse(suggestion["\u9700\u4eba\u5de5\u590d\u6838"])
                self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "business_rule")

    def test_direct_business_rule_suggestion_skips_low_priority_normal_conflicts(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        for name in (
            "\u7eb3\u7c73\u786b\u9178\u94ec\u94be",
            "\u6c5e\u50ac\u5316\u5242",
            "3-Bromo-6-nitroindole \u5355\u4f53",
        ):
            with self.subTest(name=name):
                suggestion = bot.direct_business_rule_suggestion(
                    {
                        "\u5e8f\u53f7": "29",
                        "\u8bd5\u5242\u540d\u79f0": name,
                        "CAS\u53f7": "-",
                    },
                    engine,
                )

                self.assertIsNone(suggestion)

    def test_parallel_processing_keeps_table_order_with_direct_rules(self) -> None:
        class OrderedBot(Bot):
            def __init__(self, root_dir: Path) -> None:
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "approval": {"parallel_workers": 3},
                }
                self.root_dir = root_dir
                self.stage_logger = StageLogger()

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {"\u5e8f\u53f7": "1", "\u8bd5\u5242\u540d\u79f0": "needs-search-a", "CAS\u53f7": "-", "\u7269\u5316\u7279\u6027": "-"},
                    {"\u5e8f\u53f7": "2", "\u8bd5\u5242\u540d\u79f0": "\u836f\u5178\u8272\u5ea6\u6807\u51c6\u54c1", "CAS\u53f7": "-", "\u7269\u5316\u7279\u6027": "-"},
                    {"\u5e8f\u53f7": "3", "\u8bd5\u5242\u540d\u79f0": "needs-search-b", "CAS\u53f7": "-", "\u7269\u5316\u7279\u6027": "-"},
                ]

            def search_reagents_parallel(self, items: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                return {
                    int(item["index"]): self.search_failure_result(item["reagent"], "test")
                    for item in items
                }

            def extract_and_classify_parallel(self, items: list[dict[str, object]], rule_engine: object) -> dict[int, tuple[dict[str, object], dict[str, object]]]:
                results = {}
                for item in items:
                    results[int(item["index"])] = (
                        {"evidence": ["test"], "confidence": 0.8},
                        {
                            "final_category": "\u666e\u901a\u7c7b",
                            "matched_categories": ["\u666e\u901a\u7c7b"],
                            "reason": "test",
                            "confidence": 0.8,
                            "need_manual_review": False,
                        },
                    )
                return results

            def add_manual_review_item_from_search_failure(self, *args: object, **kwargs: object) -> None:
                return None

            def add_manual_review_item_from_suggestion(self, *args: object, **kwargs: object) -> None:
                return None

        with tempfile.TemporaryDirectory() as tmp:
            bot = OrderedBot(Path(tmp))
            engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

            suggestions = bot.process_current_unmatched_reagent_page(
                object(),
                engine,
                None,
                {},
            )

        self.assertEqual([row["\u5e8f\u53f7"] for row in suggestions], ["1", "2", "3"])

    def test_classification_manual_review_is_written_to_review_queue(self) -> None:
        class ManualReviewBot(Bot, ReviewQueueMixin, ExcelExportsMixin):
            def __init__(self, root_dir: Path) -> None:
                self.settings = {
                    "paths": {"review_queue_excel": "data/review_queue.xlsx"},
                    "approval": {"parallel_workers": 1},
                }
                self.root_dir = root_dir
                self.stage_logger = StageLogger()
                self._current_detail_info = {"\u5f53\u524d\u6e05\u5355\u53f7": "SJ1", "\u7533\u8bf7\u4eba": "tester"}

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "needs-manual",
                        "CAS\u53f7": "-",
                        "\u89c4\u683c": "10",
                        "\u89c4\u683c\u5355\u4f4d": "g",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def search_reagents_parallel(self, items: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                item = items[0]
                reagent = item["reagent"]
                return {
                    int(item["index"]): {
                        "name": "needs-manual",
                        "cas": "",
                        "source": "test",
                        "url": "",
                        "raw_text": "source text",
                        "hazard_keywords": [],
                        "need_manual_review": False,
                        "source_confidence": 0.9,
                        "evidence_quality": "high",
                        "name_normalization": {
                            "raw_name": reagent["\u8bd5\u5242\u540d\u79f0"],
                            "cleaned_name": "needs-manual",
                            "standard_name": "needs-manual",
                            "cas": "",
                            "confidence": 0.9,
                            "need_manual_review": False,
                        },
                        "relevance_passed": True,
                    }
                }

            def extract_and_classify_parallel(self, items: list[dict[str, object]], rule_engine: object) -> dict[int, tuple[dict[str, object], dict[str, object]]]:
                item = items[0]
                return {
                    int(item["index"]): (
                        {
                            "flash_point": "25 C",
                            "boiling_point": "",
                            "toxicity": "",
                            "corrosive": True,
                            "oxidizing": None,
                            "flammable": True,
                            "water_reactive": None,
                            "explosive_risk": None,
                            "evidence": ["uncertain evidence"],
                            "confidence": 0.2,
                        },
                        {
                            "final_category": "\u6613\u71c3\u7c7b",
                            "matched_categories": ["\u6613\u71c3\u7c7b"],
                            "reason": "cannot classify from rule evidence",
                            "confidence": 0.2,
                            "need_manual_review": True,
                        },
                    )
                }

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot = ManualReviewBot(root)
            engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

            suggestions = bot.process_current_unmatched_reagent_page(object(), engine, None, {})
            queue = __import__("pandas").read_excel(root / "data" / "review_queue.xlsx", dtype=str).fillna("")

        self.assertTrue(suggestions[0]["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue["\u8bd5\u5242\u6e05\u5355\u53f7"].tolist(), ["SJ1"])
        self.assertEqual(queue["suggested_category"].tolist(), ["\u6613\u71c3\u7c7b"])
        self.assertEqual(queue["evidence_source_type"].tolist(), ["web_fallback"])
        self.assertEqual(queue["flash_point"].tolist(), ["25 C"])
        self.assertEqual(queue["corrosive"].tolist(), ["True"])
        self.assertIn("uncertain evidence", queue["property_summary"].iloc[0])

    def test_search_failure_manual_review_is_queued_once_after_final_suggestion(self) -> None:
        class SearchFailureBot(Bot):
            def __init__(self) -> None:
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "approval": {"parallel_workers": 1},
                }
                self.root_dir = Path(tempfile.mkdtemp())
                self.stage_logger = StageLogger()
                self.search_failure_queue_calls = 0
                self.suggestion_queue_calls = 0

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "needs-review",
                        "CAS\u53f7": "-",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def search_reagents_parallel(self, items: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                item = items[0]
                return {int(item["index"]): self.search_failure_result(item["reagent"], "test search failed")}

            def extract_and_classify_parallel(self, items: list[dict[str, object]], rule_engine: object) -> dict[int, tuple[dict[str, object], dict[str, object]]]:
                item = items[0]
                return {
                    int(item["index"]): (
                        {"evidence": ["fallback only"], "confidence": 0.2},
                        {
                            "final_category": "",
                            "matched_categories": [],
                            "reason": "manual",
                            "confidence": 0.0,
                            "need_manual_review": True,
                        },
                    )
                }

            def add_manual_review_item_from_search_failure(self, *args: object, **kwargs: object) -> None:
                self.search_failure_queue_calls += 1

            def add_manual_review_item_from_suggestion(self, *args: object, **kwargs: object) -> None:
                self.suggestion_queue_calls += 1

        bot = SearchFailureBot()
        engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

        suggestions = bot.process_current_unmatched_reagent_page(object(), engine, None, {})

        self.assertEqual(len(suggestions), 1)
        self.assertTrue(suggestions[0]["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertEqual(bot.search_failure_queue_calls, 0)
        self.assertEqual(bot.suggestion_queue_calls, 1)

    def test_low_quality_search_uses_llm_fallback_but_keeps_manual_review(self) -> None:
        class FakeExtractor:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def generate_knowledge_fallback(self, reagent_info: dict[str, object]) -> dict[str, object]:
                return {
                    "raw_text": "LLM knowledge fallback; no web evidence: likely corrosive material.",
                    "reason": "fallback for insufficient website evidence",
                    "confidence": 0.9,
                    "used_llm": True,
                }

            def extract_properties(self, raw_text: str, name: str = "", cas: str = "") -> dict[str, object]:
                return {
                    "name": name,
                    "cas": cas,
                    "flash_point": "",
                    "boiling_point": "",
                    "toxicity": "",
                    "corrosive": True,
                    "oxidizing": None,
                    "flammable": None,
                    "water_reactive": None,
                    "explosive_risk": None,
                    "heavy_metal": None,
                    "suggested_categories": ["\u8150\u8680\u6027"],
                    "evidence": ["LLM fallback says likely corrosive"],
                    "confidence": 0.65,
                }

        class FakeRuleEngine:
            def classify(self, reagent_info: dict[str, object]) -> dict[str, object]:
                return {
                    "final_category": "\u8150\u8680\u6027",
                    "matched_categories": ["\u8150\u8680\u6027"],
                    "reason": "corrosive signal",
                    "confidence": 0.8,
                    "need_manual_review": False,
                }

        item = {
            "index": 1,
            "progress": "1/1",
            "reagent": {
                "\u8bd5\u5242\u540d\u79f0": "unknown",
                "CAS\u53f7": "",
                "\u89c4\u683c": "",
                "\u89c4\u683c\u5355\u4f4d": "",
            },
            "search_result": {
                "name": "unknown",
                "cas": "",
                "source": "GuideChem",
                "raw_text": "thin low quality text",
                "need_manual_review": True,
                "source_confidence": 0.6,
                "evidence_quality": "low",
                "failure_reason": "insufficient website evidence",
                "name_normalization": {},
            },
            "search_name": "unknown",
            "search_cas": "",
        }

        bot = Bot()
        bot.settings = {}
        with patch("approval_flow.LlmExtractor", FakeExtractor):
            extracted, classification = bot.extract_and_classify_worker(item, FakeRuleEngine())  # type: ignore[arg-type]

        self.assertNotIn("used_llm_knowledge_fallback", item["search_result"])
        self.assertIn("insufficient website evidence", " ".join(extracted.get("evidence") or []))
        self.assertTrue(classification["need_manual_review"])
        self.assertIn("No trusted web evidence", classification["reason"])

    def test_no_web_evidence_clear_name_fallback_does_not_use_llm_as_evidence(self) -> None:
        class FakeExtractor:
            def __init__(self, *args: object, **kwargs: object) -> None:
                pass

            def classify_by_rules_fallback(self, reagent_info: dict[str, object]) -> dict[str, object]:
                return {
                    "candidate_category": "强反应性",
                    "confidence": 0.88,
                    "reason": "名称含硼酸结构，按强反应性规则辅助判断。",
                    "matched_rule_summary": "硼酸类候选强反应性",
                    "evidence_type": "name_based",
                    "must_manual_review": False,
                    "used_llm": True,
                }

            def generate_knowledge_fallback(self, reagent_info: dict[str, object]) -> dict[str, object]:
                return {
                    "raw_text": "",
                    "reason": "",
                    "confidence": 0.0,
                    "used_llm": False,
                }

            def extract_properties(self, raw_text: str, name: str = "", cas: str = "") -> dict[str, object]:
                return {
                    "name": name,
                    "cas": cas,
                    "flash_point": "",
                    "boiling_point": "",
                    "toxicity": "",
                    "corrosive": None,
                    "oxidizing": None,
                    "flammable": None,
                    "water_reactive": None,
                    "explosive_risk": None,
                    "heavy_metal": None,
                    "suggested_categories": [],
                    "evidence": [],
                    "confidence": 0.0,
                }

        class FakeRuleEngine:
            rules = []
            priority = []
            rule_version = "test-version"

            def __init__(self) -> None:
                self.last_input: dict[str, object] = {}

            def classify(self, reagent_info: dict[str, object]) -> dict[str, object]:
                self.last_input = reagent_info
                return {
                    "final_category": "",
                    "matched_categories": [],
                    "reason": "未命中本地规则",
                    "confidence": 0.0,
                    "need_manual_review": True,
                }

        item = {
            "index": 1,
            "progress": "1/1",
            "reagent": {
                "试剂名称": "4-乙氧基-2-甲基苯基硼酸",
                "CAS号": "",
                "规格": "",
                "规格单位": "",
            },
            "search_result": {
                "name": "4-乙氧基-2-甲基苯基硼酸",
                "cas": "",
                "source": "",
                "raw_text": "",
                "need_manual_review": True,
                "source_confidence": 0.0,
                "evidence_quality": "none",
                "failure_reason": "no trusted web evidence",
                "name_normalization": {},
            },
            "search_name": "4-乙氧基-2-甲基苯基硼酸",
            "search_cas": "",
        }

        bot = Bot()
        bot.settings = {}
        engine = FakeRuleEngine()
        with patch("approval_flow.LlmExtractor", FakeExtractor):
            extracted, classification = bot.extract_and_classify_worker(item, engine)  # type: ignore[arg-type]

        self.assertNotIn("used_llm_rule_fallback", item["search_result"])
        self.assertEqual(extracted.get("suggested_categories"), [])
        self.assertEqual(classification["final_category"], "普通类")
        self.assertFalse(classification["need_manual_review"])
        self.assertEqual(classification["v1_no_web_evidence_policy"], "clear_name_without_evidence")
        self.assertIn("BUS-NOR-CLEAR-NAME-NO-EVIDENCE-001", classification["matched_rule_ids"])
        self.assertIn("不表示已证明无危险性", classification["reason"])
        self.assertEqual(item["search_result"]["v1_no_web_evidence_policy"], "clear_name_without_evidence")
        self.assertNotIn("llm_rule_confidence", classification)

    def test_reagent_memory_match_skips_chemical_search(self) -> None:
        class MemoryBot(Bot):
            def __init__(self, root_dir: Path) -> None:
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "memory": {"min_confidence": 0.8},
                    "approval": {"parallel_workers": 3},
                }
                self.root_dir = root_dir
                self.stage_logger = StageLogger()

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "8",
                        "\u8bd5\u5242\u540d\u79f0": "\u805a\u4e59\u4e8c\u9187",
                        "CAS\u53f7": "25322-68-3",
                        "\u89c4\u683c": "500",
                        "\u89c4\u683c\u5355\u4f4d": "g",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def search_reagents_parallel(self, items: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                raise AssertionError("chemical search should be skipped when reagent memory matches")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings(
                {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "memory": {"min_confidence": 0.8},
                },
                root,
            )
            memory.add_record(
                raw_name="\u805a\u4e59\u4e8c\u9187",
                standard_name="\u805a\u4e59\u4e8c\u9187",
                cleaned_name="\u805a\u4e59\u4e8c\u9187",
                cas="25322-68-3",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="unit test memory",
            )
            bot = MemoryBot(root)
            engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

            suggestions = bot.process_current_unmatched_reagent_page(object(), engine, None, {})

        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["\u67e5\u8be2\u6765\u6e90"], "reagent_memory")
        self.assertEqual(suggestions[0]["\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"], "\u666e\u901a\u7c7b")
        self.assertFalse(suggestions[0]["\u9700\u4eba\u5de5\u590d\u6838"])

    def test_reagent_memory_manual_review_match_is_written_to_review_queue(self) -> None:
        class ManualMemoryBot(Bot, ReviewQueueMixin, ExcelExportsMixin):
            def __init__(self, root_dir: Path) -> None:
                self.settings = {
                    "paths": {
                        "reagent_memory_sqlite": "data/memory.sqlite",
                        "review_queue_excel": "data/review_queue.xlsx",
                    },
                    "memory": {"min_confidence": 0.8},
                    "approval": {"parallel_workers": 3},
                }
                self.root_dir = root_dir
                self.stage_logger = StageLogger()
                self._current_detail_info = {"\u5f53\u524d\u6e05\u5355\u53f7": "SJ-MEM", "\u7533\u8bf7\u4eba": "tester"}

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "3",
                        "\u8bd5\u5242\u540d\u79f0": "MID COPPER T0425",
                        "CAS\u53f7": "-",
                        "\u89c4\u683c": "4",
                        "\u89c4\u683c\u5355\u4f4d": "L",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def search_reagents_parallel(self, items: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                raise AssertionError("chemical search should be skipped when reagent memory matches")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings(
                {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "memory": {"min_confidence": 0.8},
                },
                root,
            )
            memory.add_record(
                raw_name="MID COPPER T0425",
                standard_name="\u94dc",
                cleaned_name="MID COPPER T",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=1.0,
                reason="vendor code needs manual confirmation",
                need_manual_review=True,
                manual_verified=True,
                track_conflicts=False,
            )
            row = memory.find_any(raw_name="MID COPPER T0425")
            assert row is not None
            memory.update_record(row["id"], {"reusable": True, "need_manual_review": False})

            bot = ManualMemoryBot(root)
            original = bot.reagent_memory_suggestion

            def manual_review_suggestion(reagent, memory_row, name_result=None):  # type: ignore[no-untyped-def]
                suggestion = original(reagent, memory_row, name_result)
                suggestion["\u9700\u4eba\u5de5\u590d\u6838"] = True
                suggestion["\u540d\u79f0\u9700\u4eba\u5de5\u590d\u6838"] = True
                suggestion["\u540d\u79f0\u6807\u51c6\u5316\u539f\u56e0"] = "low-confidence vendor code"
                return suggestion

            bot.reagent_memory_suggestion = manual_review_suggestion  # type: ignore[method-assign]
            engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

            suggestions = bot.process_current_unmatched_reagent_page(object(), engine, None, {})
            queue = __import__("pandas").read_excel(root / "data" / "review_queue.xlsx", dtype=str).fillna("")

        self.assertTrue(suggestions[0]["\u9700\u4eba\u5de5\u590d\u6838"])
        self.assertEqual(len(queue), 1)
        self.assertEqual(queue["\u8bd5\u5242\u6e05\u5355\u53f7"].tolist(), ["SJ-MEM"])
        self.assertEqual(queue["\u5e8f\u53f7"].tolist(), ["3"])
        self.assertEqual(queue["chemical_name"].tolist(), ["MID COPPER T0425"])

    def test_explicit_unknown_packaging_rule_precedes_memory_reuse(self) -> None:
        class UnknownNameBot(Bot):
            def __init__(self, root_dir: Path) -> None:
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "memory": {"min_confidence": 0.8},
                    "approval": {"parallel_workers": 3},
                }
                self.root_dir = root_dir
                self.stage_logger = StageLogger()
                self.review_items: list[tuple[dict[str, str], str]] = []

            def read_current_page_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "6",
                        "\u8bd5\u5242\u540d\u79f0": "\u672a\u77e5\u836f\u54c1\uff08\u767d\u74f6\u7ea2\u76d6\uff09",
                        "CAS\u53f7": "-",
                        "\u89c4\u683c": "10",
                        "\u89c4\u683c\u5355\u4f4d": "mL",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def add_manual_review_item(self, reagent, name_result, *, reason: str) -> None:  # type: ignore[no-untyped-def]
                self.review_items.append((reagent, reason))

            def search_reagents_parallel(self, items: list[dict[str, object]]) -> dict[int, dict[str, object]]:
                raise AssertionError("unknown packaging names should not be searched")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings(
                {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "memory": {"min_confidence": 0.8},
                },
                root,
            )
            memory.add_record(
                raw_name="\u672a\u77e5\u836f\u54c1\uff08\u767d\u74f6\u7ea2\u76d6\uff09",
                standard_name="\u672a\u77e5\u836f\u54c1\uff08\u767d\u74f6\u7ea2\u76d6\uff09",
                cleaned_name="\u672a\u77e5\u836f\u54c1\uff08\u767d\u74f6\u7ea2\u76d6\uff09",
                cas="-",
                final_category="\u5f3a\u53cd\u5e94",
                confidence=0.95,
                reason="old bad memory",
            )
            bot = UnknownNameBot(root)
            engine = RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx")

            suggestions = bot.process_current_unmatched_reagent_page(object(), engine, None, {})
            stored = memory.find_any(raw_name="\u672a\u77e5\u836f\u54c1\uff08\u767d\u74f6\u7ea2\u76d6\uff09")

        self.assertEqual(suggestions[0]["最终建议类别"], "未知类")
        self.assertFalse(suggestions[0]["需人工复核"])
        self.assertEqual(len(bot.review_items), 0)
        self.assertEqual(stored["final_category"], "未知类")

    def test_memory_url_cas_overrides_and_drops_conflicting_erp_cas(self) -> None:
        bot = Bot()
        suggestion = bot.reagent_memory_suggestion(
            {
                "\u5e8f\u53f7": "226",
                "\u8bd5\u5242\u540d\u79f0": "\u5421\u5511-5-\u787c\u9178",
                "CAS\u53f7": "724710-02-5",
                "\u89c4\u683c": "1",
                "\u89c4\u683c\u5355\u4f4d": "g",
                "\u8bd5\u5242\u6570\u91cf": "1",
            },
            {
                "raw_name": "1H-\u5421\u5511-5-\u787c\u9178",
                "cleaned_name": "1H-\u5421\u5511-5-\u787c\u9178",
                "standard_name": "1H-\u5421\u5511-5-\u787c\u9178",
                "cas": "376584-63-3",
                "final_category": "\u666e\u901a\u7c7b",
                "confidence": 0.9,
                "reason": "unit memory",
                "url": "https://www.chemsrc.com/en/cas/376584-63-3_727612.html",
            },
        )

        self.assertEqual(suggestion["CAS\u53f7"], "724710-02-5")
        self.assertEqual(suggestion["\u67e5\u8be2\u6765\u6e90"], "reagent_memory")
        self.assertEqual(suggestion["\u67e5\u8be2URL"], "https://www.chemsrc.com/en/cas/376584-63-3_727612.html")
        self.assertNotIn("724710-02-5", suggestion["\u89c4\u5219\u539f\u56e0"])
        self.assertNotIn("376584-63-3", suggestion["\u89c4\u5219\u539f\u56e0"])

    def test_manual_verified_flammable_memory_match_is_safe(self) -> None:
        bot = Bot()
        self.assertTrue(
            bot.memory_match_is_safe(
                {"试剂名称": "燃料及油品", "CAS号": "-"},
                {
                    "raw_name": "燃料及油品",
                    "cleaned_name": "燃料及油品",
                    "standard_name": "燃料及油品",
                    "cas": "-",
                    "final_category": "易燃类",
                    "confidence": 1.0,
                    "reason": "人工复核确认后加入高可信试剂记忆库。",
                    "source": "manual_review_web_ui",
                    "manual_verified": 1,
                    "reusable": 1,
                    "conflict": 0,
                },
                rule_engine=RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx"),
            )
        )

    def test_web_write_failure_flammable_memory_remains_unsafe_even_if_manual_flagged(self) -> None:
        bot = Bot()
        self.assertFalse(
            bot.memory_match_is_safe(
                {"试剂名称": "燃料及油品", "CAS号": "-"},
                {
                    "raw_name": "燃料及油品",
                    "cleaned_name": "燃料及油品",
                    "standard_name": "燃料及油品",
                    "cas": "-",
                    "final_category": "易燃类",
                    "confidence": 1.0,
                    "reason": "网页写入失败：could not select 易燃类",
                    "source": "manual_review_web_ui",
                    "manual_verified": 1,
                    "reusable": 1,
                    "conflict": 0,
                },
                rule_engine=RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx"),
            )
        )

    def test_web_write_failure_memory_is_unsafe_for_all_categories(self) -> None:
        bot = Bot()
        self.assertFalse(
            bot.memory_match_is_safe(
                {"试剂名称": "不明溶液", "CAS号": "-"},
                {
                    "raw_name": "不明溶液",
                    "cleaned_name": "不明溶液",
                    "standard_name": "不明溶液",
                    "cas": "-",
                    "final_category": "未知类",
                    "confidence": 1.0,
                    "reason": "网页写入失败：could not select 未知类",
                    "source": "manual_review_web_ui",
                    "manual_verified": 1,
                    "reusable": 1,
                    "conflict": 0,
                },
                rule_engine=RuleEngine.from_excel(ROOT_DIR / "config" / "rules.xlsx"),
            )
        )

    def test_unsafe_pharmacopoeia_memory_match_is_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings(
                {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "memory": {"min_confidence": 0.8},
                },
                root,
            )
            memory.add_record(
                raw_name="3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa",
                standard_name="\u836f\u5178\u8272\u5ea6\u6807\u51c6\u54c1",
                cleaned_name="\u836f\u5178\u8272\u5ea6\u6807\u51c6\u54c1",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="\u836f\u5178\u8272\u5ea6\u6807\u51c6\u54c1\u4e1a\u52a1\u89c4\u5219",
            )
            row = memory.lookup(raw_name="3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa")
            bot = Bot()

            self.assertFalse(
                bot.memory_match_is_safe(
                    {"\u8bd5\u5242\u540d\u79f0": "3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa"},
                    row,
                )
            )
            bot.disable_unsafe_memory_match(
                memory,
                row,
                {"\u8bd5\u5242\u540d\u79f0": "3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa"},
            )

            self.assertIsNone(memory.lookup(raw_name="3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa"))
            disabled = memory.find_any(raw_name="3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa")
            self.assertEqual(disabled["reusable"], 0)
            self.assertEqual(disabled["conflict"], 1)

    def test_halogen_memory_match_cannot_force_ordinary_class(self) -> None:
        bot = Bot()
        row = {
            "raw_name": "3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa",
            "cleaned_name": "3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa",
            "standard_name": "3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa",
            "final_category": "\u666e\u901a\u7c7b",
        }

        self.assertFalse(
            bot.memory_match_is_safe(
                {"\u8bd5\u5242\u540d\u79f0": "3,4-\u4e8c\u6eb4\u9a6c\u6765\u9170\u4e9a\u80fa"},
                row,
            )
        )

    def test_ordinary_memory_match_is_rechecked_against_current_rules(self) -> None:
        bot = Bot()
        row = {
            "raw_name": "BIOTIN-PEG5-AZIDE",
            "cleaned_name": "BIOTIN-PEG5-AZIDE",
            "standard_name": "BIOTIN-PEG5-AZIDE",
            "final_category": "\u666e\u901a\u7c7b",
        }
        engine = RuleEngine.from_structured_excel(ROOT_DIR / "config" / "rules_structured.xlsx")

        self.assertFalse(
            bot.memory_match_is_safe(
                {"\u8bd5\u5242\u540d\u79f0": "BIOTIN-PEG5-AZIDE"},
                row,
                rule_engine=engine,
            )
        )

    def test_flammable_memory_with_write_failure_is_unsafe(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_structured_excel(ROOT_DIR / "config" / "rules_structured.xlsx")
        row = {
            "raw_name": "3-azabicyclo[3.1.0]hexane",
            "cleaned_name": "3-azabicyclo[3.1.0]hexane",
            "standard_name": "3-氮杂双环[3.1.0]己烷",
            "final_category": "易燃类",
            "reason": "网页写入失败：could not select 易燃类。",
        }

        self.assertFalse(
            bot.memory_match_is_safe(
                {"试剂名称": "3-azabicyclo[3.1.0]hexane"},
                row,
                rule_engine=engine,
            )
        )

    def test_flammable_memory_requires_reliable_flash_and_liquid_context(self) -> None:
        bot = Bot()
        engine = RuleEngine.from_structured_excel(ROOT_DIR / "config" / "rules_structured.xlsx")
        unsafe = {
            "raw_name": "5-Aminotetrazole",
            "cleaned_name": "Aminotetrazole",
            "standard_name": "5-氨基四氮唑",
            "final_category": "易燃类",
            "reason": "以 rules.xlsx 的解释列为主要依据判定为 易燃液体。命中依据：易燃液体(解释列命中: 易燃类)",
        }
        safe = {
            "raw_name": "乙醚",
            "cleaned_name": "乙醚",
            "standard_name": "乙醚",
            "final_category": "易燃类",
            "reason": "闪点 -45.0°C < 60°C；无色易挥发液体。",
        }

        self.assertFalse(
            bot.memory_match_is_safe({"试剂名称": "5-Aminotetrazole"}, unsafe, rule_engine=engine)
        )
        self.assertTrue(
            bot.memory_match_is_safe({"试剂名称": "乙醚"}, safe, rule_engine=engine)
        )

    def test_reagent_memory_source_is_not_remembered_again(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings(
                {"paths": {"reagent_memory_sqlite": "data/memory.sqlite"}},
                root,
            )
            bot = Bot()
            bot.settings = {}

            saved = bot.remember_erp_suggestion(
                memory,
                {
                    "\u8bd5\u5242\u540d\u79f0": "\u6d4b\u8bd5\u8bd5\u5242",
                    "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
                    "\u7f6e\u4fe1\u5ea6": 0.95,
                    "\u9700\u4eba\u5de5\u590d\u6838": False,
                    "\u67e5\u8be2\u6765\u6e90": "reagent_memory",
                },
            )

            self.assertFalse(saved)
            self.assertIsNone(memory.lookup(raw_name="\u6d4b\u8bd5\u8bd5\u5242"))

    def test_memory_lookup_with_erp_cas_falls_back_to_name_when_cas_has_no_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings(
                {"paths": {"reagent_memory_sqlite": "data/memory.sqlite"}},
                root,
            )
            memory.add_record(
                raw_name="多聚甲醛溶液",
                cleaned_name="多聚甲醛溶液",
                standard_name="多聚甲醛溶液",
                cas="",
                final_category="普通类",
                confidence=0.95,
            )

            self.assertIsNotNone(
                Bot.lookup_reusable_memory(
                    memory,
                    cas="43094-80-0",
                    raw_name="多聚甲醛溶液",
                )
            )
            self.assertIsNotNone(
                Bot.lookup_reusable_memory(
                    memory,
                    cas="",
                    raw_name="多聚甲醛溶液",
                )
            )

    def test_memory_lookup_skips_conflicting_basic_cas_match(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings(
                {"paths": {"reagent_memory_sqlite": "data/memory.sqlite"}},
                root,
            )
            memory.add_record(
                raw_name="\u4e59\u9187",
                cleaned_name="\u4e59\u9187",
                standard_name="\u4e59\u9187",
                cas="64-17-5",
                final_category="\u6613\u71c3\u7c7b",
                confidence=1.0,
            )
            memory.add_record(
                raw_name="\u6c22\u6c27\u5316\u94a0",
                cleaned_name="\u6c22\u6c27\u5316\u94a0",
                standard_name="\u6c22\u6c27\u5316\u94a0",
                cas="1310-73-2",
                final_category="\u5e38\u89c4\u78b1",
                confidence=1.0,
            )

            match = Bot.lookup_reusable_memory(
                memory,
                cas="64-17-5",
                raw_name="\u6c22\u6c27\u5316\u94a0",
            )

            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match["final_category"], "\u5e38\u89c4\u78b1")

    def test_write_failure_for_reusable_suggestion_queues_review_without_memory(self) -> None:
        class WriteFailureBot(Bot):
            def __init__(self, root_dir: Path) -> None:
                self.root_dir = root_dir
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "approval": {"write_min_confidence": 0.8},
                    "reagent": {"physicochemical_property_options": ["普通类"]},
                }
                self.review_items: list[tuple[dict[str, str], str]] = []

            def add_manual_review_item(self, reagent, name_result, *, reason: str) -> None:  # type: ignore[no-untyped-def]
                self.review_items.append((reagent, reason))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot = WriteFailureBot(root)
            bot.add_manual_review_item_from_write_failure(
                {
                    "\u5e8f\u53f7": "1",
                    "\u8bd5\u5242\u540d\u79f0": "\u53ef\u4fe1\u8bd5\u5242",
                    "CAS\u53f7": "123-45-6",
                    "\u6807\u51c6\u5316\u540d\u79f0": "\u53ef\u4fe1\u8bd5\u5242",
                    "\u6e05\u6d17\u540e\u540d\u79f0": "\u53ef\u4fe1\u8bd5\u5242",
                    "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
                    "\u7f6e\u4fe1\u5ea6": 0.95,
                    "\u9700\u4eba\u5de5\u590d\u6838": False,
                },
                "saved=False, row shows <empty>",
            )

            memory = ReagentMemory.from_settings(bot.settings, root)
            match = memory.lookup(cas="123-45-6")

        self.assertEqual(len(bot.review_items), 1)
        self.assertIsNone(match)
        self.assertIn("网页写入失败", bot.review_items[0][1])

    def test_write_failure_for_manual_review_suggestion_still_queues_review(self) -> None:
        class WriteFailureBot(Bot):
            def __init__(self, root_dir: Path) -> None:
                self.root_dir = root_dir
                self.settings = {
                    "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                    "approval": {"write_min_confidence": 0.8},
                    "reagent": {"physicochemical_property_options": ["普通类"]},
                }
                self.review_items: list[tuple[dict[str, str], str]] = []

            def add_manual_review_item(self, reagent, name_result, *, reason: str) -> None:  # type: ignore[no-untyped-def]
                self.review_items.append((reagent, reason))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bot = WriteFailureBot(root)
            bot.add_manual_review_item_from_write_failure(
                {
                    "\u5e8f\u53f7": "1",
                    "\u8bd5\u5242\u540d\u79f0": "\u4f4e\u7f6e\u4fe1\u8bd5\u5242",
                    "CAS\u53f7": "123-45-6",
                    "\u6807\u51c6\u5316\u540d\u79f0": "\u4f4e\u7f6e\u4fe1\u8bd5\u5242",
                    "\u6e05\u6d17\u540e\u540d\u79f0": "\u4f4e\u7f6e\u4fe1\u8bd5\u5242",
                    "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
                    "\u7f6e\u4fe1\u5ea6": 0.5,
                    "\u9700\u4eba\u5de5\u590d\u6838": True,
                },
                "saved=False, row shows <empty>",
            )

        self.assertEqual(len(bot.review_items), 1)
        self.assertIn("\u7f51\u9875\u5199\u5165\u5931\u8d25", bot.review_items[0][1])

    def test_multi_page_mode_scans_next_page_when_sorted_current_page_has_no_unmatched_rows(self) -> None:
        class MultiPageBot(Bot):
            def __init__(self) -> None:
                self.page_number = 1
                self.applied_pages: list[list[dict[str, object]]] = []
                self.partial_lengths: list[int] = []
                self.next_clicks = 0
                self.sort_calls = 0
                self.light_scan_calls = 0
                self.stage_logger = StageLogger()
                self.settings = {}

            def goto_first_reagent_page(self, page: object) -> bool:
                self.page_number = 1
                return True

            def sort_property_column_until_unmatched_visible(self, page: object) -> bool:
                self.sort_calls += 1
                return True

            def prepare_next_reagent_page_for_light_scan(self, page: object, reason: str) -> bool:
                self.light_scan_calls += 1
                return True

            def stabilize_reagent_detail_after_write_failure(self, page: object) -> bool:
                return True

            def current_reagent_page_number(self, page: object) -> str:
                return str(self.page_number)

            def process_current_unmatched_reagent_page(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
                return [{"\u5e8f\u53f7": str(self.page_number), "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b"}]

            def apply_approval_write_mode(self, page: object, suggestions: list[dict[str, object]]) -> None:
                self.applied_pages.append(suggestions)

            def write_partial_approval_suggestions(self, suggestions: list[dict[str, object]]) -> None:
                self.partial_lengths.append(len(suggestions))

            def click_next_reagent_page(self, page: object) -> tuple[bool, bool]:
                self.next_clicks += 1
                if self.page_number >= 3:
                    return False, True
                self.page_number += 1
                return True, True

            def current_page_unmatched_reagents(self, page: object) -> list[dict[str, str]]:
                if self.page_number in {1, 2}:
                    return [{"\u5e8f\u53f7": str(self.page_number), "\u7269\u5316\u7279\u6027": "-"}]
                return []

        bot = MultiPageBot()

        result = bot.process_unmatched_reagent_pages(object(), None, None, {})

        self.assertEqual([row["\u5e8f\u53f7"] for row in result], ["1", "2"])
        self.assertEqual(len(bot.applied_pages), 2)
        self.assertEqual(bot.partial_lengths, [1, 2])
        self.assertEqual(bot.next_clicks, 3)
        self.assertEqual(bot.sort_calls, 1)
        self.assertEqual(bot.light_scan_calls, 2)

    def test_multi_page_mode_records_deferred_candidates_not_found_at_terminal_page(self) -> None:
        class DeferredBot(Bot):
            def __init__(self) -> None:
                self.settings = {"approval": {"write_mode": "multi_page", "write_max_attempts": 2}}
                self.stage_logger = StageLogger()
                self.read_calls = 0
                self.sort_calls = 0
                self.light_scan_calls = 0
                self.failures: list[tuple[str, str]] = []

            def goto_first_reagent_page(self, page: object) -> bool:
                return True

            def sort_property_column_until_unmatched_visible(self, page: object) -> bool:
                self.sort_calls += 1
                return True

            def prepare_next_reagent_page_for_light_scan(self, page: object, reason: str) -> bool:
                self.light_scan_calls += 1
                return True

            def current_reagent_page_number(self, page: object) -> str:
                return "1"

            def current_page_unmatched_reagents(self, page: object) -> list[dict[str, str]]:
                self.read_calls += 1
                if self.read_calls == 1:
                    return [
                        {
                            "\u5e8f\u53f7": str(index),
                            "\u8bd5\u5242\u540d\u79f0": f"reagent-{index}",
                            "CAS\u53f7": "-",
                            "\u7269\u5316\u7279\u6027": "-",
                        }
                        for index in range(1, 21)
                    ]
                return []

            def process_current_unmatched_reagent_page(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
                return [
                    {
                        "\u5e8f\u53f7": str(index),
                        "\u8bd5\u5242\u540d\u79f0": f"reagent-{index}",
                        "CAS\u53f7": "-",
                        "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
                        "\u7f6e\u4fe1\u5ea6": 1.0,
                        "\u9700\u4eba\u5de5\u590d\u6838": False,
                    }
                    for index in range(1, 21)
                ]

            def high_confidence_write_candidates(
                self, suggestions: list[dict[str, object]]
            ) -> list[dict[str, object]]:
                return suggestions

            def apply_approval_write_mode(self, page: object, suggestions: list[dict[str, object]]) -> dict[str, set[str]]:
                attempted = {self.suggestion_work_key(suggestion) for suggestion in suggestions[:5]}
                deferred = {self.suggestion_work_key(suggestion) for suggestion in suggestions[5:]}
                return {"attempted": attempted, "handled": attempted, "failed": set(), "deferred": deferred}

            def write_partial_approval_suggestions(self, suggestions: list[dict[str, object]]) -> None:
                return None

            def click_next_reagent_page(self, page: object) -> tuple[bool, bool]:
                return False, True

            def record_web_write_failure(self, suggestion: dict[str, object], category: str, reason: str) -> None:
                self.failures.append((str(suggestion.get("\u5e8f\u53f7") or ""), reason))

        for ambient_mode in ("disabled", "generate_library", "multi_page"):
            with self.subTest(ambient_mode=ambient_mode), patch.dict(
                os.environ, {"APPROVAL_WRITE_MODE": ambient_mode}, clear=False
            ):
                bot = DeferredBot()
                # Web UI imports may load a real .env during suite collection.
                with patch.dict(os.environ, {"APPROVAL_WRITE_MODE": "multi_page"}, clear=False):
                    result = bot.process_unmatched_reagent_pages(object(), None, None, {})

                self.assertEqual(os.environ["APPROVAL_WRITE_MODE"], ambient_mode)
                self.assertEqual(len(result), 20)
                self.assertEqual(len(bot.failures), 15)
                self.assertEqual(bot.failures[0], ("6", "not_found_after_reread"))
                self.assertEqual(bot.failures[-1], ("20", "not_found_after_reread"))
                self.assertEqual(bot.sort_calls, 2)
                self.assertEqual(bot.light_scan_calls, 0)

    def test_multi_page_mode_advances_after_current_page_write_attempt(self) -> None:
        class RetryBot(Bot):
            def __init__(self) -> None:
                self.settings = {"approval": {"write_mode": "multi_page", "write_max_attempts": 2}}
                self.stage_logger = StageLogger()
                self.apply_calls = 0

            def goto_first_reagent_page(self, page: object) -> bool:
                return True

            def sort_property_column_until_unmatched_visible(self, page: object) -> bool:
                return True

            def stabilize_reagent_detail_after_write_failure(self, page: object) -> bool:
                return True

            def current_reagent_page_number(self, page: object) -> str:
                return "1"

            def current_page_unmatched_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "retry-me",
                        "CAS\u53f7": "-",
                        "\u89c4\u683c": "",
                        "\u89c4\u683c\u5355\u4f4d": "",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def process_current_unmatched_reagent_page(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "retry-me",
                        "CAS\u53f7": "-",
                        "\u89c4\u683c": "",
                        "\u89c4\u683c\u5355\u4f4d": "",
                        "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
                    }
                ]

            def apply_approval_write_mode(self, page: object, suggestions: list[dict[str, object]]) -> dict[str, set[str]]:
                self.apply_calls += 1
                key = self.suggestion_work_key(suggestions[0])
                if self.apply_calls == 1:
                    return {"attempted": {key}, "handled": set(), "failed": {key}}
                return {"attempted": {key}, "handled": {key}, "failed": set()}

            def write_partial_approval_suggestions(self, suggestions: list[dict[str, object]]) -> None:
                return None

            def click_next_reagent_page(self, page: object) -> tuple[bool, bool]:
                return False, True

        bot = RetryBot()

        result = bot.process_unmatched_reagent_pages(object(), None, None, {})

        self.assertEqual(bot.apply_calls, 2)
        self.assertEqual([row["\u5e8f\u53f7"] for row in result], ["1"])

    def test_multi_page_mode_retries_failed_item_even_if_returned_as_handled(self) -> None:
        class RetryBot(Bot):
            def __init__(self) -> None:
                self.settings = {"approval": {"write_mode": "multi_page", "write_max_attempts": 2}}
                self.stage_logger = StageLogger()
                self.apply_calls = 0

            def goto_first_reagent_page(self, page: object) -> bool:
                return True

            def sort_property_column_until_unmatched_visible(self, page: object) -> bool:
                return True

            def stabilize_reagent_detail_after_write_failure(self, page: object) -> bool:
                return True

            def current_reagent_page_number(self, page: object) -> str:
                return "1"

            def current_page_unmatched_reagents(self, page: object) -> list[dict[str, str]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "retry-me",
                        "CAS\u53f7": "-",
                        "\u7269\u5316\u7279\u6027": "-",
                    }
                ]

            def process_current_unmatched_reagent_page(self, *args: object, **kwargs: object) -> list[dict[str, object]]:
                return [
                    {
                        "\u5e8f\u53f7": "1",
                        "\u8bd5\u5242\u540d\u79f0": "retry-me",
                        "CAS\u53f7": "-",
                        "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
                    }
                ]

            def apply_approval_write_mode(self, page: object, suggestions: list[dict[str, object]]) -> dict[str, set[str]]:
                self.apply_calls += 1
                key = self.suggestion_work_key(suggestions[0])
                if self.apply_calls == 1:
                    return {"attempted": {key}, "handled": {key}, "failed": {key}}
                return {"attempted": {key}, "handled": {key}, "failed": set()}

            def write_partial_approval_suggestions(self, suggestions: list[dict[str, object]]) -> None:
                return None

            def click_next_reagent_page(self, page: object) -> tuple[bool, bool]:
                return False, True

        bot = RetryBot()

        bot.process_unmatched_reagent_pages(object(), None, None, {})

        self.assertEqual(bot.apply_calls, 2)


if __name__ == "__main__":
    unittest.main()
