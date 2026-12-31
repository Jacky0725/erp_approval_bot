"""Unit tests for the read-only headless CodeBuddy CLI adapter."""
from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import openpyxl
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from task_control import SafeStop
from workbuddy_bridge import WorkBuddyBridge
import workbuddy_headless as wh


def _make_fake_cli_env(tmp_path: Path) -> dict[str, Any]:
    node = tmp_path / "node.exe"
    node.write_bytes(b"fake-node")
    cli = tmp_path / "codebuddy"
    cli.write_text("// fake cli", encoding="utf-8")
    creds = tmp_path / ".codebuddy"
    creds.mkdir(exist_ok=True)
    return {
        "headless": {
            "enabled": True,
            "node_executable": str(node),
            "cli_script": str(cli),
            "credentials_dir": str(creds),
            "timeout_seconds": 30,
        }
    }


def _make_minimal_rules_workbook(path: Path) -> None:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "rules"
    ws.append(["rule_id", "category", "condition"])
    ws.append(["R1", "易燃液体", "flash_point < 60"])
    wb.save(path)


def _prepare_isolated_batch(tmp_path: Path) -> tuple[WorkBuddyBridge, dict[str, Any]]:
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    _make_minimal_rules_workbook(tmp_path / "config" / "rules_structured.xlsx")
    settings = {
        "paths": {"structured_rules_excel": "config/rules_structured.xlsx"},
        "workbuddy": {
            "batch_size": 2,
            "batch_dir": "data/workbuddy",
            "compact_rules": True,
            "fixed_result_writer": True,
            **_make_fake_cli_env(tmp_path),
        },
    }
    bridge = WorkBuddyBridge(tmp_path, settings)
    bridge.publish_compact_rules()
    records = [
        {"清单号": "SJTEST01", "序号": "1", "_erp_record_id": "rec-1", "试剂名称": "示例试剂A", "CAS号": "64-17-5", "规格单位": "500ml", "试剂数量": "1"},
        {"清单号": "SJTEST01", "序号": "2", "_erp_record_id": "rec-2", "试剂名称": "示例试剂B", "CAS号": "7647-14-5", "规格单位": "500g", "试剂数量": "1"},
    ]
    state = bridge.prepare(records, compact=True)
    assert state is not None
    return bridge, state


def test_scoped_loop_isolates_bad_batch_and_processes_later_unclassified_ids(tmp_path, monkeypatch):
    import approval_flow
    import workbuddy_reconciliation
    from browser_bot import BrowserBot
    from types import SimpleNamespace

    bridge, first = _prepare_isolated_batch(tmp_path)
    settings = bridge.settings
    settings["workbuddy"].update(dispatch_mode="headless", write_enabled=True)
    bot = BrowserBot(settings=settings, root_dir=tmp_path)
    bot.target_list_numbers = ["SJTEST01"]
    bot.dry_run_enabled = lambda: False
    bot.approval_write_mode = lambda: "multi_page"
    bot.erp_write_backend = lambda: "api_write_with_web_verify"
    bot.run_after_login_capture = lambda _png, _html, callback: callback(object())
    rows = [{**item["input"], "物化特性": "", "_erp_parent_state": "wait"} for item in first["items"]]
    rows.extend({**rows[0], "_erp_record_id": f"rec-{i}", "序号": str(i), "物化特性": category}
                for i, category in ((3, ""), (4, "普通类"), (5, "")))
    client = SimpleNamespace(write_enabled=lambda: True, fetch_reagent_detail=lambda _: rows)
    monkeypatch.setattr(approval_flow, "ErpApiClient", lambda *_: client)
    monkeypatch.setattr(workbuddy_reconciliation, "reconcile", lambda *_: None)
    monkeypatch.setattr(WorkBuddyBridge, "check_before_dispatch", lambda *_, **__: [])
    monkeypatch.setattr(WorkBuddyBridge, "require_safe_continuation", lambda *_: None)
    monkeypatch.setenv("WORKBUDDY_TARGET_ERP_IDS", "rec-1,rec-2,rec-3,rec-4")
    sent, written = [], []

    def execute(_self, _bridge, state, **_options):
        sent.append([item["input"]["_erp_record_id"] for item in state["items"]])
        if state["batch_id"] == first["batch_id"]:
            raise wh.BatchResponseError("重复编号 R01", code="protocol_error")
        return {}

    def process(self, state, *_args, **_options):
        written.extend(item["input"]["_erp_record_id"] for item in state["items"])
        state["status"] = "completed"
        self.save(state)

    monkeypatch.setattr(wh.WorkBuddyHeadless, "execute_batch", execute)
    monkeypatch.setattr(WorkBuddyBridge, "process", process)
    bot.run_workbuddy_loop()
    assert sent == [["rec-1", "rec-2"], ["rec-3"]]
    assert written == ["rec-3"]
    isolated = next(batch for batch in bridge.batches() if batch["batch_id"] == first["batch_id"])
    assert isolated["status"] == "protocol_isolated"
    assert isolated["response_failure"]["code"] == "protocol_error"
    with pytest.raises(ValueError, match="禁止导入"):
        bridge.load_results(isolated)


def test_duplicate_review_requires_explicit_request_and_replaces_only_its_own_result(tmp_path):
    bridge, original = _prepare_isolated_batch(tmp_path)
    target = original["items"][0]
    target.update(status="review", error_code="DUPLICATE_CATEGORY_CONFLICT",
                  result={"物化特性类别": "普通类"})
    original["items"][1].update(status="saved", result={"物化特性类别": "强反应性"})
    original["status"] = "review_pending"
    bridge.save(original)
    record = target["input"]
    assert bridge.prepare([record], compact=True) is None
    bridge.request_review_rejudgment(original["batch_id"], [target["key"]], "用户明确授权")
    child = bridge.prepare([record], compact=True)
    assert [item["key"] for item in child["items"]] == [target["key"]]
    child["items"][0]["result"] = {"物化特性类别": "强反应性"}
    bridge.save(child)
    from workbuddy_bridge import rejudged_review_keys
    assert rejudged_review_keys(bridge.batches()) == {(original["batch_id"], target["key"])}


class _FakePopen:
    def __init__(self, *, stdout: str = "", stderr: str = "", returncode: int = 0, delay_seconds: float = 0.0, pid: int = 99999):
        self.pid = pid
        self.stdin = io.StringIO()
        self._stdin_captured = ""
        orig_close = self.stdin.close

        def _capture_close() -> None:
            self._stdin_captured = self.stdin.getvalue()
            orig_close()

        self.stdin.close = _capture_close  # type: ignore[method-assign]
        self.stdout = io.StringIO(stdout)
        self.stderr = io.StringIO(stderr)
        self._returncode = returncode
        self._started = time.monotonic()
        self._delay = delay_seconds
        self._terminated = False
        self.returncode: int | None = None

    def poll(self) -> int | None:
        if self._terminated:
            self.returncode = -1
            return self.returncode
        if time.monotonic() - self._started >= self._delay:
            self.returncode = self._returncode
            return self.returncode
        return None

    def terminate(self) -> None:
        self._terminated = True
        self.returncode = -1

    def kill(self) -> None:
        self._terminated = True
        self.returncode = -1

    def wait(self, timeout: float | None = None) -> int:
        self.returncode = self._returncode if not self._terminated else -1
        return self.returncode


def test_preflight_checks_node_cli_and_credentials(tmp_path: Path) -> None:
    cfg = _make_fake_cli_env(tmp_path)
    assert wh.preflight(cfg) == ""

    missing_creds = {"headless": {**cfg["headless"], "credentials_dir": str(tmp_path / "missing")}}
    assert "登录目录" in wh.preflight(missing_creds)

    missing_cli = {"headless": {**cfg["headless"], "cli_script": str(tmp_path / "missing_cli")}}
    assert "未找到" in wh.preflight(missing_cli)


def test_build_command_enforces_readonly_tools_and_scoped_add_dir(tmp_path: Path) -> None:
    cfg = _make_fake_cli_env(tmp_path)
    cfg["headless"]["model"] = "hy4-preview"
    cfg["headless"]["fallback_model"] = "deepseek-v4.1-flash"
    adapter = wh.WorkBuddyHeadless(cfg)
    paths = wh.discover_headless_cli(cfg)
    assert paths is not None

    batch_dir = tmp_path / "batch_1"
    cmd = adapter.build_command(paths, batch_dir, use_json_schema=True)
    assert cmd[0] == str(paths.node_executable)
    assert cmd[1] == str(paths.cli_script)
    assert "--strict-mcp-config" in cmd
    assert "--no-session-persistence" in cmd
    assert "--json-schema" in cmd
    assert cmd[cmd.index("--add-dir") + 1] == str(batch_dir)
    tools = cmd[cmd.index("--tools") + 1]
    assert "StructuredOutput" in tools
    assert "Bash" not in tools and "Write" not in tools and "PowerShell" not in tools
    allowed_tools = [cmd[i + 1] for i, token in enumerate(cmd) if token == "--allowedTools"]
    assert allowed_tools == ["Read", "WebSearch", "WebFetch", "StructuredOutput"]
    assert cmd[cmd.index("--model") + 1] == "hy4-preview"
    assert cmd[cmd.index("--fallback-model") + 1] == "deepseek-v4.1-flash"


def test_parse_cli_output_accepts_structured_output_and_plain_json() -> None:
    expected_ids = {"k1", "k2"}
    judgments = [
        {"记录ID": "k1", "物化特性类别": "易燃液体", "判断依据": "规则命中1"},
        {"记录ID": "k2", "物化特性类别": "普通类", "判断依据": "规则命中2"},
    ]
    structured_stdout = json.dumps([
        {"type": "system", "subtype": "init"},
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 1234,
            "num_turns": 3,
            "permission_denials": [],
            "structured_output": {"batch_id": "B001", "judgments": judgments},
        },
    ], ensure_ascii=False)
    parsed, meta = wh.parse_cli_output(structured_stdout, expected_batch_id="B001", expected_record_ids=expected_ids)
    assert len(parsed) == 2
    assert meta["duration_ms"] == 1234
    assert meta["permission_denials_count"] == 0

    plain_stdout = json.dumps([
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "```json\n" + json.dumps({"batch_id": "B001", "judgments": judgments}, ensure_ascii=False) + "\n```",
        }
    ], ensure_ascii=False)
    parsed2, _ = wh.parse_cli_output(plain_stdout, expected_batch_id="B001", expected_record_ids=expected_ids)
    assert parsed2 == parsed


@pytest.mark.parametrize("bad_case", [
    "wrong_batch", "missing_record", "duplicate_record", "extra_record", "empty_category", "truncated_json",
])
def test_parse_cli_output_rejects_protocol_violations(bad_case: str) -> None:
    expected_ids = {"k1", "k2"}
    if bad_case == "truncated_json":
        with pytest.raises(wh.HeadlessError) as exc:
            wh.parse_cli_output('[{"type":"result", "result": "{broken', expected_batch_id="B1", expected_record_ids=expected_ids)
        assert exc.value.code == "protocol_error"
        return

    payload: dict[str, Any] = {
        "batch_id": "B2" if bad_case == "wrong_batch" else "B1",
        "judgments": [
            {"记录ID": "k1", "物化特性类别": "" if bad_case == "empty_category" else "易燃液体", "判断依据": "依据1"},
            {"记录ID": "k2", "物化特性类别": "普通类", "判断依据": "依据2"},
        ],
    }
    if bad_case == "missing_record":
        payload["judgments"].pop()
    elif bad_case == "duplicate_record":
        payload["judgments"][1]["记录ID"] = "k1"
    elif bad_case == "extra_record":
        payload["judgments"].append({"记录ID": "k999", "物化特性类别": "普通类", "判断依据": "跨批"})

    raw = json.dumps([{"type": "result", "is_error": False, "structured_output": payload}], ensure_ascii=False)
    with pytest.raises(wh.HeadlessError) as exc:
        wh.parse_cli_output(raw, expected_batch_id="B1", expected_record_ids=expected_ids)
    assert exc.value.code == "protocol_error"


@pytest.mark.parametrize("message,expected_code", [
    ("Error: 401 unauthorized - not logged in", "auth_failed"),
    ("HTTP 429 rate limit exceeded", "rate_limited"),
    ("Unexpected internal failure", "process_failed"),
])
def test_parse_cli_output_classifies_error_types(message: str, expected_code: str) -> None:
    raw = json.dumps([{"type": "result", "is_error": True, "result": message}], ensure_ascii=False)
    with pytest.raises(wh.HeadlessError) as exc:
        wh.parse_cli_output(raw, expected_batch_id="B1", expected_record_ids={"k1"})
    assert exc.value.code == expected_code


@pytest.mark.parametrize("stderr,code", [("401 Authentication required", "auth_failed"),
                                         ("429 rate limit", "rate_limited"), ("", "protocol_error")])
def test_empty_cli_response_preserves_failure_type_without_credentials(stderr, code):
    with pytest.raises(wh.HeadlessError) as exc:
        wh.parse_cli_output("", raw_stderr=stderr + " private-diagnostic",
                            expected_batch_id="B1", expected_record_ids={"k1"})
    assert exc.value.code == code
    assert "private-diagnostic" not in str(exc.value)


@pytest.mark.parametrize("require_verification", [True, False])
def test_execute_batch_passes_long_utf8_stdin_freezes_digest_and_publishes_result(tmp_path: Path, monkeypatch, require_verification) -> None:
    bridge, state = _prepare_isolated_batch(tmp_path)
    if not require_verification:
        state["require_query_verification"] = False
        def unexpected_repair(*args, **kwargs):
            pytest.fail("optional query verification must skip evidence completion")
        monkeypatch.setattr(wh, "complete_evidence", unexpected_repair)
    keys = [item["key"] for item in state["items"]]
    fake_stdout = json.dumps([
        {
            "type": "function_call_result",
            "name": "Read",
            "status": "completed",
            "output": {"type": "text", "text": json.dumps({"source_sha256": state["rules_sha256"]})},
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "duration_ms": 800,
            "num_turns": 2,
            "permission_denials": [],
            "structured_output": {
                "batch_id": state["batch_id"],
                "judgments": [
                    {"记录ID": "R02", "物化特性类别": "普通类", "判断依据": "脱敏依据B"},
                    {"记录ID": "R01", "物化特性类别": "易燃液体", "判断依据": "脱敏依据A"},
                ],
            },
        },
    ], ensure_ascii=False)
    captured_popen: dict[str, Any] = {}
    fake_proc = _FakePopen(stdout=fake_stdout)

    def _factory(cmd, **kwargs):
        captured_popen["cmd"] = cmd
        captured_popen["kwargs"] = kwargs
        return fake_proc

    monkeypatch.setattr(wh, "_pid_is_alive", lambda _pid: False)
    adapter = wh.WorkBuddyHeadless(bridge.config, popen_factory=_factory, poll_interval_seconds=0.05)
    long_instructions = "规则说明：" + ("中文脱敏占位" * 6000)  # >36KB UTF-8 via stdin

    meta = adapter.execute_batch(bridge, state, instructions_text=long_instructions, check_stop=lambda: None)

    assert meta["duration_ms"] == 800
    if not require_verification:
        assert meta["query_verification_required"] is False
        assert "本批暂不要求查询核验" in fake_proc._stdin_captured
        assert (bridge.batch_path(state) / "evidence_model_initial.json").exists()
    assert len(fake_proc._stdin_captured.encode("utf-8")) > 40000
    assert '"记录ID": "R01"' in fake_proc._stdin_captured
    assert all(key not in fake_proc._stdin_captured for key in keys)
    assert state["dispatch_mode"] == "headless"
    assert state["headless_pid"] == 0
    assert state.get("judgments_sha256")
    batch_dir = bridge.batch_path(state)
    assert (batch_dir / "result.xlsx").is_file()

    # Verify published result.xlsx passes WorkBuddyBridge's full production validator
    bridge.load_results(state)
    categories = {item["input"]["试剂名称"]: item["result"]["物化特性类别"] for item in state["items"]}
    assert categories == {"示例试剂A": "易燃液体", "示例试剂B": "普通类"}


def test_rejudge_consensus_needs_no_model_call(tmp_path, monkeypatch):
    import shutil
    from workbuddy_decision import finalize

    (tmp_path / "config").mkdir()
    for file in ("rules_structured.xlsx", "reagent_name_catalog.yaml"):
        shutil.copy2(Path(__file__).resolve().parents[1] / "config" / file, tmp_path / "config" / file)
    config = _make_fake_cli_env(tmp_path)
    config.update(dispatch_mode="headless", rule_first={"enabled": True})
    config["headless"].update(require_query_verification=False, model_solution_judgment=True)
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": config})
    bridge.publish_compact_rules()
    records = [{"清单号": "SJ001", "_erp_record_id": "1", "试剂名称": "甲样品", "物化特性": "-"}]
    old = bridge.prepare(records, compact=True)
    old.update(dispatch_mode="headless", dispatch_state="submitted")
    key = old["items"][0]["key"]
    basis = dict(status="category_consensus", searched=False, source_url="", reason="候选同类",
                 candidate_scope=dict(basis="identity_alternatives", complete=True),
                 candidates=[dict(category="普通类", all_rules_checked=True,
                                  rule_ids=["BUS-NOR-KNOWN-NOMATCH-001"]) for _ in range(2)])
    finalize(bridge, old, [{"记录ID": key, "物化特性类别": "普通类",
                            "判断依据": "身份核验：" + json.dumps(basis, ensure_ascii=False)}])
    old.update(status="review_pending")
    old["items"][0].update(status="review", error_code="MODEL_UNRESOLVED")
    bridge.save(old)
    bridge.request_review_rejudgment(old["batch_id"], [key], "重新核对")
    state = bridge.prepare(records, compact=True)
    monkeypatch.setattr(wh, "_pid_is_alive", lambda _: False)
    runner = wh.WorkBuddyHeadless(config, popen_factory=lambda *a, **kw: pytest.fail("重复调用模型"))
    assert runner.execute_batch(bridge, state)["model_rows"] == 0
    bridge.load_results(state)
    assert state["items"][0]["reused_consensus_batch"] == old["batch_id"]
    assert state["items"][0]["result"]["物化特性类别"] == "普通类"


def test_model_solution_reuses_exact_groups_without_program_search(tmp_path, monkeypatch):
    import shutil
    from workbuddy_pure_lookup import PureEvidenceLookup
    from workbuddy_decision import engine_for
    from workbuddy_name_policy import name_rule_decision

    (tmp_path / "config").mkdir()
    for file in ("rules_structured.xlsx", "reagent_name_catalog.yaml"):
        shutil.copy2(Path(__file__).resolve().parents[1] / "config" / file, tmp_path / "config" / file)
    config = _make_fake_cli_env(tmp_path)
    config.update(dispatch_mode="headless", rule_first={"enabled": True})
    config["headless"].update(require_query_verification=False, model_solution_judgment=True)
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": config})
    bridge.publish_compact_rules()
    monkeypatch.setattr(PureEvidenceLookup, "_fetch", lambda *a: pytest.fail("程序不得联网"))
    monkeypatch.setattr(wh, "_pid_is_alive", lambda _: False)
    names = ["淀粉溶液", "淀粉溶液", "水溶性淀粉", "10%TMAH水溶液", "四甲基氢氧化铵水溶液(10wt%)",
             "甲醛溶液(福尔马林,第二瓶)", "四甲基氢氧化铵(Tetramethylammoniumhydroxide)", "淀粉溶液"]
    records = [{"清单号": "SJ001", "_erp_record_id": str(i), "试剂名称": name,
                "物化特性": "-", "desc": "浓度3%" if i == 7 else ""} for i, name in enumerate(names)]
    state = bridge.prepare(records, compact=True)
    engine = engine_for(bridge, state)
    assert not name_rule_decision(engine, {"试剂名称": "碳纳米管醇分散剂"})
    assert not name_rule_decision(engine, {"试剂名称": "聚合抑制剂"})
    assert name_rule_decision(engine, {"试剂名称": "酶抑制剂"})["name_rule_ids"] == ["BUS-NOR-BIO-MACRO-001"]
    assert name_rule_decision(engine, {"试剂名称": "蒙脱石散剂"})
    prompt = wh.build_headless_prompt(state, bridge.batch_path(state))
    assert "程序不再补查" in prompt and "aqueous_candidate" not in prompt
    assert not any(i.get("aqueous_plan") for i in state["items"][:3])
    basis = '身份核验：{"status":"input_only","searched":false,"reason":"ERP名称","source_url":"","verification_basis":"erp_input"}\nBUS-AQUEOUS-PURE-001'
    calls = []

    def spawn(*args, **kwargs):
        calls.append(1)
        rows = [{"记录ID": f"R{i:02d}", "物化特性类别": "普通类", "判断依据": basis} for i in range(1, 8)]
        return _FakePopen(stdout=json.dumps([
            {"type": "function_call_result", "name": "Read", "status": "completed",
             "output": {"type": "text", "text": json.dumps({"source_sha256": state["rules_sha256"]})}},
            {"type": "result", "subtype": "success", "is_error": False,
             "structured_output": {"batch_id": state["batch_id"], "judgments": rows}},
        ], ensure_ascii=False))

    runner = wh.WorkBuddyHeadless(config, popen_factory=spawn)
    assert runner.execute_batch(bridge, state)["model_rows"] == 7
    bridge.load_results(state)
    assert [i["result"]["物化特性类别"] for i in state["items"]] == ["普通类"] * 3 + ["高毒类"] * 4 + ["普通类"]
    assert state["items"][1]["reused_model_record"] == state["items"][0]["key"]
    state["items"][0]["status"] = "saved"
    state["status"] = "completed"
    bridge.save(state)
    later = bridge.prepare([{**records[0], "_erp_record_id": "later"}], compact=True)
    assert runner.execute_batch(bridge, later)["model_rows"] == 0
    assert calls == [1]
    bridge.load_results(later)
    assert later["items"][0]["result"]["物化特性类别"] == "普通类"


def test_batch_submits_once_before_missing_solutes_are_queried(tmp_path: Path, monkeypatch) -> None:
    import shutil
    from workbuddy_pure_lookup import PureEvidenceLookup

    (tmp_path / "config").mkdir()
    repo_config = Path(__file__).resolve().parents[1] / "config"
    for name in ("rules_structured.xlsx", "reagent_name_catalog.yaml"):
        shutil.copy2(repo_config / name, tmp_path / "config" / name)
    config = _make_fake_cli_env(tmp_path)
    config["headless"]["require_query_verification"] = False
    config["rule_first"] = {"enabled": True}
    bridge = WorkBuddyBridge(tmp_path, {"workbuddy": config})
    bridge.publish_compact_rules()
    calls = []

    def fetch(_self, query, by_cas, cache_key):
        assert calls == ["cli"]
        assert by_cas and query == "67-56-1"
        calls.append("lookup")
        return {"name": "甲醇", "aliases": ["甲醇"], "cas": query, "evidence": "H225",
                "source_url": "https://pubchem.ncbi.nlm.nih.gov/compound/887"}

    monkeypatch.setattr(PureEvidenceLookup, "_fetch", fetch)
    names = ["5%甲醇", "10%甲醇", "树脂水基液", "硫酸水溶液"]
    records = [{"清单号": "SJ001", "_erp_record_id": str(i), "_erp_parent_state": "wait", "试剂名称": name,
                "物化特性": "-", **({"spec": 70, "spec_unit_id": [1, "%"]} if i == 4 else {})}
               for i, name in enumerate(names, 1)]
    state = bridge.prepare(records, compact=True)
    assert not calls and len(state["items"]) == 4
    assert state["items"][0]["aqueous_plan"]["lookup_pending"]
    rows = [{"记录ID": f"R{i:02d}", "物化特性类别": "需人工复核", "判断依据": "等待规则核对"}
            for i in range(1, len(state["items"]) + 1)]
    output = json.dumps([
        {"type": "function_call_result", "name": "Read", "status": "completed",
         "output": {"type": "text", "text": json.dumps({"source_sha256": state["rules_sha256"]})}},
        {"type": "result", "subtype": "success", "is_error": False,
         "structured_output": {"batch_id": state["batch_id"], "judgments": rows}},
    ], ensure_ascii=False)

    def spawn(*args, **kwargs):
        calls.append("cli")
        return _FakePopen(stdout=output)

    def unexpected_repair(*args, **kwargs):
        pytest.fail("定向补查不能恢复全量核验")

    monkeypatch.setattr(wh, "complete_evidence", unexpected_repair)
    monkeypatch.setattr(wh, "_pid_is_alive", lambda _pid: False)
    wh.WorkBuddyHeadless(config, popen_factory=spawn, poll_interval_seconds=0.05).execute_batch(bridge, state)
    bridge.load_results(state)
    assert calls == ["cli", "lookup"]
    assert [item["result"]["物化特性类别"] for item in state["items"]] == ["易燃液体", "易燃液体", "需人工复核", "常规酸"]

    from reagent_memory import ReagentMemory
    from types import SimpleNamespace

    writes = []

    def save(record_id, category, identity, record):
        writes.append((record_id, category))
        return SimpleNamespace(saved=True, verified=True, detail="模拟 ERP 写后回读一致")

    client = SimpleNamespace(fetch_reagent_detail=lambda _number: records, save_physicochemical_property_by_id=save)
    bridge.process(state, client, ReagentMemory(tmp_path), dry_run=False)
    assert writes == [("1", "易燃类"), ("2", "易燃类"), ("4", "常规酸")]
    assert [item["status"] for item in state["items"]] == ["saved", "saved", "review", "saved"]


def test_execute_batch_timeout_and_safe_stop_terminate_process_tree(tmp_path: Path, monkeypatch) -> None:
    bridge, state = _prepare_isolated_batch(tmp_path)
    killed: list[int] = []
    monkeypatch.setattr(wh, "terminate_process_tree", lambda proc: (killed.append(proc.pid), proc.terminate()))
    monkeypatch.setattr(wh, "_pid_is_alive", lambda _pid: False)

    # 1. Timeout kills process tree
    slow_proc = _FakePopen(delay_seconds=10.0, pid=11111)
    adapter = wh.WorkBuddyHeadless(bridge.config, popen_factory=lambda *a, **k: slow_proc, poll_interval_seconds=0.05)
    with pytest.raises(wh.HeadlessError) as exc:
        adapter.execute_batch(bridge, state, timeout_seconds=1, check_stop=lambda: None)
    assert exc.value.code == "timeout"
    assert 11111 in killed

    # 2. SafeStop kills process tree and propagates SafeStop
    stop_proc = _FakePopen(delay_seconds=10.0, pid=22222)
    adapter2 = wh.WorkBuddyHeadless(bridge.config, popen_factory=lambda *a, **k: stop_proc, poll_interval_seconds=0.05)

    def _trigger_stop() -> None:
        raise SafeStop("operator requested stop")

    with pytest.raises(SafeStop):
        adapter2.execute_batch(bridge, state, timeout_seconds=10, check_stop=_trigger_stop)
    assert 22222 in killed


@pytest.mark.parametrize("phase", ["register_pid", "wait"])
@pytest.mark.parametrize("error_type", [RuntimeError, KeyboardInterrupt])
def test_process_cleanup_covers_unexpected_failures(tmp_path, monkeypatch, phase, error_type):
    proc = _FakePopen(delay_seconds=60)
    killed = []
    monkeypatch.setattr(wh, "terminate_process_tree", lambda p: (killed.append(p.pid), p.terminate()))
    adapter = wh.WorkBuddyHeadless({}, popen_factory=lambda *a, **k: proc)
    exits = []
    def fail(*args):
        raise error_type("synthetic failure")
    with pytest.raises(error_type, match="synthetic failure"):
        adapter._run_process(["fake"], stdin_text="", cwd=tmp_path, timeout_seconds=10,
            on_pid=fail if phase == "register_pid" else None,
            on_exit=lambda: exits.append(True), check_stop=fail if phase == "wait" else None, batch_id="")
    assert killed == [proc.pid]
    assert exits == [True]


def test_freeze_and_publish_rejects_rule_tampering_and_frozen_digest_change(tmp_path: Path) -> None:
    bridge, state = _prepare_isolated_batch(tmp_path)
    keys = [item["key"] for item in state["items"]]
    judgments = [
        {"记录ID": keys[0], "物化特性类别": "易燃液体", "判断依据": "依据A"},
        {"记录ID": keys[1], "物化特性类别": "普通类", "判断依据": "依据B"},
    ]
    state["judgments_sha256"] = hashlib.sha256(b"other-frozen-content").hexdigest()
    with pytest.raises(wh.HeadlessError, match="冻结后发生变化"):
        wh.freeze_and_publish_headless_result(bridge, state, judgments)

    state.pop("judgments_sha256", None)
    (bridge.batch_path(state) / "rules.xlsx").write_bytes(b"tampered")
    with pytest.raises(wh.HeadlessError, match="规则快照"):
        wh.freeze_and_publish_headless_result(bridge, state, judgments)


# ---------------------------------------------------------------------------
# Phase 2: Dual-mode orchestration, crash recovery, scheduler, Web & DingTalk
# ---------------------------------------------------------------------------

def test_recover_frozen_headless_result_republishes_without_cli_and_rejects_tamper(tmp_path: Path) -> None:
    bridge, state = _prepare_isolated_batch(tmp_path)
    keys = [item["key"] for item in state["items"]]
    judgments = [
        {"记录ID": keys[0], "物化特性类别": "易燃液体", "判断依据": "冻结依据A"},
        {"记录ID": keys[1], "物化特性类别": "普通类", "判断依据": "冻结依据B"},
    ]
    payload = json.dumps(judgments, ensure_ascii=False, indent=2).encode("utf-8")
    batch_dir = bridge.batch_path(state)
    (batch_dir / "judgments.json").write_bytes(payload)
    state["judgments_sha256"] = hashlib.sha256(payload).hexdigest()
    bridge.save(state)

    assert not (batch_dir / "result.xlsx").exists()
    assert wh.recover_frozen_headless_result(bridge, state) is True
    assert (batch_dir / "result.xlsx").is_file()

    # Tampering frozen judgments.json must fail closed
    (batch_dir / "judgments.json").write_bytes(b"[]")
    with pytest.raises(wh.HeadlessError, match="摘要不匹配"):
        wh.recover_frozen_headless_result(bridge, state)


def test_scheduler_preflight_allows_headless_without_interactive_desktop(tmp_path: Path, monkeypatch) -> None:
    import scheduler as sched

    cfg = _make_fake_cli_env(tmp_path)
    settings = {
        "app": {"dry_run": False},
        "approval": {"erp_write_backend": "api_write_with_web_verify"},
        "workbuddy": {
            "dispatch_mode": "headless",
            "desktop_enabled": False,
            "write_enabled": True,
            "executable": "",
            **cfg,
        },
        "erp_api": {"enabled_for_write": True, "discovery": {"status": "verified"}},
    }
    monkeypatch.delenv("ERP_WRITE_BACKEND", raising=False)
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setattr(sched, "interactive_desktop_available", lambda: False)
    options = {"APPROVAL_WRITE_MODE": "generate_library", "ERP_WRITE_BACKEND": "api_write_with_web_verify"}
    assert sched.workbuddy_preflight(settings, options) == ""

    # Headless default keeps auto_pass disabled until explicitly opted in
    manager_started: list[tuple[str, dict[str, Any]]] = []

    class _Manager:
        def status(self):
            return {"running": False}

        def start(self, action, opts):
            manager_started.append((action, dict(opts)))
            return {"started": True}

    settings["scheduler"] = {"enabled": True, "use_default_run_policy": False, "approval_write_mode": "generate_library"}
    s = sched.ApprovalScheduler(tmp_path, lambda: settings, _Manager())
    monkeypatch.setenv("APP_DRY_RUN", "false")
    res = s.trigger_due_run()
    assert res["started"] is True
    assert manager_started[0][0] == "workbuddy_loop"
    assert manager_started[0][1]["WORKBUDDY_AUTO_PASS"] == "false"
    assert manager_started[0][1]["AUTO_PASS"] == "false"

    # Explicit opt-in enables auto_pass in formal write mode
    settings["workbuddy"]["headless"]["auto_pass_enabled"] = True
    res2 = s.trigger_due_run()
    assert res2["started"] is True
    assert manager_started[1][1]["WORKBUDDY_AUTO_PASS"] == "true"
    assert manager_started[1][1]["AUTO_PASS"] == "true"


def test_web_and_dingtalk_respect_headless_mode_and_auto_pass_opt_in(tmp_path: Path, monkeypatch, run_with_ticket) -> None:
    from unittest.mock import Mock
    import web_app

    cfg = _make_fake_cli_env(tmp_path)
    settings = {
        "app": {"dry_run": False},
        "workbuddy": {
            "dispatch_mode": "headless",
            "desktop_enabled": False,
            "write_enabled": True,
            "executable": "",
            "fixed_result_writer": True,
            "accepted_batch_sizes": [20, 30, 50],
            **cfg,
        },
        "erp_api": {"enabled_for_write": True, "discovery": {"status": "verified"}},
    }
    monkeypatch.setenv("APP_DRY_RUN", "false")
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setattr(web_app, "load_settings", lambda: settings)
    monkeypatch.setattr(web_app, "runtime_config_snapshot", lambda: {
        "approval_write_mode": "generate_library",
        "erp_write_backend": "api_write_with_web_verify",
    })

    # DingTalk options succeed in headless mode without desktop_enabled / WorkBuddy.exe, and default auto_pass=false
    dt_opts = web_app.dingtalk_run_options()
    assert dt_opts["WORKBUDDY_AUTO_PASS"] == "false"
    assert dt_opts["AUTO_PASS"] == "false"

    # Web UI /api/run also keeps WORKBUDDY_AUTO_PASS=false by default in headless mode
    start = Mock(return_value={"started": True})
    monkeypatch.setattr(web_app.manager, "start", start)
    resp = run_with_ticket({"action": "workbuddy_loop", "approval_write_mode": "generate_library"})
    assert resp.status_code == 200
    assert start.call_args.args[1]["WORKBUDDY_AUTO_PASS"] == "false"

    # Explicit opt-in unlocks auto_pass for both DingTalk and Web UI
    settings["workbuddy"]["headless"]["auto_pass_enabled"] = True
    assert web_app.dingtalk_run_options()["WORKBUDDY_AUTO_PASS"] == "true"
    resp2 = run_with_ticket({"action": "workbuddy_loop", "approval_write_mode": "generate_library"})
    assert resp2.status_code == 200
    assert start.call_args.args[1]["WORKBUDDY_AUTO_PASS"] == "true"


def test_approval_flow_headless_recovery_and_failure_isolation(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    from unittest.mock import Mock
    import approval_flow
    from browser_bot import BrowserBot

    bridge, state = _prepare_isolated_batch(tmp_path)
    keys = [item["key"] for item in state["items"]]
    judgments = [
        {"记录ID": keys[0], "物化特性类别": "易燃液体", "判断依据": "崩溃前已冻结依据A"},
        {"记录ID": keys[1], "物化特性类别": "普通类", "判断依据": "崩溃前已冻结依据B"},
    ]
    # Simulate crash right after judgments.json was frozen and result.xlsx published, before dispatch_state="submitted"
    wh.freeze_and_publish_headless_result(bridge, state, judgments)
    state["dispatch_mode"] = "headless"
    state["dispatch_state"] = "sending"
    bridge.save(state)

    # Even if global settings switched back to desktop, in-flight headless batch recovers via headless path without invoking CLI or Desktop
    settings = {
        "paths": {"structured_rules_excel": "config/rules_structured.xlsx"},
        "app": {"dry_run": True},
        "workbuddy": {
            "dispatch_mode": "desktop",
            "desktop_enabled": True,
            "batch_size": 2,
            "batch_dir": "data/workbuddy",
            "compact_rules": True,
            "fixed_result_writer": True,
            **_make_fake_cli_env(tmp_path),
        },
    }
    bot = BrowserBot(settings=settings, root_dir=tmp_path)
    bot.target_list_numbers = ["SJTEST01"]
    bot.dry_run_enabled = lambda: True
    bot.approval_write_mode = lambda: "disabled"
    bot.run_after_login_capture = lambda _png, _html, cb: cb(object())

    client = SimpleNamespace(
        protocol="odoo_jsonrpc",
        write_enabled=lambda: False,
        fetch_reagent_detail=lambda _n: [],
    )
    monkeypatch.setattr(approval_flow, "ErpApiClient", lambda *_: client)
    cli_called = Mock(side_effect=AssertionError("CLI must not be re-invoked when result.xlsx already exists"))
    monkeypatch.setattr(wh.WorkBuddyHeadless, "execute_batch", cli_called)
    desktop_send = Mock(side_effect=AssertionError("Desktop send must not be called for in-flight headless batch"))
    import workbuddy_desktop
    monkeypatch.setattr(workbuddy_desktop.WorkBuddyDesktop, "send", desktop_send)
    monkeypatch.setattr(workbuddy_desktop.WorkBuddyDesktop, "confirm_existing_submission", desktop_send)

    load_results = WorkBuddyBridge.load_results
    validated = []

    def count_validation(self, current):
        validated.append(current["batch_id"])
        return load_results(self, current)

    monkeypatch.setattr(WorkBuddyBridge, "load_results", count_validation)

    bot.run_workbuddy_loop()

    assert client.include_workbuddy_formulation is True
    assert validated == [state["batch_id"]]
    cli_called.assert_not_called()
    desktop_send.assert_not_called()
    reloaded = bridge.batches()[0]
    assert reloaded["dispatch_state"] == "submitted"
    assert reloaded["status"] == "imported"


def test_packaged_runtime_defaults_reset_headless_settings(tmp_path: Path) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "packaging" / "windows"))
    import build_runtime_defaults as brd
    import yaml

    src = tmp_path / "src.yaml"
    dst = tmp_path / "dst.yaml"
    src.write_text(yaml.safe_dump({
        "workbuddy": {
            "dispatch_mode": "headless",
            "headless": {"enabled": True, "auto_pass_enabled": True, "cli_script": "C:/secret/cli"},
        }
    }), encoding="utf-8")
    brd.write_defaults(src, dst)
    actual = yaml.safe_load(dst.read_text(encoding="utf-8"))
    assert actual["workbuddy"]["dispatch_mode"] == "desktop"
    assert actual["workbuddy"]["headless"]["enabled"] is False
    assert actual["workbuddy"]["headless"]["auto_pass_enabled"] is False
    assert actual["workbuddy"]["headless"]["cli_script"] == ""


def test_dashboard_renders_headless_badge_and_saves_headless_settings(tmp_path: Path, monkeypatch, local_web_client) -> None:
    import web_app
    import web_runner

    cfg = _make_fake_cli_env(tmp_path)
    settings = {
        "workbuddy": {
            "dispatch_mode": "headless",
            "desktop_enabled": False,
            "headless": {**cfg["headless"], "auto_pass_enabled": False, "model": "hy4-preview"},
        }
    }
    monkeypatch.setattr(web_runner, "load_settings", lambda: settings)
    client = local_web_client
    run_html = client.get("/run").text
    settings_html = client.get("/settings").text
    assert "当前投递：CodeBuddy CLI 无头模式" in run_html
    assert "不会自动点击整单“通过”" in run_html
    assert "workbuddyDispatchModeSelect" in settings_html
    assert "workbuddy_headless_auto_pass_enabled" in settings_html

    target = {"workbuddy": {"headless": dict(cfg["headless"])}}
    web_runner._update_workbuddy_headless_settings(
        target,
        {
            "workbuddy_dispatch_mode": "headless",
            "workbuddy_headless_enabled": "true",
            "workbuddy_headless_auto_pass_enabled": "true",
            "workbuddy_headless_model": "deepseek-v4.1-flash",
        },
    )
    assert target["workbuddy"]["dispatch_mode"] == "headless"
    assert target["workbuddy"]["headless"]["enabled"] is True
    assert target["workbuddy"]["headless"]["auto_pass_enabled"] is True
    assert target["workbuddy"]["headless"]["model"] == "deepseek-v4.1-flash"

    # Reject invalid dispatch_mode, unsafe model name, auto_pass without headless enabled, and missing CLI preflight
    with pytest.raises(ValueError, match="desktop 或 headless"):
        web_runner._update_workbuddy_headless_settings(target, {"workbuddy_dispatch_mode": "invalid"})
    with pytest.raises(ValueError, match="名称无效"):
        web_runner._update_workbuddy_headless_settings(
            target,
            {"workbuddy_dispatch_mode": "headless", "workbuddy_headless_enabled": "true", "workbuddy_headless_model": "--bad"},
        )
    with pytest.raises(ValueError, match="需先启用"):
        web_runner._update_workbuddy_headless_settings(
            target,
            {"workbuddy_dispatch_mode": "headless", "workbuddy_headless_enabled": "false", "workbuddy_headless_auto_pass_enabled": "true"},
        )
    broken_target = {"workbuddy": {"headless": {"node_executable": str(tmp_path / "missing_node")}}}
    with pytest.raises(ValueError, match="无法启用 CodeBuddy CLI 无头模式"):
        web_runner._update_workbuddy_headless_settings(
            broken_target,
            {"workbuddy_dispatch_mode": "headless", "workbuddy_headless_enabled": "true"},
        )
    # Omitting workbuddy_dispatch_mode must preserve existing dispatch_mode instead of silently resetting to desktop
    web_runner._update_workbuddy_headless_settings(
        target,
        {"workbuddy_headless_enabled": "false", "workbuddy_headless_auto_pass_enabled": "false"},
    )
    assert target["workbuddy"]["dispatch_mode"] == "headless"
    assert target["workbuddy"]["headless"]["enabled"] is False


def test_job_manager_start_allows_headless_without_desktop_executable(tmp_path: Path, monkeypatch) -> None:
    import web_runner

    cfg = _make_fake_cli_env(tmp_path)
    settings = {
        "workbuddy": {
            "dispatch_mode": "headless",
            "desktop_enabled": False,
            "executable": "",
            "batch_dir": "data/workbuddy",
            **cfg,
        }
    }
    monkeypatch.setattr(web_runner, "load_settings", lambda: settings)

    started_threads: list[Any] = []

    class _NoopThread:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

        def start(self) -> None:
            started_threads.append(self)

        def is_alive(self) -> bool:
            return False

    monkeypatch.setattr(web_runner.threading, "Thread", _NoopThread)

    manager = web_runner.AutomationJobManager(root_dir=tmp_path)
    res = manager.start("workbuddy_loop", {"TARGET_LIST_NUMBERS": "SJTEST01"})
    assert res["started"] is True
    assert len(started_threads) == 1

    # When headless is disabled, manager.start must reject cleanly
    settings["workbuddy"]["headless"]["enabled"] = False
    manager2 = web_runner.AutomationJobManager(root_dir=tmp_path)
    res2 = manager2.start("workbuddy_loop", {"TARGET_LIST_NUMBERS": "SJTEST01"})
    assert res2["started"] is False
    assert "无头模式尚未启用" in res2["message"]


def test_headless_prompt_preserves_type_desc_list_number_and_strips_file_delivery_clauses(tmp_path: Path) -> None:
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    _make_minimal_rules_workbook(tmp_path / "config" / "rules_structured.xlsx")
    settings = {
        "paths": {"structured_rules_excel": "config/rules_structured.xlsx"},
        "workbuddy": {"batch_size": 2, "batch_dir": "data/workbuddy", "compact_rules": True, **_make_fake_cli_env(tmp_path)},
    }
    bridge = WorkBuddyBridge(tmp_path, settings)
    bridge.publish_compact_rules()
    state = bridge.prepare([
        {
            "清单号": "SJ999",
            "序号": "1",
            "_erp_record_id": "101",
            "试剂名称": "盐酸溶液",
            "CAS号": "7647-01-0",
            "type": "分析纯 37%",
            "desc": "浓盐酸水溶液；包装 500 mL/瓶；仓库第三排",
            "spec": 37,
            "spec_unit_id": [1, "%"],
        }
    ], compact=True)
    assert state is not None
    raw_instructions = (
        "【试剂审批文件协议】\n"
        "1. 规则来源：只用本批 rules.xlsx。\n"
        "2. 判定依据：按本批规则处理优先级。\n"
        "3. WB-EXCEL-v1：读取 input.xlsx，运行 write_result.py，发布 result.xlsx。\n"
        "4. WB-JSON-v1：只交付 judgments.json。\n"
    )
    prompt = wh.build_headless_prompt(state, bridge.batch_path(state), instructions_text=raw_instructions)
    assert "SJ999" in prompt
    assert "分析纯 37%" in prompt
    assert "浓盐酸水溶液" in prompt
    assert '"规格": "37 %"' in prompt
    assert "500 mL/瓶" not in prompt and "仓库第三排" not in prompt
    assert state["rules_sha256"] in prompt
    assert "同一清单" in prompt
    assert "WB-EXCEL-v1" not in prompt
    assert "write_result.py" not in prompt
    assert "WB-JSON-v1" not in prompt


def test_build_command_rejects_disallowed_tools_and_unsafe_models(tmp_path: Path) -> None:
    cfg = _make_fake_cli_env(tmp_path)
    paths = wh.discover_headless_cli(cfg)
    assert paths is not None

    cfg_bad_tool = {"headless": {**cfg["headless"], "tools": "Read,Bash"}}
    with pytest.raises(wh.HeadlessError) as exc_tool:
        wh.WorkBuddyHeadless(cfg_bad_tool).build_command(paths, tmp_path)
    assert exc_tool.value.code == "config_error"

    cfg_bad_model = {"headless": {**cfg["headless"], "model": "--dangerously-skip-permissions"}}
    with pytest.raises(wh.HeadlessError) as exc_model:
        wh.WorkBuddyHeadless(cfg_bad_model).build_command(paths, tmp_path)
    assert exc_model.value.code == "config_error"


def test_execute_batch_isolates_cwd_clears_pid_on_error_and_rejects_nonzero_exit(tmp_path: Path, monkeypatch) -> None:
    bridge, state = _prepare_isolated_batch(tmp_path)
    keys = [item["key"] for item in state["items"]]
    monkeypatch.setattr(wh, "_pid_is_alive", lambda _pid: False)
    monkeypatch.setattr(wh, "terminate_process_tree", lambda proc: proc.terminate())

    # 1. Timeout must clear headless_pid in finally and run in isolated cwd outside batch_dir
    seen_cwds: list[Path] = []
    slow_proc = _FakePopen(delay_seconds=10.0, pid=33333)

    def _slow_factory(cmd, **kwargs):
        seen_cwds.append(Path(kwargs["cwd"]))
        return slow_proc

    adapter = wh.WorkBuddyHeadless(bridge.config, popen_factory=_slow_factory, poll_interval_seconds=0.05)
    with pytest.raises(wh.HeadlessError) as exc_timeout:
        adapter.execute_batch(bridge, state, timeout_seconds=1, check_stop=lambda: None)
    assert exc_timeout.value.code == "timeout"
    assert state["headless_pid"] == 0
    assert seen_cwds[0].resolve() != bridge.batch_path(state).resolve()
    assert not seen_cwds[0].resolve().is_relative_to(tmp_path.resolve())

    # 2. Non-zero exit code must fail even if stdout contains JSON
    bad_exit_stdout = json.dumps([
        {
            "type": "result",
            "is_error": False,
            "structured_output": {
                "batch_id": state["batch_id"],
                "judgments": [
                    {"记录ID": keys[0], "物化特性类别": "易燃液体", "判断依据": "依据A"},
                    {"记录ID": keys[1], "物化特性类别": "普通类", "判断依据": "依据B"},
                ],
            },
        }
    ], ensure_ascii=False)
    bad_proc = _FakePopen(stdout=bad_exit_stdout, stderr="fatal crash", returncode=1, pid=44444)
    adapter2 = wh.WorkBuddyHeadless(bridge.config, popen_factory=lambda *a, **k: bad_proc, poll_interval_seconds=0.05)
    with pytest.raises(wh.HeadlessError) as exc_exit:
        adapter2.execute_batch(bridge, state, check_stop=lambda: None)
    assert exc_exit.value.code == "process_failed"
    assert state["headless_pid"] == 0


def test_parse_cli_output_validates_basis_and_extracts_json_with_surrounding_braces() -> None:
    bad_basis = json.dumps([
        {
            "type": "result",
            "is_error": False,
            "structured_output": {
                "batch_id": "B1",
                "judgments": [{"记录ID": "k1", "物化特性类别": "普通类", "判断依据": "---"}],
            },
        }
    ], ensure_ascii=False)
    with pytest.raises(wh.HeadlessError) as exc:
        wh.parse_cli_output(bad_basis, expected_batch_id="B1", expected_record_ids={"k1"})
    assert exc.value.code == "protocol_error"

    noisy_plain = json.dumps([
        {
            "type": "result",
            "is_error": False,
            "result": (
                "前置说明 {note: ignore}\n"
                + json.dumps({
                    "batch_id": "B1",
                    "judgments": [{"记录ID": "k1", "物化特性类别": "普通类", "判断依据": "依据充分"}],
                }, ensure_ascii=False)
                + "\n尾部说明 {done: true}"
            ),
        }
    ], ensure_ascii=False)
    parsed, _ = wh.parse_cli_output(noisy_plain, expected_batch_id="B1", expected_record_ids={"k1"})
    assert parsed[0]["物化特性类别"] == "普通类"


def test_task_control_and_bridge_recognize_failed_headless_dispatch_and_recheck_erp(tmp_path: Path, monkeypatch) -> None:
    from types import SimpleNamespace
    import approval_flow
    from browser_bot import BrowserBot
    from task_control import TaskControl

    bridge, state = _prepare_isolated_batch(tmp_path)
    state["dispatch_mode"] = "headless"
    state["dispatch_state"] = "sending"
    state["headless_pid"] = 0
    bridge.save(state)

    # 1. TaskControl recognizes headless dispatch checkpoints as reviewable/discardable failed dispatches
    tc = TaskControl(tmp_path)
    tc.register("t-headless-fail", "workbuddy_loop", {"TARGET_LIST_NUMBERS": "SJTEST01"}, {"source": "web"}, {})
    tc.checkpoint("t-headless-fail", "WorkBuddy 无头 CLI 等待结果", batch_id=state["batch_id"])
    tc.finish("t-headless-fail", "failed")

    task = tc.get("t-headless-fail")
    assert TaskControl.failed_workbuddy_dispatch(task) is True
    assert any(item["task_id"] == "t-headless-fail" for item in tc.stopped())
    assert tc.has_unresolved_workbuddy(bridge.failed_dispatch_requires_review) is True
    review_batch = bridge.review_batch(task)
    assert review_batch is not None and review_batch["batch_id"] == state["batch_id"]
    assert bridge.can_discard_review(task, review_batch) is True

    # If headless_pid is still alive, discard must be blocked
    review_batch["headless_pid"] = 55555
    monkeypatch.setattr(wh, "_pid_is_alive", lambda pid: pid == 55555)
    assert bridge.can_discard_review(task, review_batch) is False
    review_batch["headless_pid"] = 0

    # 2. Retrying a sending headless batch must still run check_before_dispatch and honor headless.timeout_seconds
    settings = {
        "paths": {"structured_rules_excel": "config/rules_structured.xlsx"},
        "app": {"dry_run": True},
        "workbuddy": {
            "dispatch_mode": "headless",
            "desktop_enabled": False,
            "batch_size": 2,
            "batch_dir": "data/workbuddy",
            "compact_rules": True,
            "fixed_result_writer": True,
            "result_timeout_seconds": 900,
            "headless": {**_make_fake_cli_env(tmp_path)["headless"], "timeout_seconds": 432},
        },
    }
    monkeypatch.delenv("WORKBUDDY_RESULT_TIMEOUT_SECONDS", raising=False)
    bot = BrowserBot(settings=settings, root_dir=tmp_path)
    bot.target_list_numbers = ["SJTEST01"]
    bot.dry_run_enabled = lambda: True
    bot.approval_write_mode = lambda: "disabled"
    bot.run_after_login_capture = lambda _png, _html, cb: cb(object())

    erp_rows = [
        {"清单号": "SJTEST01", "序号": "1", "_erp_record_id": "rec-1", "_erp_parent_state": "wait", "试剂名称": "示例试剂A", "CAS号": "64-17-5", "物化特性": ""},
        {"清单号": "SJTEST01", "序号": "2", "_erp_record_id": "rec-2", "_erp_parent_state": "wait", "试剂名称": "示例试剂B", "CAS号": "7647-14-5", "物化特性": ""},
    ]
    client = SimpleNamespace(
        protocol="odoo_jsonrpc",
        write_enabled=lambda: False,
        fetch_reagent_detail=lambda _n: erp_rows,
    )
    monkeypatch.setattr(approval_flow, "ErpApiClient", lambda *_: client)
    check_calls: list[str] = []
    orig_check = WorkBuddyBridge.check_before_dispatch

    def _spy_check(self, s, c, **kwargs):
        check_calls.append(s["batch_id"])
        return orig_check(self, s, c, **kwargs)

    monkeypatch.setattr(WorkBuddyBridge, "check_before_dispatch", _spy_check)
    captured_timeouts: list[int | None] = []
    keys = [item["key"] for item in state["items"]]

    def _fake_exec(self, br, st, *, instructions_text="", timeout_seconds=None, check_stop=None):
        captured_timeouts.append(timeout_seconds)
        wh.freeze_and_publish_headless_result(br, st, [
            {"记录ID": keys[0], "物化特性类别": "易燃液体", "判断依据": "重试依据A"},
            {"记录ID": keys[1], "物化特性类别": "普通类", "判断依据": "重试依据B"},
        ])
        return {"subtype": "success", "duration_ms": 500, "num_turns": 2, "permission_denials_count": 0}

    monkeypatch.setattr(wh.WorkBuddyHeadless, "execute_batch", _fake_exec)

    bot.run_workbuddy_loop()
    assert check_calls == [state["batch_id"]]
    assert captured_timeouts == [432]


def test_probe_auth_uses_isolated_cwd_not_credentials_dir(tmp_path: Path, monkeypatch) -> None:
    cfg = _make_fake_cli_env(tmp_path)
    seen_cwds: list[Path] = []
    ok_proc = _FakePopen(stdout=json.dumps([{"type": "result", "is_error": False, "duration_ms": 120}]))

    def _factory(cmd, **kwargs):
        seen_cwds.append(Path(kwargs["cwd"]))
        return ok_proc

    adapter = wh.WorkBuddyHeadless(cfg, popen_factory=_factory, poll_interval_seconds=0.05)
    result = adapter.probe_auth(timeout_seconds=10)
    assert result["ok"] is True
    assert seen_cwds[0].resolve() != Path(cfg["headless"]["credentials_dir"]).resolve()


def test_execute_batch_rejects_read_permission_denial_and_unverified_rule_read(tmp_path: Path, monkeypatch) -> None:
    bridge, state = _prepare_isolated_batch(tmp_path)
    keys = [item["key"] for item in state["items"]]
    monkeypatch.setattr(wh, "_pid_is_alive", lambda _pid: False)

    # 1. Exact reproduction: Read tool denied in non-interactive mode while exit=0 & permission_denials=[]
    denied_stdout = json.dumps([
        {
            "type": "function_call_result",
            "name": "Read",
            "status": "failed",
            "output": {"type": "text", "text": "Read tool was denied because this is running in non-interactive mode"},
        },
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "permission_denials": [],
            "structured_output": {
                "batch_id": state["batch_id"],
                "judgments": [
                    {"记录ID": keys[0], "物化特性类别": "需人工复核", "判断依据": "无法完成判定：Read 权限被拒，无法读取 rules_compact。"},
                    {"记录ID": keys[1], "物化特性类别": "需人工复核", "判断依据": "无法完成判定：Read 权限被拒，无法读取 rules_compact。"},
                ],
            },
        },
    ], ensure_ascii=False)
    adapter = wh.WorkBuddyHeadless(
        bridge.config,
        popen_factory=lambda *a, **k: _FakePopen(stdout=denied_stdout),
        poll_interval_seconds=0.05,
    )
    with pytest.raises(wh.HeadlessError) as exc_denied:
        adapter.execute_batch(bridge, state, check_stop=lambda: None)
    assert exc_denied.value.code == "permission_denied"
    batch_dir = bridge.batch_path(state)
    assert not (batch_dir / "judgments.json").exists()
    assert not (batch_dir / "result.xlsx").exists()

    # 2. Even if no failed Read event is emitted, missing rules_sha256 Read evidence must fail closed in execute_batch
    no_read_stdout = json.dumps([
        {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "permission_denials": [],
            "structured_output": {
                "batch_id": state["batch_id"],
                "judgments": [
                    {"记录ID": keys[0], "物化特性类别": "易燃液体", "判断依据": "未读规则猜测"},
                    {"记录ID": keys[1], "物化特性类别": "普通类", "判断依据": "未读规则猜测"},
                ],
            },
        },
    ], ensure_ascii=False)
    adapter2 = wh.WorkBuddyHeadless(
        bridge.config,
        popen_factory=lambda *a, **k: _FakePopen(stdout=no_read_stdout),
        poll_interval_seconds=0.05,
    )
    with pytest.raises(wh.HeadlessError) as exc_no_read:
        adapter2.execute_batch(bridge, state, check_stop=lambda: None)
    assert exc_no_read.value.code == "permission_denied"
    assert not (batch_dir / "judgments.json").exists()
    assert not (batch_dir / "result.xlsx").exists()



def test_codebuddy_global_model_read_write_preserves_secrets_and_rejects_corrupt(tmp_path, monkeypatch):
    import web_app
    from fastapi.testclient import TestClient

    creds_dir = tmp_path / ".codebuddy"
    creds_dir.mkdir()
    settings_file = creds_dir / "settings.json"
    original = {
        "env": {"CODEBUDDY_AUTH_TOKEN": "secret-token-xyz", "CODEBUDDY_INTERNET_ENVIRONMENT": "internal"},
        "model": "glm-5.4",
        "reasoningEffort": "high",
        "trustedDirectories": ["D:/codex/reagent-approval-bot"],
    }
    settings_file.write_text(json.dumps(original, ensure_ascii=False, indent=2), encoding="utf-8")

    wb_cfg = {"headless": {"credentials_dir": str(creds_dir), "model": ""}}
    monkeypatch.setattr(wh, "list_codebuddy_supported_models", lambda *_a, **_k: ["glm-5.4", "deepseek-v4-pro"])

    read_res = wh.read_codebuddy_global_model(wb_cfg)
    assert read_res["model"] == "glm-5.4"
    assert read_res["supported_models"] == ["glm-5.4", "deepseek-v4-pro"]
    assert "env" not in read_res
    assert "secret-token-xyz" not in json.dumps(read_res)

    parsed = wh.parse_codebuddy_supported_models(
        "--model <model> Currently supported: (hy4std, glm-5.4, deepseek-v4-pro, glm-5.4)"
    )
    assert parsed == ["hy4std", "glm-5.4", "deepseek-v4-pro"]

    with pytest.raises(wh.HeadlessError):
        wh.write_codebuddy_global_model("--bad-flag", wb_cfg)

    write_res = wh.write_codebuddy_global_model("deepseek-v4-pro", wb_cfg)
    assert write_res["saved"] is True
    assert write_res["previous_model"] == "glm-5.4"
    updated = json.loads(settings_file.read_text(encoding="utf-8"))
    assert updated["model"] == "deepseek-v4-pro"
    assert updated["env"] == original["env"]
    assert updated["reasoningEffort"] == "high"
    assert updated["trustedDirectories"] == original["trustedDirectories"]

    # Corrupted JSON must fail closed without overwriting existing file
    settings_file.write_text("{broken json", encoding="utf-8")
    with pytest.raises(ValueError, match="格式无效"):
        wh.write_codebuddy_global_model("glm-5.4", wb_cfg)
    assert settings_file.read_text(encoding="utf-8") == "{broken json"

    # Web API CSRF, running lock, and roundtrip checks
    settings_file.write_text(json.dumps(original, ensure_ascii=False, indent=2), encoding="utf-8")
    monkeypatch.setattr(web_app, "load_settings", lambda: {"workbuddy": wb_cfg})
    with TestClient(web_app.app, base_url="http://localhost:8000") as client:
        assert client.get("/api/settings/codebuddy_global_model").json()["model"] == "glm-5.4"
        assert client.post(
            "/api/settings/codebuddy_global_model",
            json={"model": "deepseek-v4-pro"},
            headers={"Origin": "http://localhost:8000"},
        ).status_code == 403
        headers = {"Origin": "http://localhost:8000", "X-Reagent-CSRF": web_app.security.csrf_token}
        monkeypatch.setattr(web_app.manager, "status", lambda: {"running": True})
        assert client.post(
            "/api/settings/codebuddy_global_model",
            json={"model": "deepseek-v4-pro"},
            headers=headers,
        ).status_code == 409
        monkeypatch.setattr(web_app.manager, "status", lambda: {"running": False})
        resp = client.post(
            "/api/settings/codebuddy_global_model",
            json={"model": "deepseek-v4-pro"},
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["model"] == "deepseek-v4-pro"
        assert json.loads(settings_file.read_text(encoding="utf-8"))["env"] == original["env"]


def test_run_workbuddy_loop_auto_releases_safe_isolated_batch_on_next_run(tmp_path, monkeypatch):
    import approval_flow
    import workbuddy_reconciliation
    from browser_bot import BrowserBot
    from types import SimpleNamespace
    from workbuddy_bridge import WorkBuddyBridge

    bridge, isolated = _prepare_isolated_batch(tmp_path)
    source = [dict(item["input"], 物化特性="", _erp_parent_state="wait") for item in isolated["items"]]
    bridge.isolate_response_failure(isolated, code="protocol_error", reason="空记录ID")

    settings = bridge.settings
    settings["workbuddy"].update(dispatch_mode="headless", write_enabled=True)
    bot = BrowserBot(settings=settings, root_dir=tmp_path)
    bot.target_list_numbers = [source[0]["试剂清单号"]]
    bot.dry_run_enabled = lambda: False
    bot.auto_pass_enabled = lambda: False
    bot.approval_write_mode = lambda: "multi_page"
    bot.erp_write_backend = lambda: "api_write_with_web_verify"
    bot.run_after_login_capture = lambda _png, _html, fn: fn(object())

    client = SimpleNamespace(protocol="odoo_jsonrpc", write_enabled=lambda: True, fetch_reagent_detail=lambda _: list(source))
    monkeypatch.setattr(approval_flow, "ErpApiClient", lambda *_: client)
    monkeypatch.setattr(workbuddy_reconciliation, "reconcile", lambda *_: None)
    monkeypatch.setattr(WorkBuddyBridge, "check_before_dispatch", lambda *_, **__: [])
    monkeypatch.setattr(WorkBuddyBridge, "require_safe_continuation", lambda *_: None)
    monkeypatch.setattr(WorkBuddyBridge, "reconciled_batch", lambda *_: False)
    monkeypatch.setattr(WorkBuddyBridge, "matched_records", lambda *_args, **_kw: list(source))
    seen_batches = []

    def execute(_self, _bridge, state, **_options):
        seen_batches.append(state["batch_id"])
        return {}

    def process(self, state, *_args, **_options):
        state["status"] = "completed"
        self.save(state)

    monkeypatch.setattr(wh.WorkBuddyHeadless, "execute_batch", execute)
    monkeypatch.setattr(WorkBuddyBridge, "process", process)
    bot.run_workbuddy_loop()

    assert len(seen_batches) == 1
    assert seen_batches[0] != isolated["batch_id"]
    from workbuddy_bridge import SUPERSEDED_FAILURE
    old_state = next(b for b in bridge.batches() if b["batch_id"] == isolated["batch_id"])
    assert old_state["status"] == SUPERSEDED_FAILURE


def test_execute_batch_preserves_saved_sibling_without_repair(tmp_path, monkeypatch):
    from workbuddy_consistency import classification_key
    from workbuddy_decision import VERSION as RULE_FIRST_VERSION

    bridge, state = _prepare_isolated_batch(tmp_path)
    state["model_solution_judgment"] = True
    state["rule_first_version"] = RULE_FIRST_VERSION
    state["require_query_verification"] = True
    bridge.save(state)

    headless = wh.WorkBuddyHeadless({"enabled": True, "mode": "headless"})
    for item in state["items"]:
        prior_item = {
            "key": "prior-" + item["key"][:8],
            "status": "saved",
            "input": dict(item["input"], _erp_record_id="prior-" + item["input"]["_erp_record_id"], 序号="0"),
            "result": {
                "记录ID": "prior-" + item["key"][:8],
                "物化特性类别": "普通类",
                "判断依据": '身份核验：{"status":"input_only","reason":"已知普通试剂","source_url":"","searched":false,"verification_basis":"model_knowledge"}\n规则：普通类',
            },
        }
        group_key = (state["rules_sha256"], classification_key(item["input"]))
        headless._judged_groups[group_key] = (prior_item, prior_item["result"], ())

    called_repair = []
    monkeypatch.setattr(wh, "preflight", lambda *_: "")
    monkeypatch.setattr(headless, "_run_process", lambda *_, **__: (_ for _ in ()).throw(AssertionError("should not invoke CLI")))
    monkeypatch.setattr(wh, "complete_evidence",
                        lambda _b, _s, rows, _t, _q, **_kw: (called_repair.append(_kw.get("skip_repair_keys")), (rows, {"evidence_repair_count": 0}))[1])
    monkeypatch.setattr("workbuddy_decision.engine_for", lambda *_: None)
    headless.execute_batch(bridge, state)
    assert called_repair == [{item["key"] for item in state["items"]}]
    judgments = json.loads((bridge.batch_path(state) / "judgments.json").read_text(encoding="utf-8"))
    assert len(judgments) == len(state["items"])
    assert all(j["物化特性类别"] == "普通类" for j in judgments)
