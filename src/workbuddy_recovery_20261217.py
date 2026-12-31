"""One-time project recovery. No network access when preparing the request."""
import hashlib
import json

from rule_engine import ANILINE_RULE, RuleEngine
from task_control import TaskControl, checkpoint
from workbuddy_bridge import (
    DISCARDED_FOR_REJUDGMENT, EMPTY_PROPERTIES, ISOLATED_RESPONSE_FAILURE,
    JUDGMENTS_NAME, SUPERSEDED_FAILURE, record_identity, record_key, text,
)
from workbuddy_consistency import reagent_group_key

TIMEOUT = "20261217_142600_9b046738"
CORRECTIONS = {
    "20261217_123506_baa4764a": {"731870"},
    "20261217_124358_c309d981": {"731324", "731330", "731339"},
    "20261217_133218_7abf6f15": {"731211", "731212", "731213", "731232"},
    "20261217_145119_b1a285ad": {"729666"},
}
# Seal complete original identities, batch order and prior categories, not just IDs.
SAVED_SHA = "90160eb8b37acb0867224a9e2eec0d2e6b6d7da058a4ac8f1c1909b4eb45fe73"
TIMEOUT_SHA = "b0b2d8685bf669a851cefcf62f57ffeab755cd8cb7120028c21b78bae47b72d1"
TARGET = "高毒类"


def digest(rows):
    return hashlib.sha256(json.dumps(rows, sort_keys=True).encode()).hexdigest()


def load_scope(bridge):
    saved, pending = [], []
    for batch_id in [*CORRECTIONS, TIMEOUT]:
        path = bridge.batch_path({"batch_id": batch_id})
        state = json.loads((path / "state.json").read_text(encoding="utf-8"))
        if state["batch_id"] != batch_id or state.get("operator_stop_task"):
            raise ValueError("原批次标识不符或已暂停")
        for item in state["items"]:
            row = item["input"]
            if batch_id != TIMEOUT and row["_erp_record_id"] not in CORRECTIONS[batch_id]:
                continue
            if item["key"] != record_key(row):
                raise ValueError("原始明细已变更")
            entry = (batch_id, row, item.get("erp_category"))
            if batch_id == TIMEOUT:
                if (item["status"] != "pending" or item.get("attempts") != 0
                        or item.get("write_started") or item.get("library") or item.get("result")):
                    raise ValueError("超时投递存在处理痕迹")
                pending.append(entry)
            elif item["status"] == "saved":
                saved.append(entry)
    if digest(saved) != SAVED_SHA or digest(pending) != TIMEOUT_SHA:
        raise ValueError("授权范围与原始批次不符")
    return saved, pending, state


def checked_row(rows, identity):
    matches = [r for r in rows if record_identity(r)["_erp_record_id"] == identity["_erp_record_id"]]
    if len(matches) != 1 or record_identity(matches[0]) != identity:
        raise ValueError("ERP 明细缺失、重复或身份已变化")
    if matches[0].get("_erp_parent_state") != "wait":
        raise ValueError("清单不在待审批状态")
    return matches[0]


def correct(bridge, client, engine, entry, directory):
    batch_id, identity, old = entry
    rid = identity["_erp_record_id"]
    number = identity["试剂清单号"]
    decision = engine.classify({"reagent_name": identity["试剂名称"], "ordinary_evidence_complete": False})
    if (identity["CAS号"] or decision.get("final_category") != TARGET or decision["need_manual_review"]
            or ANILINE_RULE not in decision.get("matched_rule_ids", [])):
        raise ValueError("临时规则未命中，停止纠错")
    rows = client.fetch_reagent_detail(number)
    row = checked_row(rows, identity)
    if text(row.get("物化特性")) == TARGET:
        return "already_correct"
    old_id, old_name = client._odoo_property_identity(row)
    if not old_id or old_name != old or text(row.get("物化特性")) != old:
        raise ValueError("原类别已变化")
    if any(record_identity(peer)["_erp_record_id"] != rid and reagent_group_key(peer) == reagent_group_key(row)
           and text(peer.get("物化特性")) not in EMPTY_PROPERTIES | {TARGET} for peer in rows):
        raise ValueError("同单同名类别存在冲突")
    audit = dict(batch=batch_id, identity=identity, previous=old, decision=decision)
    bridge.audit.record_decision(identity["试剂名称"], audit, dry_run=False)
    # Never repeat an uncertain operation after a crash or verification failure.
    with (directory / (rid + ".started.json")).open("x", encoding="utf-8") as stream:
        json.dump(audit, stream, ensure_ascii=False)
    result = client.save_physicochemical_property_by_id(
        rid, TARGET, dict(identity, _expected_property=old, _expected_property_id=old_id), row)
    if not result.saved or not result.verified:
        raise RuntimeError("保存或验证未成功，禁止自动重试")
    fresh = checked_row(client.fetch_reagent_detail(number), identity)
    if text(fresh.get("物化特性")) != TARGET:
        raise RuntimeError("清单回读不一致")
    return "verified"


def release_timeout(bridge, client, pending, state):
    path = bridge.batch_path(state)
    if (state["status"] != ISOLATED_RESPONSE_FAILURE or state.get("dispatch_state") != "rejected"
            or state.get("response_failure", {}).get("code") != "timeout"
            or any(state.get(k) for k in ("headless_pid", "replacement", "result_sha256", "judgments_sha256"))
            or any((path / name).exists() for name in ("result.xlsx", JUDGMENTS_NAME))):
        raise ValueError("原隔离批次不可补跑")
    rows = client.fetch_reagent_detail(pending[0][1]["试剂清单号"])
    for _, identity, _ in pending:
        if text(checked_row(rows, identity).get("物化特性")) not in EMPTY_PROPERTIES:
            raise ValueError("超时批次已有分类，保留隔离")
    state["status"] = SUPERSEDED_FAILURE
    state["operator_disposition"] = dict(reason=DISCARDED_FOR_REJUDGMENT, task_id=TIMEOUT,
                                         scope_sha256=TIMEOUT_SHA)
    bridge.save(state)
    bridge.audit.info(json.dumps({"event": "workbuddy_timeout_requeued", "batch_id": TIMEOUT,
                                  "scope_sha256": TIMEOUT_SHA, "count": len(pending)}))

REQUEST = "recovery_20261217"


def queue(bridge):
    """Create only a local request. Consumption requires a normal project run."""
    saved, pending, _ = load_scope(bridge)
    directory = bridge.directory / REQUEST
    directory.mkdir(exist_ok=True)
    request = {"corrections": SAVED_SHA, "timeout": TIMEOUT_SHA,
               "rules": hashlib.sha256(bridge.rules_path().read_bytes()).hexdigest()}
    path = directory / "request.json"
    if not path.exists():
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(request), encoding="utf-8")
        bridge._replace_checkpoint(temp, path)
        bridge.audit.info(json.dumps({"event": "recovery_requested", **request}))
    if json.loads(path.read_text(encoding="utf-8")) != request:
        raise ValueError("已有请求与当前规则不一致")
    return len(saved), len(pending)


def consume(bridge, client, scope):
    """Called under the normal project lock, never by the queue producer."""
    directory = bridge.directory / REQUEST
    path = directory / "request.json"
    if not path.exists() or (directory / "finished.json").exists():
        return
    request = json.loads(path.read_text(encoding="utf-8"))
    if request != {"corrections": SAVED_SHA, "timeout": TIMEOUT_SHA,
                   "rules": hashlib.sha256(bridge.rules_path().read_bytes()).hexdigest()}:
        raise ValueError("受控请求或规则已变化")
    if client.protocol != "odoo_jsonrpc" or not client.write_enabled():
        raise RuntimeError("未启用已验证的接口")
    saved, pending, state = load_scope(bridge)
    engine = RuleEngine.from_structured_excel(bridge.rules_path())
    batches = bridge.batches()
    holds = bridge._held_identities(batches)
    cleared = TaskControl(bridge.root_dir).cleared_batch_ids()
    if cleared.intersection({*CORRECTIONS, TIMEOUT}):
        raise RuntimeError("原任务已清除，禁止恢复")
    for other in batches:
        if other.get("operator_stop_task") or other["status"] == "operator_stopped":
            holds.update((i["input"]["试剂清单号"], i["input"]["_erp_record_id"]) for i in other["items"])
    for entry in saved:
        identity = entry[1]
        rid, number = identity["_erp_record_id"], identity["试剂清单号"]
        receipt = directory / (rid + ".json")
        if number not in scope or receipt.exists():
            continue
        checkpoint("受控苯胺类纠错", current_list=number)
        if (number, rid) in holds:
            raise RuntimeError("纠错明细另有隔离任务")
        try:
            outcome = correct(bridge, client, engine, entry, directory)
        except ValueError as exc:
            outcome = "blocked: " + str(exc)
        event = {"event": "controlled_correction", "input": identity, "previous": entry[2],
                 "target": TARGET, "outcome": outcome}
        bridge.audit.info(json.dumps(event, ensure_ascii=False))
        receipt.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
        print(f"[workbuddy] {number} 序号 {identity['序号']} 纠错 {outcome}", flush=True)
    released = directory / "timeout.json"
    if pending[0][1]["试剂清单号"] in scope and not released.exists():
        disposition = state.get("operator_disposition") or {}
        outcome = "released"
        if not (state["status"] == SUPERSEDED_FAILURE and disposition.get("scope_sha256") == TIMEOUT_SHA):
            try:
                release_timeout(bridge, client, pending, state)
            except ValueError as exc:
                outcome = "blocked: " + str(exc)
        event = {"batch": TIMEOUT, "scope": TIMEOUT_SHA, "outcome": outcome}
        bridge.audit.info(json.dumps({"event": "controlled_timeout", **event}, ensure_ascii=False))
        released.write_text(json.dumps(event, ensure_ascii=False), encoding="utf-8")
        print(f"[workbuddy] 原超时批次 50 条补跑核对 {outcome}", flush=True)
    if released.exists() and all((directory / (row["_erp_record_id"] + ".json")).exists() for _, row, _ in saved):
        (directory / "finished.json").write_text(json.dumps(request), encoding="utf-8")
