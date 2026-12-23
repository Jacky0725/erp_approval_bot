"""Task-scoped CodeBuddy rule prefix. Never persist a business prompt in the parent."""
from __future__ import annotations

import hashlib
import json
import secrets
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path

from workbuddy_rules import build_sections


def execution_text(payload: bytes, relaxed: bool) -> str:
    """Keep source row numbers, conditions and provenance. Filter only known exclusions."""
    result = []
    fallback = None
    columns = {}
    for part in build_sections(payload):
        title, _, *lines = part.splitlines()
        sheet = title.split(" ", 1)[1]
        result.append(title)
        for line in lines:
            number, data = line.split(" ", 1)
            cells = json.loads(data)
            if number == "1":
                columns[sheet] = cells.index("enabled")
            elif columns[sheet] >= len(cells) or str(cells[columns[sheet]]).strip().lower() not in {"1", "true", "yes", "on", "y"}:
                continue
            elif sheet == "rules" and (str(cells[0]).startswith("LEGACY-SAC-") or
                                       cells[0] == "BUS-NOR-CLEAR-NAME-NO-EVIDENCE-001"):
                continue
            elif sheet == "notes" and cells[0] == "NOTE-IRR-DEF-002" and cells[1] == fallback:
                continue
            if sheet == "notes" and cells[0] == "NOTE-TOX-FALLBACK-001":
                fallback = cells[1]
            result.append(line)
    if relaxed:
        result.append("无有效 ERP CAS 的候选共同类别适用本批无头简化协议，严格核验的目录要求仅适用于严格模式。")
    result.append("物质族已明确、仅具体品种或浓度未知时按已启用族规则判定。未知氨基酸按氨基酸规则，优先于泛称未知。")
    return "\n".join(result)


@dataclass(frozen=True)
class Prefix:
    text: str
    proof: str
    digest: str
    session_id: str = ""


class RuleSession:
    """One immutable parent per run. Each request forks, including evidence repairs."""
    def __init__(self):
        self.lock = threading.Lock()
        self.parent = None
        self.view = None
        self.disabled = False
        self.failure = None
        self.temp = None

    def close(self):
        if self.temp:
            self.temp.cleanup()
            self.temp = None

    def prepare(self, mode, state, batch, command, run, timeout, callbacks):
        from workbuddy_headless import HeadlessError, _extract_result_envelope, classify_cli_error

        raw = (batch / "rules.xlsx").read_bytes()
        if hashlib.sha256(raw).hexdigest() != state["rules_sha256"]:
            raise HeadlessError("规则快照已变化，禁止复用。", code="protocol_error")
        relaxed = state.get("require_query_verification") is False
        models = tuple(command[command.index(flag) + 1] if flag in command else ""
                       for flag in ("--model", "--fallback-model"))
        key = (state["rules_sha256"], relaxed, tuple(command[:2]), models,
               state.get("rule_first_version"), state.get("identity_policy_version"))
        with self.lock:
            if self.failure:
                raise HeadlessError("规则会话不可用，已停止派发。", code=self.failure)
            if self.disabled:
                return None
            if mode == "fork" and self.parent and self.parent[0] == key:
                return self.parent[1]
            if not self.view or self.view[0] != key:
                self.view = key, execution_text(raw, relaxed)
            text = self.view[1]
            digest = hashlib.sha256(text.encode()).hexdigest()
            left, right = secrets.token_hex(6), secrets.token_hex(6)
            text = f"源规则 {key[0]}，首标记 {left}\n{text}\n尾标记 {right}"
            if mode == "inline":
                return Prefix(text, left + right, digest)
            if mode != "fork":
                raise ValueError("不支持的规则加载方式")
            if not self.temp:
                self.temp = tempfile.TemporaryDirectory(prefix="codebuddy-rules-")
            session = str(uuid.uuid4())
            # The seed has no --add-dir, business items or web tools.
            seed = [*command[:2], "-p", "--output-format", "json", "--tools", "",
                    "--strict-mcp-config", "--session-id", session]
            for flag in ("--model", "--fallback-model"):
                if flag in command:
                    seed.extend([flag, command[command.index(flag) + 1]])
            self.failure = "process_failed"  # Block queued jobs if seed initialization is interrupted.
            out, err, code = run(seed, cwd=Path(self.temp.name), timeout_seconds=timeout,
                                 stdin_text=text + "\n仅记住全部规则并回复 READY，不输出首尾标记。",
                                 **callbacks)
            try:
                env = _extract_result_envelope(out) if out.strip() else {}
            except HeadlessError:
                env = {}
            failure = classify_cli_error(str(env.get("result", "")) + err)
            if failure in {"auth_failed", "rate_limited"}:
                self.failure = failure
                raise HeadlessError("规则会话认证失败或触发限流，暂停派发。", code=failure)
            self.failure = None
            if (code or env.get("is_error") or env.get("session_id") != session
                    or str(env.get("result", "")).strip() != "READY"):
                self.disabled = True
                print("[workbuddy] 规则母会话未确认，本次任务回退到逐批读取。", flush=True)
                return None
            prefix = Prefix("", left + right, digest, session)
            self.parent = key, prefix
            return prefix


def scoped_request(prefix, command, prompt):
    """Require both random markers from the parent, never include them in a fork prompt."""
    cmd = list(command)
    if prefix.session_id:
        cmd.extend(["--resume", prefix.session_id, "--fork-session"])
    if "--json-schema" in cmd:
        index = cmd.index("--json-schema") + 1
        schema = json.loads(cmd[index])
        schema["properties"]["rules_proof"] = {"type": "string"}
        schema["required"].append("rules_proof")
        cmd[index] = json.dumps(schema, ensure_ascii=False)
    lines = prompt.splitlines()
    index = next(i for i, line in enumerate(lines) if line.startswith("规则目录："))
    lines[index] = "使用已提供的规则，顶层 JSON 必须额外包含 rules_proof，值为首标记和尾标记依次拼接，无分隔符。"
    return cmd, prefix.text + "\n" + "\n".join(lines)
