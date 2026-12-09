import os
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from web_security import WebSecurity, normalize_run_confirmation_options


def request(method: str, headers: dict[str, str]) -> Request:
    return Request({"type": "http", "method": method, "headers": [(key.encode(), value.encode()) for key, value in headers.items()]})


def test_rejects_cross_site_write_with_valid_token():
    security = WebSecurity()
    with pytest.raises(HTTPException, match="跨站"):
        security.validate_request(request("POST", {
            "host": "127.0.0.1:8000",
            "origin": "http://127.0.0.1:8000",
            "x-reagent-csrf": security.csrf_token,
            "sec-fetch-site": "cross-site",
        }))


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_synthetic_testserver_host_is_never_a_runtime_exception(method):
    security = WebSecurity()
    with pytest.raises(HTTPException, match="地址"):
        security.validate_request(request(method, {
            "host": "testserver", "origin": "http://testserver", "x-reagent-csrf": security.csrf_token,
        }))


def test_local_run_still_requires_a_valid_operation_ticket(local_web_client, monkeypatch):
    import web_app
    start = patch("web_app.manager.start")
    with start as mocked:
        response = local_web_client.post("/api/run", data={"action": "suggestions"})
        assert response.status_code == 403
        mocked.assert_not_called()


def test_testserver_cannot_reach_update_or_run():
    import web_app
    with TestClient(web_app.app) as client, patch("web_app.manager.start") as start, patch("web_app._install_update") as update:
        assert client.post("/api/run", data={"action": "suggestions"}).status_code == 403
        assert client.post("/api/update/install", json={}).status_code == 403
        start.assert_not_called()
        update.assert_not_called()


@pytest.mark.parametrize("filename", ["web_run_state.yaml", "erp_api_candidate.yaml", "memory.sqlite", "memory.db", "reagent_memory_backup.txt"])
def test_download_rejects_private_runtime_files(tmp_path, monkeypatch, filename):
    import web_app
    monkeypatch.setattr(web_app, "LOG_DIR", tmp_path)
    (tmp_path / filename).write_text("synthetic data", encoding="utf-8")
    assert web_app.artifact_path_for_download(filename) is None
    (tmp_path / "approval_suggestions.xlsx").write_bytes(b"synthetic report")
    assert web_app.artifact_path_for_download("approval_suggestions.xlsx") == tmp_path / "approval_suggestions.xlsx"


@pytest.mark.parametrize("path,worker", [("/api/llm/models", "fetch_provider_models"),
                                       ("/api/review/llm_advice", "generate_review_llm_advice"),
                                       ("/api/update/install", "_install_update")])
def test_blocking_requests_leave_health_responsive(monkeypatch, path, worker):
    import asyncio
    import threading
    import httpx
    import web_app
    from fastapi.responses import JSONResponse

    entered, release = threading.Event(), threading.Event()
    def slow(*args, **kwargs):
        entered.set()
        if not release.wait(timeout=5):
            raise AssertionError("worker was not released while health was checked")
        return JSONResponse({}) if worker == "_install_update" else {"generated": True}
    monkeypatch.setattr(web_app, worker, slow)
    monkeypatch.setattr(web_app.manager, "status", lambda: {"running": False})
    async def check():
        headers = {"Origin": "http://localhost:8000", "X-Reagent-CSRF": web_app.security.csrf_token}
        payload = {"operation_ticket": web_app.security.issue_ticket("update", {})["ticket"]} if worker == "_install_update" else {}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=web_app.app),
                                    base_url="http://localhost:8000", headers=headers) as client:
            task = asyncio.create_task(client.post(path, json=payload))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                assert not task.done()
                response = await asyncio.wait_for(client.get("/api/health"), timeout=2)
                assert response.status_code == 200
                assert not task.done()
            finally:
                release.set()
                response = await task
            assert response.status_code == 200
    asyncio.run(check())


def test_rejects_bad_origin_and_accepts_local_write():
    security = WebSecurity()
    with pytest.raises(HTTPException, match="来源"):
        security.validate_request(request("POST", {
            "host": "localhost:8000", "origin": "http://evil.example", "x-reagent-csrf": security.csrf_token,
        }))
    security.validate_request(request("POST", {
        "host": "localhost:8000", "origin": "http://localhost:8000", "x-reagent-csrf": security.csrf_token,
    }))


def test_operation_ticket_is_single_use_and_payload_bound():
    security = WebSecurity()
    ticket = security.issue_ticket("run", {"action": "suggestions"})["ticket"]
    with pytest.raises(HTTPException, match="参数"):
        security.consume_ticket(ticket, "run", {"action": "erp_smoke"})
    with pytest.raises(HTTPException, match="无效"):
        security.consume_ticket(ticket, "run", {"action": "suggestions"})


def test_run_ticket_treats_missing_unchecked_flags_as_false():
    security = WebSecurity()
    prepared = normalize_run_confirmation_options(
        {
            "action": "suggestions",
            "target_list_numbers": "SJ1",
            "approval_write_mode": "multi_page",
        }
    )
    submitted = normalize_run_confirmation_options(
        {
            "action": "suggestions",
            "target_list_numbers": "SJ1",
            "process_all_todos": "false",
            "approval_write_mode": "multi_page",
            "auto_pass": "false",
        }
    )

    assert prepared == submitted
    ticket = security.issue_ticket("run", prepared)["ticket"]
    security.consume_ticket(ticket, "run", submitted)


def test_run_confirmation_normalization_is_fixed_to_v1():
    assert normalize_run_confirmation_options({"pipeline_version": "v3"})["pipeline_version"] == "v1"


def test_web_middleware_returns_403_for_missing_csrf():
    from web_app import app

    with TestClient(app, base_url="http://localhost:8000") as client:
        response = client.post("/api/stop", headers={"Origin": "http://localhost:8000"})
    assert response.status_code == 403
    assert response.json()["detail"] == "CSRF 令牌无效。"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_health_endpoint_does_not_build_dashboard_runtime():
    from app_info import app_version
    from web_app import ROOT_DIR, app

    with patch("web_app.runtime_config_snapshot", side_effect=AssertionError("heavy status called")):
        with TestClient(app, base_url="http://localhost:8000") as client:
            response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "version": app_version(), "install_root": str(ROOT_DIR.resolve()), "process_id": os.getpid()}


def test_memory_inline_update_accepts_optional_category_without_allowing_other_fields():
    from web_app import app, security

    headers = {"Origin": "http://localhost:8000", "X-Reagent-CSRF": security.csrf_token}
    flags = {"reusable": False, "manual_verified": True, "conflict": False}
    with TestClient(app, base_url="http://localhost:8000") as client, \
            patch("web_app.manager.status", return_value={"running": False}), \
            patch("web_app.update_memory_record", return_value={"updated": True}) as update:
        path = "/api/memory/1/flags"
        assert client.patch(path, json=flags, headers=headers).status_code == 200
        update.assert_called_once_with(1, flags)
        update.reset_mock()
        fields = {**flags, "final_category": "普通类"}
        assert client.patch(path, json=fields, headers=headers).status_code == 200
        update.assert_called_once_with(1, fields)
        update.reset_mock()
        assert client.patch(path, json={**flags, "final_category": ""}, headers=headers).status_code == 422
        assert client.patch(path, json={**flags, "raw_name": "other"}, headers=headers).status_code == 422
        update.assert_not_called()


def test_run_prepare_rejects_explicit_retired_pipeline():
    from web_app import app, security

    with TestClient(app, base_url="http://localhost:8000") as client:
        response = client.post(
            "/api/run/prepare",
            json={"action": "suggestions", "pipeline_version": "v3"},
            headers={
                "Origin": "http://localhost:8000",
                "x-reagent-csrf": security.csrf_token,
            },
        )
    assert response.status_code == 400
    assert "V2/V3 已停用" in response.json()["detail"]


def test_run_endpoint_rejects_explicit_retired_pipeline():
    from web_app import app, security

    with TestClient(app, base_url="http://localhost:8000") as client:
        response = client.post(
            "/api/run",
            data={"action": "suggestions", "pipeline_version": "v2"},
            headers={
                "Origin": "http://localhost:8000",
                "x-reagent-csrf": security.csrf_token,
            },
        )
    assert response.status_code == 400
    assert "V2/V3 已停用" in response.json()["detail"]


def test_settings_endpoint_rejects_retired_pipeline_value():
    from web_app import app, security

    with patch("web_app.manager.status", return_value={"running": False}), TestClient(
        app, base_url="http://localhost:8000"
    ) as client:
        response = client.post(
            "/api/settings",
            data={"approval_pipeline_version": "v3"},
            headers={
                "Origin": "http://localhost:8000",
                "x-reagent-csrf": security.csrf_token,
            },
        )
    assert response.status_code == 400
    assert "V2/V3 已停用" in response.json()["detail"]


@pytest.mark.parametrize("enabled,expected", [("true", "true"), ("", "false")])
def test_settings_endpoint_forwards_identity_enrichment_fields(enabled, expected):
    from web_app import app, security

    data = {
        "identity_enrichment_model": "test-model",
        "identity_enrichment_timeout_seconds": "12",
        "identity_enrichment_max_calls_per_batch": "7",
        "identity_enrichment_max_calls_per_day": "42",
    }
    if enabled:
        data["identity_enrichment_enabled"] = enabled
    with patch("web_app.manager.status", return_value={"running": False}), \
         patch("web_app.save_runtime_config", return_value={}) as save, \
         patch("web_app.scheduler.reload"), patch("web_app.scheduler.status", return_value={}), \
         patch("web_app.dingtalk_stream_bot.reload"), patch("web_app.dingtalk_stream_bot.status", return_value={}), \
         TestClient(app, base_url="http://localhost:8000") as client:
        response = client.post("/api/settings", data=data, headers={
            "Origin": "http://localhost:8000", "x-reagent-csrf": security.csrf_token,
        })
    assert response.status_code == 200
    forwarded = save.call_args.args[0]
    assert forwarded["identity_enrichment_enabled"] == expected
    for key, value in data.items():
        assert forwarded[key] == value


def test_retired_pipeline_diagnostic_routes_are_removed():
    from web_app import app

    with TestClient(app, base_url="http://localhost:8000") as client:
        assert client.get("/api/v3/invalid_results").status_code == 404
        assert client.get("/api/enrichment_shadow").status_code == 404


def test_ui_exposes_only_v1_and_keeps_identity_enrichment_settings():
    from web_app import app

    with TestClient(app, base_url="http://localhost:8000") as client:
        run_page = client.get("/run")
        settings_page = client.get("/settings")
        logs_page = client.get("/logs")
    assert run_page.status_code == settings_page.status_code == logs_page.status_code == 200
    assert "name=\"pipeline_version\"" not in run_page.text
    assert "V2 物化信息链路" not in settings_page.text
    assert "V3 百炼" not in settings_page.text
    assert "name=\"identity_enrichment_api_key\"" in settings_page.text
    assert "V3 无效结果" not in logs_page.text
