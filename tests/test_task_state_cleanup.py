import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from task_control import TaskControl
from task_state_cleanup import clearance_revision, clear_task_state
from workbuddy_bridge import WorkBuddyBridge


@pytest.fixture
def task(tmp_path, monkeypatch):
    import task_state_cleanup
    monkeypatch.setattr(task_state_cleanup, "worker_may_be_alive", lambda pid: pid is not None and pid != 123)
    control = TaskControl(tmp_path)
    task_id = "a" * 32
    control.register(task_id, "workbuddy_loop", {}, {"source": "web"}, {})
    control.checkpoint(task_id, "WorkBuddy 无头 CLI 等待结果")
    control.record_details(task_id, batch_id="20261211_091755_1234abcd", worker_pid=123, saved=50)
    control.finish(task_id, "failed")
    path = tmp_path / "data/workbuddy/20261211_091755_1234abcd"
    path.mkdir(parents=True)
    (path / "state.json").write_text(json.dumps({
        "batch_id": "20261211_091755_1234abcd", "status": "completed", "headless_pid": 0,
        "items": [{"status": "saved", "erp_category": "普通类"}],
    }), encoding="utf-8")
    (path / "result.xlsx").write_bytes(b"original evidence")
    return tmp_path, control, task_id, path


def test_closure_preserves_results_and_keeps_auditable_state(task):
    root, control, task_id, path = task
    before = {p.name: p.read_bytes() for p in path.iterdir()}
    old = control.get(task_id)
    result = clear_task_state(root, {}, task_id, clearance_revision(old), {"source": "web"})
    assert result["cleared"]
    now = control.get(task_id)
    assert now["state"] == "closed"
    assert now["details"]["saved"] == 50
    assert now["details"]["state_clearance"]["previous_state"] == "failed"
    assert now["details"]["state_clearance"]["actor"] == {"source": "web"}
    assert {p.name: p.read_bytes() for p in path.iterdir()} == before
    assert control.stopped() == []
    assert not control.has_unresolved_workbuddy(lambda task: True)
    assert not TaskControl.can_resume(now["action"], now["state"], now["details"])


@pytest.mark.parametrize("changes", [{"worker_pid": 456}, {"worker_launching": True}])
def test_live_or_uncertain_worker_blocks_clear(task, changes):
    root, control, task_id, _ = task
    control.record_details(task_id, **changes)
    old = control.get(task_id)
    with pytest.raises(ValueError, match="进程"):
        clear_task_state(root, {}, task_id, clearance_revision(old), {"source": "web"})
    assert control.get(task_id)["state"] == "failed"


def test_live_cli_blocks_clear_even_when_worker_ended(task):
    root, control, task_id, path = task
    p = path / "state.json"
    batch = json.loads(p.read_text())
    batch["headless_pid"] = 456
    p.write_text(json.dumps(batch))
    with pytest.raises(ValueError, match="CLI"):
        clear_task_state(root, {}, task_id, clearance_revision(control.get(task_id)), {"source": "web"})


def test_revision_change_or_other_running_task_blocks_clear(task):
    root, control, task_id, _ = task
    revision = clearance_revision(control.get(task_id))
    control.record_details(task_id, saved=51)
    with pytest.raises(ValueError, match="变化"):
        clear_task_state(root, {}, task_id, revision, {"source": "web"})
    control.register("b" * 32, "suggestions", {}, {}, {})
    with pytest.raises(ValueError, match="运行中"):
        clear_task_state(root, {}, task_id, clearance_revision(control.get(task_id)), {"source": "web"})
    assert control.get(task_id)["state"] == "failed"


def test_unfinished_batch_remains_blocked_without_modifying_batch(task):
    root, control, task_id, path = task
    p = path / "state.json"
    state = json.loads(p.read_text())
    state["status"] = "waiting_result"
    state["items"][0]["input"] = {"试剂清单号": "DEMO001"}
    p.write_text(json.dumps(state))
    clear_task_state(root, {}, task_id, clearance_revision(control.get(task_id)), {"source": "web"})
    bridge = WorkBuddyBridge(root, {})
    with pytest.raises(RuntimeError, match="禁止自动"):
        bridge.require_no_operator_hold(state)
    with pytest.raises(RuntimeError, match="不会自动"):
        bridge.prepare([], scope={"DEMO001"})


def test_clear_only_closes_resuming_ancestors_of_same_batch(task):
    root, control, task_id, _ = task
    parent, unrelated = "b" * 32, "c" * 32
    for key, batch in ((parent, "20261211_091755_1234abcd"), (unrelated, "another_batch")):
        control.register(key, "workbuddy_loop", {}, {}, {})
        control.record_details(key, batch_id=batch)
        control.finish(key, "resuming")
    control.record_details(task_id, resume_ancestors=[parent, unrelated])
    result = clear_task_state(root, {}, task_id, clearance_revision(control.get(task_id)), {"source": "web"})
    assert result["closed_task_ids"] == [task_id, parent]
    assert control.get(parent)["state"] == "closed"
    assert control.get(unrelated)["state"] == "resuming"


@pytest.fixture
def api(task, monkeypatch):
    import web_app
    root, control, task_id, path = task
    monkeypatch.setattr(web_app, "ROOT_DIR", root)
    monkeypatch.setattr(web_app, "load_settings", lambda: {})
    monkeypatch.setattr(web_app.manager, "status", lambda **kw: {"running": False})
    monkeypatch.setattr(web_app.manager, "_unsettled_workbuddy_startup", lambda: False)
    client = TestClient(web_app.app, base_url="http://localhost:8000")
    headers = {"Origin": "http://localhost:8000", "x-reagent-csrf": web_app.security.csrf_token}
    return client, headers, control, task_id, web_app


def test_api_confirmation_csrf_ticket_and_state_clear(api):
    client, headers, control, task_id, _ = api
    payload = {"task_id": task_id, "verified": True}
    assert client.post("/api/tasks/clear/prepare", json=payload).status_code == 403
    assert client.post("/api/tasks/clear/prepare", headers=headers, json={"task_id": task_id}).status_code == 400
    prepared = client.post("/api/tasks/clear/prepare", headers=headers, json=payload)
    assert prepared.status_code == 200, prepared.text
    payload.update({k: prepared.json()[k] for k in ("ticket", "revision")})
    assert client.post("/api/tasks/clear", headers=headers, json=payload).json()["cleared"]
    assert client.post("/api/tasks/clear", headers=headers, json=payload).status_code == 403
    assert control.get(task_id)["state"] == "closed"


def test_api_rechecks_running_and_revision_before_mutation(api, monkeypatch):
    client, headers, control, task_id, app = api
    payload = {"task_id": task_id, "verified": True}
    prepared = client.post("/api/tasks/clear/prepare", headers=headers, json=payload).json()
    payload.update({k: prepared[k] for k in ("ticket", "revision")})
    monkeypatch.setattr(app.manager, "status", lambda **kw: {"running": True})
    assert client.post("/api/tasks/clear", headers=headers, json=payload).status_code == 409
    assert control.get(task_id)["state"] == "failed"
    monkeypatch.setattr(app.manager, "status", lambda **kw: {"running": False})
    prepared = client.post("/api/tasks/clear/prepare", headers=headers, json={"task_id": task_id, "verified": True}).json()
    payload.update({k: prepared[k] for k in ("ticket", "revision")})
    control.record_details(task_id, saved=52)
    assert client.post("/api/tasks/clear", headers=headers, json=payload).status_code == 409
    assert control.get(task_id)["state"] == "failed"


def test_api_ticket_cannot_clear_a_different_task(api):
    client, headers, control, task_id, _ = api
    payload = {"task_id": task_id, "verified": True}
    prepared = client.post("/api/tasks/clear/prepare", headers=headers, json=payload).json()
    payload.update({k: prepared[k] for k in ("ticket", "revision")})
    payload["task_id"] = "b" * 32
    assert client.post("/api/tasks/clear", headers=headers, json=payload).status_code == 403
    assert control.get(task_id)["state"] == "failed"
