from __future__ import annotations

import sys
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path


ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "src"))

from reagent_memory import ReagentMemory  # noqa: E402


class ReagentMemoryTest(unittest.TestCase):
    def make_memory(self) -> tuple[tempfile.TemporaryDirectory[str], ReagentMemory]:
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        memory = ReagentMemory.from_settings(
            {
                "paths": {"reagent_memory_sqlite": "data/memory.sqlite"},
                "memory": {"min_confidence": 0.8},
            },
            root,
        )
        return tmp, memory

    def test_reviewed_unknown_only_reuses_exact_category_without_new_facts(self):
        from approval_flow import ApprovalFlowMixin
        from reagent_memory import UNKNOWN_NAME_ONLY
        tmp, memory = self.make_memory()
        with tmp:
            name = "Sample-A"
            memory.add_record(raw_name=name, source="workbuddy:test:item", final_category="未知类",
                              reason=UNKNOWN_NAME_ONLY, force_reusable=True)
            bot = ApprovalFlowMixin()
            bot.current_detail_list_number = lambda: "test"
            for field in ("CAS号", "cas_code", "规格", "_formulation_spec", "desc", "type", "成分", "配方"):
                self.assertIsNone(bot.lookup_reusable_memory(memory, raw_name=name, record={field: "新增资料"}))
            self.assertIsNone(memory.lookup(raw_name=name, cas="64-17-5"))
            self.assertIsNone(memory.lookup(raw_name=name.lower()))
            self.assertIsNone(bot.lookup_reusable_memory(memory, raw_name=name, cas="64-17-5"))
            row = bot.lookup_reusable_memory(memory, raw_name=name)
            self.assertTrue(bot.memory_match_is_safe({"试剂名称": name}, row))
            result = bot.reagent_memory_suggestion({"试剂名称": name}, row)
            self.assertEqual(result["最终建议类别"], "未知类")
            self.assertEqual(result["证据质量"], "category_only")
            self.assertFalse(result.get("CAS号"))
            self.assertIsNone(memory.lookup_verified_identity(raw_name=name))

    def test_lookup_reuses_high_confidence_exact_match(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            added = memory.add_record(
                raw_name="PEG",
                cleaned_name="聚乙二醇",
                standard_name="聚乙二醇",
                cas="25322-68-3",
                final_category="普通类",
                confidence=0.95,
                reason="test",
                source="unit_test",
            )

            self.assertTrue(added)
            self.assertEqual(memory.lookup(cas="25322-68-3")["final_category"], "普通类")
            self.assertEqual(memory.lookup(standard_name="聚乙二醇")["final_category"], "普通类")
            self.assertEqual(memory.lookup(cleaned_name="聚乙二醇")["final_category"], "普通类")
            self.assertEqual(memory.lookup(raw_name="PEG")["final_category"], "普通类")

    def test_sqlite_connection_uses_busy_timeout_and_wal(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory._ensure_schema()  # noqa: SLF001 - focused database connection regression test.
            with closing(memory._connect()) as conn:  # noqa: SLF001 - verifies connection-level safety settings.
                self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 15000)
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")

    def test_delete_non_reusable_backs_up_all_records_and_keeps_reusable_rows(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory._ensure_schema()
            with closing(memory._connect()) as conn, conn:
                conn.executemany(
                    "INSERT INTO reagent_memory (created_at, updated_at, raw_name, reusable, manual_verified, conflict) "
                    "VALUES (CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, ?, ?, ?)",
                    [("keep", 1, 1, 0), ("remove verified", 0, 1, 0), ("remove conflict", 0, 0, 1)],
                )
            backup = Path(tmp.name) / "backups" / "memory.sqlite"
            self.assertEqual(memory.delete_non_reusable_records(backup), 2)
            with closing(sqlite3.connect(backup)) as restored:
                self.assertEqual(restored.execute("SELECT COUNT(*) FROM reagent_memory").fetchone()[0], 3)
            with closing(memory._connect()) as conn:
                self.assertEqual([row[0] for row in conn.execute("SELECT raw_name FROM reagent_memory")], ["keep"])
            empty_backup = backup.with_name("empty.sqlite")
            self.assertEqual(memory.delete_non_reusable_records(empty_backup), 0)
            self.assertFalse(empty_backup.exists())

    def test_delete_non_reusable_does_not_delete_if_backup_fails(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory._ensure_schema()
            with closing(memory._connect()) as conn, conn:
                conn.execute(
                    "INSERT INTO reagent_memory (created_at, updated_at, raw_name, reusable) "
                    "VALUES (CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 'keep on failure', 0)"
                )
            with self.assertRaises(sqlite3.OperationalError):
                memory.delete_non_reusable_records(Path(tmp.name))
            with closing(memory._connect()) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM reagent_memory").fetchone()[0], 1)

    def test_low_confidence_manual_review_and_conflict_are_not_reused(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            self.assertFalse(
                memory.add_record(
                    raw_name="low",
                    final_category="普通类",
                    confidence=0.5,
                    need_manual_review=False,
                )
            )
            self.assertIsNone(memory.lookup(raw_name="low"))

            self.assertFalse(
                memory.add_record(
                    raw_name="manual",
                    final_category="普通类",
                    confidence=1.0,
                    need_manual_review=True,
                )
            )
            self.assertIsNone(memory.lookup(raw_name="manual"))

            self.assertTrue(
                memory.add_record(
                    raw_name="same",
                    final_category="普通类",
                    confidence=0.95,
                )
            )
            self.assertFalse(
                memory.add_record(
                    raw_name="same",
                    final_category="易燃类",
                    confidence=0.95,
                )
            )
            self.assertIsNone(memory.lookup(raw_name="same"))

    def test_web_write_failure_and_llm_fallback_are_never_reused(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            self.assertFalse(
                memory.add_record(
                    raw_name="failed write",
                    final_category="未知类",
                    confidence=1.0,
                    reason="网页写入失败：could not select 未知类",
                    source="manual_review_web_ui",
                    manual_verified=True,
                )
            )
            self.assertIsNone(memory.lookup(raw_name="failed write"))

            self.assertFalse(
                memory.add_record(
                    raw_name="llm only",
                    final_category="普通类",
                    confidence=0.95,
                    reason="LLM知识托底，低置信，仅供复核。",
                    source="LLM knowledge fallback",
                )
            )
            self.assertIsNone(memory.lookup(raw_name="llm only"))

    def test_verified_erp_write_is_reusable_despite_preliminary_llm_reason(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            self.assertTrue(
                memory.add_record(
                    raw_name="FTGX-B-0019",
                    cleaned_name="FTGX-B-0019",
                    standard_name="FTGX-B-0019",
                    final_category="未知类",
                    confidence=1.0,
                    reason="LLM知识托底，仅供复核。ERP 接口稳定记录 ID 42 两次回读确认 未知类。",
                    source="verified_erp_write",
                    manual_verified=True,
                    track_conflicts=False,
                    force_reusable=True,
                )
            )
            match = memory.lookup(raw_name="FTGX-B-0019")
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match["final_category"], "未知类")
            self.assertEqual(match["source"], "verified_erp_write")

    def test_lookup_skips_legacy_reusable_write_failure_record(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="legacy failed write",
                final_category="未知类",
                confidence=1.0,
                reason="人工确认未知类",
                source="manual_review_web_ui",
                manual_verified=True,
            )
            row = memory.find_any(raw_name="legacy failed write")
            assert row is not None
            memory.update_record(
                row["id"],
                {
                    "reason": "网页写入失败：could not select 未知类",
                    "reusable": True,
                    "conflict": False,
                    "need_manual_review": False,
                    "manual_verified": True,
                },
            )

            self.assertIsNone(memory.lookup(raw_name="legacy failed write"))

    def test_placeholder_cas_does_not_match_unrelated_memory(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="PMSF solution",
                cleaned_name="PMSF solution",
                standard_name="PMSF",
                cas="-",
                final_category="test-category",
                confidence=0.95,
            )

            self.assertIsNone(memory.lookup(cas="-", raw_name="unknown bottle"))
            self.assertIsNone(memory.lookup(cas="-"))
            self.assertEqual(memory.lookup(raw_name="PMSF solution")["standard_name"], "PMSF")

    def test_duplicate_identity_updates_existing_record(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            self.assertTrue(
                memory.add_record(
                    raw_name="old reagent name",
                    cleaned_name="old clean",
                    standard_name="old standard",
                    cas="123-45-6",
                    final_category="normal",
                    confidence=0.85,
                    reason="first",
                    source="unit_test",
                )
            )
            self.assertTrue(
                memory.add_record(
                    raw_name="new reagent name",
                    cleaned_name="new clean",
                    standard_name="new standard",
                    cas="123-45-6",
                    final_category="normal",
                    confidence=0.95,
                    reason="second",
                    source="unit_test_2",
                )
            )

            self.assertEqual(memory.count_records(), 1)
            row = memory.lookup(cas="123-45-6")
            assert row is not None
            self.assertEqual(row["raw_name"], "new reagent name")
            self.assertEqual(row["standard_name"], "new standard")
            self.assertEqual(row["confidence"], 0.95)
            self.assertIn("first", row["reason"])
            self.assertIn("second", row["reason"])

    def test_duplicate_name_without_cas_updates_existing_record(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="name only",
                cleaned_name="shared clean",
                standard_name="shared standard",
                final_category="normal",
                confidence=0.9,
            )
            memory.add_record(
                raw_name="name only changed",
                cleaned_name="shared clean",
                standard_name="shared standard",
                final_category="normal",
                confidence=0.91,
            )

            self.assertEqual(memory.count_records(), 1)
            row = memory.lookup(standard_name="shared standard")
            assert row is not None
            self.assertEqual(row["raw_name"], "name only changed")

    def test_same_name_different_categories_with_different_cas_is_not_reused(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            self.assertTrue(
                memory.add_record(
                    raw_name="same reagent",
                    cleaned_name="same reagent",
                    standard_name="same reagent",
                    cas="111-11-1",
                    final_category="强反应",
                    confidence=0.9,
                    source="unit_test",
                )
            )
            self.assertTrue(
                memory.add_record(
                    raw_name="same reagent",
                    cleaned_name="same reagent",
                    standard_name="same reagent",
                    cas="222-22-2",
                    final_category="普通类",
                    confidence=0.9,
                    source="unit_test",
                )
            )

            self.assertIsNone(memory.lookup(standard_name="same reagent"))
            self.assertEqual(memory.count_records(conflict="1"), 2)

    def test_conflicting_identity_keeps_real_category_conflict(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            self.assertTrue(
                memory.add_record(
                    raw_name="same cas one",
                    cas="456-78-9",
                    final_category="normal",
                    confidence=0.9,
                )
            )
            self.assertFalse(
                memory.add_record(
                    raw_name="same cas two",
                    cas="456-78-9",
                    final_category="flammable",
                    confidence=0.9,
                )
            )

            self.assertEqual(memory.count_records(), 2)
            self.assertEqual(memory.count_conflicting_records(), 2)
            self.assertIsNone(memory.lookup(cas="456-78-9"))

    def test_list_and_update_record_refresh_lookup_keys(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="old name",
                cleaned_name="old clean",
                standard_name="old standard",
                cas="111-11-1",
                final_category="普通类",
                confidence=0.9,
            )
            rows = memory.list_records(query="old standard")
            self.assertEqual(len(rows), 1)

            updated = memory.update_record(
                rows[0]["id"],
                {
                    "raw_name": "new name",
                    "cleaned_name": "new clean",
                    "standard_name": "new standard",
                    "cas": "222-22-2",
                    "final_category": "易燃类",
                    "confidence": "0.95",
                    "reusable": True,
                    "conflict": False,
                    "manual_verified": True,
                    "reason": "manual correction",
                },
            )

            self.assertEqual(updated["final_category"], "易燃类")
            self.assertIsNone(memory.lookup(cas="111-11-1"))
            match = memory.lookup(standard_name="new standard")
            self.assertIsNotNone(match)
            assert match is not None
            self.assertEqual(match["cas"], "222-22-2")
            self.assertEqual(match["final_category"], "易燃类")

    def test_not_recommended_category_is_stored_as_reject_class(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="reject sample",
                final_category="不建议接收类",
                confidence=0.95,
            )

            row = memory.lookup(raw_name="reject sample")

            self.assertIsNotNone(row)
            assert row is not None
            self.assertEqual(row["final_category"], "拒收类")

    def test_update_normalizes_not_recommended_category_to_reject_class(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="reject edit",
                final_category="普通类",
                confidence=0.95,
            )
            row = memory.lookup(raw_name="reject edit")
            assert row is not None

            updated = memory.update_record(row["id"], {"final_category": "不建议接收类"})

            self.assertEqual(updated["final_category"], "拒收类")

    def test_unknown_packaging_names_are_reusable_unknown_class(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="Lot#L2107277",
                cleaned_name="Lot#L2107277",
                standard_name="Lot#L2107277",
                cas="-",
                final_category="\u5f3a\u53cd\u5e94",
                confidence=0.95,
                reason="old imported result",
            )
            row = memory.find_any(raw_name="Lot#L2107277")

            self.assertEqual(row["final_category"], "\u672a\u77e5\u7c7b")
            self.assertEqual(row["reusable"], 1)
            self.assertEqual(row["need_manual_review"], 0)
            self.assertEqual(row["conflict"], 0)
            self.assertIsNotNone(memory.lookup(raw_name="Lot#L2107277"))

    def test_generic_unknown_name_is_reusable_unknown_class(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="\u672a\u77e5\u7c89\u72b6\u7269",
                cleaned_name="\u672a\u77e5\u7c89\u72b6\u7269",
                standard_name="\u672a\u77e5\u7c89\u72b6\u7269",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="old imported result",
            )
            row = memory.find_any(raw_name="\u672a\u77e5\u7c89\u72b6\u7269")

            self.assertEqual(row["final_category"], "\u672a\u77e5\u7c7b")
            self.assertEqual(row["reusable"], 1)
            self.assertEqual(row["need_manual_review"], 0)
            self.assertEqual(row["conflict"], 0)

    def test_unknown_keyword_overrides_business_normal_memory_rule(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(
                raw_name="\u8bd5\u5242\uff08\u672a\u77e5\uff09",
                cleaned_name="\u8bd5\u5242 \u672a\u77e5",
                standard_name="\u8bd5\u5242 \u672a\u77e5",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="business normal keyword",
            )
            row = memory.find_any(raw_name="\u8bd5\u5242\uff08\u672a\u77e5\uff09")

            self.assertEqual(row["final_category"], "\u672a\u77e5\u7c7b")
            self.assertEqual(row["reusable"], 1)
            self.assertEqual(row["need_manual_review"], 0)
            self.assertEqual(row["conflict"], 0)

            memory.add_record(
                raw_name="\u672a\u77e5\u836f\u7269",
                cleaned_name="\u672a\u77e5\u836f\u7269",
                standard_name="\u672a\u77e5\u836f\u7269",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="business normal keyword",
            )
            drug_row = memory.find_any(raw_name="\u672a\u77e5\u836f\u7269")

            self.assertEqual(drug_row["final_category"], "\u672a\u77e5\u7c7b")
            self.assertEqual(drug_row["reusable"], 1)
            self.assertEqual(drug_row["need_manual_review"], 0)
            self.assertEqual(drug_row["conflict"], 0)

            memory.add_record(
                raw_name="\u672a\u77e5\u76d0\u9178\u6587\u62c9\u6cd5\u8f9b",
                cleaned_name="\u76d0\u9178\u6587\u62c9\u6cd5\u8f9b",
                standard_name="\u76d0\u9178\u6587\u62c9\u6cd5\u8f9b",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="pharmaceutical normal keyword",
            )
            venlafaxine_row = memory.find_any(raw_name="\u672a\u77e5\u76d0\u9178\u6587\u62c9\u6cd5\u8f9b")

            self.assertEqual(venlafaxine_row["final_category"], "\u672a\u77e5\u7c7b")
            self.assertEqual(venlafaxine_row["reusable"], 1)
            self.assertEqual(venlafaxine_row["need_manual_review"], 0)
            self.assertEqual(venlafaxine_row["conflict"], 0)

            memory.add_record(
                raw_name="\u672a\u77e5\u7ec6\u80de\u67d3\u8272\u6807\u5b9a\u6db2",
                cleaned_name="\u672a\u77e5\u7ec6\u80de\u67d3\u8272\u6807\u5b9a\u6db2",
                standard_name="\u672a\u77e5\u7ec6\u80de\u67d3\u8272\u6807\u5b9a\u6db2",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="business normal keyword",
            )
            biology_row = memory.find_any(raw_name="\u672a\u77e5\u7ec6\u80de\u67d3\u8272\u6807\u5b9a\u6db2")

            self.assertEqual(biology_row["final_category"], "\u672a\u77e5\u7c7b")
            self.assertEqual(biology_row["reusable"], 1)
            self.assertEqual(biology_row["need_manual_review"], 0)
            self.assertEqual(biology_row["conflict"], 0)

            memory.add_record(
                raw_name="\u672a\u77e5\u4e00\u6b21\u6027\u75c5\u6bd2\u91c7\u6837\u7ba1",
                cleaned_name="\u672a\u77e5\u4e00\u6b21\u6027\u75c5\u6bd2\u91c7\u6837\u7ba1",
                standard_name="\u672a\u77e5\u4e00\u6b21\u6027\u75c5\u6bd2\u91c7\u6837\u7ba1",
                cas="-",
                final_category="\u666e\u901a\u7c7b",
                confidence=0.95,
                reason="business normal keyword",
            )
            disposable_virus_row = memory.find_any(
                raw_name="\u672a\u77e5\u4e00\u6b21\u6027\u75c5\u6bd2\u91c7\u6837\u7ba1"
            )

            self.assertEqual(disposable_virus_row["final_category"], "\u672a\u77e5\u7c7b")
            self.assertEqual(disposable_virus_row["reusable"], 1)
            self.assertEqual(disposable_virus_row["need_manual_review"], 0)
            self.assertEqual(disposable_virus_row["conflict"], 0)

    def test_update_record_keeps_unknown_packaging_names_reusable(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(raw_name="normal", final_category="普通类", confidence=0.9)
            row = memory.lookup(raw_name="normal")
            assert row is not None

            updated = memory.update_record(
                row["id"],
                {
                    "raw_name": "未知药品（白瓶红盖）",
                    "cleaned_name": "未知药品（白瓶红盖）",
                    "standard_name": "未知药品（白瓶红盖）",
                    "final_category": "强反应",
                    "reusable": True,
                    "conflict": False,
                    "need_manual_review": False,
                    "manual_verified": True,
                },
            )

            self.assertEqual(updated["final_category"], "未知类")
            self.assertEqual(updated["reusable"], 1)
            self.assertEqual(updated["conflict"], 0)
            self.assertEqual(updated["need_manual_review"], 0)
            self.assertEqual(updated["manual_verified"], 1)

    def test_list_records_supports_pagination_and_count(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            for index in range(25):
                memory.add_record(
                    raw_name=f"paged-{index:02d}",
                    final_category="普通类",
                    confidence=0.9,
                    source="unit_test",
                )

            self.assertEqual(memory.count_records(), 25)
            first_page = memory.list_records(limit=20, offset=0)
            second_page = memory.list_records(limit=20, offset=20)

            self.assertEqual(len(first_page), 20)
            self.assertEqual(len(second_page), 5)
            self.assertNotEqual(first_page[0]["id"], second_page[0]["id"])

    def test_delete_conflicting_records_removes_manual_confirmed_too(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(raw_name="delete-me", final_category="普通类", confidence=0.9)
            delete_row = memory.list_records(query="delete-me")[0]
            memory.update_record(delete_row["id"], {"conflict": True, "manual_verified": False})

            memory.add_record(raw_name="keep-confirmed", final_category="普通类", confidence=0.9)
            keep_row = memory.list_records(query="keep-confirmed")[0]
            memory.update_record(keep_row["id"], {"conflict": True, "manual_verified": True})

            memory.add_record(raw_name="keep-normal", final_category="普通类", confidence=0.9)

            self.assertEqual(memory.count_conflicting_records(), 2)
            self.assertEqual(memory.delete_conflicting_records(), 2)

            self.assertIsNone(memory.find_any(raw_name="delete-me"))
            self.assertIsNone(memory.find_any(raw_name="keep-confirmed"))
            self.assertIsNotNone(memory.find_any(raw_name="keep-normal"))

    def test_deduplicate_conflicting_records_keeps_true_conflicts_only(self) -> None:
        tmp, memory = self.make_memory()
        with tmp:
            memory.add_record(raw_name="dup-a", cas="111-22-3", final_category="普通类", confidence=0.9)
            memory.add_record(raw_name="dup-b", cas="111-22-3", final_category="易燃类", confidence=0.9)
            with closing(memory._connect()) as conn:  # noqa: SLF001 - focused database cleanup regression test.
                with conn:
                    base = conn.execute(
                        "SELECT * FROM reagent_memory WHERE cas_key = ? AND final_category = ? LIMIT 1",
                        ("111-22-3", "普通类"),
                    ).fetchone()
                    assert base is not None
                    values = dict(base)
                    values.pop("id")
                    columns = ", ".join(values)
                    placeholders = ", ".join("?" for _ in values)
                    conn.execute(
                        f"INSERT INTO reagent_memory ({columns}) VALUES ({placeholders})",
                        list(values.values()),
                    )

            result = memory.deduplicate_conflicting_records()

            self.assertEqual(result["deleted"], 1)
            self.assertEqual(result["cleared"], 0)
            self.assertEqual(memory.count_records(), 2)
            self.assertEqual(memory.count_conflicting_records(), 2)

            memory.delete_conflicting_records()
            memory.add_record(raw_name="false-conflict", cas="222-33-4", final_category="普通类", confidence=0.9)
            row = memory.lookup(cas="222-33-4")
            assert row is not None
            memory.update_record(row["id"], {"conflict": True, "reusable": False})

            result = memory.deduplicate_conflicting_records()

            self.assertEqual(result["cleared"], 1)
            self.assertEqual(memory.count_conflicting_records(), 0)
            self.assertIsNotNone(memory.lookup(cas="222-33-4"))


if __name__ == "__main__":
    unittest.main()
