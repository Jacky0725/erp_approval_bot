from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright, expect


def test_policy_and_maintenance_controls_in_desktop_and_mobile(tmp_path, monkeypatch):
    import web_app
    import web_runner
    import config_transfer

    monkeypatch.setattr(web_app, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(web_app, "CONFIG_PATH", tmp_path / "settings.yaml")
    for key in config_transfer.ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    settings = {"approval": {"enable_llm_manual_review_advice": True, "llm_manual_review_advice_mode": "on_demand",
                             "adopt_llm_second_opinion_when_rule_unresolved": True},
                "workbuddy": {"dispatch_mode": "desktop"}, "maintenance": {"audit_log_max_bytes": 10*1024*1024}}
    monkeypatch.setattr(web_runner, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(web_runner, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(web_runner, "load_settings", lambda: settings)
    monkeypatch.setattr(web_app, "load_settings", lambda: settings)
    for key, value in {"ERP_URL": "https://erp.invalid", "ERP_USERNAME": "tester", "ENABLE_LLM_MANUAL_REVIEW_ADVICE": "true",
                       "ADOPT_LLM_SECOND_OPINION_WHEN_RULE_UNRESOLVED": "true"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(web_app.manager, "status", lambda **_: {"running": False})
    monkeypatch.setattr(web_app.manager, "running", False)
    monkeypatch.setattr(web_app.manager, "_shutting_down", False)
    monkeypatch.setattr(web_app, "todo_tasks_summary", lambda: {"tasks": []})
    for service in (web_app.scheduler, web_app.dingtalk_stream_bot):
        monkeypatch.setattr(service, "status", lambda: {"enabled": False})
        monkeypatch.setattr(service, "reload", lambda: None)
    runtime = web_runner.runtime_config_snapshot()
    monkeypatch.setattr(web_app, "runtime_config_snapshot", lambda: runtime)
    save = Mock(return_value=runtime)
    monkeypatch.setattr(web_app, "save_runtime_config", save)
    dangerous_name = 'data/logs/<img src=x onerror=alert(1)>.png'
    report = {"candidates": [{"path": dangerous_name, "bytes": 2048, "age_days": 120}],
              "candidate_bytes": 2048, "protected": ["protected"], "excluded_directories": ["data/logs/runs"]}
    report_state = {"empty": False}
    monkeypatch.setattr(web_app, "retention_preview", lambda *a, **k: report if not report_state["empty"] else {**report, "candidates": [], "candidate_bytes": 0})
    worker = Mock(return_value={"sample_rows": 20, "scope": "synthetic_temporary_storage", "erp_calls": 0,
        "memory": {"elapsed_ms": 12.1, "connections": 20, "matched_rows": 20},
        "queue": {"elapsed_ms": 35.5, "rows": 20, "excel_writes": 1}})
    monkeypatch.setattr(web_app, "quick_storage_benchmark", worker)
    status = {"runtime": runtime, "status": {"running": False}, "program_control": {"available": True, "pending_workbuddy": False}}
    screenshots = Path(__file__).resolve().parents[1] / "outputs/ui/maintenance_20261209"
    screenshots.mkdir(parents=True, exist_ok=True)

    with TestClient(web_app.app, base_url="http://localhost:8000") as client, sync_playwright() as playwright:
        if not Path(playwright.chromium.executable_path).is_file():
            pytest.skip("Playwright Chromium is not installed")
        browser = playwright.chromium.launch()
        try:
            for width in (1280, 390):
                report_state["empty"] = False
                page = browser.new_page(viewport={"width": width, "height": 900})
                errors = []
                page.on("pageerror", lambda error: errors.append(str(error)))
                def fulfill(route):
                    parsed = urlsplit(route.request.url)
                    path = parsed.path
                    if path == "/api/status":
                        route.fulfill(json=status)
                    elif path == "/api/memory/sync/certificate":
                        route.fulfill(json={"sha256": "a"*64, "pem": "sample-cert"})
                    elif path == "/api/settings/workbuddy/detect":
                        route.fulfill(json={"candidates": [{"path": "D:/Tools/WorkBuddy.exe", "source": "running"}]})
                    elif path == "/api/settings/webdav/preview":
                        route.fulfill(json={"ticket": "preview", "changes": [
                            {"field": "ERP_USERNAME", "before": "", "after": "example"}]})
                    elif path in {"/settings", "/api/settings", "/api/settings/export", "/api/settings/import/preview", "/api/llm/providers"} or path.startswith("/static/") or path.startswith("/api/maintenance/"):
                        response = client.request(route.request.method, path + ("?"+parsed.query if parsed.query else ""),
                            content=route.request.post_data_buffer, headers=route.request.all_headers())
                        route.fulfill(status=response.status_code, headers=dict(response.headers), body=response.content)
                    else:
                        route.fulfill(json={})
                page.route("**/*", fulfill)
                page.goto("http://localhost:8000/settings")
                expect(page.locator('[name="workbuddy_executable"]')).to_have_value("D:/Tools/WorkBuddy.exe")
                page.get_by_role("tab", name="钉钉与云同步").click()
                address = page.locator('[name="memory_sync_base_url"]')
                original = address.input_value()
                address.fill("https://192.168.1.2:5006")
                page.once("dialog", lambda dialog: dialog.dismiss())
                page.locator("#readDavCert").click()
                expect(page.locator("#readDavCert")).to_be_enabled()
                expect(page.locator("#davCertHint")).to_have_text("")
                page.once("dialog", lambda dialog: dialog.accept())
                page.locator("#readDavCert").click()
                expect(page.locator("#davCertHint")).to_contain_text("请保存设置")
                address.fill(original)
                expect(page.locator("#davCertHint")).to_have_text("")
                page.get_by_role("tab", name="审批与定时").click()
                expect(page.locator('[name="llm_manual_review_advice_mode"]')).to_have_value("on_demand")
                expect(page.locator('[name="adopt_llm_second_opinion_when_rule_unresolved"]')).to_be_checked()
                expect(page.locator("#advicePolicyHint")).to_contain_text("按需")
                page.locator('[name="llm_manual_review_advice_mode"]').select_option("batch")
                page.locator('[name="adopt_llm_second_opinion_when_rule_unresolved"]').uncheck()
                expect(page.locator("#advicePolicyHint")).to_contain_text("运行时")
                page.get_by_role("tab", name="维护与迁移").click()
                expect(page.locator("#configTransferPassphrase")).to_be_hidden()
                page.locator("#configTransfer").get_by_role("button", name="展开").click()
                page.locator("#exportConfigButton").click()
                expect(page.locator("#configTransferMessage")).to_contain_text("12")
                page.locator("#configTransferPassphrase").fill("test-only-configuration")
                with page.expect_download(timeout=7000) as download:
                    page.locator("#exportConfigButton").click()
                assert download.value.suggested_filename.endswith(".rabconfig")
                sample = tmp_path / "test.rabconfig"
                download.value.save_as(sample)
                # Chromium's intercepted multipart body omits disk-backed file bytes.
                assert sample.read_bytes().startswith(config_transfer.HEADER)
                page.locator("#configTransferFile").set_input_files({
                    "name": sample.name, "mimeType": "application/octet-stream", "buffer": sample.read_bytes()})
                page.locator("#configTransferPassphrase").fill("test-only-configuration")
                page.locator("#previewConfigButton").click()
                expect(page.locator("#configTransferMessage")).to_contain_text("核对差异")
                expect(page.locator("#configTransferChanges")).to_contain_text("ERP_USERNAME")
                page.locator("#configTransferPassphrase").fill("")
                page.locator("#davConfigPreview").click()
                expect(page.locator("#applyConfigButton")).to_be_visible()
                expect(page.locator("#configTransferChanges")).to_contain_text("example")
                page.locator("#davConfigMode").select_option("encrypted")
                expect(page.locator("#applyConfigButton")).to_be_hidden()
                page.locator("#davConfigUpload").click()
                expect(page.locator("#configTransferMessage")).to_contain_text("12")
                assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
                page.locator("#configTransfer").get_by_role("button", name="收起").click()
                page.get_by_label("单文件归档大小（MiB）").fill("1025")
                page.locator("#settingsAuditLog").get_by_role("button", name="收起").click()
                expect(page.get_by_label("单文件归档大小（MiB）")).to_be_hidden()
                previous_saves = save.call_count
                page.get_by_role("button", name="保存设置", exact=True).click()
                expect(page.get_by_label("单文件归档大小（MiB）")).to_be_visible()
                assert save.call_count == previous_saves
                page.get_by_label("单文件归档大小（MiB）").fill("16")
                page.get_by_label("每日空闲清理").select_option("false")
                page.locator('[name="snapshot_days"]').fill("36")
                page.get_by_role("button", name="保存设置", exact=True).click()
                expect(page.locator("#settingsSaveState")).to_have_text("已保存")
                form = save.call_args.args[0]
                assert form["llm_manual_review_advice_mode"] == "batch"
                assert form["adopt_llm_second_opinion_when_rule_unresolved"] == "false"
                assert form["enable_llm_manual_review_advice"] == "true" and form["audit_log_max_mib"] == "16"
                assert form["auto_cleanup"] == "false" and form["snapshot_days"] == "36"
                page.get_by_role("button", name="生成清理预览").click()
                expect(page.locator("#retentionPreviewStatus")).to_contain_text("候选 1 项")
                expect(page.locator("#retentionPreviewTable")).to_contain_text(dangerous_name)
                assert page.locator("#retentionPreviewTable img").count() == 0
                page.get_by_role("button", name="运行快速测试").click()
                expect(page.locator("#storageBenchmarkStatus")).to_contain_text("测试完成")
                expect(page.locator("#storageBenchmarkTable")).to_contain_text("1 次 Excel 发布")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                page.evaluate("window.scrollTo(0,0)")
                page.screenshot(path=str(screenshots / f"settings_{width}.png"), full_page=True)
                report_state["empty"] = True
                page.get_by_role("button", name="生成清理预览").click()
                expect(page.locator("#retentionPreviewStatus")).to_contain_text("没有符合条件")
                expect(page.locator("#retentionPreviewResults")).to_be_hidden()
                status["status"]["running"] = True
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(page.locator("#runStorageBenchmarkButton")).to_be_disabled()
                status["status"]["running"] = False
                page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                expect(page.locator("#runStorageBenchmarkButton")).to_be_enabled()
                assert not errors
                page.close()
            # New templates may be served by an old in-memory backend until
            # restart. Do not present fake values or submit unsupported fields.
            runtime.pop("web_maintenance_controls_available")
            page = browser.new_page(viewport={"width": 390, "height": 900})
            page.route("**/*", fulfill)
            page.goto("http://localhost:8000/settings")
            page.get_by_role("tab", name="审批与定时").click()
            expect(page.locator("#advicePolicyHint")).to_contain_text("重启")
            expect(page.locator('[name="advice_policy_present"]')).to_be_disabled()
            page.get_by_role("tab", name="维护与迁移").click()
            expect(page.locator("#runStorageBenchmarkButton")).to_be_disabled()
            expect(page.locator("#previewRetentionButton")).to_be_disabled()
            page.close()
        finally:
            browser.close()
    assert worker.call_count == 2
