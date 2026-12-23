from copy import deepcopy
from pathlib import Path
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from web_maintenance import operational_controls, operational_snapshot, quick_storage_benchmark, MIB


def test_idle_cleanup_policy_and_legacy_forms():
    legacy = {"maintenance_config_present": "true", "audit_log_max_mib": "10"}
    assert operational_controls(legacy)["maintenance"] == {"audit_log_max_bytes": 10 * MIB}
    form = dict(legacy, auto_cleanup="false", snapshot_days="31", log_days="92")
    policy = operational_controls(form)["maintenance"]
    assert policy == dict(auto_cleanup=False, snapshot_days=31, log_days=92, audit_log_max_bytes=10 * MIB)
    assert not operational_snapshot({"maintenance": policy})["auto_cleanup"]
    for bad in ("0", "-1", "1.5", "3651"):
        with pytest.raises(ValueError):
            operational_controls(dict(form, log_days=bad))


def test_storage_cleanup_guard(monkeypatch, tmp_path):
    import web_app
    manager = Mock(_lock=threading.RLock(), running=True, _shutting_down=False)
    manager._unsettled_workbuddy_startup.return_value = False
    monkeypatch.setattr(web_app, "manager", manager)
    monkeypatch.setattr(web_app, "ROOT_DIR", tmp_path)
    monkeypatch.setattr(web_app, "load_settings", lambda: {"maintenance": {"snapshot_days": 35}})
    cleanup = Mock(return_value={"count": 0})
    monkeypatch.setattr(web_app, "cleanup_closed_files", cleanup)
    assert web_app._idle_cleanup() is None
    manager.running = False
    with web_app.maintenance_benchmark_lock:
        assert web_app._idle_cleanup() is None
    cleanup.assert_not_called()
    assert web_app._idle_cleanup() == {"count": 0}
    cleanup.assert_called_once_with(tmp_path, snapshot_days=35, log_days=90, preview=False)


def test_snapshot_respects_existing_policy_and_environment():
    settings = {"approval": {"enable_llm_manual_review_advice": True, "llm_manual_review_advice_mode": "on_demand",
                             "adopt_llm_second_opinion_when_rule_unresolved": True},
                "maintenance": {"audit_log_max_bytes": 0}}
    assert operational_snapshot(settings, {}) == {
        "web_maintenance_controls_available": True,
        "auto_cleanup": True, "snapshot_days": 30, "log_days": 90,
        "enable_llm_manual_review_advice": True, "llm_manual_review_advice_mode": "on_demand",
        "adopt_llm_second_opinion_when_rule_unresolved": True, "audit_log_max_mib": 0,
    }
    assert not operational_snapshot(settings, {"ADOPT_LLM_SECOND_OPINION_WHEN_RULE_UNRESOLVED": "false"})["adopt_llm_second_opinion_when_rule_unresolved"]


@pytest.mark.parametrize("value", ["-1", "1025", "NaN", "Infinity", "abc", ""])
def test_invalid_archive_limit_is_rejected(value):
    with pytest.raises(ValueError, match="归档"):
        operational_controls({"maintenance_config_present": "true", "audit_log_max_mib": value})


def test_old_forms_do_not_change_new_controls():
    assert operational_controls({}) == {"approval": {}, "maintenance": {}, "env": {}}


def test_new_settings_survive_configuration_transfer(tmp_path):
    from config_transfer import export_profile, merge_profile, ConfigTransferError
    env = tmp_path / ".env"
    env.write_text("ENABLE_LLM_MANUAL_REVIEW_ADVICE=true\nADOPT_LLM_SECOND_OPINION_WHEN_RULE_UNRESOLVED=false\n")
    settings = {"approval": {"enable_llm_manual_review_advice": True, "llm_manual_review_advice_mode": "batch",
                             "adopt_llm_second_opinion_when_rule_unresolved": False},
                "maintenance": {"audit_log_max_bytes": 16*MIB}}
    profile = export_profile(settings, env, environment={})
    restored, updates, changes = merge_profile(profile, {}, tmp_path / "missing.env")
    assert restored["approval"] == settings["approval"]
    assert restored["maintenance"] == settings["maintenance"]
    assert updates["ADOPT_LLM_SECOND_OPINION_WHEN_RULE_UNRESOLVED"] == "false"
    assert any(c["field"] == "approval.adopt_llm_second_opinion_when_rule_unresolved" and c["safety"] for c in changes)
    with pytest.raises(ConfigTransferError):
        merge_profile({"settings": {"maintenance.audit_log_max_bytes": 1024**3+1}, "env": {}}, {}, env)


@pytest.fixture
def isolated_save(monkeypatch):
    import web_runner
    settings = {"approval": {"enable_llm_manual_review_advice": True, "llm_manual_review_advice_mode": "on_demand",
                             "adopt_llm_second_opinion_when_rule_unresolved": True},
                "maintenance": {"audit_log_max_bytes": 10*MIB, "retained_custom_setting": 42}}
    write_env, save_settings = Mock(), Mock()
    monkeypatch.setattr(web_runner, "load_settings", lambda: deepcopy(settings))
    monkeypatch.setattr(web_runner, "update_env_file", write_env)
    monkeypatch.setattr(web_runner, "save_settings", save_settings)
    monkeypatch.setattr(web_runner, "runtime_config_snapshot", lambda: {})
    return web_runner, settings, write_env, save_settings


def test_controls_save_both_config_and_effective_environment(isolated_save):
    runner, _, write_env, save = isolated_save
    runner._save_runtime_config({"advice_policy_present": "true", "llm_manual_review_advice_mode": "batch",
                                "enable_llm_manual_review_advice": "true", "maintenance_config_present": "true",
                                "audit_log_max_mib": "12.5"})
    actual = save.call_args.args[0]
    assert actual["approval"]["llm_manual_review_advice_mode"] == "batch"
    assert actual["approval"]["enable_llm_manual_review_advice"] is True
    assert actual["approval"]["adopt_llm_second_opinion_when_rule_unresolved"] is False
    assert actual["maintenance"] == {"audit_log_max_bytes": int(12.5*MIB), "retained_custom_setting": 42}
    assert write_env.call_args.args[1]["ADOPT_LLM_SECOND_OPINION_WHEN_RULE_UNRESOLVED"] == "false"


def test_old_save_preserves_new_fields(isolated_save):
    runner, original, write_env, save = isolated_save
    runner._save_runtime_config({})
    actual = save.call_args.args[0]
    for key, value in original["approval"].items():
        assert actual["approval"][key] == value
    assert actual["maintenance"] == original["maintenance"]
    assert "ENABLE_LLM_MANUAL_REVIEW_ADVICE" not in write_env.call_args.args[1]


def test_invalid_control_has_no_partial_writes(isolated_save):
    runner, _, env, save = isolated_save
    with pytest.raises(ValueError):
        runner._save_runtime_config({"advice_policy_present": "true", "llm_manual_review_advice_mode": "invalid"})
    env.assert_not_called()
    save.assert_not_called()


def test_real_quick_benchmark_is_bounded_and_quiet(capsys):
    result = quick_storage_benchmark()
    assert result["sample_rows"] == 20 and result["erp_calls"] == 0
    assert result["memory"]["matched_rows"] == result["memory"]["connections"] == 20
    assert result["queue"]["rows"] == 20 and result["queue"]["excel_writes"] == 1
    assert capsys.readouterr().out == ""


def test_preview_api_is_read_only_and_bounds_output(local_web_client, monkeypatch):
    import web_app
    report = {"candidates": [{"path": f"data/logs/{i}.png", "bytes": 1, "age_days": 100} for i in range(60)],
              "candidate_bytes": 60, "protected": [1, 2], "excluded_directories": ["data/logs/runs"]}
    preview = Mock(return_value=report)
    monkeypatch.setattr(web_app, "retention_preview", preview)
    response = local_web_client.get("/api/maintenance/retention?keep_days=120&keep_backups=5")
    assert response.status_code == 200
    data = response.json()
    assert data["candidate_count"] == 60 and len(data["candidates"]) == 50
    assert data["protected_count"] == 2 and data["mode"] == "preview_only"
    assert preview.call_args.kwargs == {"keep_days": 120, "keep_backups": 5}
    assert local_web_client.get("/api/maintenance/retention?keep_days=0").status_code == 422


@pytest.mark.parametrize("running,closing", [(True, False), (False, True)])
def test_benchmark_refuses_busy_service(local_web_client, monkeypatch, running, closing):
    import web_app
    monkeypatch.setattr(web_app.manager, "running", running)
    monkeypatch.setattr(web_app.manager, "_shutting_down", closing)
    worker = Mock()
    monkeypatch.setattr(web_app, "quick_storage_benchmark", worker)
    assert local_web_client.post("/api/maintenance/benchmark").status_code == 409
    worker.assert_not_called()


def test_benchmark_is_mutually_exclusive_and_keeps_health_available(local_web_client, monkeypatch):
    import web_app
    monkeypatch.setattr(web_app.manager, "running", False)
    monkeypatch.setattr(web_app.manager, "_shutting_down", False)
    entered, release = threading.Event(), threading.Event()
    def worker():
        entered.set()
        assert release.wait(5)
        return {"sample_rows": 20}
    monkeypatch.setattr(web_app, "quick_storage_benchmark", worker)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(local_web_client.post, "/api/maintenance/benchmark")
        try:
            assert entered.wait(3)
            assert local_web_client.post("/api/maintenance/benchmark").status_code == 409
            assert not web_app.manager._lock.acquire(blocking=False)
            assert local_web_client.get("/api/health").status_code == 200
        finally:
            release.set()
        assert future.result().status_code == 200


def test_maintenance_writes_require_csrf():
    from fastapi.testclient import TestClient
    import web_app
    with TestClient(web_app.app, base_url="http://localhost:8000") as client:
        assert client.post("/api/maintenance/benchmark", headers={"Origin": "http://localhost:8000"}).status_code == 403


def test_settings_route_validates_and_forwards_controls(local_web_client, monkeypatch):
    import web_app
    save = Mock(return_value={})
    monkeypatch.setattr(web_app, "save_runtime_config", save)
    monkeypatch.setattr(web_app.manager, "status", lambda **_: {"running": False})
    monkeypatch.setattr(web_app.scheduler, "reload", lambda: None)
    monkeypatch.setattr(web_app.dingtalk_stream_bot, "reload", lambda: None)
    data = {"advice_policy_present": "true", "llm_manual_review_advice_mode": "on_demand",
            "adopt_llm_second_opinion_when_rule_unresolved": "true", "maintenance_config_present": "true", "audit_log_max_mib": "0"}
    assert local_web_client.post("/api/settings", data=data).status_code == 200
    assert all(save.call_args.args[0][key] == value for key, value in data.items())
    assert local_web_client.post("/api/settings", data={**data, "audit_log_max_mib": "NaN"}).status_code == 422
    assert save.call_count == 1
