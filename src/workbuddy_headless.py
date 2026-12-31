"""Read-only headless CodeBuddy CLI adapter for WorkBuddy reagent batches.

This module isolates headless CLI execution from ``workbuddy_desktop.py`` and
``workbuddy_recovery.py``. The CLI process is restricted to read-only/search
tools (no Write/Bash/PowerShell); all JSON validation, digest freezing, and
atomic Excel publication are performed locally by Python.
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from task_control import SafeStop, checkpoint
from workbuddy_result_writer import JUDGMENTS_NAME, parse_judgments, publish_result, valid_basis
from workbuddy_rules import verify_compact
from workbuddy_identity import IDENTITY_INSTRUCTIONS
from workbuddy_evidence import complete_evidence, initial_checkpoint, web_trace


DEFAULT_HEADLESS_TOOLS = "Read,WebSearch,WebFetch,StructuredOutput"
DEFAULT_HEADLESS_TOOLS_PLAIN = "Read,WebSearch,WebFetch"
ALLOWED_HEADLESS_TOOLS = frozenset({"Read", "WebSearch", "WebFetch", "StructuredOutput"})
DEFAULT_TIMEOUT_SECONDS = 900
DEFAULT_POLL_INTERVAL_SECONDS = 0.25
MAX_CLI_OUTPUT_BYTES = 16 * 1024 * 1024
MAX_MODEL_NAME_LENGTH = 128

AUTH_ERROR_RE = re.compile(
    r"(not logged in|unauthorized|authentication|invalid api key|token expired|login required|未登录|登录已过期|鉴权失败|认证失败|401)",
    re.IGNORECASE,
)
RATE_LIMIT_RE = re.compile(
    r"(rate limit|too many requests|quota exceeded|overloaded|限流|额度不足|频率超限|429)",
    re.IGNORECASE,
)
PERMISSION_DENIED_RE = re.compile(
    r"(permission denied|tool was denied|denied because|requires permission|not allowed|权限被拒|被拒绝|拒绝访问|无法读取)",
    re.IGNORECASE,
)
UNRESOLVED_CATEGORIES = frozenset({"", "需人工复核", "无法判定", "证据不足"})


class HeadlessError(RuntimeError):
    """Structured error raised by the headless CodeBuddy CLI adapter."""

    def __init__(self, message: str, *, code: str = "process_failed", metadata: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.metadata = dict(metadata or {})


class BatchResponseError(HeadlessError):
    """A single read-only batch failed before publishing results."""


@dataclass(frozen=True)
class HeadlessCliPaths:
    node_executable: Path
    cli_script: Path
    credentials_dir: Path


def headless_settings(workbuddy_config: dict[str, Any] | None) -> dict[str, Any]:
    raw = (workbuddy_config or {}).get("headless")
    return dict(raw) if isinstance(raw, dict) else {}


def workbuddy_dispatch_mode(workbuddy_config: dict[str, Any] | None) -> str:
    mode = str((workbuddy_config or {}).get("dispatch_mode") or "desktop").strip().lower()
    return "headless" if mode == "headless" else "desktop"


def workbuddy_mode_enabled(workbuddy_config: dict[str, Any] | None) -> bool:
    """Unified WorkBuddy mode availability check across UI, DingTalk, scheduler, and loop."""
    cfg = workbuddy_config or {}
    if workbuddy_dispatch_mode(cfg) == "headless":
        return bool(headless_settings(cfg).get("enabled", False))
    return bool(cfg.get("desktop_enabled", False))


def workbuddy_headless_auto_pass_allowed(workbuddy_config: dict[str, Any] | None) -> bool:
    """Headless mode keeps WorkBuddyAutoPass opt-in until separately accepted."""
    return bool(headless_settings(workbuddy_config).get("auto_pass_enabled", False))


def validate_model_name(value: Any, *, field_label: str = "无头模型") -> str:
    model = str(value or "").strip()
    if not model:
        return ""
    if (
        len(model) > MAX_MODEL_NAME_LENGTH
        or model.startswith("-")
        or any(ord(ch) < 32 or ch in "\r\n\0" for ch in model)
        or any(ch.isspace() for ch in model)
    ):
        raise HeadlessError(
            f"{field_label}名称无效：不能以 '-' 开头、包含空白或控制字符，且长度不超过 {MAX_MODEL_NAME_LENGTH}。",
            code="config_error",
        )
    return model


def validate_headless_tools(tools_raw: str, *, use_json_schema: bool) -> str:
    if not tools_raw.strip():
        return DEFAULT_HEADLESS_TOOLS if use_json_schema else DEFAULT_HEADLESS_TOOLS_PLAIN
    parsed = [part.strip() for part in tools_raw.split(",") if part.strip()]
    disallowed = [tool for tool in parsed if tool not in ALLOWED_HEADLESS_TOOLS]
    if disallowed:
        raise HeadlessError(
            f"无头模式仅允许只读/检索工具（{', '.join(sorted(ALLOWED_HEADLESS_TOOLS))}），禁止配置：{', '.join(disallowed)}。",
            code="config_error",
        )
    deduped = list(dict.fromkeys(parsed))
    if use_json_schema and "StructuredOutput" not in deduped:
        deduped.append("StructuredOutput")
    elif not use_json_schema:
        deduped = [tool for tool in deduped if tool != "StructuredOutput"]
    return ",".join(deduped)


def recover_frozen_headless_result(bridge: Any, state: dict[str, Any]) -> bool:
    """Republish result.xlsx from a previously frozen judgments.json after a crash."""
    batch_dir = bridge.batch_path(state)
    judgments_path = batch_dir / JUDGMENTS_NAME
    frozen_digest = str(state.get("judgments_sha256") or "").strip()
    if not frozen_digest or not judgments_path.is_file():
        return False
    if judgments_path.resolve() != judgments_path:
        raise HeadlessError("恢复时发现已冻结的判定文件路径越界，禁止发布结果。", code="protocol_error")
    payload = judgments_path.read_bytes()
    actual_digest = hashlib.sha256(payload).hexdigest()
    if actual_digest != frozen_digest:
        raise HeadlessError("恢复时发现已冻结的判定文件摘要不匹配，保留现场并停止。", code="protocol_error")
    rules_path = batch_dir / "rules.xlsx"
    if not rules_path.is_file() or hashlib.sha256(rules_path.read_bytes()).hexdigest() != state["rules_sha256"]:
        raise HeadlessError("本批规则快照缺失或已被修改，禁止恢复发布结果。", code="protocol_error")
    if state.get("compact_rules_sha256"):
        verify_compact(batch_dir, state["rules_sha256"], state["compact_rules_sha256"])
    expected_ids = {str(item["key"]) for item in state["items"]}
    parse_judgments(payload, expected_ids)
    publish_result(batch_dir, judgments_payload=payload)
    return True


def _default_cli_script_candidates() -> list[Path]:
    candidates: list[Path] = []
    appdata = os.getenv("APPDATA", "").strip()
    if appdata:
        candidates.append(
            Path(appdata) / "npm" / "node_modules" / "@tencent-ai" / "codebuddy-code" / "bin" / "codebuddy"
        )
    npm_prefix = os.getenv("NPM_CONFIG_PREFIX", "").strip()
    if npm_prefix:
        candidates.append(
            Path(npm_prefix) / "node_modules" / "@tencent-ai" / "codebuddy-code" / "bin" / "codebuddy"
        )
    home = Path.home()
    candidates.append(home / ".npm-global" / "lib" / "node_modules" / "@tencent-ai" / "codebuddy-code" / "bin" / "codebuddy")
    return candidates


def discover_headless_cli(workbuddy_config: dict[str, Any] | None = None) -> HeadlessCliPaths | None:
    cfg = headless_settings(workbuddy_config)
    configured_node = str(cfg.get("node_executable") or "").strip()
    node_path: Path | None = None
    if configured_node:
        candidate = Path(configured_node)
        if candidate.is_file():
            node_path = candidate
    else:
        found = shutil.which("node")
        if found:
            node_path = Path(found)
    if node_path is None:
        return None

    configured_cli = str(cfg.get("cli_script") or "").strip()
    cli_path: Path | None = None
    if configured_cli:
        candidate = Path(configured_cli)
        if candidate.is_file():
            cli_path = candidate
    else:
        for candidate in _default_cli_script_candidates():
            if candidate.is_file():
                cli_path = candidate
                break
    if cli_path is None:
        return None

    creds_dir = Path(str(cfg.get("credentials_dir") or "").strip() or (Path.home() / ".codebuddy"))
    return HeadlessCliPaths(node_executable=node_path, cli_script=cli_path, credentials_dir=creds_dir)


def preflight(workbuddy_config: dict[str, Any] | None = None) -> str:
    """Perform local dependency checks without invoking the model."""
    paths = discover_headless_cli(workbuddy_config)
    if paths is None:
        return "未找到 Node.js 或全局 @tencent-ai/codebuddy-code CLI 脚本"
    if not paths.credentials_dir.exists():
        return f"未检测到 CodeBuddy 登录目录（{paths.credentials_dir}），请先在终端执行 codebuddy.cmd 登录"
    return ""


def build_headless_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "batch_id": {"type": "string"},
            "judgments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "记录ID": {"type": "string"},
                        "物化特性类别": {"type": "string"},
                        "判断依据": {"type": "string"},
                    },
                    "required": ["记录ID", "物化特性类别", "判断依据"],
                },
            },
        },
        "required": ["batch_id", "judgments"],
    }


def sanitize_headless_instructions(instructions_text: str) -> str:
    """Keep rule/classification principles while removing conflicting file-delivery clauses."""
    kept: list[str] = []
    for raw_line in (instructions_text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^[34]\.\s*WB-(EXCEL|JSON)-v1", line, re.IGNORECASE):
            continue
        kept.append(line)
    return "\n".join(kept)


def model_record_ids(state: dict[str, Any]) -> dict[str, str]:
    return {f"R{index:02d}": str(item["key"]) for index, item in enumerate(state["items"], 1)}


def build_headless_prompt(
    state: dict[str, Any],
    batch_dir: Path,
    *,
    instructions_text: str = "",
    use_json_schema: bool = True,
) -> str:
    batch_id = str(state["batch_id"])
    rules_sha256 = str(state.get("rules_sha256") or "")
    from workbuddy_aqueous import decision_metadata, formulation_spec

    items_payload = []
    for short_id, item in zip(model_record_ids(state), state["items"], strict=True):
        inp = item["input"]
        entry = {
            "记录ID": short_id,
            "试剂清单号": str(inp.get("试剂清单号") or ""),
            "试剂名称": str(inp.get("试剂名称") or ""),
            "CAS号": str(inp.get("CAS号") or ""),
        }
        spec = formulation_spec(inp)
        if spec:
            entry["规格"] = spec
        description = decision_metadata(inp.get("desc"))
        if description:
            entry["desc"] = description
        reagent_type = decision_metadata(inp.get("type"))
        if reagent_type:
            entry["type"] = reagent_type
        if item.get("identity_evidence"):
            entry["本地身份核验"] = item["identity_evidence"]
        if item.get("name_rule_plan"):
            entry["本地名称规则预判"] = item["name_rule_plan"]
        if item.get("name_search_hints"):
            entry["名称搜索候选"] = item["name_search_hints"]
        if item.get("aqueous_plan"):
            plan = item["aqueous_plan"]
            hint = {key: plan[key] for key in ("solute", "formulation_basis", "concentrations", "pure") if key in plan}
            if hint:
                entry["本地水溶液依据"] = hint
        if item.get("component_hint"):
            entry["已知组分资料（不推断溶剂）"] = item["component_hint"]
        if item.get("named_pure_plan"):
            entry["本地纯品依据"] = item["named_pure_plan"]["pure"]
        if item.get("aqueous_candidate_requested"):
            entry["请从原名提取溶质候选"] = True
        if item.get("nonwater_solvent"):
            entry["ERP标注的非水溶剂"] = item["nonwater_solvent"]
        if item.get("existing_peer_category"):
            entry["同清单相同试剂的ERP现有类别"] = item["existing_peer_category"]
        items_payload.append(entry)
    items_json = json.dumps(items_payload, ensure_ascii=False, indent=2)
    header = sanitize_headless_instructions(instructions_text)
    if state.get("require_query_verification") is False:
        header = re.sub(r"允许category_consensus例外：[^\n]*", "", header)
    header += ("\n仅执行启用且适用于本模式的规则。类别优先级以 categories 为准。"
               "未说明品种、浓度、纯度或规格不代表身份未知。未知氨基酸、未知浓度氨基酸按"
               "BUS-NOR-AMINO-ACID-001 判普通类，其他已明确且有正式物质族规则的名称同理。"
               "疑似、衍生物、未明组分不可套用。浓度专项及更高优先级命中仍优先。")
    parts = [header] if header else []
    rules_line = (
        f"规则目录：{batch_dir / 'rules_compact'}（先读取 manifest.json 核对源规则 SHA-256 为 {rules_sha256}，"
        "再按编号逐段完整读取所有 part 文本；不要读/写任何 Excel，不要写任何文件，不要运行终端或脚本）。"
        if rules_sha256
        else f"规则目录：{batch_dir / 'rules_compact'}（请完整读取 manifest.json 及所有分段文本；不要写任何文件，不要运行终端或脚本）。"
    )
    output_line = (
        "最终仅通过 StructuredOutput 返回 JSON 对象：{\"batch_id\": \"...\", \"judgments\": [{\"记录ID\": \"...\", \"物化特性类别\": \"...\", \"判断依据\": \"...\"}]}。"
        if use_json_schema
        else "最终仅输出纯 JSON 对象（不要包含其他文字或代码块）：{\"batch_id\": \"...\", \"judgments\": [{\"记录ID\": \"...\", \"物化特性类别\": \"...\", \"判断依据\": \"...\"}]}。"
    )
    parts.append(
        "\n".join([
            "【无头只读结构化判定模式】",
            f"批次ID：{batch_id}",
            rules_line,
            f"本批待判定试剂列表（共 {len(items_payload)} 条）：",
            items_json,
            "",
            "请严格按本批规则逐条独立判定，原样返回每条记录的批内短编号（如 R01）作为记录ID，不得遗漏、重复或改写。",
            ("本批暂不要求查询核验。可用规则、ERP输入、已核验本地资料或模型知识判定；"
             "常见物质无需搜索。生僻名称、身份歧义或缺关键物化数据时按需用WebSearch/WebFetch查可靠资料，"
             "只查询公开物质名称或CAS，不发送清单、内部编号和规则。按原协议在判断依据首行输出 身份核验：+ 单行JSON。"
             "实际查证成功时填status=verified、searched=true、source_url、verified_name、verified_cas、reason，勿虚构数据。"
             "仅用ERP输入或模型知识时填status=input_only、searched=false、source_url为空、"
             "verification_basis只填erp_input或model_knowledge之一，二者兼用填model_knowledge，提供reason，verified_name和verified_cas留空。"
             "不可虚构来源或声称身份已确认。身份存疑、无法分类时按原规则处理。"
             if state.get("require_query_verification") is False else IDENTITY_INSTRUCTIONS),
            "同一清单内原名、CAS 和配方信息相同的重复试剂须给出一致类别。",
            "按完整名称、CAS和标签主动辨别同音、形近、漏字、多字及多处错字（如硫带乙酰铵疑为硫代乙酰胺）。"
            "候选只作提示，不机械替换胺/氨/铵，不改变盐型、水合态、配方或浓度。"
            "仅有错字时在身份JSON增加spelling_correction字段（纠正后的完整名称字符串），reason说明原名及依据。"
            "疑似错字时先复用已有独立证据，证据不足须在本轮检索原名、纠正名和CAS，核实后再判定。"
            "不得仅凭模型知识确认纠错。名称与有效ERP CAS冲突时按CAS核实和判定，忽略冲突名称。",
            ("无有效ERP CAS且身份存在歧义，列出全部合理候选并依据本批规则分别判定。类别一致采用共同类别，不一致归未知类。"
               "使用status=category_consensus，candidate_scope={basis:identity_alternatives,complete:true}，"
               "candidates逐项给出category,rule_ids,all_rules_checked=true；名称、CAS和来源仅按实际掌握情况提供，"
               "searched如实填写。不声称已确认身份，不选定单一CAS。"
               "说明如何穷尽合理候选，注意数字/位次缺失、错字及反向编号等价，勿把同物异名当不同候选。"
               "不能限定范围时归未知类，不用示例子集推断共同类别。"
               if state.get("require_query_verification") is False else
            "无有效CAS且错字多解或来源身份不一致，逐项核实合理候选。类别一致采用共同类别，不一致归未知类。"
            "使用status=category_consensus，searched=true，candidate_scope={basis:identity_alternatives,complete:true}，"
            "candidates逐项给出name,cas,category,rule_ids,source_url,all_rules_checked=true，引用真实来源，不选定单一CAS。"),
            "只有本条提供已核验本地身份时才能引用local_identity，纯品资料不能冒充该字段。"
            "有真实来源时提供对应verified_name、verified_cas和来源，禁止把猜测当核实结果。",
            "同清单相同试剂的ERP现有类别是复核参考，若结果不同，优先核对原类别对应的规则和证据并说明差异，禁止照抄。"
            "命中易燃液体仍须核对更高优先级规则，尤其经口急毒数据的单位、途径和最低有效值，"
            "以及短链取代二胺是否符合LEGACY-ODO-0054的结构条件，不能仅看名称关键词。复用已有资料，避免重复搜索。"
            "local_name_rule、local_aqueous_rule 和 local_named_pure_rule 仅由程序生成，模型不得填写这些 source_ref。",
            "每条 判断依据 须完整写明适用规则及事实来源（模型知识如实标注）。",
            "首行身份核验必须是单行完整 JSON 对象并以 } 结束，不得加入占位符、注释或省略号。"
            "逐条核对全部短编号，即使查不到资料也须返回该条复核记录。",
            "按本批 BUS-AQUEOUS-PURE-001：单一已确认溶质的水溶液按该溶质纯品项目类别判定，硫酸、硝酸、高氯酸等浓度专项规则优先，其他已确认危险组分按类别优先级比较。注明采用的纯品依据及原始浓度。",
            "名称尾部括号中的纯度或最低含量（如 99%、70%+）不表示水溶液。明确标注非水溶剂时执行 BUS-MIXTURE-SOLVENT-001，"
            "优先成品 SDS 或闪点，缺少时按主要溶剂体系及可靠资料判定，并比较已确认的其他危险类别；不要把纯品或水溶液类别套到该成品。",
            ("自主区分纯度、含量、水溶性、溶剂和多组分配方。百分比或溶液字样不能证明水为溶剂。"
             "结合原名、别名、盐型及已核验资料直接给出类别和依据。"
             + ("已核实身份但关键证据不足时程序最多补查一次。" if state.get("targeted_evidence_repair") else "程序不再补查。")
             + "仅当身份或配方确实无法确认时按未知类规则写明原因；查询失败不得用未知类兜底。"
             "关键身份或成分不足以判定时保留复核，不得缺证默认普通类。"
             if state.get("model_solution_judgment") else
             "本地溶质仅是提示，复用已给出的纯品资料。缺证时由程序按可靠CAS或标准溶质名称定向补查。"),
            output_line,
        ])
    )
    if state.get("rule_first_version"):
        from workbuddy_decision import INSTRUCTIONS as RULE_FIRST_INSTRUCTIONS
        parts.append(RULE_FIRST_INSTRUCTIONS)
    if any(item.get("aqueous_candidate_requested") for item in state["items"]):
        parts.append("仅对标记‘请从原名提取溶质候选’的记录，若能识别，在判断依据首行的身份核验 JSON 增加 "
                     'aqueous_candidate:{"name_fragment":"ERP原名中原样出现的单一溶质片段",'
                     '"solvent":"水、其他溶剂或空字符串","other_components":[]}。'
                     "额外组分如实列出，不能推断厂商配方。程序负责定向查证，无需为此额外查询或调用模型。")
    return "\n\n".join(parts)


def classify_cli_error(text: str) -> str:
    if AUTH_ERROR_RE.search(text or ""):
        return "auth_failed"
    if RATE_LIMIT_RE.search(text or ""):
        return "rate_limited"
    return "process_failed"


def _check_empty_output(raw_stdout: str, raw_stderr: str) -> None:
    # Some CLI versions exit zero after reporting an HTTP error only to stderr.
    # Keep proxy addresses and authentication diagnostics out of user logs.
    if not raw_stdout.strip() and raw_stderr.strip():
        code = classify_cli_error(raw_stderr)
        if code == "auth_failed":
            raise HeadlessError("CodeBuddy 认证失败，请在本机执行 codebuddy.cmd 并使用 /login 重新登录。", code=code)
        if code == "rate_limited":
            raise HeadlessError("CodeBuddy 触发限流或额度限制。", code=code)


def _parse_cli_events(raw_stdout: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    text = (raw_stdout or "").strip()
    if not text:
        raise HeadlessError("CodeBuddy 无头 CLI 未返回任何输出。", code="protocol_error")
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as error:
        raise HeadlessError(f"CodeBuddy 无头 CLI 输出不是合法 JSON：{error}", code="protocol_error") from error
    if isinstance(parsed, dict):
        return [parsed], parsed
    if isinstance(parsed, list) and parsed:
        events = [ev for ev in parsed if isinstance(ev, dict)]
        for event in reversed(events):
            if event.get("type") == "result" or "structured_output" in event:
                return events, event
        if events:
            return events, events[-1]
    raise HeadlessError("CodeBuddy 无头 CLI 输出缺少结果事件。", code="protocol_error")


def _extract_result_envelope(raw_stdout: str) -> dict[str, Any]:
    _, envelope = _parse_cli_events(raw_stdout)
    return envelope


def _tool_output_text(output: Any) -> str:
    if isinstance(output, str):
        return output
    if isinstance(output, dict):
        parts: list[str] = []
        for key in ("text", "content", "error", "message"):
            val = output.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
        return "\n".join(parts)
    return ""


def _inspect_read_events(events: list[dict[str, Any]], expected_rules_sha256: str = "") -> dict[str, Any]:
    read_completed = 0
    read_failed = 0
    rules_sha_observed = False
    sha_needle = expected_rules_sha256.strip().lower()
    for event in events:
        if event.get("type") != "function_call_result":
            continue
        if str(event.get("name") or "").strip() != "Read":
            continue
        status = str(event.get("status") or "").strip().lower()
        out_text = _tool_output_text(event.get("output"))
        if status == "completed" and not PERMISSION_DENIED_RE.search(out_text):
            read_completed += 1
            if sha_needle and sha_needle in out_text.lower():
                rules_sha_observed = True
        else:
            read_failed += 1
    return {
        "read_completed_count": read_completed,
        "read_failed_count": read_failed,
        "rules_sha_observed": rules_sha_observed,
    }


def _extract_structured_payload(envelope: dict[str, Any]) -> dict[str, Any]:
    structured = envelope.get("structured_output")
    if isinstance(structured, dict):
        return structured
    result_text = str(envelope.get("result") or "").strip()
    if not result_text:
        raise HeadlessError("CodeBuddy 无头 CLI 未返回结构化判定内容。", code="protocol_error")
    if result_text.startswith("```"):
        lines = result_text.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            result_text = "\n".join(lines[1:-1]).strip()
    decoder = json.JSONDecoder()
    first_dict: dict[str, Any] | None = None
    index = 0
    while True:
        brace = result_text.find("{", index)
        if brace == -1:
            break
        try:
            candidate, end = decoder.raw_decode(result_text, brace)
        except json.JSONDecodeError:
            index = brace + 1
            continue
        if isinstance(candidate, dict):
            if "batch_id" in candidate and "judgments" in candidate:
                return candidate
            if first_dict is None:
                first_dict = candidate
        index = end
    if first_dict is not None:
        return first_dict
    raise HeadlessError("CodeBuddy 无头 CLI 返回文本中未找到有效 JSON 对象。", code="protocol_error")


def parse_cli_output(
    raw_stdout: str,
    *,
    expected_batch_id: str,
    expected_record_ids: set[str],
    raw_stderr: str = "",
    require_rule_read: bool = False,
    expected_rules_sha256: str = "",
    rules_proof: str = "",
) -> tuple[list[dict[str, str]], dict[str, Any]]:
    """Independently validate CLI envelope, rule-read evidence, batch_id, and complete record set."""
    _check_empty_output(raw_stdout, raw_stderr)
    events, envelope = _parse_cli_events(raw_stdout)
    read_stats = _inspect_read_events(events, expected_rules_sha256=expected_rules_sha256)
    metadata = {
        "subtype": str(envelope.get("subtype") or ""),
        "is_error": bool(envelope.get("is_error")),
        "duration_ms": envelope.get("duration_ms"),
        "num_turns": envelope.get("num_turns"),
        "permission_denials_count": len(envelope.get("permission_denials") or []),
        **read_stats,
    }
    if envelope.get("is_error"):
        detail = str(envelope.get("result") or raw_stderr or "CodeBuddy CLI 返回错误").strip()
        code = classify_cli_error(detail)
        if code == "auth_failed":
            raise HeadlessError(
                "CodeBuddy 登录态已失效，请在终端执行 codebuddy.cmd 重新登录后重试。",
                code=code,
                metadata=metadata,
            )
        if code == "rate_limited":
            raise HeadlessError(f"CodeBuddy 触发限流或额度限制：{detail[:200]}", code=code, metadata=metadata)
        raise HeadlessError(f"CodeBuddy 无头执行失败：{detail[:200]}", code=code, metadata=metadata)

    if read_stats["read_failed_count"] > 0 and read_stats["read_completed_count"] == 0:
        raise HeadlessError(
            "CodeBuddy 无头 CLI 读取规则文件被拒绝或失败，已中止本批导入。",
            code="permission_denied",
            metadata=metadata,
        )
    if require_rule_read:
        if read_stats["read_completed_count"] == 0 or (
            expected_rules_sha256.strip() and not read_stats["rules_sha_observed"]
        ):
            raise HeadlessError(
                "CodeBuddy 无头 CLI 未成功读取本批 rules_compact 规则清单（未观测到源规则 SHA-256），拒绝采纳判定结果。",
                code="permission_denied",
                metadata=metadata,
            )

    payload = _extract_structured_payload(envelope)
    if rules_proof and payload.get("rules_proof") != rules_proof:
        raise HeadlessError("未验证规则首尾标记，拒绝采纳本批结果。", code="permission_denied")
    actual_batch_id = str(payload.get("batch_id") or "").strip()
    if actual_batch_id != expected_batch_id:
        raise HeadlessError(
            f"无头返回批次ID不匹配：期望 {expected_batch_id}，实际 {actual_batch_id or '<空>'}。",
            code="protocol_error",
            metadata=metadata,
        )
    judgments = payload.get("judgments")
    if not isinstance(judgments, list) or not judgments:
        raise HeadlessError("无头返回缺少 judgments 列表或列表为空。", code="protocol_error", metadata=metadata)

    normalized: list[dict[str, str]] = []
    seen: set[str] = set()
    for row in judgments:
        if not isinstance(row, dict):
            raise HeadlessError("无头返回包含非对象条目。", code="protocol_error", metadata=metadata)
        record_id = str(row.get("记录ID") or "").strip()
        category = str(row.get("物化特性类别") or "").strip()
        reason = str(row.get("判断依据") or "").strip()
        if not record_id or not category or not reason:
            raise HeadlessError("无头返回存在空记录ID、空类别或空判断依据。", code="protocol_error", metadata=metadata)
        if not valid_basis(reason):
            raise HeadlessError(
                f"无头返回记录 {record_id} 的判断依据为空、仅含符号或不足两个有效字符。",
                code="protocol_error",
                metadata=metadata,
            )
        if record_id in seen:
            raise HeadlessError(f"无头返回包含重复记录ID：{record_id}。", code="protocol_error", metadata=metadata)
        if record_id not in expected_record_ids:
            raise HeadlessError(f"无头返回包含跨批或未知记录ID：{record_id}。", code="protocol_error", metadata=metadata)
        seen.add(record_id)
        normalized.append({"记录ID": record_id, "物化特性类别": category, "判断依据": reason})

    missing = expected_record_ids - seen
    if missing:
        raise HeadlessError(
            f"无头返回遗漏 {len(missing)} 条记录（疑似截断）。",
            code="protocol_error",
            metadata=metadata,
        )
    if (
        normalized
        and all(row["物化特性类别"] in UNRESOLVED_CATEGORIES for row in normalized)
        and all(
            "read" in row["判断依据"].lower() and PERMISSION_DENIED_RE.search(row["判断依据"])
            for row in normalized
        )
    ):
        raise HeadlessError(
            "CodeBuddy 无头 CLI 全部条目因 Read 权限被拒无法读取规则而未判定，已中止本批导入。",
            code="permission_denied",
            metadata=metadata,
        )
    return normalized, metadata


def terminate_process_tree(proc: subprocess.Popen[str]) -> None:
    """Terminate the CLI child process and any descendants cleanly."""
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass
    try:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=3)
    except Exception:
        try:
            proc.kill()
            proc.wait(timeout=3)
        except Exception:
            pass


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        with tmp.open("wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def freeze_and_publish_headless_result(
    bridge: Any,
    state: dict[str, Any],
    judgments: list[dict[str, str]],
) -> Path:
    """Verify rule snapshot integrity, freeze judgments digest, and publish result.xlsx."""
    batch_dir = bridge.batch_path(state)
    rules_path = batch_dir / "rules.xlsx"
    if not rules_path.is_file() or hashlib.sha256(rules_path.read_bytes()).hexdigest() != state["rules_sha256"]:
        raise HeadlessError("本批规则快照缺失或已被修改，禁止发布结果。", code="protocol_error")
    if state.get("compact_rules_sha256"):
        verify_compact(batch_dir, state["rules_sha256"], state["compact_rules_sha256"])

    payload = json.dumps(judgments, ensure_ascii=False, indent=2).encode("utf-8")
    expected_ids = {str(item["key"]) for item in state["items"]}
    parse_judgments(payload, expected_ids)

    digest = hashlib.sha256(payload).hexdigest()
    if state.get("judgments_sha256", digest) != digest:
        raise HeadlessError("判定结果在冻结后发生变化，保留现场并停止。", code="protocol_error")

    _atomic_write_bytes(batch_dir / JUDGMENTS_NAME, payload)
    state["judgments_sha256"] = digest
    bridge.save(state)
    publish_result(batch_dir, judgments_payload=payload)
    return batch_dir / "result.xlsx"


def _pid_is_alive(pid: int) -> bool:
    """Fail-closed check for whether a previously spawned headless node PID is still alive."""
    if not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
        kernel.WaitForSingleObject.restype = wintypes.DWORD
        kernel.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
        )
        kernel.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)

        synchronize = 0x00100000
        query_limited = 0x1000
        handle = kernel.OpenProcess(synchronize | query_limited, False, pid)
        if not handle:
            err = ctypes.get_last_error()
            if err == 87:  # ERROR_INVALID_PARAMETER: process no longer exists
                return False
            handle = kernel.OpenProcess(synchronize, False, pid)
            if not handle:
                return ctypes.get_last_error() != 87
            try:
                return kernel.WaitForSingleObject(handle, 0) != 0
            finally:
                kernel.CloseHandle(handle)
        try:
            if kernel.WaitForSingleObject(handle, 0) == 0:
                return False
            buf_size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(buf_size.value)
            if kernel.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
                image_name = Path(buf.value).name.casefold()
                if image_name and image_name not in {"node.exe", "node"}:
                    return False
            return True
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _receipt_limit(row_count: int) -> int:
    """Bound retained web evidence by distinct model rows, independent of ERP duplicates."""
    return min(240000, max(80000, 8000 * row_count))


class WorkBuddyHeadless:
    """Execute WorkBuddy reagent batches via read-only CodeBuddy CLI."""

    def __init__(
        self,
        workbuddy_config: dict[str, Any] | None = None,
        *,
        popen_factory: Callable[..., subprocess.Popen[str]] = subprocess.Popen,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    ):
        self.workbuddy_config = dict(workbuddy_config or {})
        self.config = headless_settings(self.workbuddy_config)
        self._popen = popen_factory
        # Lifetime is one approval loop. Only reuse after ERP confirmed the prior row.
        from workbuddy_session import RuleSession
        self.rule_session = RuleSession()
        self._judged_groups = {}
        self._poll_interval = max(0.05, float(poll_interval_seconds))

    def build_command(self, paths: HeadlessCliPaths, batch_dir: Path, *, use_json_schema: bool = True) -> list[str]:
        configured_tools = validate_headless_tools(
            str(self.config.get("tools") or ""),
            use_json_schema=use_json_schema,
        )

        tool_list = [tool for tool in configured_tools.split(",") if tool]
        command = [
            str(paths.node_executable),
            str(paths.cli_script),
            "-p",
            "--output-format",
            "json",
            "--tools",
            configured_tools,
            "--strict-mcp-config",
            "--no-session-persistence",
            "--add-dir",
            str(batch_dir),
        ]
        # CodeBuddy CLI requires repeated --allowedTools flags (not a single comma string)
        # to pre-authorize Read across --add-dir when cwd is an isolated temp directory.
        for tool in tool_list:
            command.extend(["--allowedTools", tool])
        if use_json_schema:
            command.extend(["--json-schema", json.dumps(build_headless_schema(), ensure_ascii=False)])
        model = validate_model_name(self.config.get("model"), field_label="无头主模型")
        if model:
            command.extend(["--model", model])
        fallback_model = validate_model_name(self.config.get("fallback_model"), field_label="无头备用模型")
        if fallback_model:
            command.extend(["--fallback-model", fallback_model])
        return command

    def probe_auth(self, *, timeout_seconds: int = 30) -> dict[str, Any]:
        """Run a zero-business-data probe to verify live CodeBuddy authentication."""
        issue = preflight(self.workbuddy_config)
        if issue:
            raise HeadlessError(issue, code="dependency_missing")
        paths = discover_headless_cli(self.workbuddy_config)
        assert paths is not None
        command = [
            str(paths.node_executable),
            str(paths.cli_script),
            "-p",
            "--output-format",
            "json",
            "--tools",
            "",
            "--strict-mcp-config",
            "--no-session-persistence",
        ]
        with tempfile.TemporaryDirectory(prefix="codebuddy-probe-cwd-") as isolated_cwd:
            stdout_text, stderr_text, returncode = self._run_process(
                command,
                stdin_text="Reply with OK only.",
                cwd=Path(isolated_cwd),
                timeout_seconds=timeout_seconds,
                on_pid=None,
                on_exit=None,
                check_stop=None,
                batch_id="",
            )
        _check_empty_output(stdout_text, stderr_text)
        if returncode != 0 and not stdout_text.strip():
            detail = (stderr_text or f"CLI exited with code {returncode}").strip()
            raise HeadlessError(detail[:200], code=classify_cli_error(detail))
        envelope = _extract_result_envelope(stdout_text)
        if returncode != 0 or envelope.get("is_error"):
            detail = str(envelope.get("result") or stderr_text or "认证探针失败").strip()
            code = classify_cli_error(detail)
            raise HeadlessError(detail[:200], code=code)
        return {"ok": True, "duration_ms": envelope.get("duration_ms")}

    def execute_batch(
        self,
        bridge: Any,
        state: dict[str, Any],
        *,
        instructions_text: str = "",
        timeout_seconds: int | None = None,
        check_stop: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Run a single batch in read-only headless mode and atomically publish result.xlsx."""
        issue = preflight(self.workbuddy_config)
        if issue:
            raise HeadlessError(issue, code="dependency_missing")
        paths = discover_headless_cli(self.workbuddy_config)
        assert paths is not None

        old_pid = int(state.get("headless_pid") or 0)
        if old_pid and _pid_is_alive(old_pid):
            raise HeadlessError(
                f"批次 {state['batch_id']} 原无头进程（PID {old_pid}）仍在运行，禁止重复启动。",
                code="process_failed",
            )

        batch_dir = bridge.batch_path(state)
        if not (batch_dir / "rules_compact" / "manifest.json").is_file():
            raise HeadlessError("无头只读模式要求本批已生成 rules_compact 分片规则。", code="protocol_error")
        if state.get("compact_rules_sha256"):
            verify_compact(batch_dir, state["rules_sha256"], state["compact_rules_sha256"])

        use_json_schema = bool(self.config.get("use_json_schema", True))
        budget = int(timeout_seconds or self.config.get("timeout_seconds") or DEFAULT_TIMEOUT_SECONDS)
        deadline = time.monotonic() + budget
        from workbuddy_consistency import classification_key
        from workbuddy_decision import (engine_for, replay_verified_family, reusable_consensus,
                                        verified_local_row, verified_memory_row)
        parents = ({b["batch_id"]: b for b in bridge.batches()}
                   if any(i.get("rejudges") for i in state["items"]) else {})
        local_engine = (engine_for(bridge, state) if state.get("model_solution_judgment")
                        and state.get("rule_first_version") and self.config.get("reuse_verified_local") else None)
        memory_sources, history = {}, {}
        if local_engine and not state.get("evidence_model_initial_sha256") and not state.get("rule_decisions_sha256"):
            from reagent_memory import ReagentMemory
            memory_sources = ReagentMemory.from_settings(bridge.settings, bridge.root_dir).verified_batch_sources(
                [i["input"]["试剂名称"] for i in state["items"]])
        representatives, reused, groups, saved_reused = {}, {}, {}, {}
        for item in state["items"]:
            key = item["key"]
            group = classification_key(item["input"]) if state.get("model_solution_judgment") else None
            group = (state.get("rules_sha256"), group or key)
            groups[key] = group
            if item.get("rejudges"):
                # Keep an explicit review isolated from same-name peers in this run.
                group = groups[key] = (state["rules_sha256"], "review", key)
                verified = replay_verified_family(bridge, state, item, parents)
                if verified:
                    row, receipts, source_batch = verified
                    reused[group] = (item, row, receipts)
                    item["replayed_evidence_batch"] = source_batch
                    print(f"[workbuddy] 按当前规则复算已核验来源：{source_batch}。", flush=True)
                    continue
                historical = reusable_consensus(bridge, state, item, parents)
                if historical:
                    reused[group] = (item, historical, ())
                    item["reused_consensus_batch"] = item["rejudges"][0]["batch_id"]
                    continue
            if local_engine and not item.get("rejudges"):
                local = verified_local_row(local_engine, item, bridge.settings)
                if local:
                    group = groups[key] = (state["rules_sha256"], "local", key)
                    reused[group] = (item, local, ())
                    item["local_rule_replay"] = True
                    continue
            prior = self._judged_groups.get(group)
            if prior and prior[0].get("status") == "saved":
                saved_result = prior[0].get("result")
                if isinstance(saved_result, dict) and saved_result.get("物化特性类别") and saved_result.get("判断依据"):
                    preserved = {
                        "记录ID": key,
                        "物化特性类别": str(saved_result["物化特性类别"]),
                        "判断依据": str(saved_result["判断依据"]),
                    }
                    saved_reused[key] = preserved
                    reused[group] = (prior[0], preserved, prior[2])
                else:
                    reused[group] = prior
                continue
            if memory_sources and not item.get("rejudges") and group not in representatives:
                source = memory_sources.get(item["input"]["试剂名称"])
                replay = verified_memory_row(bridge, state, local_engine, item, source, history)
                if replay:
                    reused[group] = replay
                    continue
            if group not in reused:
                representatives.setdefault(group, item)
        request = {**state, "items": list(representatives.values())}
        prompt = build_headless_prompt(
            request,
            batch_dir,
            instructions_text=instructions_text,
            use_json_schema=use_json_schema,
        )
        command = self.build_command(paths, batch_dir, use_json_schema=use_json_schema)

        def record_pid(pid: int) -> None:
            state["dispatch_mode"] = "headless"
            state["headless_pid"] = pid
            bridge.save(state)

        def clear_pid() -> None:
            if state.get("headless_pid"):
                state["headless_pid"] = 0
                bridge.save(state)

        def ask(prompt_text: str, request_state: dict[str, Any], call_budget: int):
            from workbuddy_session import scoped_request
            mode = self.config.get("rules_mode", "files")
            cmd = command
            callbacks = dict(on_pid=record_pid, on_exit=clear_pid, check_stop=check_stop,
                             batch_id=str(state["batch_id"]))
            prefix = None
            if mode != "files" and state.get("compact_rules_sha256"):
                prefix = self.rule_session.prepare(mode, state, batch_dir, command, self._run_process,
                                                   min(120, call_budget), callbacks)
                if prefix:
                    cmd, prompt_text = scoped_request(prefix, command, prompt_text)
                    state["rule_input"] = {"mode": mode, "sha256": prefix.digest,
                                           "parent": prefix.session_id}
                    bridge.save(state)
            if mode != "files" and check_stop:
                check_stop()
            remaining = min(call_budget, int(deadline - time.monotonic() + 0.999))
            if remaining <= 0:
                raise HeadlessError("规则准备超时，未发送明细。", code="timeout")
            with tempfile.TemporaryDirectory(prefix="codebuddy-headless-cwd-") as isolated_cwd:
                stdout_text, stderr_text, returncode = self._run_process(
                    cmd,
                    stdin_text=prompt_text,
                    cwd=Path(self.rule_session.temp.name if prefix and prefix.session_id else isolated_cwd),
                    timeout_seconds=remaining,
                    **callbacks,
                )

            if returncode != 0:
                detail = ""
                if stdout_text.strip():
                    try:
                        env = _extract_result_envelope(stdout_text)
                        detail = str(env.get("result") or "").strip()
                    except HeadlessError:
                        detail = ""
                detail = (detail or stderr_text or f"CLI exited with code {returncode}").strip()
                code = classify_cli_error(detail)
                if code == "auth_failed":
                    raise HeadlessError(
                        "CodeBuddy 登录态已失效，请在终端执行 codebuddy.cmd 重新登录后重试。",
                        code=code,
                    )
                if code == "rate_limited":
                    raise HeadlessError(f"CodeBuddy 触发限流或额度限制：{detail[:200]}", code=code)
                raise HeadlessError(f"CodeBuddy 无头进程退出异常（exit={returncode}）：{detail[:200]}", code=code)

            ids = model_record_ids(request_state)
            try:
                judgments, metadata = parse_cli_output(
                    stdout_text,
                    expected_batch_id=str(state["batch_id"]),
                    expected_record_ids=set(ids),
                    raw_stderr=stderr_text,
                    require_rule_read=not prefix,
                    rules_proof=prefix.proof if prefix else "",
                    expected_rules_sha256=str(state.get("rules_sha256") or ""),
                )
            except HeadlessError as error:
                if error.code == "protocol_error":
                    raise BatchResponseError(str(error), code=error.code, metadata=error.metadata) from error
                raise
            metadata["rules_mode"] = mode if prefix else "files"
            if prefix:
                metadata["rule_input_sha256"] = prefix.digest
            for judgment in judgments:
                judgment["记录ID"] = ids[judgment["记录ID"]]
            events, _ = _parse_cli_events(stdout_text)
            # Bound local receipts per distinct request. A fixed batch cap cut
            # off dose and route data in larger searches before rule matching.
            return judgments, metadata, web_trace(events, limit=_receipt_limit(len(ids)))

        cached = initial_checkpoint(bridge, state)
        if cached:
            judgments, trace = cached
            metadata = {"restored_evidence_checkpoint": True}
        else:
            if representatives:
                judgments, metadata, trace = ask(prompt, request, budget)
            else:
                state["dispatch_mode"] = "headless"
                judgments, metadata, trace = [], {"model_rows": 0}, []
            if state.get("model_solution_judgment"):
                original_trace = tuple(trace)
                by_group = {groups[row["记录ID"]]: row for row in judgments}
                for group, (_, row, receipts) in reused.items():
                    by_group[group] = row
                    trace.extend(receipt for receipt in receipts if receipt not in trace)
                judgments = []
                for item in state["items"]:
                    group = groups[item["key"]]
                    row = by_group[group]
                    if row["记录ID"] != item["key"]:
                        item["reused_model_record"] = row["记录ID"]
                    judgments.append({**row, "记录ID": item["key"]})
                    if group in representatives and representatives[group] is item:
                        self._judged_groups[group] = (item, row, original_trace)
                metadata["model_rows"] = len(representatives)
                count = sum(bool(i.get("reused_consensus_batch")) for i in state["items"])
                if count:
                    metadata["reused_consensus_rows"] = count
                    print(f"[workbuddy] 已本地复算历史候选判定 {count} 条，未重新发送这些记录。", flush=True)

        from workbuddy_decision import complete_aqueous_candidates
        complete_aqueous_candidates(bridge, state, judgments)

        def repair_query(subset: dict[str, Any], extra: str):
            remaining = int(deadline - time.monotonic())
            if remaining < 5:
                raise HeadlessError("本批总超时预算已耗尽，未发起额外补查。", code="timeout")
            repair_budget = min(remaining, max(5, int((self.config.get("evidence_repair") or {}).get("timeout_seconds", 600))))
            repair_prompt = build_headless_prompt(subset, batch_dir, instructions_text=instructions_text, use_json_schema=use_json_schema)
            return ask(repair_prompt + "\n" + extra, subset, repair_budget)

        if state.get("require_query_verification") is False:
            from workbuddy_evidence import record_unverified_judgments
            judgments = record_unverified_judgments(bridge, state, judgments, trace)
            repair_meta = {"evidence_repair_count": 0, "query_verification_required": False}
            if (state.get("targeted_evidence_repair") and state.get("rule_first_version")
                    and (self.config.get("evidence_repair") or {}).get("enabled") is True):
                judgments, meta = complete_evidence(bridge, state, judgments, trace, repair_query,
                                                    targeted=True, skip_repair_keys=set(saved_reused) or None)
                repair_meta.update(meta)
        else:
            judgments, repair_meta = complete_evidence(bridge, state, judgments, trace, repair_query,
                enabled=(self.config.get("evidence_repair") or {}).get("enabled", True) is not False,
                skip_repair_keys=set(saved_reused) or None)
        metadata.update(repair_meta)
        from workbuddy_decision import finalize as finalize_decisions
        all_trace = list(trace)
        repair_path = batch_dir / "evidence_repair_web.json"
        if repair_path.is_file():
            all_trace.extend(json.loads(repair_path.read_text(encoding="utf-8")))
        judgments = finalize_decisions(bridge, state, judgments, all_trace, preserved_rows=saved_reused or None)
        freeze_and_publish_headless_result(bridge, state, judgments)
        return metadata

    def _run_process(
        self,
        command: list[str],
        *,
        stdin_text: str,
        cwd: Path,
        timeout_seconds: int,
        on_pid: Callable[[int], None] | None,
        on_exit: Callable[[], None] | None,
        check_stop: Callable[[], None] | None,
        batch_id: str,
    ) -> tuple[str, str, int]:
        popen_kwargs: dict[str, Any] = {
            "cwd": str(cwd),
            "stdin": subprocess.PIPE,
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if os.name == "nt":
            popen_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = self._popen(command, **popen_kwargs)
        try:
            if on_pid is not None:
                on_pid(int(proc.pid))

            stdout_chunks: list[str] = []
            stderr_chunks: list[str] = []
            truncated = {"stdout": False}

            def _drain(stream: Any, target: list[str], mark_key: str = "") -> None:
                if stream is None:
                    return
                remaining = MAX_CLI_OUTPUT_BYTES
                try:
                    while True:
                        chunk = stream.read(65536)
                        if not chunk:
                            break
                        if remaining > 0:
                            encoded_len = len(chunk.encode("utf-8", errors="replace"))
                            if encoded_len <= remaining:
                                target.append(chunk)
                                remaining -= encoded_len
                            else:
                                target.append(chunk[:remaining])
                                remaining = 0
                                if mark_key:
                                    truncated[mark_key] = True
                        elif mark_key:
                            truncated[mark_key] = True
                finally:
                    try:
                        stream.close()
                    except Exception:
                        pass

            t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks, "stdout"), daemon=True)
            t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
            t_out.start()
            t_err.start()

            if proc.stdin is not None:
                try:
                    proc.stdin.write(stdin_text)
                    proc.stdin.flush()
                except BrokenPipeError:
                    pass
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

            started = time.monotonic()
            deadline = started + max(1, int(timeout_seconds))
            warned = False
            try:
                while proc.poll() is None:
                    if batch_id and not warned and time.monotonic() - started >= 180:
                        warned = True
                        print(f"[workbuddy] 批次 {batch_id} 等待模型已满 3 分钟，进程仍在运行；未重复发送。", flush=True)
                    if check_stop is not None:
                        check_stop()
                    else:
                        if batch_id:
                            checkpoint("WorkBuddy 无头 CLI 等待结果", batch_id=batch_id)
                        else:
                            checkpoint("WorkBuddy 无头 CLI 等待结果")
                    if time.monotonic() >= deadline:
                        terminate_process_tree(proc)
                        raise BatchResponseError(
                            f"CodeBuddy 无头判定超时（>{timeout_seconds}s），已终止子进程树。",
                            code="timeout",
                        )
                    time.sleep(self._poll_interval)
            except SafeStop:
                terminate_process_tree(proc)
                raise
            finally:
                if proc.poll() is None:
                    terminate_process_tree(proc)
                t_out.join(timeout=5)
                t_err.join(timeout=5)

            if truncated["stdout"]:
                raise BatchResponseError(
                    f"CodeBuddy 无头输出超出安全上限（>{MAX_CLI_OUTPUT_BYTES} 字节），已拒绝解析。",
                    code="protocol_error",
                )
            return "".join(stdout_chunks), "".join(stderr_chunks), int(proc.returncode or 0)
        finally:
            if proc.poll() is None:
                terminate_process_tree(proc)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
            if on_exit is not None and proc.poll() is not None:
                on_exit()


_SUPPORTED_MODELS_RE = re.compile(r"Currently supported:\s*\(([^)]+)\)", re.IGNORECASE)
_SUPPORTED_MODELS_CACHE: dict[tuple[str, int], list[str]] = {}


def codebuddy_settings_path(workbuddy_config: dict[str, Any] | None = None) -> Path:
    cfg = headless_settings(workbuddy_config)
    creds_dir = Path(str(cfg.get("credentials_dir") or "").strip() or (Path.home() / ".codebuddy"))
    return creds_dir / "settings.json"


def parse_codebuddy_supported_models(help_text: str) -> list[str]:
    match = _SUPPORTED_MODELS_RE.search(str(help_text or ""))
    if not match:
        return []
    models: list[str] = []
    seen: set[str] = set()
    for raw in match.group(1).split(","):
        candidate = raw.strip()
        if not candidate or candidate in seen:
            continue
        try:
            validated = validate_model_name(candidate, field_label="CodeBuddy 全局模型")
        except HeadlessError:
            continue
        if validated and validated not in seen:
            seen.add(validated)
            models.append(validated)
    return models


def list_codebuddy_supported_models(
    workbuddy_config: dict[str, Any] | None = None,
    *,
    force_refresh: bool = False,
) -> list[str]:
    paths = discover_headless_cli(workbuddy_config)
    if paths is None:
        return []
    try:
        mtime_ns = paths.cli_script.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    cache_key = (str(paths.cli_script), mtime_ns)
    if not force_refresh and cache_key in _SUPPORTED_MODELS_CACHE:
        return list(_SUPPORTED_MODELS_CACHE[cache_key])

    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 25,
    }
    if os.name == "nt" and hasattr(subprocess, "CREATE_NO_WINDOW"):
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW
    try:
        completed = subprocess.run(
            [str(paths.node_executable), str(paths.cli_script), "--help"],
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError):
        return []

    parsed = parse_codebuddy_supported_models(f"{completed.stdout or ''}\n{completed.stderr or ''}")
    if parsed:
        _SUPPORTED_MODELS_CACHE[cache_key] = parsed
    return list(parsed)


def read_codebuddy_global_model(
    workbuddy_config: dict[str, Any] | None = None,
    *,
    force_refresh: bool = False,
) -> dict[str, Any]:
    path = codebuddy_settings_path(workbuddy_config)
    cfg = headless_settings(workbuddy_config)
    headless_override = str(cfg.get("model") or "").strip()
    supported = list_codebuddy_supported_models(workbuddy_config, force_refresh=force_refresh)
    model = ""
    error_message = ""
    exists = path.is_file()
    if exists:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                model = str(raw.get("model") or "").strip()
            else:
                error_message = "settings.json 根节点不是 JSON 对象"
        except (OSError, ValueError):
            error_message = "settings.json 读取或解析失败"
    payload: dict[str, Any] = {
        "model": model,
        "supported_models": supported,
        "settings_exists": exists,
        "settings_path": str(path),
        "headless_override": headless_override,
        "cli_ready": discover_headless_cli(workbuddy_config) is not None,
    }
    if error_message:
        payload["error"] = error_message
    return payload


def write_codebuddy_global_model(
    model_name: Any,
    workbuddy_config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    validated = validate_model_name(model_name, field_label="CodeBuddy 全局模型")
    if not validated:
        raise ValueError("请选择或输入有效的 CodeBuddy 全局模型名称。")

    path = codebuddy_settings_path(workbuddy_config)
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ValueError(f"{path} 格式无效，已中止写入以保护原有配置。") from error
        if not isinstance(data, dict):
            raise ValueError(f"{path} 根节点不是 JSON 对象，已中止写入以保护原有配置。")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {}

    previous = str(data.get("model") or "").strip()
    data["model"] = validated
    tmp_path = path.with_name(f"{path.name}.tmp")
    tmp_path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return {
        "saved": True,
        "model": validated,
        "previous_model": previous,
        "settings_path": str(path),
    }
