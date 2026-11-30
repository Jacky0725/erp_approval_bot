from __future__ import annotations

import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pandas as pd


ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))

from reagent_memory import ReagentMemory  # noqa: E402
from web_runner import (  # noqa: E402
    confirm_review_item,
    delete_conflicting_memory,
    delete_memory_record,
    delete_review_item,
    import_approval_suggestions_to_memory,
    memory_summary,
    review_queue_summary,
    update_memory_record,
)


class WebReviewConfirmationTest(unittest.TestCase):
    def test_review_queue_cold_load_reads_workbook_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            queue_path = root / "data" / "review_queue.xlsx"
            queue_path.parent.mkdir(parents=True)
            pd.DataFrame([{
                "timestamp": "2026-11-11T09:00:00",
                "list_number": "SJ1",
                "chemical_name": "样本",
                "reason": "需要人工确认",
                "status": "pending",
            }]).to_excel(queue_path, index=False)
            original = pd.read_excel
            with patch.object(pd, "read_excel", wraps=original) as reader:
                self.assertEqual(review_queue_summary(root)["pending"], 1)
                self.assertEqual(review_queue_summary(root)["pending"], 1)
                reads = [call for call in reader.call_args_list if call.args and Path(call.args[0]) == queue_path]
                self.assertEqual(len(reads), 1)

    def test_review_queue_summary_includes_manual_review_evidence_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "list_number": "SJ1",
                        "chemical_name": "llm-only",
                        "cas": "",
                        "standard_name": "llm-only",
                        "reason": "needs manual review",
                        "status": "pending",
                        "suggested_category": "腐蚀性",
                        "classification_confidence": "0.65",
                        "property_summary": "corrosive=True",
                        "evidence_source_type": "llm_fallback",
                        "source_confidence": "",
                        "llm_confidence": "0.65",
                        "evidence_quality": "llm_low",
                        "source_url": "",
                        "flash_point": "",
                        "boiling_point": "",
                        "toxicity": "",
                        "corrosive": "True",
                        "oxidizing": "",
                        "flammable": "",
                        "water_reactive": "",
                        "explosive_risk": "",
                        "used_llm_knowledge_fallback": "True",
                        "review_advice": "LLM fallback is advisory only.",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["suggested_category"], "腐蚀性")
        self.assertEqual(row["evidence_source_type"], "llm_fallback")
        self.assertEqual(row["llm_confidence"], "0.65")
        self.assertEqual(row["corrosive"], "True")
        self.assertEqual(row["review_advice"], "LLM fallback is advisory only.")
        self.assertEqual(row["display_suggestion"], "LLM辅助建议：腐蚀性")
        self.assertEqual(row["evidence_status"], "LLM辅助，置信度 0.65")
        self.assertEqual(row["allow_suggestion_preselect"], "False")

    def test_review_queue_summary_paginates_pending_rows_server_side(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            rows = []
            for index in range(45):
                rows.append(
                    {
                        "timestamp": f"2026-08-17T10:{index:02d}:00",
                        "list_number": "SJ1" if index < 30 else "SJ2",
                        "chemical_name": f"试剂{index:02d}",
                        "standard_name": f"标准{index:02d}",
                        "reason": "needs manual review",
                        "status": "pending",
                    }
                )
            pd.DataFrame(rows).to_excel(queue_path, index=False)

            page_two = review_queue_summary(root, page=2, per_page=20, sort_direction="desc")
            filtered = review_queue_summary(root, page=1, per_page=20, list_number="SJ2", sort_direction="desc")

        self.assertEqual(page_two["pending"], 45)
        self.assertEqual(page_two["filtered"], 45)
        self.assertEqual(page_two["page"], 2)
        self.assertEqual(page_two["pages"], 3)
        self.assertEqual(len(page_two["preview"]), 20)
        self.assertEqual(filtered["filtered"], 15)
        self.assertEqual(filtered["pages"], 1)
        self.assertTrue(all(row["list_number"] == "SJ2" for row in filtered["preview"]))

    def test_review_queue_summary_sanitizes_llm_failure_without_preselect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            raw_error = (
                "LLM extraction failed: Error code: 402 - {'code': 30001, "
                "'message': 'Sorry, your account balance is insufficient'}"
            )
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "list_number": "SJ1",
                        "chemical_name": "unknown",
                        "standard_name": "unknown",
                        "reason": raw_error,
                        "status": "pending",
                        "suggested_category": "常规酸",
                        "classification_confidence": "0.84",
                        "property_summary": f"corrosive=True | evidence={raw_error}",
                        "evidence_source_type": "none",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["display_suggestion"], "暂无可靠建议")
        self.assertEqual(row["evidence_status"], "证据不足")
        self.assertEqual(row["allow_suggestion_preselect"], "False")
        self.assertIn("账户余额不足", row["display_reason"])
        self.assertNotIn("Error code: 402", row["display_reason"])
        self.assertNotIn("30001", row["detail_summary"])

    def test_review_queue_summary_localizes_review_detail_text(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-08-19T05:31:29",
                        "list_number": "SJ1",
                        "chemical_name": "1-戊烷磺酸钠",
                        "standard_name": "1-戊烷磺酸钠",
                        "reason": "No trusted web evidence was found, so low-confidence LLM knowledge fallback was used.",
                        "status": "pending",
                        "classification_confidence": "0.5",
                        "property_summary": (
                            "toxicity=No specific acute toxicity data provided. | "
                            "evidence=Based on general chemical knowledge of alkyl sulfonates, "
                            "it is expected to be a white to off-white crystalline solid or powder at room temperature. | "
                            "LLM fallback evidence is advisory only and requires manual review."
                        ),
                        "evidence_source_type": "llm_fallback",
                        "used_llm_knowledge_fallback": "True",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        detail = summary["preview"][0]["detail_summary"]
        self.assertIn("毒性：未提供明确的急性毒性数据", detail)
        self.assertIn("证据：根据通用化学知识", detail)
        self.assertIn("白色至类白色结晶固体或粉末", detail)
        self.assertIn("LLM 辅助证据仅供参考，需要人工复核", detail)
        self.assertNotIn("toxicity=", detail)
        self.assertNotIn("evidence=", detail)

    def test_review_queue_summary_downgrades_acid_salt_without_trusted_web(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "list_number": "SJ1",
                        "chemical_name": "苯肼盐酸盐",
                        "standard_name": "苯肼盐酸盐",
                        "reason": "Known ordinary mineral acid (盐酸); classify as regular acid by business rule.",
                        "status": "pending",
                        "suggested_category": "常规酸",
                        "classification_confidence": "0.84",
                        "evidence_source_type": "none",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["display_suggestion"], "暂无可靠建议")
        self.assertEqual(row["evidence_status"], "证据不足")
        self.assertEqual(row["allow_suggestion_preselect"], "False")
        self.assertIn("不能直接按对应无机酸判定", row["display_reason"])

    def test_review_queue_summary_keeps_trusted_web_suggestion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "list_number": "SJ1",
                        "chemical_name": "盐酸",
                        "standard_name": "盐酸",
                        "reason": "trusted evidence",
                        "status": "pending",
                        "suggested_category": "常规酸",
                        "classification_confidence": "0.9",
                        "evidence_source_type": "trusted_web",
                        "source_confidence": "0.92",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["display_suggestion"], "常规酸")
        self.assertEqual(row["evidence_status"], "可信网站，资料可信度 0.92")
        self.assertEqual(row["allow_suggestion_preselect"], "True")

    def test_review_queue_summary_maps_rule_category_for_preselect(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-08-19T06:54:45",
                        "list_number": "SJ1",
                        "chemical_name": "4-乙氧基-2-甲基苯基硼酸",
                        "standard_name": "4-乙氧基-2-甲基苯基硼酸",
                        "reason": "trusted evidence",
                        "status": "pending",
                        "suggested_category": "强反应性",
                        "classification_confidence": "0.9",
                        "evidence_source_type": "trusted_web",
                        "source_confidence": "0.92",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["suggested_category"], "强反应")
        self.assertEqual(row["display_suggestion"], "强反应性")
        self.assertEqual(row["allow_suggestion_preselect"], "True")

    def test_review_queue_summary_shows_llm_rule_fallback_without_auto_preselect_when_low_confidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-08-19T06:54:45",
                        "list_number": "SJ1",
                        "chemical_name": "未知硼酸类",
                        "standard_name": "未知硼酸类",
                        "status": "pending",
                        "suggested_category": "强反应性",
                        "classification_confidence": "0.65",
                        "evidence_source_type": "llm_rule_fallback",
                        "used_llm_rule_fallback": "True",
                        "llm_rule_confidence": "0.65",
                        "llm_rule_reason": "名称含硼酸结构，但没有可信网页证据。",
                        "llm_rule_matched_rule": "硼酸类候选强反应性",
                        "llm_rule_must_manual_review": "False",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["suggested_category"], "强反应")
        self.assertEqual(row["display_suggestion"], "LLM按规则辅助建议：强反应性")
        self.assertEqual(row["evidence_status"], "LLM规则辅助，置信度 0.65，需人工确认")
        self.assertEqual(row["allow_suggestion_preselect"], "False")
        self.assertIn("匹配规则：硼酸类候选强反应性", row["detail_summary"])

    def test_review_queue_summary_keeps_unmapped_llm_rule_candidate_visible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-08-19T06:54:45",
                        "list_number": "SJ1",
                        "chemical_name": "未映射试剂",
                        "standard_name": "未映射试剂",
                        "status": "pending",
                        "suggested_category": "未配置类别",
                        "classification_confidence": "0.9",
                        "evidence_source_type": "llm_rule_fallback",
                        "used_llm_rule_fallback": "True",
                        "llm_rule_confidence": "0.9",
                        "llm_rule_reason": "模型返回了未配置类别。",
                        "llm_rule_must_manual_review": "False",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["suggested_category"], "未配置类别")
        self.assertEqual(row["allow_suggestion_preselect"], "False")
        self.assertEqual(row["display_suggestion"], "LLM按规则辅助建议：未配置类别")

    def test_review_queue_summary_does_not_preselect_high_risk_llm_rule_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-08-19T06:54:45",
                        "list_number": "SJ1",
                        "chemical_name": "高风险试剂",
                        "standard_name": "高风险试剂",
                        "status": "pending",
                        "suggested_category": "高毒类",
                        "classification_confidence": "0.9",
                        "evidence_source_type": "llm_rule_fallback",
                        "used_llm_rule_fallback": "True",
                        "llm_rule_confidence": "0.9",
                        "llm_rule_reason": "模型按规则提示高风险，但缺少可信网页证据。",
                        "llm_rule_must_manual_review": "False",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["display_suggestion"], "LLM按规则辅助建议：高毒类")
        self.assertEqual(row["allow_suggestion_preselect"], "False")

    def test_review_queue_summary_shows_applied_cas_correction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "list_number": "SJ1",
                        "chemical_name": "氢氧化钠",
                        "cas": "1310-73-2",
                        "standard_name": "氢氧化钠",
                        "reason": "CAS corrected",
                        "status": "pending",
                        "suggested_category": "普通类",
                        "classification_confidence": "0.9",
                        "evidence_source_type": "trusted_web",
                        "source_confidence": "0.92",
                        "original_erp_cas": "64-17-5",
                        "corrected_cas": "1310-73-2",
                        "cas_name_conflict": "True",
                        "cas_correction_applied": "True",
                        "cas_correction_source": "Chemsrc",
                        "cas_correction_url": "https://example.test/naoh",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)

        row = summary["preview"][0]
        self.assertEqual(row["display_suggestion"], "CAS 已按试剂名称自动修正")
        self.assertIn("原 CAS：64-17-5", row["display_reason"])
        self.assertIn("修正 CAS：1310-73-2", row["display_reason"])
        self.assertEqual(row["evidence_status"], "Chemsrc，CAS修正已应用")
        self.assertEqual(row["original_erp_cas"], "64-17-5")
        self.assertEqual(row["corrected_cas"], "1310-73-2")

    def test_confirm_review_item_marks_resolved_and_adds_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "试剂清单号": "SJ1",
                        "序号": "1",
                        "试剂名称": "测试试剂",
                        "cas": "123-45-6",
                        "standard_name": "测试试剂",
                        "cleaned_name": "测试试剂",
                        "reason": "测试原因",
                        "status": "pending",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)
            review_key = summary["preview"][0]["review_key"]
            result = confirm_review_item(
                {
                    "review_key": review_key,
                    "final_category": "普通类",
                    "reason": "人工确认普通类",
                },
                root,
            )

            self.assertTrue(result["confirmed"])
            self.assertTrue(result["memory_added"])
            self.assertEqual(review_queue_summary(root)["pending"], 0)

            memory = ReagentMemory.from_settings({}, root)
            match = memory.lookup(cas="123-45-6")
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match["final_category"], "普通类")

    def test_delete_review_item_removes_pending_row_without_memory_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "试剂清单号": "SJ1",
                        "序号": "1",
                        "试剂名称": "待删除试剂",
                        "cas": "123-45-6",
                        "standard_name": "待删除试剂",
                        "cleaned_name": "待删除试剂",
                        "reason": "不需要继续处理",
                        "status": "pending",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)
            result = delete_review_item({"review_key": summary["preview"][0]["review_key"]}, root)

            self.assertTrue(result["deleted"])
            self.assertEqual(review_queue_summary(root)["pending"], 0)
            memory = ReagentMemory.from_settings({}, root)
            self.assertIsNone(memory.lookup(cas="123-45-6"))

    def test_missing_erp_cas_candidate_is_not_promoted_without_explicit_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-09-14T10:00:00",
                        "试剂清单号": "SJ-CAS-1",
                        "序号": "1",
                        "试剂名称": "\u7532\u9178\u94f5",
                        "cas": "",
                        "candidate_cas": "540-69-2",
                        "identity_status": "cas_missing",
                        "standard_name": "\u7532\u9178\u94f5",
                        "cleaned_name": "\u7532\u9178\u94f5",
                        "reason": "ERP CAS missing",
                        "status": "pending",
                    }
                ]
            ).to_excel(queue_path, index=False)

            review_key = review_queue_summary(root)["preview"][0]["review_key"]
            result = confirm_review_item(
                {"review_key": review_key, "final_category": "\u666e\u901a\u7c7b", "reason": "\u4eba\u5de5\u786e\u8ba4"},
                root,
            )

            self.assertTrue(result["confirmed"])
            memory = ReagentMemory.from_settings({}, root)
            self.assertIsNone(memory.lookup(cas="540-69-2"))
            self.assertIsNotNone(memory.lookup(raw_name="\u7532\u9178\u94f5"))
            resolved = pd.read_excel(queue_path, dtype=str).fillna("")
            self.assertEqual(resolved.loc[0, "cas"], "")
            self.assertEqual(resolved.loc[0, "candidate_cas"], "540-69-2")

    def test_missing_erp_cas_can_be_confirmed_with_valid_cas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-09-14T10:00:00",
                        "试剂清单号": "SJ-CAS-2",
                        "序号": "1",
                        "试剂名称": "\u7532\u9178\u94f5",
                        "cas": "",
                        "candidate_cas": "540-69-2",
                        "identity_status": "cas_missing",
                        "standard_name": "\u7532\u9178\u94f5",
                        "cleaned_name": "\u7532\u9178\u94f5",
                        "reason": "ERP CAS missing",
                        "status": "pending",
                    }
                ]
            ).to_excel(queue_path, index=False)

            review_key = review_queue_summary(root)["preview"][0]["review_key"]
            result = confirm_review_item(
                {
                    "review_key": review_key,
                    "final_category": "\u666e\u901a\u7c7b",
                    "confirmed_cas": "540-69-2",
                    "reason": "\u4eba\u5de5\u786e\u8ba4",
                },
                root,
            )

            self.assertTrue(result["confirmed"])
            memory = ReagentMemory.from_settings({}, root)
            self.assertIsNotNone(memory.lookup(cas="540-69-2"))
            resolved = pd.read_excel(queue_path, dtype=str).fillna("")
            self.assertEqual(resolved.loc[0, "cas"], "540-69-2")
            self.assertEqual(resolved.loc[0, "confirmed_cas"], "540-69-2")

    def test_confirm_review_item_resolves_duplicate_pending_review_keys(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "试剂清单号": "SJ1",
                        "序号": "1",
                        "试剂名称": "重复试剂",
                        "cas": "",
                        "standard_name": "重复试剂",
                        "cleaned_name": "重复试剂",
                        "reason": "第一次加入复核",
                        "status": "pending",
                    },
                    {
                        "timestamp": "2026-06-25T10:05:00",
                        "试剂清单号": "SJ1",
                        "序号": "1",
                        "试剂名称": "重复试剂",
                        "cas": "",
                        "standard_name": "重复试剂",
                        "cleaned_name": "重复试剂",
                        "reason": "第二次加入复核",
                        "status": "pending",
                    },
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)
            self.assertEqual(summary["pending"], 1)
            result = confirm_review_item(
                {
                    "review_key": summary["preview"][0]["review_key"],
                    "final_category": "未知类",
                    "reason": "人工确认未知类",
                },
                root,
            )

            self.assertTrue(result["confirmed"])
            self.assertEqual(review_queue_summary(root)["pending"], 0)
            resolved = pd.read_excel(queue_path, dtype=str).fillna("")
            self.assertEqual(set(resolved["status"].astype(str)), {"confirmed"})
            self.assertEqual(set(resolved["manual_result"].astype(str)), {"未知类"})

    def test_confirm_review_item_accepts_reject_alias_as_writable_erp_decision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-06-25T10:00:00",
                        "试剂清单号": "SJ1",
                        "序号": "1",
                        "试剂名称": "TNT",
                        "cas": "",
                        "standard_name": "TNT",
                        "cleaned_name": "TNT",
                        "reason": "命中拒收类规则",
                        "status": "pending",
                    }
                ]
            ).to_excel(queue_path, index=False)

            summary = review_queue_summary(root)
            review_key = summary["preview"][0]["review_key"]
            result = confirm_review_item(
                {
                    "review_key": review_key,
                    "final_category": "拒收类",
                    "reason": "人工确认拒收类",
                },
                root,
            )

            self.assertTrue(result["confirmed"])
            self.assertTrue(result["memory_added"])
            self.assertEqual(review_queue_summary(root)["pending"], 0)

            memory = ReagentMemory.from_settings({}, root)
            rows = memory.list_records(query="TNT")
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["final_category"], "拒收类")
            self.assertEqual(rows[0]["reusable"], 1)

    def test_confirm_review_item_uses_clean_payload_when_legacy_queue_columns_are_garbled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data_dir = root / "data"
            data_dir.mkdir(parents=True)
            queue_path = data_dir / "review_queue.xlsx"
            pd.DataFrame(
                [
                    {
                        "timestamp": "2026-08-19T14:15:31",
                        "�Լ��嵥��": "SJ202608180001",
                        "���": "27",
                        "chemical_name": "鐕冩枡鍙婃补鍝�",
                        "�Լ�����": "鐕冩枡鍙婃补鍝�",
                        "cas": "-",
                        "standard_name": "鐕冩枡鍙婃补鍝�",
                        "cleaned_name": "鐕冩枡鍙婃补鍝�",
                        "reason": "LLM fallback evidence is advisory only and requires manual review.",
                        "status": "pending",
                    }
                ]
            ).to_excel(queue_path, index=False)

            result = confirm_review_item(
                {
                    "list_number": "SJ202608180001",
                    "sequence": "27",
                    "reagent_name": "燃料及油品",
                    "cleaned_name": "燃料及油品",
                    "standard_name": "燃料及油品",
                    "cas": "-",
                    "final_category": "易燃类",
                    "reason": "人工确认燃料及油品按易燃类处理。",
                },
                root,
            )

            self.assertTrue(result["confirmed"])
            self.assertTrue(result["memory_added"])
            self.assertEqual(review_queue_summary(root)["pending"], 0)

            memory = ReagentMemory.from_settings({}, root)
            match = memory.lookup(raw_name="燃料及油品")
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match["raw_name"], "燃料及油品")
            self.assertEqual(match["final_category"], "易燃类")
            self.assertEqual(match["reusable"], 1)

    def test_memory_summary_and_update_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings({}, root)
            memory.add_record(
                raw_name="old",
                standard_name="old",
                cleaned_name="old",
                cas="111-11-1",
                final_category="普通类",
                confidence=0.9,
            )

            summary = memory_summary(query="old", root_dir=root)
            self.assertEqual(summary["rows"], 1)
            record_id = summary["preview"][0]["id"]

            result = update_memory_record(
                record_id,
                {"standard_name": "new", "final_category": "易燃类", "reusable": True},
                root_dir=root,
            )

            self.assertTrue(result["updated"])
            self.assertEqual(memory_summary(query="new", root_dir=root)["preview"][0]["final_category"], "易燃类")

    def test_memory_summary_paginates_preview_but_keeps_total(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings({}, root)
            for index in range(25):
                memory.add_record(
                    raw_name=f"page-item-{index:02d}",
                    final_category="普通类",
                    confidence=0.9,
                    source="unit_test",
                )

            first = memory_summary(root_dir=root, page=1, per_page=20)
            second = memory_summary(root_dir=root, page=2, per_page=20)

            self.assertEqual(first["rows"], 25)
            self.assertEqual(first["page_rows"], 20)
            self.assertEqual(first["pages"], 2)
            self.assertEqual(second["rows"], 25)
            self.assertEqual(second["page_rows"], 5)
            self.assertEqual(second["page"], 2)

    def test_delete_conflicting_memory_creates_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings({}, root)
            memory.add_record(raw_name="delete-me", final_category="普通类", confidence=0.9)
            delete_row = memory_summary(query="delete-me", root_dir=root)["preview"][0]
            update_memory_record(delete_row["id"], {"conflict": True, "manual_verified": False}, root_dir=root)

            memory.add_record(raw_name="keep-confirmed", final_category="普通类", confidence=0.9)
            keep_row = memory_summary(query="keep-confirmed", root_dir=root)["preview"][0]
            update_memory_record(keep_row["id"], {"conflict": True, "manual_verified": True}, root_dir=root)

            result = delete_conflicting_memory(root_dir=root)

            self.assertEqual(result["deleted"], 2)
            self.assertTrue(Path(result["backup"]).exists())
            self.assertEqual(memory_summary(query="delete-me", root_dir=root)["rows"], 0)
            self.assertEqual(memory_summary(query="keep-confirmed", root_dir=root)["rows"], 0)

    def test_update_memory_record_maps_rule_category_to_erp_property(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings({}, root)
            memory.add_record(
                raw_name="old",
                standard_name="old",
                cleaned_name="old",
                cas="111-11-1",
                final_category="普通类",
                confidence=0.9,
            )
            record_id = memory_summary(query="old", root_dir=root)["preview"][0]["id"]

            result = update_memory_record(
                record_id,
                {"final_category": "易燃液体", "reusable": True},
                root_dir=root,
            )

            self.assertTrue(result["updated"])
            self.assertEqual(result["record"]["final_category"], "易燃类")

    def test_memory_summary_exposes_erp_category_without_changing_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings({}, root)
            for name, category in (("样本A", "易燃液体"), ("样本B", "不建议接收类"), ("样本C", "不建议接受类")):
                memory.add_record(raw_name=name, final_category=category, confidence=0.9)
                # Recreate historical values that bypassed current insert normalization.
                with closing(memory._connect()) as conn:
                    with conn:
                        conn.execute("UPDATE reagent_memory SET final_category=? WHERE raw_name=?", (category, name))

            for name, expected in (("样本A", "易燃类"), ("样本B", "拒收类"), ("样本C", "拒收类")):
                row = memory_summary(query=name, root_dir=root)["preview"][0]
                self.assertEqual(row["erp_category"], expected)
                self.assertNotEqual(row["final_category"], expected)
                self.assertEqual(memory.find_by_id(row["id"])["final_category"], row["final_category"])

    def test_update_memory_record_reusable_clears_blocking_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings({}, root)
            memory.add_record(
                raw_name="blocked reusable",
                standard_name="blocked reusable",
                cleaned_name="blocked reusable",
                final_category="普通类",
                confidence=1.0,
                need_manual_review=True,
            )
            record_id = memory.find_any(raw_name="blocked reusable")["id"]
            memory.update_record(record_id, {"conflict": True, "reusable": False})

            result = update_memory_record(
                record_id,
                {
                    "raw_name": "blocked reusable",
                    "standard_name": "blocked reusable",
                    "cleaned_name": "blocked reusable",
                    "final_category": "普通类",
                    "confidence": 1,
                    "reusable": True,
                    "conflict": True,
                    "manual_verified": False,
                    "need_manual_review": True,
                },
                root_dir=root,
            )

            self.assertTrue(result["updated"])
            self.assertEqual(result["record"]["reusable"], 1)
            self.assertEqual(result["record"]["conflict"], 0)
            self.assertEqual(result["record"]["manual_verified"], 1)
            self.assertEqual(result["record"]["need_manual_review"], 0)

    def test_update_memory_record_rejects_unmapped_category(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            memory = ReagentMemory.from_settings({}, root)
            memory.add_record(
                raw_name="old",
                standard_name="old",
                cleaned_name="old",
                cas="111-11-1",
                final_category="普通类",
                confidence=0.9,
            )
            record_id = memory_summary(query="old", root_dir=root)["preview"][0]["id"]

            with self.assertRaises(ValueError):
                update_memory_record(record_id, {"final_category": "不存在类别"}, root_dir=root)

    def test_import_approval_suggestions_to_memory_skips_unsafe_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            log_dir = root / "data" / "logs"
            log_dir.mkdir(parents=True)
            pd.DataFrame(
                [
                    {
                        "试剂名称": "可信试剂",
                        "清洗后名称": "可信试剂",
                        "标准化名称": "可信试剂",
                        "CAS号": "111-11-1",
                        "最终建议类别": "普通类",
                        "置信度": "0.92",
                        "需人工复核": "False",
                        "规则原因": "test",
                    },
                    {
                        "试剂名称": "人工复核试剂",
                        "CAS号": "222-22-2",
                        "最终建议类别": "易燃类",
                        "置信度": "0.95",
                        "需人工复核": "True",
                    },
                    {
                        "试剂名称": "低置信试剂",
                        "CAS号": "333-33-3",
                        "最终建议类别": "普通类",
                        "置信度": "0.3",
                        "需人工复核": "False",
                    },
                ]
            ).to_excel(log_dir / "approval_suggestions.xlsx", index=False)
            pd.DataFrame(
                [
                    {
                        "试剂名称": "历史时间戳试剂",
                        "清洗后名称": "历史时间戳试剂",
                        "标准化名称": "历史时间戳试剂",
                        "CAS号": "444-44-4",
                        "最终建议类别": "普通类",
                        "置信度": "0.91",
                        "需人工复核": "False",
                    }
                ]
            ).to_excel(log_dir / "approval_suggestions_20260616_110830.xlsx", index=False)
            pd.DataFrame(
                [
                    {
                        "\u8bd5\u5242\u540d\u79f0": "memory sourced",
                        "\u6e05\u6d17\u540e\u540d\u79f0": "wrong clean",
                        "\u6807\u51c6\u5316\u540d\u79f0": "wrong standard",
                        "CAS\u53f7": "-",
                        "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b": "\u666e\u901a\u7c7b",
                        "\u7f6e\u4fe1\u5ea6": "0.95",
                        "\u9700\u4eba\u5de5\u590d\u6838": "False",
                        "\u67e5\u8be2\u6765\u6e90": "reagent_memory",
                    }
                ]
            ).to_excel(log_dir / "approval_suggestions_memory_source.xlsx", index=False)

            stats = import_approval_suggestions_to_memory(root)

            self.assertEqual(stats["scanned"], 5)
            self.assertEqual(stats["imported"], 2)
            self.assertEqual(stats["candidate_manual_review"], 1)
            self.assertEqual(stats["candidate_low_confidence"], 1)
            self.assertEqual(stats["skipped_memory_source"], 1)
            self.assertEqual(memory_summary(query="可信试剂", root_dir=root)["rows"], 1)
            self.assertEqual(memory_summary(query="历史时间戳试剂", root_dir=root)["rows"], 1)
            manual_candidate = memory_summary(query="人工复核试剂", root_dir=root)["preview"][0]
            low_candidate = memory_summary(query="低置信试剂", root_dir=root)["preview"][0]
            self.assertEqual(manual_candidate["reusable"], 0)
            self.assertEqual(manual_candidate["need_manual_review"], 1)
            self.assertEqual(low_candidate["reusable"], 0)
            self.assertEqual(low_candidate["need_manual_review"], 1)

            delete_result = delete_memory_record(manual_candidate["id"], root_dir=root)
            self.assertTrue(delete_result["deleted"])
            self.assertEqual(memory_summary(query="人工复核试剂", root_dir=root)["rows"], 0)


if __name__ == "__main__":
    unittest.main()
