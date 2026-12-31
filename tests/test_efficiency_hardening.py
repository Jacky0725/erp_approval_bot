from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from dingtalk_state import DingTalkState  # noqa: E402
from web_runner import rotate_aggregate_log  # noqa: E402
from workbuddy_bridge import WorkBuddyBridge  # noqa: E402
from workbuddy_evidence import complete_evidence  # noqa: E402


class EfficiencyHardeningTests(unittest.TestCase):
    def test_batches_cache_avoids_reread_and_invalidates_on_save_and_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bridge = WorkBuddyBridge(root, {"workbuddy": {"batch_dir": "data/workbuddy"}})
            batch_dir = root / "data" / "workbuddy" / "20261231_120000_aaaaaaaa"
            batch_dir.mkdir(parents=True)
            state_path = batch_dir / "state.json"
            state = {"batch_id": "20261231_120000_aaaaaaaa", "status": "completed", "items": []}
            state_path.write_text(json.dumps(state), encoding="utf-8")

            first = bridge.batches()
            self.assertEqual(len(first), 1)
            self.assertEqual(first[0]["status"], "completed")

            with patch.object(Path, "read_text", side_effect=AssertionError("should use mtime cache")):
                second = bridge.batches()
            self.assertEqual(len(second), 1)
            self.assertEqual(second[0]["batch_id"], "20261231_120000_aaaaaaaa")

            updated = {**state, "status": "review_pending"}
            bridge.save(updated)
            third = bridge.batches()
            self.assertEqual(third[0]["status"], "review_pending")

            state_path.unlink()
            self.assertEqual(bridge.batches(), [])

    def test_evidence_repair_chunks_large_groups_and_preserves_succeeded_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = {"workbuddy": {"batch_dir": "data/workbuddy", "headless": {"evidence_repair_chunk_size": 2}}}
            bridge = WorkBuddyBridge(root, settings)
            batch_id = "20261231_120001_bbbbbbbb"
            (root / "data" / "workbuddy" / batch_id).mkdir(parents=True)
            items = []
            judgments = []
            for idx in range(5):
                key = f"key-{idx}"
                items.append({
                    "key": key,
                    "status": "pending",
                    "input": {
                        "试剂清单号": "SJ001",
                        "序号": str(idx + 1),
                        "试剂名称": f"测试试剂{idx}",
                        "CAS号": "",
                        "规格": "500",
                        "规格单位": "ml",
                        "描述": "",
                    },
                })
                judgments.append({
                    "批次ID": batch_id,
                    "记录ID": key,
                    "试剂名称": f"测试试剂{idx}",
                    "物化特性类别": "普通类",
                    "判断依据": '身份核验：{"status":"input_only","searched":false,"verification_basis":"erp_input"}\n模型知识推测',
                })
            state = {"batch_id": batch_id, "status": "waiting_result", "items": items}
            bridge.save(state)

            chunk_sizes: list[int] = []

            def fake_query(chunk_subset: dict, _extra: str):
                chunk_items = chunk_subset["items"]
                chunk_sizes.append(len(chunk_items))
                if len(chunk_sizes) == 2:
                    raise TimeoutError("simulated chunk timeout")
                repaired = []
                trace = []
                for it in chunk_items:
                    url = f"https://pubchem.ncbi.nlm.nih.gov/compound/{it['key']}"
                    trace.append({"tool": "WebFetch", "url": url, "reference_urls": [url], "content": f"{it['input']['试剂名称']} flash point > 100 C"})
                    repaired.append({
                        "批次ID": batch_id,
                        "记录ID": it["key"],
                        "试剂名称": it["input"]["试剂名称"],
                        "物化特性类别": "普通类",
                        "判断依据": json.dumps({
                            "status": "verified",
                            "searched": True,
                            "verification_basis": "verified_web",
                            "source_ref": url,
                        }, ensure_ascii=False),
                    })
                return repaired, {"turns": 1}, trace

            completed, meta = complete_evidence(bridge, state, judgments, [], fake_query, enabled=True)
            self.assertEqual(chunk_sizes, [2, 2, 1])
            self.assertEqual(meta["evidence_repair_rows"], 5)
            by_key = {row["记录ID"]: row for row in completed}
            # Chunk 1 (key-0, key-1) and Chunk 3 (key-4) were preserved; Chunk 2 (key-2, key-3) failed gracefully.
            self.assertIn("repair_failed", by_key["key-2"]["判断依据"])
            self.assertIn("repair_failed", by_key["key-3"]["判断依据"])
            self.assertNotIn("repair_failed", by_key["key-0"]["判断依据"])
            self.assertNotIn("repair_failed", by_key["key-4"]["判断依据"])
            self.assertEqual(state["evidence_repair"]["phase"], "completed")

    def test_rotate_aggregate_log_rotates_when_over_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log_path = Path(tmp) / "web_run_stdout.txt"
            log_path.write_text("small\n", encoding="utf-8")
            self.assertFalse(rotate_aggregate_log(log_path, max_bytes=100))
            self.assertTrue(log_path.exists())

            log_path.write_text("x" * 200, encoding="utf-8")
            self.assertTrue(rotate_aggregate_log(log_path, max_bytes=100))
            self.assertFalse(log_path.exists())
            prev = Path(tmp) / "web_run_stdout.prev.txt"
            self.assertTrue(prev.exists())
            self.assertEqual(len(prev.read_text(encoding="utf-8")), 200)

    def test_dingtalk_state_uses_wal_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = DingTalkState(tmp)
            with state.connection() as conn:
                mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
                busy = conn.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(str(mode).lower(), "wal")
            self.assertGreaterEqual(int(busy), 15000)


if __name__ == "__main__":
    unittest.main()
