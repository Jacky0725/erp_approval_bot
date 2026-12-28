"""Read-only ERP reconciliation. Original batch decisions/writes are never rewritten."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any
from playwright.sync_api import Error as PlaywrightError

DONE = {"erp_classified", "list_approved"}
UNVERIFIED = {"not_visible", "query_error", "identity_changed"}
EMPTY = {"", "-", "--", "未选择", "请选择", "false", "none"}


def fingerprint(item: dict) -> str:
    return hashlib.sha256(json.dumps(item["input"], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def latest(path: Path, item: dict) -> dict:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}  # A damaged observation never proves completion.
    if not isinstance(data, dict) or not isinstance(data.get("items"), dict):
        return {}
    value = data["items"].get(item["key"], {})
    return value if isinstance(value, dict) and value.get("input_sha256") == fingerprint(item) else {}


def candidate(item: dict, generate_library: bool = False) -> bool:
    return item.get("status") != "saved" or bool(item.get("error_code")) or (generate_library and
        not item.get("manual_save_only") and not item.get("model_adopted_unverified") and
        (item.get("library") or {}).get("status") not in {"created_verified", "existing_unchanged", "skipped_list_approved"})


def observe(client: Any, items: list[dict]) -> dict[str, dict]:
    """Read exact line IDs first, then exact parent IDs; names only locate missing parents."""
    def search(model: str, domain: list, fields: list[str]) -> list[dict]:
        value = client._rpc_call(model, "search_read", [], {"domain": domain, "fields": fields,
            "limit": 500, "context": {"active_test": False}})
        if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
            raise ValueError("ERP只读查询返回结构无效")
        ids = [row.get("id") for row in value]
        if len(set(ids)) != len(ids):
            raise ValueError("ERP只读查询返回重复ID")
        field, operator, expected = domain[0]
        if operator != "in" or any(row.get(field) not in expected for row in value):
            raise ValueError("ERP只读查询返回范围外记录")
        return value

    if getattr(client, "protocol", None) != "odoo_jsonrpc":
        raise ValueError("ERP状态回查仅支持已验证的Odoo接口")
    requested = {int(item["input"]["_erp_record_id"]) for item in items}
    lines = []
    for start in range(0, len(requested), 200):
        chunk = sorted(requested)[start:start+200]
        lines.extend(search(client._rpc_model("line_model", "reagent.list.line"), [["id", "in", chunk]],
                            ["name", "cas_code", "reagent_list_id", "phchproperty_id"]))
    if any(row.get("id") not in requested for row in lines):
        raise ValueError("ERP只读查询返回范围外ID")
    by_id = {str(row["id"]): row for row in lines}
    parent_ids = sorted({row["reagent_list_id"][0] for row in lines
                         if isinstance(row.get("reagent_list_id"), list) and len(row["reagent_list_id"]) == 2})
    parents = search(client._rpc_model("list_model", "reagent.list"), [["id", "in", parent_ids]],
                     ["name", "state"]) if parent_ids else []
    missing_names = sorted({item["input"]["试剂清单号"] for item in items
                            if item["input"]["_erp_record_id"] not in by_id})
    if missing_names:
        parents.extend(search(client._rpc_model("list_model", "reagent.list"), [["name", "in", missing_names]],
                              ["name", "state"]))
    parent_by_id = {row["id"]: row for row in parents}
    result = {}
    for item in items:
        identity = item["input"]
        row = by_id.get(identity["_erp_record_id"])
        relation = row.get("reagent_list_id") if row else None
        parent = parent_by_id.get(relation[0]) if isinstance(relation, list) and len(relation) == 2 else None
        matching = {p["id"]: p for p in parents if p.get("name") == identity["试剂清单号"]}
        if parent is None and len(matching) == 1:
            parent = next(iter(matching.values()))
        value = {"status": "not_visible", "reason": "原清单或明细不可见，不能证明已审批。"}
        if row and (str(row.get("name") or "").strip() != str(identity.get("试剂名称") or "").strip()
                    or not parent or parent.get("name") != identity["试剂清单号"]):
            value = {"status": "identity_changed", "reason": "稳定ID对应名称或父清单不一致，未认定完成。"}
        elif parent and parent.get("state") == "yes":
            value = {"status": "list_approved", "reason": "ERP清单已通过，无需继续审批。"}
        elif row and parent:
            prop = row.get("phchproperty_id")
            category = str(prop[1]).strip() if isinstance(prop, list) and len(prop) == 2 else ""
            if category.lower() not in EMPTY:
                value = {"status": "erp_classified", "reason": "ERP已有物化类别；不覆盖，不冒记为本批写入。",
                         "erp_category": category}
            elif parent.get("state") == "wait":
                value = {"status": "pending", "reason": "ERP明细类别为空且清单待审批。"}
            else:
                value = {"status": "query_error", "reason": "ERP清单状态非待审批或已通过，需核实。"}
        if row:
            prop = row.get("phchproperty_id")
            if isinstance(prop, list) and len(prop) == 2:
                value["erp_category"] = str(prop[1])
        if parent:
            value.update(parent_id=parent["id"], parent_state=parent.get("state"))
            if value["status"] == "identity_changed":
                value["same_list"] = parent.get("name") == identity["试剂清单号"]
        result[item["key"]] = value
    return result


def reconcile(bridge: Any, state: dict, client: Any = None, *, failure: str = "") -> dict:
    items = [item for item in state["items"] if candidate(item, state.get("generate_library", False))]
    if not items:
        return {}
    try:
        if failure:
            raise ValueError(failure)
        values = observe(client, items)
    except (RuntimeError, ValueError, TypeError, OSError, KeyError, PlaywrightError) as error:
        values = {item["key"]: {"status": "query_error", "reason": f"ERP回查未完成（{type(error).__name__}）：{str(error)[:220]}"}
                  for item in items}
    checked = datetime.now(timezone.utc).isoformat()
    for item in items:
        values[item["key"]].update(checked_at=checked, input_sha256=fingerprint(item),
            original_status=item.get("status"), original_error_code=item.get("error_code", ""))
    path = bridge.batch_path(state) / "erp_reconciliation.json"
    payload = {"batch_id": state["batch_id"], "checked_at": checked, "items": values}
    temporary = path.with_suffix(".pending")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    bridge._replace_checkpoint(temporary, path)
    bridge.audit.info(json.dumps({"event": "workbuddy_erp_reconciliation", **payload}, ensure_ascii=False))
    done = sum(v["status"] in DONE for v in values.values())
    uncertain = sum(v["status"] in UNVERIFIED for v in values.values())
    print(f"[workbuddy erp_reconciliation] {state['batch_id']}：已分类/已通过 {done} 条，无法核实 {uncertain} 条，仍待处理 {len(values)-done-uncertain} 条。", flush=True)
    if uncertain:
        print(f"[workbuddy uncertain] {uncertain} 条ERP状态无法核实，已隔离，不自动重写、不认定审批成功。", flush=True)
    return payload


def refresh_notification(root: Path, settings: dict, batch_ids: set[str]) -> None:
    """One isolated read-only login before notification; no match/write/pass/library calls."""
    from browser_bot import BrowserBot
    from playwright.sync_api import Error as PlaywrightError
    from erp_api_client import ErpApiClient
    from workbuddy_bridge import WorkBuddyBridge
    bridge = WorkBuddyBridge(root, settings)
    states = [s for s in bridge.batches() if s["batch_id"] in batch_ids and
              any(candidate(i, s.get("generate_library", False)) for i in s["items"])]
    if not states:
        return
    observed = set()
    def read_only(page):
        client = ErpApiClient(page, settings)
        for state in states:
            reconcile(bridge, state, client)
            observed.add(state["batch_id"])
    try:
        BrowserBot(settings=settings, root_dir=root).run_after_login_capture(
            "workbuddy_reconciliation.png", "workbuddy_reconciliation.html", read_only)
    except (RuntimeError, ValueError, OSError, PlaywrightError) as error:
        for state in states:
            if state["batch_id"] not in observed:
                reconcile(bridge, state, failure=f"通知前登录/回查失败：{type(error).__name__}")
