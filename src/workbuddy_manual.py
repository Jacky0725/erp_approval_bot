"""Explicit, ticketed operator choices. No model calls, list matching or final submission."""
import json
from datetime import datetime, timezone
from threading import Lock

from category_mapper import erp_property_options
from task_control import checkpoint
from workbuddy_bridge import (EMPTY_PROPERTIES, LIBRARY_DONE, pending_model_review, record_identity,
                              record_key, rejudged_review_keys, text)
from workbuddy_consistency import reagent_group_key
from workbuddy_reconciliation import DONE, UNVERIFIED, fingerprint, observe, reconcile


_refresh_lock = Lock()
_snapshot = "manual_erp_observations.json"


def review_candidates(bridge, *, refresh=False):
    batches = bridge.batches()
    replaced = rejudged_review_keys(batches)
    path = bridge.directory / _snapshot
    cache = {}
    if not refresh and path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                cache = loaded
        except (OSError, ValueError):
            cache = {}
    for batch in batches:
        if batch["status"] != "review_pending" or batch.get("operator_stop_task") or batch.get("replacement"):
            continue
        for item in batch["items"]:
            if (not pending_model_review(item) or (batch["batch_id"], item["key"]) in replaced
                    or (bridge.directory / "manual_saves" / (item["key"] + ".started.json")).exists()
                    or any(item.get(k) for k in ("attempts", "write_started", "library", "operator_confirmed_category"))
                    or record_key(item["input"]) != item["key"]):
                continue
            observation = bridge.erp_observation(batch, item)
            latest = cache.get(batch["batch_id"], {}).get(item["key"], {})
            if (latest.get("input_sha256") == fingerprint(item)
                    and latest["checked_at"] > observation.get("checked_at", "")):
                observation = latest
            if observation.get("status") not in DONE and not (
                    observation.get("parent_state") == "yes" and observation.get("same_list") is True):
                yield batch, item, observation


def available(bridge):
    for batch, item, observation in review_candidates(bridge):
        if observation.get("status") not in UNVERIFIED:
            yield batch, item


def refresh_reviews(bridge):
    """Refresh the dashboard only. Never write a worker's batch checkpoints."""
    from browser_bot import BrowserBot
    from erp_api_client import ErpApiClient

    if not _refresh_lock.acquire(blocking=False):
        raise RuntimeError("ERP 回查进行中。")
    try:
        pairs = [(b["batch_id"], i) for b, i, _ in review_candidates(bridge, refresh=True)]
        if not pairs:
            return 0

        def read_only(page):
            checked = datetime.now(timezone.utc).isoformat()
            values = observe(ErpApiClient(page, bridge.settings), [i for _, i in pairs])
            cache = {}
            for batch_id, item in pairs:
                key = item["key"]
                cache.setdefault(batch_id, {})[key] = dict(values[key], checked_at=checked,
                                                          input_sha256=fingerprint(item))
            path = bridge.directory / _snapshot
            temporary = path.with_suffix(".pending")
            temporary.write_text(json.dumps(cache, ensure_ascii=False), encoding="utf-8")
            bridge._replace_checkpoint(temporary, path)
            bridge.audit.info(json.dumps({"event": "manual_erp_refresh", "checked_at": checked,
                                          "count": len(pairs)}, ensure_ascii=False))

        BrowserBot(settings=bridge.settings, root_dir=bridge.root_dir).run_after_login_capture(
            "manual_recheck.png", "manual_recheck.html", read_only)
        return len(pairs)
    finally:
        _refresh_lock.release()


def choices(bridge, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= 50:
        raise ValueError("每次请选择 1 至 50 条复核记录。")
    eligible = {(b["batch_id"], i["key"]): (b, i) for b, i in available(bridge)}
    selected, seen, groups = [], set(), {}
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {"batch", "key", "category"}
                or not all(isinstance(v, str) for v in row.values())
                or row["category"] not in erp_property_options(bridge.settings)):
            raise ValueError("复核记录或类别无效。")
        pair = eligible.get((row["batch"], row["key"]))
        if not pair:
            raise ValueError("复核记录已变化，请刷新。")
        batch, item = pair
        bridge.require_no_operator_hold({**batch, "items": [item]})
        identity = item["input"]
        rid = identity["_erp_record_id"]
        group = reagent_group_key(identity)
        if not group or not rid or rid in seen or groups.setdefault(group, row["category"]) != row["category"]:
            raise ValueError("明细重复或同单同名类别冲突。")
        seen.add(rid)
        selected.append((batch, item, row["category"]))
    return selected


def save_choices(bridge, client, rows, generate_library):
    selected = choices(bridge, rows)
    client.include_workbuddy_formulation = True
    journal = bridge.directory / "manual_saves"
    journal.mkdir(exist_ok=True)
    for batch, item, category in selected:
        identity = item["input"]
        number, rid = identity["试剂清单号"], identity["_erp_record_id"]
        checkpoint("人工复核保存前", batch_id=batch["batch_id"], current_list=number)
        fresh = client.fetch_reagent_detail(number)
        matches = [r for r in fresh if record_identity(r)["_erp_record_id"] == rid]
        if len(matches) == 1 and record_identity(matches[0]) == identity:
            row = matches[0]
            already_classified = ("物化特性" in row and text(row["物化特性"]) not in EMPTY_PROPERTIES)
            if row.get("_erp_parent_state") == "yes" or already_classified:
                reason = "清单已审核" if row.get("_erp_parent_state") == "yes" else "ERP已有物化类别"
                bridge.audit.info(json.dumps({"event": "manual_save_skipped_existing_erp",
                    "batch": batch["batch_id"], "key": item["key"], "reason": reason}, ensure_ascii=False))
                print(f"[workbuddy] {number} 序号 {identity['序号']} 已跳过：{reason}。", flush=True)
                continue
        if (len(matches) != 1 or record_identity(matches[0]) != identity
                or matches[0].get("_erp_parent_state") != "wait" or "物化特性" not in matches[0]
                or any(text(r.get("物化特性")) not in EMPTY_PROPERTIES | {category} for r in fresh
                       if reagent_group_key(r) == reagent_group_key(identity))):
            raise ValueError(f"{number} 序号 {identity['序号']} 已变化或有冲突，未覆盖。")
        event = dict(batch=batch["batch_id"], key=item["key"], category=category,
                     generate_library=generate_library, at=datetime.now().isoformat())
        # Exclusive receipt survives a crash between ERP write and readback.
        with (journal / (item["key"] + ".started.json")).open("x", encoding="utf8") as stream:
            json.dump(event, stream, ensure_ascii=False)
        bridge.audit.record_decision(identity["试剂名称"], event, dry_run=False)
        result = client.save_physicochemical_property_by_id(rid, category, identity, matches[0])
        if not result.saved or not result.verified or not client.verify_physicochemical_property(rid, category, identity):
            raise RuntimeError("人工保存结果待核对，禁止自动重试。")
        item.update(operator_confirmed_category=category, erp_category=category, status="saved",
                    manual_save_only=not generate_library,
                    stage="人工确认", error_code="", detail="人工确认并保存，ERP 回读通过。")
        if generate_library:
            item["library"] = {"status": "sending"}
        bridge.save(batch)
        print(f"[workbuddy] {number} 序号 {identity['序号']} 人工确认已保存并回读。", flush=True)
        if generate_library:
            item["library"] = client.generate_reagent_library_by_id(rid, identity, category)
            bridge.save(batch)
            if item["library"]["status"] not in LIBRARY_DONE:
                raise RuntimeError("分类已保存，试剂库结果待核对。")
        bridge.audit.info(json.dumps({"event": "manual_save_verified", **event,
                                      "library": (item.get("library") or {}).get("status")}, ensure_ascii=False))
    for batch in {b["batch_id"]: b for b, _, _ in selected}.values():
        if all(i["status"] == "saved" and (not batch.get("generate_library") or i.get("manual_save_only")
               or (i.get("library") or {}).get("status") in LIBRARY_DONE) for i in batch["items"]):
            batch["status"] = "completed"
            bridge.save(batch)
        reconcile(bridge, batch, client)
