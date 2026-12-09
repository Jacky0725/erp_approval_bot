"""Safe packaging probe: synthetic storage only, no ERP or service startup."""
from pathlib import Path
import sys
import tempfile
import json

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from audit_logger import AuditLogger
from reagent_memory import ReagentMemory
from review_queue import ReviewQueueMixin
from excel_exports import ExcelExportsMixin


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        memory = ReagentMemory(root)
        memory.add_record(raw_name="synthetic sample", final_category="普通类")
        assert memory.lookup(raw_name="synthetic sample")["final_category"] == "普通类"
        class Bot(ReviewQueueMixin, ExcelExportsMixin):
            pass
        bot = Bot()
        bot.root_dir, bot.settings = root, {}
        with bot.manual_review_batch():
            bot.add_manual_review_item({"序号": "1", "试剂名称": "synthetic sample"}, {}, reason="synthetic review")
        audit = AuditLogger.from_settings({}, root)
        audit.info("synthetic packaging probe")
        for handler in list(audit.logger.handlers):
            audit.logger.removeHandler(handler)
            handler.close()
    print(json.dumps({"ok": True, "frozen": bool(getattr(sys, "frozen", False)), "real_erp_calls": 0}))
