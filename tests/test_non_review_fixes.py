"""Regression cases for deterministic fixes, without new review policies."""
import io
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from playwright.sync_api import Error

from erp_session import ErpSessionMixin
from approval_flow import ApprovalFlowMixin
from erp_api_client import ApiWriteResult
from name_normalizer import NameNormalizer
from reagent_memory import ReagentMemory
from rule_engine import RuleEngine


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def engine():
    return RuleEngine.from_structured_excel(ROOT / "config/rules_structured.xlsx")


@pytest.mark.parametrize("acid,concentration,category", [
    ("硫酸", "98%", "特殊酸"), ("硫酸", "70%", "常规酸"),
    ("硝酸", "68%", "特殊酸"), ("硝酸", "65%", "常规酸"),
])
def test_acid_suffix_concentration_and_grade_are_not_salts(engine, acid, concentration, category):
    for name in (f"{acid} {concentration}", f"{concentration} {acid}", f"{acid} AR {concentration}"):
        result = engine.classify({"reagent_name": name})
        assert result["final_category"] == category, name
        assert not result["need_manual_review"]
    assert engine.classify({"reagent_name": f"{acid}钠"})["final_category"] not in {"特殊酸", "常规酸"}


def test_listed_azide_catalog_rejection_precedes_dermal_and_explosive(engine):
    result = engine.classify({"reagent_name": "叠氮化钠", "toxicity": "Dermal LD50 20 mg/kg"})
    assert {"不建议接收类", "剧毒品", "易爆类"} <= set(result["matched_categories"])
    assert result["final_category"] == "不建议接收类"
    assert "REG-CN-ACUTE-2015-0217" in result["matched_rule_ids"]
    assert not result["need_manual_review"]


def test_dermal_toxicity_reject_wins_over_azide_explosive(engine):
    result = engine.classify({"reagent_name": "示例叠氮化物", "toxicity": "Dermal LD50 20 mg/kg"})
    assert {"剧毒品", "易爆类"} <= set(result["matched_categories"])
    assert result["final_category"] == "剧毒品"
    assert not result["need_manual_review"]


@pytest.mark.parametrize("name", ["2-丁酮", "1,4-二氧六环", "2,2'-联吡啶", "维生素B12", "六水合氯化钴"])
def test_name_cleaning_retains_chemical_digits(name):
    normalizer = NameNormalizer(root_dir=ROOT, enable_llm=False)
    assert normalizer._clean_name(f"{name} AR 500ml") == name


@pytest.mark.parametrize("stored,alias", [("强反应性", "强反应"), ("易燃液体", "易燃类")])
def test_legacy_aliases_do_not_disable_valid_memory(tmp_path, stored, alias):
    memory = ReagentMemory(tmp_path, {})
    memory.add_record(raw_name="中性测试样本", cas="64-17-5", final_category=alias, source="manual")
    # Simulate pre-normalization legacy rows without modifying any real DB.
    from contextlib import closing
    with closing(memory._connect()) as conn, conn:
        conn.execute("INSERT INTO reagent_memory (created_at,updated_at,raw_name,raw_name_key,cas,cas_key,final_category,confidence,reusable) "
                     "SELECT created_at,updated_at,raw_name,raw_name_key,cas,cas_key,?,1,1 FROM reagent_memory", (stored,))
    result = memory.lookup(raw_name="中性测试样本", cas="64-17-5")
    assert result is not None
    with closing(memory._connect()) as conn:
        assert conn.execute("SELECT SUM(conflict) FROM reagent_memory").fetchone()[0] == 0


@pytest.mark.parametrize("failure", ["mismatch", "playwright"])
def test_password_failure_never_logs_typed_or_readback_values(tmp_path, failure):
    bot = ErpSessionMixin()
    bot.capture_login_failure = MagicMock()
    bot.input_value = MagicMock(return_value="synthetic-partial-secret")
    scope = MagicMock()
    if failure == "playwright":
        scope.locator.return_value.first.fill.side_effect = Error('fill("synthetic-full-secret") timed out')
    output = io.StringIO()
    with redirect_stdout(output), pytest.raises(RuntimeError) as error:
        bot.fill_login_field(scope, "#password", "synthetic-full-secret", "password", tmp_path)
    assert "synthetic-" not in output.getvalue() + str(error.value)


@pytest.mark.parametrize("failure", ["screenshot", "content", "structure"])
def test_final_diagnostics_do_not_replay_or_fail_completed_business(tmp_path, monkeypatch, failure):
    bot = ErpSessionMixin()
    bot.settings = {"browser": {"headless": False}}
    bot._log_dir = lambda: tmp_path
    bot.open_login_page = MagicMock()
    bot.login = MagicMock()
    bot.wait_for_app_shell = MagicMock()
    bot.print_page_structure = MagicMock()
    callback = MagicMock()
    monkeypatch.setenv("ERP_URL", "https://erp.invalid")
    monkeypatch.setenv("ERP_USERNAME", "test")
    monkeypatch.setenv("ERP_PASSWORD", "synthetic-secret")
    with patch("erp_session.sync_playwright") as playwright:
        chromium = playwright.return_value.__enter__.return_value.chromium
        page = chromium.launch.return_value.new_context.return_value.new_page.return_value
        page.content.return_value = "<html></html>"
        if failure == "structure":
            bot.print_page_structure.side_effect = RuntimeError("page moved")
        else:
            getattr(page, failure).side_effect = Error("page moved")
        bot.run_after_login_capture("final.png", "final.html", callback)
        callback.assert_called_once()
        chromium.launch.assert_called_once()
        chromium.launch.return_value.close.assert_called_once()


def test_verified_api_save_generates_requested_library_without_web_resave(tmp_path, monkeypatch):
    monkeypatch.delenv("AUTOMATION_TASK_ID", raising=False)
    monkeypatch.delenv("APP_DRY_RUN", raising=False)
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.delenv("APPROVAL_WRITE_MODE", raising=False)
    bot = ApprovalFlowMixin()
    bot.root_dir = tmp_path
    bot.settings = {"app": {"dry_run": False}, "approval": {"write_mode": "generate_library"},
                    "erp_api": {"web_verify_after_api_write": False}}
    bot.save_results = []
    bot.high_confidence_write_candidates = lambda rows: rows
    bot.queue_low_confidence_write_skips = MagicMock()
    bot.erp_write_backend = lambda: "api_write_with_web_verify"
    bot.erp_api_discovery_settings = lambda: {"enabled": False, "status": "verified"}
    bot.current_detail_list_number = lambda: "SJTEST"
    bot.remember_verified_approval_suggestion = MagicMock(return_value=True)
    bot.clear_web_write_failure = MagicMock()
    bot.clear_existing_edit_state = MagicMock(side_effect=AssertionError("must not resave via page"))
    row = object()
    bot.find_reagent_row_by_sequence = MagicMock(return_value=row)
    events = []
    bot.record_pending_library = lambda operation: events.append(dict(operation))
    api = MagicMock()
    api.configuration_status.return_value = {"configured": True, "write_enabled": True}
    api.resolve_reagent_record_id.return_value = ("123", {"_erp_record_id": "123"})
    api.save_physicochemical_property.return_value = ApiWriteResult(True, True, True, "verified", False, "123")
    api.confirm_property_twice_by_id.return_value = True
    writer = MagicMock()
    writer.generate_reagent_library.return_value = True
    suggestion = {"序号": "1", "试剂名称": "中性测试样本", "CAS号": "64-17-5", "最终建议类别": "普通类",
                  "置信度": 1, "需人工复核": False}
    page = object()
    with patch("approval_flow.ErpApiClient", return_value=api), patch("approval_flow.ApprovalWriter", return_value=writer):
        result = bot.apply_approval_write_mode(page, [suggestion])
    assert len(result["handled"]) == 1 and not result["failed"]
    api.save_physicochemical_property.assert_called_once()
    writer.generate_reagent_library.assert_called_once_with(page, row)
    assert [e["state"] for e in events] == ["pending", "sending", "done"]
    assert any(r["name"] == "reagent_library_1" and r["success"] for r in bot.save_results)
