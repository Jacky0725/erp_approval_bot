from __future__ import annotations

import json
import re
import shutil
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from rule_engine import RuleEngine
from workbuddy_bridge import WorkBuddyBridge
from workbuddy_dispatcher import BatchDispatcher
from workbuddy_headless import WorkBuddyHeadless, HeadlessError, parse_cli_output
from workbuddy_session import RuleSession
from test_workbuddy_headless import _make_fake_cli_env

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def engine():
    return RuleEngine.from_structured_excel(ROOT / "config/rules_structured.xlsx")


@pytest.mark.parametrize("name", ["未知氨基酸", "未知浓度氨基酸", "氨基酸（品种未知）", "氨基酸(浓度未知)",
                                  "未知纯度氨基酸", "氨基酸规格未知", "浓度未知氨基酸溶液"])
def test_known_family(engine, name):
    from workbuddy_name_policy import name_rule_decision
    from reagent_name_rules import unknown_reagent_name_reason
    assert not unknown_reagent_name_reason(name)
    result = name_rule_decision(engine, {"试剂名称": name})
    assert result["final_category"] == "普通类"
    assert "BUS-NOR-AMINO-ACID-001" in result["name_rule_ids"]


@pytest.mark.parametrize("name", ["未知培养基", "未知琼脂", "未知抗体", "未知浓度缓冲液", "未知聚合物"])
def test_exact_family_only(engine, name):
    from workbuddy_name_policy import name_rule_decision
    assert name_rule_decision(engine, {"试剂名称": name})["final_category"] == "普通类"
    assert not name_rule_decision(engine, {"试剂名称": name, "desc": "另含未知成分"})
    assert not name_rule_decision(engine, {"试剂名称": name}, "H330")


def test_boundaries(engine):
    from reagent_name_rules import business_normal_name_reason
    for name in ("未知氨基酸衍生物", "未知成分混合液", "未知样品（疑似氨基酸）"):
        assert engine.classify({"reagent_name": name})["final_category"] == "未知类"
    for name in ("caustic potash", "organic pigment"):
        assert not business_normal_name_reason(name)
        assert not engine._is_low_priority_business_normal_name({"reagent_name": name})
    assert business_normal_name_reason("ICP 标准溶液")
    assert engine.classify({"reagent_name": "氨基苯甲酸"})["final_category"] == "特殊酸"
    assert engine.classify({"reagent_name": "caustic potash"})["final_category"] == "常规碱"
    assert engine.classify({"reagent_name": "dimethyl ketone", "cas": "64-17-5"})["need_manual_review"]
    for name, alias in engine.aliases.items():
        info = {"cas": alias["cas"], "ordinary_evidence_complete": False}
        left = engine.classify({**info, "reagent_name": name})
        right = engine.classify({**info, "reagent_name": alias["standard_name"]})
        assert left["final_category"] == right["final_category"], name


def setup_bridge(root):
    (root / "config").mkdir()
    for name in ["rules_structured.xlsx", "reagent_name_catalog.yaml"]:
        shutil.copy2(ROOT / "config" / name, root / "config")
    cfg = _make_fake_cli_env(root)
    cfg.update(dispatch_mode="headless", write_enabled=True, batch_size=2, compact_rules=True,
               rule_first={"enabled": True})
    cfg["headless"].update(require_query_verification=False, model_solution_judgment=True, max_workers=2)
    bridge = WorkBuddyBridge(root, {"workbuddy": cfg})
    bridge.publish_compact_rules()
    return bridge


def record(i, name):
    return {"试剂清单号": "SJ001", "_erp_record_id": str(i), "序号": str(i),
            "试剂名称": name, "物化特性": "", "_erp_parent_state": "wait"}


def test_parallel_loop(tmp_path, monkeypatch):
    import approval_flow
    import workbuddy_reconciliation
    from browser_bot import BrowserBot
    bridge = setup_bridge(tmp_path)
    bot = BrowserBot(settings=bridge.settings, root_dir=tmp_path)
    bot.target_list_numbers = ["SJ001"]
    bot.dry_run_enabled = lambda: False
    bot.approval_write_mode = lambda: "multi_page"
    bot.erp_write_backend = lambda: "api_write_with_web_verify"
    bot.run_after_login_capture = lambda _png, _html, callback: callback(object())
    rows = [record(i, f"样品{i}") for i in range(6)]
    owner = threading.get_ident()
    sent, written = [], []
    release = threading.Event()
    barrier = threading.Barrier(2, timeout=15)
    monkeypatch.setattr(approval_flow, "ErpApiClient", lambda *_: SimpleNamespace(write_enabled=lambda: True))
    monkeypatch.setattr(workbuddy_reconciliation, "reconcile", lambda *_: None)
    discovery = []
    def read_rows(*args, **kwargs):
        discovery.append(len(written))
        return rows
    monkeypatch.setattr(WorkBuddyBridge, "matched_records", read_rows)
    monkeypatch.setattr(WorkBuddyBridge, "check_before_dispatch", lambda *a, **kw: [])
    monkeypatch.setattr(WorkBuddyBridge, "reconcile_unsent_batch", lambda *a, **kw: False)

    def execute(self, bridge, state, **opts):
        assert threading.get_ident() != owner
        first = state["items"][0]["input"]["_erp_record_id"]
        sent.append(first)
        if first in ("0", "2"):
            barrier.wait()
        if first == "0":
            assert release.wait(20)
        if first == "4":
            release.set()
        return {}

    def process(self, state, *a, **opts):
        assert threading.get_ident() == owner
        for item in state["items"]:
            i = int(item["input"]["_erp_record_id"])
            written.append(i)
            rows[i]["物化特性"] = "普通类"
            item["status"] = "saved"
        state["status"] = "completed"
        self.save(state)

    monkeypatch.setattr(WorkBuddyHeadless, "execute_batch", execute)
    monkeypatch.setattr(WorkBuddyBridge, "process", process)
    bot.run_workbuddy_loop()
    assert sorted(sent) == ["0", "2", "4"]
    assert discovery.count(0) == 1
    assert written[:2] == [2, 3]
    assert sorted(written) == list(range(6))


@pytest.mark.parametrize("mode", ["fork", "inline"])
def test_rule_prefix_isolation(tmp_path, mode, monkeypatch):
    bridge = setup_bridge(tmp_path)
    bridge.config["headless"]["rules_mode"] = mode
    runner = WorkBuddyHeadless(bridge.config)
    calls = []
    proof = ""
    def run(cmd, *, stdin_text, **kw):
        nonlocal proof
        calls.append(cmd)
        if "--session-id" in cmd or mode == "inline":
            assert "LEGACY-SAC-0059" not in stdin_text
            assert "BUS-AQUEOUS-PURE-001" in stdin_text
            proof = "".join(re.findall(r"[首尾]标记 ([a-f0-9]{12})", stdin_text))
            assert len(proof) == 24
        if "--session-id" in cmd:
            assert "样品" + "测试" not in stdin_text and "--add-dir" not in cmd
            return json.dumps({"session_id": cmd[cmd.index("--session-id")+1], "result": "READY"}), "", 0
        assert "--no-session-persistence" in cmd
        if mode == "fork":
            assert "--fork-session" in cmd and "--resume" in cmd and proof[:12] not in stdin_text
        return json.dumps({"type":"result","structured_output":{"batch_id":state["batch_id"],
            "rules_proof":proof,"judgments":[{"记录ID":"R01","物化特性类别":"未知类",
            "判断依据":"身份核验：" + json.dumps(dict(status="input_only", searched=False,
            source_url="", reason="原始名称未知"),ensure_ascii=False)}]}}), "", 0
    monkeypatch.setattr(runner, "_run_process", run)
    try:
        for i in range(2):
            state = bridge.prepare([record(i, f"未知样品测试{i}")], compact=True)
            result = runner.execute_batch(bridge, state)
            assert result["rules_mode"] == mode
            assert (bridge.batch_path(state) / "result.xlsx").is_file()
            state["status"] = "completed"
            bridge.save(state)
        assert len(calls) == (3 if mode == "fork" else 2)
    finally:
        runner.rule_session.close()


def test_bad_proof():
    with pytest.raises(HeadlessError, match="首尾标记"):
        parse_cli_output(json.dumps({"structured_output":{"batch_id":"b","rules_proof":"wrong"}}),
                         expected_batch_id="b", expected_record_ids={"R01"}, rules_proof="expected")


def test_family_replay_without_model_or_cas(tmp_path, monkeypatch):
    bridge = setup_bridge(tmp_path)
    bridge.config["headless"]["reuse_verified_local"] = True
    runner = WorkBuddyHeadless(bridge.config)
    monkeypatch.setattr(runner, "_run_process", lambda *a, **k: pytest.fail("unexpected CLI"))
    state = bridge.prepare([record(1, "未知氨基酸"), record(2, "未知浓度氨基酸")], compact=True)
    assert runner.execute_batch(bridge, state)["model_rows"] == 0
    bridge.load_results(state)
    for item in state["items"]:
        assert item["result"]["物化特性类别"] == "普通类"
        assert "BUS-NOR-AMINO-ACID-001" in item["result"]["判断依据"]
        assert not item["input"]["CAS号"]


def test_local_replay(tmp_path, monkeypatch):
    bridge = setup_bridge(tmp_path)
    bridge.config["headless"]["reuse_verified_local"] = True
    runner = WorkBuddyHeadless(bridge.config)
    monkeypatch.setattr(runner, "_run_process", lambda *a, **k: pytest.fail("unexpected CLI"))
    state = bridge.prepare([record(1,"10%TMAH水溶液"), record(2,"20%TMAH水溶液")],compact=True)
    assert runner.execute_batch(bridge, state)["model_rows"] == 0
    bridge.load_results(state)
    for item, strength in zip(state["items"], ["10%", "20%"]):
        assert item["result"]["物化特性类别"] == "高毒类"
        assert strength in item["result"]["判断依据"]


def test_only_verified_frozen_evidence_can_be_reused(tmp_path, monkeypatch):
    from test_workbuddy_decision import NAME, model_row, trace
    from workbuddy_decision import classify, engine_for, verified_memory_row
    from workbuddy_evidence import record_unverified_judgments
    from reagent_memory import ReagentMemory

    bridge = setup_bridge(tmp_path)
    old = bridge.prepare([record(1, NAME)], compact=True)
    engine = engine_for(bridge, old)
    item = old["items"][0]
    row = model_row(old, verified_name=NAME, verified_cas="1750-12-5")
    result, audit = classify(engine, item, row, trace(), bridge.settings)
    assert audit["source_binding"] == "actual_source_receipt"
    record_unverified_judgments(bridge, old, [row], trace())
    item.update(status="saved", result=result)
    old["status"] = "completed"
    bridge.save(old)
    memory = ReagentMemory.from_settings(bridge.settings, tmp_path)
    memory.record_workbuddy_result(old["batch_id"], item["key"], item["input"], result, synced=True)
    source = memory.verified_batch_sources([NAME])[NAME]
    state = bridge.prepare([{**record(2, NAME), "试剂清单号": "SJ002"}], compact=True)
    new = state["items"][0]
    assert verified_memory_row(bridge, state, engine, new, source, {})
    changed = {**new, "input": {**new["input"], "desc": "另含其他组分"}}
    assert not verified_memory_row(bridge, state, engine, changed, source, {})
    runner = WorkBuddyHeadless(bridge.config)
    runner.config["reuse_verified_local"] = True
    monkeypatch.setattr(runner, "_run_process", lambda *a, **k: pytest.fail("unexpected CLI"))
    assert runner.execute_batch(bridge, state)["model_rows"] == 0
    assert new["replayed_evidence_batch"] == old["batch_id"]
    bridge.load_results(state)
    assert new["result"]["物化特性类别"] == result["物化特性类别"]


def test_seed_falls_back_before_business_submission(tmp_path):
    bridge = setup_bridge(tmp_path)
    state = bridge.prepare([record(1, "样品")], compact=True)
    sessions = RuleSession()
    calls = []
    def reject(command, **kwargs):
        calls.append(command)
        assert "SJ001" not in kwargs["stdin_text"]
        return "", "unsupported session flag", 1
    try:
        for _ in range(2):
            assert not sessions.prepare("fork", state, bridge.batch_path(state), ["node", "cli"], reject, 30, {})
        assert len(calls) == 1
    finally:
        sessions.close()


@pytest.mark.parametrize("detail, expected", [("401 Unauthorized", "auth_failed"), ("429 rate limit", "rate_limited")])
def test_session_global_errors_block_waiters(tmp_path, detail, expected):
    bridge = setup_bridge(tmp_path)
    state = bridge.prepare([record(1, "样品")], compact=True)
    sessions = RuleSession()
    calls = []
    def reject(*args, **kw):
        calls.append(1)
        return "", detail, 1
    try:
        for _ in range(2):
            with pytest.raises(HeadlessError) as problem:
                sessions.prepare("fork", state, bridge.batch_path(state), ["node", "cli"], reject, 30, {})
            assert problem.value.code == expected
        assert calls == [1]
    finally:
        sessions.close()


def test_dispatcher_failure_cancels_inflight_and_prevents_duplicate():
    from task_control import SafeStop
    started = threading.Event()
    drained = threading.Event()
    def work(state):
        started.set()
        assert dispatcher.cancel.wait(3)
        drained.set()
    with pytest.raises(SafeStop):
        with BatchDispatcher(2) as dispatcher:
            state = {"batch_id":"first", "items":[{"input":record(1,"样品")}]}
            dispatcher.submit(state, work)
            assert started.wait(3)
            with pytest.raises(RuntimeError, match="相同试剂"):
                dispatcher.submit({**state, "batch_id":"other"}, work)
            raise SafeStop("stop")
    assert drained.is_set()


def test_settings_validation(monkeypatch):
    from web_runner import _update_workbuddy_headless_settings
    settings = {"workbuddy": {}}
    form = dict(workbuddy_dispatch_mode="desktop", workbuddy_max_workers="3", workbuddy_rules_mode="fork")
    _update_workbuddy_headless_settings(settings, form)
    assert settings["workbuddy"]["headless"]["max_workers"] == 3
    assert settings["workbuddy"]["headless"]["rules_mode"] == "fork"
    for override in (dict(workbuddy_max_workers="4"), dict(workbuddy_rules_mode="continue")):
        with pytest.raises(ValueError):
            _update_workbuddy_headless_settings(settings, {**form, **override})
