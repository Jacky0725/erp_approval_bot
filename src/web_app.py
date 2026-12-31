from __future__ import annotations

import asyncio
from contextlib import suppress
import os
import json
import hashlib
from contextlib import asynccontextmanager
from pathlib import Path
import subprocess
import sys
import threading
import time
from typing import Annotated

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile, File, Query
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from fastapi.templating import Jinja2Templates
from dotenv import load_dotenv

from app_info import app_version
from llm_providers import fetch_provider_models, provider_options
from dingtalk_stream_bot import DingTalkStreamBot
from task_control import TaskControl
from audit_logger import AuditLogger
from scheduler import ApprovalScheduler
from update_checker import (
    browser_is_installed,
    check_for_update,
    current_process_is_frozen,
    download_update,
    launch_verified_updater,
)
from memory_sync import MemorySyncError, MemorySyncService, certificate_context
from erp_api_client import normalize_erp_write_backend
from web_runner import (
    CONFIG_PATH,
    ENV_PATH,
    ROOT_DIR,
    approval_summary,
    artifact_summary,
    cockpit_metrics_summary,
    confirm_review_item,
    delete_conflicting_memory,
    delete_non_reusable_memory,
    delete_memory_record,
    delete_review_item,
    generate_review_llm_advice,
    import_approval_suggestions_to_memory,
    load_settings,
    manager,
    memory_summary,
    memory_sync_status,
    memory_sync_service,
    memory_sync_versions,
    normalize_web_write_mode,
    normalize_pipeline_version,
    parse_target_list_numbers,
    current_run_lines,
    review_queue_summary,
    runtime_config_snapshot,
    save_runtime_config,
    test_memory_sync_connection,
    todo_tasks_summary,
    update_memory_record,
    upload_memory_sync,
    download_memory_sync,
)
from data_health import apply_data_health_repairs, data_health_summary
from runtime_paths import source_root
from config_migration import migrate_security_defaults
import config_transfer
from web_security import SECURITY_HEADERS, WebSecurity, normalize_run_confirmation_options
from reagent_page import normalize_todo_list_number
from workbuddy_discovery import WorkBuddyConfigError, client_path, discover_clients
from task_state_cleanup import clearance_issue, clearance_revision, clear_task_state
from web_maintenance import operational_controls, quick_storage_benchmark
from storage_maintenance import retention_preview, cleanup_closed_files


SOURCE_ROOT = source_root()
TEMPLATES_DIR = SOURCE_ROOT / "src" / "templates"
STATIC_DIR = SOURCE_ROOT / "src" / "static"
LOG_DIR = ROOT_DIR / "data" / "logs"

config_transfer.recover_pending(ROOT_DIR, CONFIG_PATH, ENV_PATH)
load_dotenv(ENV_PATH, override=True)
security = WebSecurity(ticket_ttl_seconds=60)
maintenance_benchmark_lock = threading.Lock()
update_operation_lock = threading.Lock()
config_backup_lock = threading.Lock()


def _idle_cleanup():
    if maintenance_benchmark_lock.locked() or update_operation_lock.locked():
        return None
    with manager._lock:
        if manager.running or manager._shutting_down or manager._unsettled_workbuddy_startup():
            return None
        policy = load_settings().get("maintenance") or {}
        if policy.get("auto_cleanup", True) is not True:
            return {"disabled": True}
        if TaskControl(ROOT_DIR).has_unsettled_recovery():
            return None
        return cleanup_closed_files(ROOT_DIR, snapshot_days=policy.get("snapshot_days", 30),
                                    log_days=policy.get("log_days", 90), preview=False)


scheduler = ApprovalScheduler(root_dir=ROOT_DIR, settings_loader=load_settings, job_manager=manager,
                              idle_cleanup=_idle_cleanup)
dingtalk_stream_bot = DingTalkStreamBot(
    settings_loader=load_settings,
    job_manager=manager,
    run_options_builder=lambda list_number, pipeline: dingtalk_run_options(list_number, pipeline),
    status_provider=manager.status,
    root_dir=ROOT_DIR,
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    migrated = ROOT_DIR.resolve() != SOURCE_ROOT.resolve() and migrate_security_defaults(ROOT_DIR)
    if migrated:
        load_dotenv(ENV_PATH, override=True)
    manager.recover_workbuddy_on_startup()
    async def finish_startup_recovery():
        while manager._unsettled_workbuddy_startup() and not manager.running:
            await asyncio.sleep(5)
            await asyncio.to_thread(manager.recover_workbuddy_on_startup)

    recovery = asyncio.create_task(finish_startup_recovery())
    scheduler.start()
    dingtalk_stream_bot.start()
    try:
        yield
    finally:
        recovery.cancel()
        with suppress(asyncio.CancelledError):
            await recovery
        dingtalk_stream_bot.stop()
        scheduler.stop()


app = FastAPI(title="试剂审批自动化控制台", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
templates = Jinja2Templates(directory=TEMPLATES_DIR)


@app.exception_handler(config_transfer.ConfigTransferError)
@app.exception_handler(WorkBuddyConfigError)
async def configuration_error_response(_: Request, error: config_transfer.ConfigTransferError) -> JSONResponse:
    """Expose configuration validation failures without a server-error page."""
    return JSONResponse(status_code=422, content={"detail": str(error)})


@app.middleware("http")
async def protect_local_console(request: Request, call_next):
    try:
        security.validate_request(request)
    except HTTPException as error:
        response = JSONResponse(status_code=error.status_code, content={"detail": error.detail})
        for name, value in SECURITY_HEADERS.items():
            response.headers[name] = value
        return response
    response = await call_next(request)
    for name, value in SECURITY_HEADERS.items():
        response.headers[name] = value
    return response

PAGE_DEFS = {
    "overview": {
        "path": "/",
        "label": "总览",
        "title": "试剂判定工作台",
        "description": "查看关键指标、流程进度和当前运行摘要。",
    },
    "run": {
        "path": "/run",
        "label": "运行控制",
        "title": "运行控制",
        "description": "启动自动化任务，查看运行状态和判定证据。",
    },
    "settings": {
        "path": "/settings",
        "label": "基础设置",
        "title": "基础设置",
        "description": "维护 ERP、LLM、写入模式和默认安全选项。",
    },
    "suggestions": {
        "path": "/suggestions",
        "label": "审批建议",
        "title": "审批建议",
        "description": "查看建议结果，并核对网站、LLM 与规则判定证据。",
    },
    "review": {
        "path": "/review",
        "label": "人工复核",
        "title": "人工复核",
        "description": "处理需要人工确认的审批建议。",
    },
    "memory": {
        "path": "/memory",
        "label": "试剂记忆库",
        "title": "试剂记忆库",
        "description": "搜索、修正和复用高可信历史判定。",
    },
    "artifacts": {
        "path": "/artifacts",
        "label": "产物下载",
        "title": "产物下载",
        "description": "下载截图、HTML、Excel 和运行产物。",
    },
    "logs": {
        "path": "/logs",
        "label": "运行日志",
        "title": "运行日志",
        "description": "查看最近的任务输出和诊断信息。",
    },
}


def static_asset_version() -> str:
    asset_paths = [
        path
        for path in STATIC_DIR.rglob("*")
        if path.is_file() and path.suffix.lower() in {".css", ".js", ".svg"}
    ]
    mtimes = [path.stat().st_mtime for path in asset_paths]
    return str(int(max(mtimes))) if mtimes else "1"


def dashboard_context(request: Request, active_page: str) -> dict:
    page = PAGE_DEFS.get(active_page, PAGE_DEFS["overview"])
    runtime = runtime_config_snapshot()
    status = manager.status()
    approval = approval_summary() if active_page in {"overview", "suggestions"} else {"exists": False, "rows": 0, "categories": {}, "manual_review": 0, "preview": []}
    cockpit = cockpit_metrics_summary() if active_page == "overview" else {}
    review_queue = review_queue_summary() if active_page in {"overview", "review"} else {"exists": False, "rows": 0, "pending": 0, "preview": [], "list_numbers": []}
    artifacts = artifact_summary() if active_page == "artifacts" else []
    return {
        "request": request,
        "csrf_token": security.csrf_token,
        "active_page": active_page,
        "page": page,
        "pages": PAGE_DEFS,
        "runtime": runtime,
        "status": status,
        "approval": approval,
        "cockpit": cockpit,
        "artifacts": artifacts,
        "review_queue": review_queue,
        "todo_tasks": todo_tasks_summary(),
        "scheduler": scheduler.status(),
        "dingtalk_stream": dingtalk_stream_bot.status(),
        "static_version": static_asset_version(),
        "dashboard_data": {
            "activePage": active_page,
            "runtime": runtime,
            "reviewDecisionOptions": runtime.get("review_decision_options") or [],
            "llmProviderOptions": runtime.get("llm_provider_options") or [],
            "currentLlm": {
                "provider": runtime.get("llm_provider") or "",
                "baseUrl": runtime.get("llm_base_url") or "",
                "model": runtime.get("llm_model") or "",
            },
            "scheduler": scheduler.status(),
            "dingtalkStream": dingtalk_stream_bot.status(),
            "updates": {
                "currentVersion": runtime.get("app_version") or "",
                "frozen": runtime.get("app_frozen") or False,
            },
        },
    }


def render_dashboard(request: Request, active_page: str) -> HTMLResponse:
    return templates.TemplateResponse(
        request=request,
        name="dashboard.html",
        context=dashboard_context(request, active_page),
    )


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request) -> HTMLResponse:
    return render_dashboard(request, "overview")


@app.get("/run", response_class=HTMLResponse)
def run_page(request: Request) -> HTMLResponse:
    return render_dashboard(request, "run")


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request) -> HTMLResponse:
    return render_dashboard(request, "settings")


@app.get("/suggestions", response_class=HTMLResponse)
def suggestions_page(request: Request) -> HTMLResponse:
    return render_dashboard(request, "suggestions")


@app.get("/review", response_class=HTMLResponse)
def review_page(request: Request) -> HTMLResponse:
    return render_dashboard(request, "review")


@app.get("/memory", response_class=HTMLResponse)
def memory_page(request: Request) -> HTMLResponse:
    return render_dashboard(request, "memory")


@app.get("/artifacts", response_class=HTMLResponse)
def artifacts_page(request: Request) -> HTMLResponse:
    return render_dashboard(request, "artifacts")


@app.get("/logs", response_class=HTMLResponse)
def logs_page(request: Request) -> HTMLResponse:
    return render_dashboard(request, "logs")


@app.get("/api/status")
def api_status() -> JSONResponse:
    status = manager.status(light=True)
    if status.get("running"):
        options = manager._last_options
        action = status.get("action", "")
        status["effective_policy"] = {
            "pipeline": "workbuddy" if action.startswith("workbuddy_") else "v1" if action == "suggestions" else "none",
            "write_mode": options.get("APPROVAL_WRITE_MODE", "disabled"),
            "write_backend": options.get("ERP_WRITE_BACKEND", "web_ui"),
            "process_all_todos": options.get("PROCESS_ALL_TODOS", "false"),
            "target_list_numbers": options.get("TARGET_LIST_NUMBERS", ""),
            "auto_pass": options.get("AUTO_PASS", "false"),
            "fallback_reason": options.get("SCHEDULED_FALLBACK_REASON", ""),
        }
    return JSONResponse(
        {
            "runtime": runtime_config_snapshot(),
            "status": status,
            "todo_tasks": todo_tasks_summary(),
            "scheduler": scheduler.status(),
            "dingtalk_stream": dingtalk_stream_bot.status(),
            "program_control": {
                "available": callable(getattr(app.state, "request_server_shutdown", None)),
                "pending_workbuddy": _pending_workbuddy_shutdown(),
            },
        }
    )


@app.get("/api/health")
def api_health() -> JSONResponse:
    executable = Path(sys.executable).resolve()
    install_root = executable.parent.parent.parent if getattr(sys, "frozen", False) else ROOT_DIR.resolve()
    return JSONResponse({"ok": True, "version": app_version(), "install_root": str(install_root), "process_id": os.getpid()})


@app.get("/api/approval_summary")
def api_approval_summary() -> JSONResponse:
    return JSONResponse(approval_summary())


@app.get("/api/cockpit_metrics")
def api_cockpit_metrics() -> JSONResponse:
    return JSONResponse(cockpit_metrics_summary())


@app.get("/api/data_health")
def api_data_health() -> JSONResponse:
    return JSONResponse(data_health_summary(ROOT_DIR, settings=load_settings()))


@app.post("/api/data_health/repair")
def api_data_health_repair() -> JSONResponse:
    return JSONResponse(apply_data_health_repairs(ROOT_DIR, settings=load_settings()))


@app.get("/api/review_queue")
def api_review_queue(
    page: int = 1,
    per_page: int = 20,
    list_number: str = "",
    sort: str = "desc",
) -> JSONResponse:
    return JSONResponse(
        review_queue_summary(
            page=page,
            per_page=per_page,
            list_number=list_number,
            sort_direction=sort,
        )
    )


@app.get("/api/artifacts")
def api_artifacts() -> JSONResponse:
    return JSONResponse({"artifacts": artifact_summary()})


@app.get("/api/log_tail")
def api_log_tail() -> JSONResponse:
    status = manager.status()
    fallback = status.get("log_tail") or []
    lines = current_run_lines(status.get("run_log_path"), fallback=fallback)
    return JSONResponse({"log_tail": lines[-160:]})


@app.get("/CLodopfuncs.js")
def clodop_probe() -> Response:
    return Response(
        content="window.getCLodop = window.getCLodop || function(){ return null; };\n",
        media_type="application/javascript",
    )


@app.get("/api/update/check")
def api_update_check() -> JSONResponse:
    return JSONResponse(check_for_update().as_dict())


@app.post("/api/update/prepare")
def api_update_prepare() -> JSONResponse:
    return JSONResponse(security.issue_ticket("update", {}))


@app.get("/api/update/status")
def api_update_status() -> JSONResponse:
    from secure_update import UPDATE_STATE

    return JSONResponse(UPDATE_STATE.as_dict())


@app.post("/api/update/install")
async def api_update_install(request: Request) -> JSONResponse:
    payload = await request.json()
    security.consume_ticket(str(payload.get("operation_ticket") or ""), "update", {})
    if not update_operation_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="已有更新任务正在运行。")
    try:
        return await run_in_threadpool(_install_update)
    finally:
        update_operation_lock.release()


def _install_update() -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，请停止或等待结束后再更新程序。")
    info = check_for_update()
    if not info.ok:
        raise HTTPException(status_code=502, detail=info.error or "检查更新失败。")
    if not info.update_available or info.asset is None:
        return JSONResponse({"started": False, "message": "当前已经是最新版本。", **info.as_dict()})
    if not current_process_is_frozen():
        return JSONResponse(
            {
                "started": False,
                "message": "当前是源码开发模式，不能自动应用更新包。请在正式安装版中使用在线更新。",
                **info.as_dict(),
            }
        )
    if info.verification_policy != "sha256-manifest":
        raise HTTPException(status_code=422, detail="该 Release 缺少已验证清单，不能自动安装。请手工安装 0.1.20 安全迁移版。")
    from secure_update import UPDATE_STATE

    UPDATE_STATE.set("downloading")
    try:
        update_package = download_update(info.asset)
        browser_package = None
        if info.browser_asset and not browser_is_installed(info.browser_asset.browser_revision):
            browser_package = download_update(info.browser_asset)
        launch_verified_updater(info, update_package, browser_package)
    except (OSError, ValueError) as error:
        UPDATE_STATE.set("failed", str(error))
        raise HTTPException(status_code=502, detail="更新包验证或启动失败。") from error
    threading.Thread(target=delayed_exit, name="web-ui-update-exit", daemon=True).start()
    return JSONResponse(
        {
            "started": True,
            "message": "已下载更新包并启动更新器，当前程序即将退出。",
            "package": update_package.name,
            "browser_downloaded": bool(browser_package),
            **info.as_dict(),
        }
    )


@app.get("/api/memory")
def api_memory(
    q: str = "",
    category: str = "",
    reusable: str = "",
    conflict: str = "",
    limit: int = 20,
    page: int = 1,
    per_page: int = 20,
) -> JSONResponse:
    return JSONResponse(
        memory_summary(
            query=q,
            category=category,
            reusable=reusable,
            conflict=conflict,
            limit=limit,
            page=page,
            per_page=per_page,
        )
    )


@app.post("/api/memory/import_suggestions")
def api_memory_import_suggestions() -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再导入历史审批建议。")
    return JSONResponse(import_approval_suggestions_to_memory())


@app.get("/api/memory/sync/status")
def api_memory_sync_status(check_remote: bool = False) -> JSONResponse:
    return JSONResponse(memory_sync_status(check_remote=check_remote))


@app.post("/api/memory/sync/certificate")
def api_memory_certificate(address: Annotated[str, Form()]) -> JSONResponse:
    from memory_sync import read_nas_certificate

    try:
        return JSONResponse(read_nas_certificate(address.strip()))
    except MemorySyncError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@app.post("/api/memory/sync/folders")
def api_memory_folders(parent: Annotated[str, Form()] = "") -> JSONResponse:
    try:
        service = memory_sync_service(ROOT_DIR)
        return JSONResponse({"folders": service.folders(parent)})
    except MemorySyncError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@app.post("/api/memory/sync/test")
def api_memory_sync_test() -> JSONResponse:
    try:
        return JSONResponse(test_memory_sync_connection())
    except MemorySyncError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@app.post("/api/memory/sync/upload")
def api_memory_sync_upload() -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再上传试剂记忆库。")
    try:
        return JSONResponse(upload_memory_sync())
    except MemorySyncError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@app.post("/api/memory/sync/download")
def api_memory_sync_download(force: Annotated[str, Form()] = "") -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再下载试剂记忆库。")
    try:
        return JSONResponse(download_memory_sync(force=normalize_checkbox(force) == "true"))
    except MemorySyncError as error:
        detail = error.payload or {"message": str(error)}
        detail.setdefault("message", str(error))
        raise HTTPException(status_code=error.status_code, detail=detail) from error


@app.get("/api/memory/sync/versions")
def api_memory_sync_versions() -> JSONResponse:
    try:
        return JSONResponse(memory_sync_versions())
    except MemorySyncError as error:
        raise HTTPException(status_code=error.status_code, detail=str(error)) from error


@app.post("/api/memory/delete_conflicting")
def api_memory_delete_conflicting() -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再批量删除试剂记忆库记录。")
    return JSONResponse(delete_conflicting_memory())


@app.post("/api/memory/delete_conflicting_unverified")
def api_memory_delete_conflicting_unverified() -> JSONResponse:
    return api_memory_delete_conflicting()


@app.post("/api/memory/delete_non_reusable")
def api_memory_delete_non_reusable() -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再批量删除试剂记忆库记录。")
    return JSONResponse(delete_non_reusable_memory())


@app.post("/api/memory/{record_id}")
async def api_memory_update(record_id: int, request: Request) -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再修改试剂记忆库。")
    payload = await request.json()
    try:
        return JSONResponse(update_memory_record(record_id, payload))
    except ValueError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error


@app.patch("/api/memory/{record_id}/flags")
async def api_memory_update_flags(record_id: int, request: Request) -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再修改试剂记忆库。")
    payload = await request.json()
    fields = {"reusable", "manual_verified", "conflict"}
    if not isinstance(payload, dict) or not fields <= payload.keys() or payload.keys() - fields - {"final_category"} or any(
        not isinstance(payload[field], bool) for field in fields
    ):
        raise HTTPException(status_code=422, detail="请提供三项有效的记录状态。")
    if "final_category" in payload and (
        not isinstance(payload["final_category"], str) or not payload["final_category"].strip()
    ):
        raise HTTPException(status_code=422, detail="请选择有效的物化特性。")
    try:
        return JSONResponse(update_memory_record(record_id, payload))
    except ValueError as error:
        raise HTTPException(status_code=400, detail=str(error)) from error


@app.delete("/api/memory/{record_id}")
def api_memory_delete(record_id: int) -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，结束后再删除试剂记忆库记录。")
    result = delete_memory_record(record_id)
    if not result.get("deleted"):
        raise HTTPException(status_code=404, detail=f"Memory record not found: {record_id}")
    return JSONResponse(result)


@app.get("/api/llm/providers")
def api_llm_providers() -> JSONResponse:
    return JSONResponse({"providers": provider_options()})


@app.post("/api/llm/models")
async def api_llm_models(request: Request) -> JSONResponse:
    payload = await request.json()
    result = await run_in_threadpool(fetch_provider_models,
        provider_id=str(payload.get("provider") or "siliconflow"),
        base_url=str(payload.get("base_url") or ""),
        api_key=str(payload.get("api_key") or ""),
        timeout_seconds=20,
    )
    return JSONResponse(result)


@app.post("/api/settings/workbuddy/detect")
def api_detect_workbuddy() -> JSONResponse:
    return JSONResponse({"candidates": discover_clients()})


@app.get("/api/maintenance/retention")
def api_retention_preview(keep_days: Annotated[int, Query(ge=1, le=3650)] = 90,
                          keep_backups: Annotated[int, Query(ge=1, le=100)] = 10) -> JSONResponse:
    report = retention_preview(ROOT_DIR, keep_days=keep_days, keep_backups=keep_backups)
    return JSONResponse({"mode": "preview_only", "keep_days": keep_days, "keep_backups": keep_backups,
                         "last_cleanup": scheduler.last_cleanup,
                         "candidate_count": len(report["candidates"]), "candidate_bytes": report["candidate_bytes"],
                         "protected_count": len(report["protected"]), "candidates": report["candidates"][:50],
                         "excluded_directories": report["excluded_directories"]})


@app.post("/api/maintenance/benchmark")
def api_storage_benchmark() -> JSONResponse:
    if not maintenance_benchmark_lock.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="快速存储测试正在运行，请等待结果。")
    try:
        # All existing launch paths acquire this same lock. A short diagnostic
        # must neither overlap an approval nor allow one to start midway.
        with manager._lock:
            if manager.running or manager._shutting_down:
                raise HTTPException(status_code=409, detail="任务运行或程序退出期间不能启动存储测试。")
            return JSONResponse(quick_storage_benchmark())
    finally:
        maintenance_benchmark_lock.release()


@app.get("/api/settings/codebuddy_global_model")
async def api_get_codebuddy_global_model(refresh: bool = False) -> JSONResponse:
    from workbuddy_headless import read_codebuddy_global_model

    workbuddy_cfg = load_settings().get("workbuddy") or {}
    payload = await run_in_threadpool(
        lambda: read_codebuddy_global_model(workbuddy_cfg, force_refresh=refresh)
    )
    return JSONResponse(payload)


@app.post("/api/settings/codebuddy_global_model")
async def api_set_codebuddy_global_model(request: Request) -> JSONResponse:
    from workbuddy_headless import HeadlessError, write_codebuddy_global_model

    if manager.status().get("running"):
        raise HTTPException(
            status_code=409,
            detail="当前自动化任务正在运行，请等待结束后再修改 CodeBuddy 全局模型。",
        )
    try:
        body = await request.json()
    except (ValueError, TypeError) as error:
        raise HTTPException(status_code=400, detail="请求体必须是有效的 JSON。") from error
    model_name = body.get("model", "") if isinstance(body, dict) else ""
    workbuddy_cfg = load_settings().get("workbuddy") or {}
    try:
        result = await run_in_threadpool(write_codebuddy_global_model, model_name, workbuddy_cfg)
    except (HeadlessError, ValueError) as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    return JSONResponse(result)


def save_settings_and_backup(form: dict) -> tuple[dict, str]:
    # Serialize saves and readback, but never hold the job manager lock during network I/O.
    with config_backup_lock:
        old = load_settings()
        old_sync = old.get("memory_sync") or {}
        before = None
        if old_sync.get("enabled") and old_sync.get("auto_config"):
            with suppress(ValueError, OSError):
                before = config_transfer.encode_dav(old, ENV_PATH, "")
        snapshot = save_runtime_config(form)
        if not snapshot.get("memory_sync_auto_config"):
            return snapshot, ""
        try:
            settings = load_settings()
            sync = settings.get("memory_sync") or {}
            if not sync.get("enabled") or not sync.get("auto_config"):
                return snapshot, ""
            blob = config_transfer.encode_dav(settings, ENV_PATH, "")
            if before == blob and sync == old_sync and not form.get("memory_sync_password"):
                return snapshot, ""
            service = MemorySyncService(root_dir=ROOT_DIR, settings=settings)
            service.configuration(encrypted=False, upload=blob)
        except (MemorySyncError, OSError, ValueError):
            return snapshot, "failed"
        return snapshot, "verified"


@app.post("/api/settings")
def api_settings(
    workbuddy_config_present: Annotated[str, Form()] = "",
    workbuddy_executable: Annotated[str, Form()] = "",
    workbuddy_project_name: Annotated[str, Form()] = "",
    workbuddy_desktop_enabled: Annotated[str, Form()] = "",
    workbuddy_dispatch_mode: Annotated[str, Form()] = "",
    workbuddy_headless_enabled: Annotated[str, Form()] = "",
    workbuddy_headless_auto_pass_enabled: Annotated[str, Form()] = "",
    workbuddy_headless_model: Annotated[str, Form()] = "",
    workbuddy_max_workers: Annotated[str, Form()] = "",
    workbuddy_rules_mode: Annotated[str, Form()] = "",
    erp_url: Annotated[str, Form()] = "",
    erp_username: Annotated[str, Form()] = "",
    erp_password: Annotated[str, Form()] = "",
    target_list_numbers: Annotated[str, Form()] = "",
    process_all_todos: Annotated[str, Form()] = "",
    process_all_todos_max: Annotated[str, Form()] = "50",
    app_dry_run: Annotated[str, Form()] = "",
    approval_write_mode: Annotated[str, Form()] = "disabled",
    approval_write_min_confidence: Annotated[str, Form()] = "0.8",
    approval_write_batch_size: Annotated[str, Form()] = "3",
    erp_write_backend: Annotated[str, Form()] = "web_ui",
    approval_pipeline_version: Annotated[str, Form()] = "v1",
    approval_parallel_workers: Annotated[str, Form()] = "3",
    identity_enrichment_enabled: Annotated[str, Form()] = "",
    identity_enrichment_base_url: Annotated[str, Form()] = "",
    identity_enrichment_api_key: Annotated[str, Form()] = "",
    identity_enrichment_model: Annotated[str, Form()] = "",
    identity_enrichment_timeout_seconds: Annotated[str, Form()] = "",
    identity_enrichment_max_calls_per_batch: Annotated[str, Form()] = "",
    identity_enrichment_max_calls_per_day: Annotated[str, Form()] = "",
    auto_pass: Annotated[str, Form()] = "",
    scheduler_enabled: Annotated[str, Form()] = "",
    scheduler_pipeline: Annotated[str, Form()] = "workbuddy",
    scheduler_mode: Annotated[str, Form()] = "interval",
    scheduler_interval_hours: Annotated[str, Form()] = "6",
    scheduler_daily_time: Annotated[str, Form()] = "16:00",
    scheduler_use_default_run_policy: Annotated[str, Form()] = "",
    scheduler_process_all_todos_max: Annotated[str, Form()] = "50",
    scheduler_approval_write_mode: Annotated[str, Form()] = "disabled",
    scheduler_approval_write_min_confidence: Annotated[str, Form()] = "0.8",
    scheduler_skip_manual_review_lists: Annotated[str, Form()] = "",
    dingtalk_notification_enabled: Annotated[str, Form()] = "",
    dingtalk_at_all: Annotated[str, Form()] = "",
    dingtalk_stream_enabled: Annotated[str, Form()] = "",
    dingtalk_stream_corp_id: Annotated[str, Form()] = "",
    dingtalk_stream_agent_id: Annotated[str, Form()] = "",
    dingtalk_stream_robot_code: Annotated[str, Form()] = "",
    dingtalk_stream_open_conversation_id: Annotated[str, Form()] = "",
    dingtalk_stream_client_id: Annotated[str, Form()] = "",
    dingtalk_stream_client_secret: Annotated[str, Form()] = "",
    dingtalk_stream_api_token: Annotated[str, Form()] = "",
    dingtalk_chat_enabled: Annotated[str, Form()] = "",
    dingtalk_chat_use_main_llm: Annotated[str, Form()] = "",
    dingtalk_chat_base_url: Annotated[str, Form()] = "",
    dingtalk_chat_model: Annotated[str, Form()] = "",
    dingtalk_chat_api_key: Annotated[str, Form()] = "",
    dingtalk_chat_timeout_seconds: Annotated[str, Form()] = "20",
    dingtalk_chat_context_turns: Annotated[str, Form()] = "4",
    dingtalk_chat_requests_per_minute: Annotated[str, Form()] = "6",
    dingtalk_chat_persona_prompt: Annotated[str | None, Form(max_length=2000)] = None,
    dingtalk_admin_user_ids: Annotated[str, Form()] = "",
    dingtalk_management_group_ids: Annotated[str, Form()] = "",
    memory_sync_enabled: Annotated[str, Form()] = "",
    memory_sync_auto_config: Annotated[str | None, Form()] = None,
    memory_sync_base_url: Annotated[str, Form()] = "",
    memory_sync_cert: Annotated[str, Form()] = "",
    memory_sync_clear_cert: Annotated[str, Form()] = "",
    memory_sync_remote_dir: Annotated[str, Form()] = "",
    memory_sync_username: Annotated[str, Form()] = "",
    memory_sync_password: Annotated[str, Form()] = "",
    memory_sync_keep_versions: Annotated[str, Form()] = "10",
    memory_sync_auto_upload_after_memory_change: Annotated[str, Form()] = "",
    memory_sync_check_remote_on_startup: Annotated[str, Form()] = "",
    update_token: Annotated[str, Form()] = "",
    llm_provider: Annotated[str, Form()] = "siliconflow",
    llm_base_url: Annotated[str, Form()] = "",
    llm_model: Annotated[str, Form()] = "",
    llm_api_key: Annotated[str, Form()] = "",
    siliconflow_api_key: Annotated[str, Form()] = "",
    llm_timeout_seconds: Annotated[str, Form()] = "45",
    llm_max_retries: Annotated[str, Form()] = "1",
    advice_policy_present: Annotated[str, Form()] = "",
    enable_llm_manual_review_advice: Annotated[str, Form()] = "",
    llm_manual_review_advice_mode: Annotated[str, Form()] = "",
    adopt_llm_second_opinion_when_rule_unresolved: Annotated[str, Form()] = "",
    maintenance_config_present: Annotated[str, Form()] = "",
    audit_log_max_mib: Annotated[str, Form()] = "",
    auto_cleanup: Annotated[str, Form()] = "",
    snapshot_days: Annotated[str, Form()] = "",
    log_days: Annotated[str, Form()] = "",
) -> JSONResponse:
    if approval_pipeline_version.strip().lower() not in {"", "v1"}:
        raise HTTPException(status_code=400, detail="审批链路已固定为 V1，V2/V3 已停用。")
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前有任务正在运行，基础设置将在任务结束后再修改。")

    controls = {"advice_policy_present": advice_policy_present,
                "enable_llm_manual_review_advice": normalize_checkbox(enable_llm_manual_review_advice),
                "llm_manual_review_advice_mode": llm_manual_review_advice_mode,
                "adopt_llm_second_opinion_when_rule_unresolved": normalize_checkbox(adopt_llm_second_opinion_when_rule_unresolved),
                "maintenance_config_present": maintenance_config_present, "audit_log_max_mib": audit_log_max_mib,
                "auto_cleanup": auto_cleanup, "snapshot_days": snapshot_days, "log_days": log_days}
    try:
        operational_controls(controls)
        if memory_sync_cert:
            if memory_sync_clear_cert or not memory_sync_base_url.strip().startswith("https://"):
                raise ValueError("请填写 HTTPS 地址，导入证书时不要同时选择恢复系统验证。")
            certificate_context(memory_sync_cert)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    snapshot, backup = save_settings_and_backup(
        {
            **controls,
            **({"workbuddy_executable": workbuddy_executable,
                "workbuddy_project_name": workbuddy_project_name,
                "workbuddy_desktop_enabled": normalize_checkbox(workbuddy_desktop_enabled),
                **({"workbuddy_dispatch_mode": workbuddy_dispatch_mode,
                    "workbuddy_headless_enabled": normalize_checkbox(workbuddy_headless_enabled),
                    "workbuddy_headless_auto_pass_enabled": normalize_checkbox(workbuddy_headless_auto_pass_enabled),
                    "workbuddy_headless_model": workbuddy_headless_model,
                    "workbuddy_max_workers": workbuddy_max_workers,
                    "workbuddy_rules_mode": workbuddy_rules_mode}
                   if workbuddy_dispatch_mode else {})}
               if normalize_checkbox(workbuddy_config_present) == "true" else {}),
            "erp_url": erp_url,
            "erp_username": erp_username,
            "erp_password": erp_password,
            "process_all_todos": normalize_checkbox(process_all_todos),
            "process_all_todos_max": process_all_todos_max,
            "app_dry_run": normalize_checkbox(app_dry_run),
            "approval_write_mode": approval_write_mode,
            "approval_write_min_confidence": approval_write_min_confidence,
            "approval_write_batch_size": approval_write_batch_size,
            "erp_write_backend": erp_write_backend,
            "approval_pipeline_version": "v1",
            "approval_parallel_workers": approval_parallel_workers,
            "identity_enrichment_enabled": normalize_checkbox(identity_enrichment_enabled),
            "identity_enrichment_base_url": identity_enrichment_base_url,
            "identity_enrichment_api_key": identity_enrichment_api_key,
            "identity_enrichment_model": identity_enrichment_model,
            "identity_enrichment_timeout_seconds": identity_enrichment_timeout_seconds,
            "identity_enrichment_max_calls_per_batch": identity_enrichment_max_calls_per_batch,
            "identity_enrichment_max_calls_per_day": identity_enrichment_max_calls_per_day,
            "auto_pass": normalize_checkbox(auto_pass),
            "scheduler_enabled": normalize_checkbox(scheduler_enabled),
            "scheduler_pipeline": scheduler_pipeline,
            "scheduler_mode": scheduler_mode,
            "scheduler_interval_hours": scheduler_interval_hours,
            "scheduler_daily_time": scheduler_daily_time,
            "scheduler_use_default_run_policy": normalize_checkbox(scheduler_use_default_run_policy),
            "scheduler_process_all_todos_max": scheduler_process_all_todos_max,
            "scheduler_approval_write_mode": scheduler_approval_write_mode,
            "scheduler_approval_write_min_confidence": scheduler_approval_write_min_confidence,
            "scheduler_skip_manual_review_lists": normalize_checkbox(scheduler_skip_manual_review_lists),
            "dingtalk_notification_enabled": normalize_checkbox(dingtalk_notification_enabled),
            "dingtalk_at_all": normalize_checkbox(dingtalk_at_all),
            "dingtalk_stream_enabled": normalize_checkbox(dingtalk_stream_enabled),
            "dingtalk_stream_corp_id": dingtalk_stream_corp_id,
            "dingtalk_stream_agent_id": dingtalk_stream_agent_id,
            "dingtalk_stream_robot_code": dingtalk_stream_robot_code,
            "dingtalk_stream_open_conversation_id": dingtalk_stream_open_conversation_id,
            "dingtalk_stream_client_id": dingtalk_stream_client_id,
            "dingtalk_stream_client_secret": dingtalk_stream_client_secret,
            "dingtalk_stream_api_token": dingtalk_stream_api_token,
            "dingtalk_chat_enabled": normalize_checkbox(dingtalk_chat_enabled),
            "dingtalk_chat_use_main_llm": normalize_checkbox(dingtalk_chat_use_main_llm),
            "dingtalk_chat_base_url": dingtalk_chat_base_url,
            "dingtalk_chat_model": dingtalk_chat_model,
            "dingtalk_chat_api_key": dingtalk_chat_api_key,
            "dingtalk_chat_timeout_seconds": dingtalk_chat_timeout_seconds,
            "dingtalk_chat_context_turns": dingtalk_chat_context_turns,
            "dingtalk_chat_requests_per_minute": dingtalk_chat_requests_per_minute,
            **({"dingtalk_chat_persona_prompt": dingtalk_chat_persona_prompt}
               if dingtalk_chat_persona_prompt is not None else {}),
            "dingtalk_admin_user_ids": dingtalk_admin_user_ids,
            "dingtalk_management_group_ids": dingtalk_management_group_ids,
            "memory_sync_enabled": normalize_checkbox(memory_sync_enabled),
            "memory_sync_auto_config": normalize_checkbox(memory_sync_auto_config) if memory_sync_auto_config is not None else None,
            "memory_sync_base_url": memory_sync_base_url,
            "memory_sync_cert": memory_sync_cert,
            "memory_sync_clear_cert": memory_sync_clear_cert,
            "memory_sync_remote_dir": memory_sync_remote_dir,
            "memory_sync_username": memory_sync_username,
            "memory_sync_password": memory_sync_password,
            "memory_sync_keep_versions": memory_sync_keep_versions,
            "memory_sync_auto_upload_after_memory_change": normalize_checkbox(
                memory_sync_auto_upload_after_memory_change
            ),
            "memory_sync_check_remote_on_startup": normalize_checkbox(memory_sync_check_remote_on_startup),
            "update_token": update_token,
            "llm_provider": llm_provider,
            "llm_base_url": llm_base_url,
            "llm_model": llm_model,
            "llm_api_key": llm_api_key,
            "siliconflow_api_key": siliconflow_api_key,
            "llm_timeout_seconds": llm_timeout_seconds,
            "llm_max_retries": llm_max_retries,
        }
    )
    scheduler.reload()
    dingtalk_stream_bot.reload()
    return JSONResponse(
        {
            "saved": True,
            "runtime": snapshot,
            "config_backup": backup,
            "scheduler": scheduler.status(),
            "dingtalk_stream": dingtalk_stream_bot.status(),
        }
    )


@app.post("/api/settings/export")
def api_export_configuration(passphrase: Annotated[str, Form()]) -> Response:
    with manager._lock:
        profile = config_transfer.export_profile(load_settings(), ENV_PATH, environment=os.environ)
    payload = config_transfer.encrypt_profile(profile, passphrase)
    return Response(payload, media_type="application/octet-stream",
                    headers={"Content-Disposition": 'attachment; filename="reagent-approval.rabconfig"'})


@app.post("/api/settings/import/preview")
def api_preview_configuration(profile: Annotated[UploadFile, File()], passphrase: Annotated[str, Form()]) -> JSONResponse:
    blob = profile.file.read(config_transfer.MAX_BYTES + 1)
    value = config_transfer.decrypt_profile(blob, passphrase)
    with manager._lock:
        _, _, changes = config_transfer.merge_profile(value, load_settings(), ENV_PATH)
        binding = configuration_binding(blob)
    ticket = security.issue_ticket("settings_import", binding)["ticket"]
    return JSONResponse({"changes": changes, "ticket": ticket})


def configuration_binding(blob: bytes) -> dict[str, str]:
    return {"file": hashlib.sha256(blob).hexdigest(),
            "target": config_transfer.config_revision(CONFIG_PATH, ENV_PATH)}


@app.post("/api/settings/import")
def api_import_configuration(profile: Annotated[UploadFile, File()], passphrase: Annotated[str, Form()],
                             ticket: Annotated[str, Form()]) -> JSONResponse:
    blob = profile.file.read(config_transfer.MAX_BYTES + 1)
    value = config_transfer.decrypt_profile(blob, passphrase)
    return apply_configuration(blob, value, ticket)


@app.post("/api/settings/webdav/{action}")
def dav_configuration(action: str, passphrase: Annotated[str, Form()] = "",
                      mode: Annotated[str, Form()] = "", ticket: Annotated[str, Form()] = ""):
    if action not in {"upload", "preview", "apply"} or mode not in {"public", "encrypted"}:
        raise HTTPException(400, "无效的配置操作。")
    encrypted = mode == "encrypted"
    if encrypted != bool(passphrase):
        raise HTTPException(400, "请核对备份类型和配置口令。")
    with manager._lock:
        if manager.running:
            raise HTTPException(409, "请等待当前任务结束。")
        settings = load_settings()
        service = MemorySyncService(root_dir=ROOT_DIR, settings=settings)
        upload = config_transfer.encode_dav(settings, ENV_PATH, passphrase) if action == "upload" else None
    try:
        blob = service.configuration(encrypted=encrypted, upload=upload)
    except MemorySyncError as error:
        message = "远端没有此类备份，请核对目录和备份类型。" if error.status_code == 404 else (
            "请先启用并保存 WebDAV，检查 HTTPS 地址、账号、应用密码和读写权限。")
        raise HTTPException(error.status_code, message) from None
    if action == "upload":
        return {"verified": True}
    value = config_transfer.decode_dav(blob, passphrase)
    if action == "preview":
        with manager._lock:
            local = load_settings()
            _, _, changes = config_transfer.merge_profile(value, local, ENV_PATH)
            return {"changes": changes, **security.issue_ticket("dav_import", configuration_binding(blob))}
    return apply_configuration(blob, value, ticket, operation="dav_import")


def apply_configuration(blob: bytes, value: dict, ticket: str, *, operation="settings_import"):
    from workbuddy_bridge import WorkBuddyBridge
    with manager._lock:
        if manager.running or TaskControl(ROOT_DIR).has_unsettled_recovery():
            raise HTTPException(status_code=409, detail="存在正在运行或等待恢复的任务，不能导入配置。")
        settings = load_settings()
        bridge = WorkBuddyBridge(ROOT_DIR, settings)
        with bridge.exclusive():
            if bridge.has_unsettled_batch():
                raise HTTPException(status_code=409, detail="存在未收尾的 WorkBuddy 批次或 ERP 操作，不能导入配置。")
            security.consume_ticket(ticket, operation, configuration_binding(blob))
            merged, updates, changes = config_transfer.merge_profile(value, settings, ENV_PATH)
            if changes:
                config_transfer.apply_profile(ROOT_DIR, CONFIG_PATH, ENV_PATH, merged, updates)
                load_dotenv(ENV_PATH, override=True)
        if changes:
            scheduler.reload()
    if changes:
        dingtalk_stream_bot.reload()
    return JSONResponse({"saved": True, "changes": len(changes)})


@app.post("/api/run")
def api_run(
    request: Request,
    action: Annotated[str, Form()],
    target_list_numbers: Annotated[str, Form()] = "",
    process_all_todos: Annotated[str, Form()] = "",
    process_all_todos_max: Annotated[str, Form()] = "50",
    approval_write_mode: Annotated[str, Form()] = "disabled",
    approval_write_min_confidence: Annotated[str, Form()] = "0.8",
    approval_write_batch_size: Annotated[str, Form()] = "3",
    erp_write_backend: Annotated[str, Form()] = "web_ui",
    pipeline_version: Annotated[str, Form()] = "v1",
    auto_pass: Annotated[str, Form()] = "false",
    workbuddy_batch_size: Annotated[str, Form()] = "",
    operation_ticket: Annotated[str, Form()] = "",
) -> JSONResponse:
    if pipeline_version.strip().lower() not in {"", "v1"}:
        raise HTTPException(status_code=400, detail="审批链路已固定为 V1，V2/V3 已停用。")
    allowed_actions = {"suggestions", "todo_export", "debug_capture", "judgement_capture", "erp_smoke", "api_discovery", "workbuddy_prepare", "workbuddy_import", "workbuddy_loop"}
    if action not in allowed_actions:
        raise HTTPException(status_code=400, detail=f"Unsupported action: {action}")

    raw_options = normalize_run_confirmation_options({
        "action": action,
        "target_list_numbers": target_list_numbers,
        "process_all_todos": process_all_todos,
        "process_all_todos_max": process_all_todos_max,
        "approval_write_mode": approval_write_mode,
        "approval_write_min_confidence": approval_write_min_confidence,
        "approval_write_batch_size": approval_write_batch_size,
        "erp_write_backend": erp_write_backend,
        "pipeline_version": "v1",
        "auto_pass": auto_pass,
        "workbuddy_batch_size": workbuddy_batch_size,
    })
    security.consume_ticket(operation_ticket, "run", raw_options)
    options = run_options(
        target_list_numbers=target_list_numbers,
        process_all_todos=process_all_todos,
        process_all_todos_max=process_all_todos_max,
        approval_write_mode=approval_write_mode,
        approval_write_min_confidence=approval_write_min_confidence,
        approval_write_batch_size=approval_write_batch_size,
        erp_write_backend=erp_write_backend,
        pipeline_version="v1",
        auto_pass=auto_pass,
    )
    if action == "workbuddy_loop":
        settings = load_settings()
        if (not options["TARGET_LIST_NUMBERS"]
                and options["PROCESS_ALL_TODOS"] == "true"
                and (settings.get("workbuddy") or {}).get("freeze_web_todo_scope") is True):
            options["FREEZE_TODO_SCOPE"] = "true"
        dry_run = normalize_checkbox(str((settings.get("app", {}) or {}).get("dry_run", False))) == "true"
        dry_run = dry_run or normalize_checkbox(os.getenv("APP_DRY_RUN") or os.getenv("DRY_RUN") or "false") == "true"
        from workbuddy_headless import workbuddy_dispatch_mode, workbuddy_headless_auto_pass_allowed
        wb_cfg = settings.get("workbuddy") or {}
        headless_blocks_auto_pass = (
            workbuddy_dispatch_mode(wb_cfg) == "headless"
            and not workbuddy_headless_auto_pass_allowed(wb_cfg)
        )
        if not dry_run and options["APPROVAL_WRITE_MODE"] != "disabled" and not headless_blocks_auto_pass:
            options["WORKBUDDY_AUTO_PASS"] = options["AUTO_PASS"] = "true"
        else:
            options["WORKBUDDY_AUTO_PASS"] = options["AUTO_PASS"] = "false"
    options.update(workbuddy_run_size(raw_options))
    return JSONResponse(manager.start(action, options))


@app.post("/api/run/prepare")
async def api_run_prepare(request: Request) -> JSONResponse:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="操作参数格式无效。")
    requested_pipeline = str(payload.get("pipeline_version") or "v1").strip().lower()
    if requested_pipeline != "v1":
        raise HTTPException(status_code=400, detail="审批链路已固定为 V1，V2/V3 已停用。")
    payload["pipeline_version"] = "v1"
    options = normalize_run_confirmation_options(payload)
    workbuddy_run_size(options)
    return JSONResponse(security.issue_ticket("run", options))


def workbuddy_run_size(options: dict[str, str]) -> dict[str, str]:
    from workbuddy_bridge import WEB_BATCH_TIMEOUTS, web_batch_sizes

    size = options.get("workbuddy_batch_size")
    if size is None and options.get("action") != "workbuddy_loop":
        return {}
    config = load_settings().get("workbuddy") or {}
    accepted = web_batch_sizes(config)
    if size is None:
        default = config.get("batch_size", 20)
        size = str(default if default in accepted else 20)
    if size not in {"20", "30", "50"}:
        raise HTTPException(status_code=422, detail="WorkBuddy 每批只能选择 20、30 或 50 条。")
    amount = int(size)
    canary = config.get("batch_size_canary") or {}
    trial = (
        amount not in accepted and config.get("fixed_result_writer") is True
        and canary.get("size") == amount and (amount != 50 or 30 in accepted)
        and canary.get("list_number") and options.get("target_list_numbers") == canary["list_number"]
        and options.get("process_all_todos") == "false" and options.get("approval_write_mode") == "generate_library"
    )
    if amount not in accepted and not trial:
        raise HTTPException(status_code=422, detail=f"WorkBuddy 每批 {size} 条尚未正式放行。")
    result = {"WORKBUDDY_BATCH_SIZE": size, "WORKBUDDY_RESULT_TIMEOUT_SECONDS": str(WEB_BATCH_TIMEOUTS[amount])}
    if trial:
        result["WORKBUDDY_CANARY_BATCH"] = "true"
    return result


@app.post("/api/stop")
def api_stop() -> JSONResponse:
    return JSONResponse(manager.stop())


@app.post("/api/safe-stop/prepare")
async def api_safe_stop_prepare(request: Request) -> JSONResponse:
    payload = await request.json()
    task_id = str(payload.get("task_id") or "") if isinstance(payload, dict) else ""
    status = manager.status(light=True)
    if not status.get("running") or task_id != status.get("task_id"):
        raise HTTPException(status_code=409, detail="任务已结束或已切换，请刷新状态。")
    return JSONResponse(security.issue_ticket("safe_stop", {"task_id": task_id}))


@app.post("/api/safe-stop")
async def api_safe_stop(request: Request) -> JSONResponse:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="操作参数格式无效。")
    task_id = str(payload.get("task_id") or "")
    security.consume_ticket(str(payload.get("ticket") or ""), "safe_stop", {"task_id": task_id})
    return JSONResponse(manager.request_safe_stop(task_id, {"source": "web"}))


@app.get("/api/stopped-tasks")
def api_stopped_tasks() -> JSONResponse:
    from workbuddy_bridge import WorkBuddyBridge

    tasks = TaskControl(ROOT_DIR).stopped(limit=None)
    bridge = WorkBuddyBridge(ROOT_DIR, load_settings())
    items = []
    idle = not manager.status(light=True).get("running") and not manager._unsettled_workbuddy_startup()
    for task in tasks:
        item = {key: task[key] for key in ("task_id", "action", "phase", "details", "state")}
        failed_dispatch = task["state"] == "failed"
        if failed_dispatch and not bridge.failed_dispatch_requires_review(task):
            continue
        issue = clearance_issue(ROOT_DIR, task, bridge)
        item["can_clear"] = idle and not issue
        item["clear_issue"] = issue if issue else ("请等待当前任务结束。" if not idle else "")
        item["can_resume"] = TaskControl.can_resume(task["action"], task["state"], task["details"])
        try:
            batch = bridge.review_batch(task)
            can_discard = bool(batch and bridge.can_discard_review(task, batch))
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            batch, can_discard = None, False
        if failed_dispatch and not can_discard:
            item["review_issue"] = "旧批次可能已有结果或写入记录，不能直接恢复或作废；可在进程结束后仅清除本地任务状态。"
        if batch:
            item["can_discard"] = can_discard
            item["lists"] = sorted({entry["input"]["试剂清单号"] for entry in batch["items"]})
        items.append(item)
        if len(items) >= 50:
            break
    return JSONResponse({"tasks": items})


def _task_clear_payload(payload: object) -> dict:
    if not isinstance(payload, dict) or payload.get("verified") is not True:
        raise HTTPException(status_code=400, detail="请先确认仅清除本地任务状态，保留 ERP 结果和批次审计。")
    task_id = payload.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise HTTPException(status_code=400, detail="缺少任务 ID。")
    return {"task_id": task_id, "verified": True}


def _require_idle_for_task_clear() -> None:
    if manager.status(light=True).get("running") or manager._unsettled_workbuddy_startup():
        raise HTTPException(status_code=409, detail="请等待当前任务结束后再清除旧任务状态。")


@app.post("/api/tasks/clear/prepare")
async def api_task_clear_prepare(request: Request) -> JSONResponse:
    payload = _task_clear_payload(await request.json())
    with manager._lock:
        _require_idle_for_task_clear()
        from workbuddy_bridge import WorkBuddyBridge
        task = TaskControl(ROOT_DIR).get(payload["task_id"])
        issue = clearance_issue(ROOT_DIR, task, WorkBuddyBridge(ROOT_DIR, load_settings()))
        if issue:
            raise HTTPException(status_code=409, detail=issue)
        payload["revision"] = clearance_revision(task)
        return JSONResponse({**security.issue_ticket("clear_task_state", payload), "revision": payload["revision"]})


@app.post("/api/tasks/clear")
async def api_task_clear(request: Request) -> JSONResponse:
    raw = await request.json()
    payload = _task_clear_payload(raw)
    payload["revision"] = str(raw.get("revision") or "")
    security.consume_ticket(str(raw.get("ticket") or ""), "clear_task_state", payload)
    with manager._lock:
        _require_idle_for_task_clear()
        try:
            result = clear_task_state(ROOT_DIR, load_settings(), payload["task_id"], payload["revision"], {"source": "web"})
        except (ValueError, RuntimeError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
    return JSONResponse(result)


@app.post("/api/resume/prepare")
async def api_resume_prepare(request: Request) -> JSONResponse:
    payload = await request.json()
    if not isinstance(payload, dict) or payload.get("verified") is not True:
        raise HTTPException(status_code=400, detail="必须先人工核对 ERP、投递状态和结果文件。")
    task_id = str(payload.get("task_id") or "")
    task = TaskControl(ROOT_DIR).get(task_id)
    discard = payload.get("discard") is True
    if not task or not (TaskControl.can_resume(task["action"], task["state"], task["details"])
                        or discard and TaskControl.failed_workbuddy_dispatch(task)):
        raise HTTPException(status_code=409, detail="原任务不是已人工停止状态。")
    if discard:
        return JSONResponse(security.issue_ticket("discard_workbuddy", {"task_id": task_id}))
    return JSONResponse(security.issue_ticket("resume", {"task_id": task_id, "verified": True}))


@app.post("/api/resume")
async def api_resume(request: Request) -> JSONResponse:
    payload = await request.json()
    if not isinstance(payload, dict) or payload.get("verified") is not True:
        raise HTTPException(status_code=400, detail="请先完成手工核对。")
    task_id = str(payload.get("task_id") or "")
    if payload.get("discard") is True:
        from web_runner import worker_may_be_alive
        from workbuddy_bridge import WorkBuddyBridge

        security.consume_ticket(str(payload.get("ticket") or ""), "discard_workbuddy", {"task_id": task_id})
        with manager._lock:
            if manager.running or manager._unsettled_workbuddy_startup():
                raise HTTPException(status_code=409, detail="请等待当前任务结束后再处置旧批次。")
            bridge = WorkBuddyBridge(ROOT_DIR, load_settings())
            with bridge.exclusive():
                task = TaskControl(ROOT_DIR).get(task_id)
                batch = bridge.review_batch(task)
                if (not batch or not (TaskControl.can_resume(task["action"], task["state"], task["details"])
                                      or TaskControl.failed_workbuddy_dispatch(task))
                        or worker_may_be_alive(task["details"].get("worker_pid"))):
                    raise HTTPException(status_code=409, detail="旧任务状态无法确认，当前不能作废。")
                try:
                    bridge.discard_review(task, batch)
                except ValueError as error:
                    raise HTTPException(status_code=409, detail=str(error)) from error
        return JSONResponse({"discarded": True, "batch_id": batch["batch_id"]})
    security.consume_ticket(str(payload.get("ticket") or ""), "resume", {"task_id": task_id, "verified": True})
    result = manager.resume_stopped_task(task_id)
    AuditLogger.from_settings(load_settings(), ROOT_DIR).info(json.dumps({"event": "manual_task_resume", "task_id": task_id, "started": bool(result.get("started"))}, ensure_ascii=False))
    return JSONResponse(result)


@app.post("/api/restart")
def api_restart() -> JSONResponse:
    _begin_program_shutdown(restart=True)
    return JSONResponse({"restarting": True, "old_process_id": os.getpid(), "message": "旧服务退出后将启动新服务；如未恢复请检查 web_ui_restart.log。"})


@app.post("/api/exit/prepare")
def api_exit_prepare() -> JSONResponse:
    _check_program_shutdown_ready()
    return JSONResponse(security.issue_ticket("exit_program", {}))


@app.post("/api/exit")
async def api_exit(request: Request) -> JSONResponse:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="操作参数格式无效。")
    security.consume_ticket(str(payload.get("ticket") or ""), "exit_program", {})
    _begin_program_shutdown(restart=False)
    return JSONResponse({"exiting": True, "message": "Web UI 正在正常退出。"})


@app.post("/api/review/confirm")
async def api_review_confirm(request: Request) -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，请先停止或等待任务结束后，再确认人工复核项。")
    payload = await request.json()
    return JSONResponse(confirm_review_item(payload))


@app.post("/api/review/llm_advice")
async def api_review_llm_advice(request: Request) -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，请等待结束后再生成第二意见。")
    result = await run_in_threadpool(generate_review_llm_advice, await request.json())
    if not result.get("generated") and not result.get("cached"):
        raise HTTPException(status_code=422, detail=result.get("message") or "LLM 第二意见生成失败。")
    return JSONResponse(result)


@app.post("/api/workbuddy/manual/refresh")
def refresh_manual_workbuddy_rows():
    from playwright.sync_api import Error as PlaywrightError
    from workbuddy_bridge import WorkBuddyBridge
    from workbuddy_manual import refresh_reviews
    bridge = WorkBuddyBridge(ROOT_DIR, load_settings())
    try:
        checked = refresh_reviews(bridge)
    except (ValueError, RuntimeError, OSError, KeyError, TypeError, PlaywrightError) as error:
        raise HTTPException(503, "ERP 回查未完成，请检查登录、网络及任务占用后重试。") from error
    return {**manual_workbuddy_rows(), "checked": checked}


def _manual_write_enabled(bridge):
    return (bridge.config.get("write_enabled") is True
            and bridge.settings.get("app", {}).get("dry_run", True) is False
            and normalize_checkbox(os.getenv("APP_DRY_RUN") or os.getenv("DRY_RUN") or "false") != "true")


@app.get("/api/workbuddy/manual")
def manual_workbuddy_rows():
    from category_mapper import erp_property_options
    from workbuddy_bridge import WorkBuddyBridge, review_can_be_rejudged
    from workbuddy_manual import review_candidates
    bridge = WorkBuddyBridge(ROOT_DIR, load_settings())
    rows = []
    models = {}
    unchecked = []
    queued = 0
    requested = None
    for batch, item, observation in review_candidates(bridge):
        bid = batch["batch_id"]
        identity = item["input"]
        if observation.get("status") != "pending":
            unchecked.append({"number": identity["试剂清单号"], "seq": identity["序号"],
                              "reason": {"identity_changed": "原明细已变更，请核实 ERP",
                                         "not_visible": "原清单或明细在 ERP 已不存在/不可见（无需写入）",
                                         "query_error": "上次回查未成功"}
                                         .get(observation.get("status"), "尚未回查")})
            continue
        if requested is None:
            requested = bridge._requested_rejudgments(hashlib.sha256(bridge.rules_path().read_bytes()).hexdigest())
        if (bid, item["key"]) in requested:
            queued += 1
            continue
        if bid not in models:
            models[bid] = {}
            path = bridge.batch_path(batch) / "rule_decisions.json"
            if batch.get("rule_decisions_sha256") and path.is_file():
                data = path.read_bytes()
                if hashlib.sha256(data).hexdigest() == batch["rule_decisions_sha256"]:
                    saved = json.loads(data)
                    models[bid] = {d["record_id"]: d for d in saved["decisions"]}
        decision = models[bid].get(item["key"], {})
        rule = decision.get("rule_result") or {}
        reason = item.get("detail", "").split("本地正式规则判定：")[0].strip()
        if decision.get("decision_origin") == "rule_engine_review" and rule.get("reason"):
            reason = rule["reason"]
        elif decision.get("decision_origin") == "higher_model_hazard_without_rule_proof":
            reason = "AI 建议的危险类别优先级更高，缺少可核对的原文依据。请核实资料后再选择类别。"
        elif reason.startswith("身份核验："):
            from workbuddy_evidence import raw_assessment
            reason = raw_assessment(reason).get("reason") or "身份核验信息不完整，请核对原始标签。"
        rows.append(dict(batch=bid, key=item["key"], number=identity["试剂清单号"], seq=identity["序号"],
                         name=identity["试剂名称"], cas=identity.get("CAS号", ""),
                         checked_at=observation.get("checked_at"),
                         can_rejudge=review_can_be_rejudged(batch, item, explicitly_requested=True),
                         has_decision=bool(decision),
                         model=decision.get("model_category"), local=rule.get("final_category"),
                         reason=reason[-320:]))
    return {"rows": rows, "categories": sorted(erp_property_options(bridge.settings)),
            "unchecked": unchecked, "queued": queued, "running": manager.running,
            "write_enabled": _manual_write_enabled(bridge),
            "recovery": TaskControl(ROOT_DIR).has_unsettled_recovery()}


@app.post("/api/workbuddy/manual/prepare")
@app.post("/api/workbuddy/manual")
async def manual_workbuddy_save(request: Request):
    from workbuddy_bridge import WorkBuddyBridge
    from workbuddy_manual import choices
    data = await request.json()
    if not isinstance(data, dict) or not isinstance(data.get("library"), bool):
        raise HTTPException(400, "无效的复核参数。")
    payload = {"rows": data.get("rows"), "library": data["library"]}
    if manager.running or TaskControl(ROOT_DIR).has_unsettled_recovery():
        raise HTTPException(409, "任务运行中或等待恢复，请稍后再确认。")
    bridge = WorkBuddyBridge(ROOT_DIR, load_settings())
    if not _manual_write_enabled(bridge):
        raise HTTPException(403, "当前为测试模式或 WorkBuddy 写入未开启。")
    try:
        with bridge.exclusive():
            selected = choices(bridge, payload["rows"])
    except (ValueError, RuntimeError) as error:
        raise HTTPException(409, str(error)) from error
    if request.url.path.endswith("/prepare"):
        return security.issue_ticket("manual_workbuddy", payload)
    security.consume_ticket(str(data.get("ticket", "")), "manual_workbuddy", payload)
    numbers = sorted({item["input"]["试剂清单号"] for _, item, _ in selected})
    return manager.start("workbuddy_import", {
        "TARGET_LIST_NUMBERS": ",".join(numbers), "PROCESS_ALL_TODOS": "false",
        "AUTO_PASS": "false", "WORKBUDDY_AUTO_PASS": "false",
        "APPROVAL_WRITE_MODE": "generate_library" if payload["library"] else "multi_page",
        "ERP_WRITE_BACKEND": "api_write_with_web_verify",
        "WORKBUDDY_MANUAL_ROWS": json.dumps(payload["rows"], ensure_ascii=False),
    })


@app.post("/api/workbuddy/rejudge_review")
async def api_workbuddy_rejudge_review(request: Request) -> JSONResponse:
    """Queue an explicit local rejudgment request, not an ERP operation."""
    from workbuddy_bridge import WorkBuddyBridge

    payload = await request.json()
    if (not isinstance(payload, dict) or not isinstance(payload.get("batch_id"), str)
            or not isinstance(payload.get("record_keys"), list)
            or not all(isinstance(key, str) for key in payload["record_keys"])
            or not isinstance(payload.get("reason"), str)):
        raise HTTPException(status_code=400, detail="须提供 batch_id、record_keys 和 reason。")
    with manager._lock:
        if manager.running or TaskControl(ROOT_DIR).has_unsettled_recovery():
            raise HTTPException(status_code=409, detail="任务正在运行或等待恢复，不能重新判定。")
        bridge = WorkBuddyBridge(ROOT_DIR, load_settings())
        try:
            from workbuddy_manual import available
            eligible = {i["key"] for b, i in available(bridge) if b["batch_id"] == payload["batch_id"]}
            if not set(payload["record_keys"]).issubset(eligible):
                raise ValueError("复核记录已变化，请刷新 ERP 状态后重新选择。")
            result = bridge.request_review_rejudgment(payload["batch_id"], payload["record_keys"], payload["reason"])
        except (ValueError, RuntimeError) as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
    return JSONResponse({"requested": True, "request": result, "erp_written": False})


@app.delete("/api/review")
async def api_review_delete(request: Request) -> JSONResponse:
    if manager.status().get("running"):
        raise HTTPException(status_code=409, detail="当前自动化任务正在运行，请先停止或等待任务结束后，再删除人工复核项。")
    payload = await request.json()
    result = delete_review_item(payload)
    if not result.get("deleted"):
        raise HTTPException(status_code=404, detail=result.get("message") or "人工复核项不存在。")
    return JSONResponse(result)


@app.get("/artifacts/{filename}")
def download_artifact(filename: str) -> FileResponse:
    path = artifact_path_for_download(filename)
    if path is None:
        raise HTTPException(status_code=404, detail="Artifact not found")
    return FileResponse(path)


def artifact_path_for_download(filename: str) -> Path | None:
    from web_runner import is_downloadable_artifact

    log_dir = LOG_DIR.resolve()
    path = (log_dir / filename).resolve()
    try:
        path.relative_to(log_dir)
    except ValueError:
        return None
    if not path.exists() or not path.is_file() or not is_downloadable_artifact(path):
        return None
    return path


def run_options(
    *,
    target_list_numbers: str,
    process_all_todos: str,
    process_all_todos_max: str,
    approval_write_mode: str,
    approval_write_min_confidence: str,
    approval_write_batch_size: str,
    erp_write_backend: str,
    auto_pass: str,
    pipeline_version: str = "v1",
) -> dict[str, str]:
    list_numbers = dict.fromkeys(
        normalize_todo_list_number(number) for number in parse_target_list_numbers(target_list_numbers)
    )
    return {
        "TARGET_LIST_NUMBER": "",
        "TARGET_LIST_NUMBERS": ",".join(list_numbers),
        "PROCESS_ALL_TODOS": normalize_checkbox(process_all_todos),
        "PROCESS_ALL_TODOS_MAX": process_all_todos_max.strip() or "50",
        "APPROVAL_WRITE_MODE": normalize_web_write_mode(approval_write_mode),
        "APPROVAL_WRITE_MIN_CONFIDENCE": approval_write_min_confidence.strip() or "0.8",
        "APPROVAL_WRITE_BATCH_SIZE": approval_write_batch_size.strip() or "3",
        "ERP_WRITE_BACKEND": normalize_erp_write_backend(erp_write_backend),
        "APPROVAL_PIPELINE_VERSION": normalize_pipeline_version(pipeline_version, emit_deprecation=True),
        "AUTO_PASS": normalize_checkbox(auto_pass),
    }


def dingtalk_run_options(list_number: str = "", pipeline: str = "workbuddy") -> dict[str, str]:
    if pipeline not in {"workbuddy", "v1"}:
        raise ValueError("不支持的审批链路。")
    runtime = runtime_config_snapshot()
    settings = load_settings()
    if pipeline == "workbuddy":
        from workbuddy_headless import preflight as headless_preflight, workbuddy_dispatch_mode, workbuddy_mode_enabled
        workbuddy = settings.get("workbuddy", {}) or {}
        if workbuddy_dispatch_mode(workbuddy) == "headless":
            if not workbuddy_mode_enabled(workbuddy):
                raise ValueError("WorkBuddy 无头模式未启用。")
            issue = headless_preflight(workbuddy)
            if issue:
                raise ValueError(issue)
        else:
            if not workbuddy.get("desktop_enabled", False):
                raise ValueError("WorkBuddy 客户端自动投递未启用。")
            if client_path(str(workbuddy.get("executable") or "")) is None:
                raise ValueError("WorkBuddy 程序路径无效，请先在本机完成客户端配置。")
    target_list_number = str(list_number or "").strip()
    options = run_options(
        target_list_numbers=target_list_number,
        process_all_todos="false" if target_list_number else "true",
        process_all_todos_max=str(runtime.get("process_all_todos_max") or "50"),
        approval_write_mode=str(runtime.get("approval_write_mode") or "disabled"),
        approval_write_min_confidence=str(runtime.get("approval_write_min_confidence") or "0.8"),
        approval_write_batch_size=str(runtime.get("approval_write_batch_size") or "3"),
        erp_write_backend=str(runtime.get("erp_write_backend") or "web_ui"),
        pipeline_version="v1",
        auto_pass=str(runtime.get("auto_pass") or "false"),
    )
    options["FREEZE_TODO_SCOPE"] = "true"
    if pipeline == "workbuddy":
        try:
            options.update(workbuddy_run_size({"workbuddy_batch_size": "50"}))
        except HTTPException as error:
            raise ValueError(str(error.detail)) from error
    dry_run = normalize_checkbox(str((settings.get("app", {}) or {}).get("dry_run", False))) == "true"
    dry_run = dry_run or normalize_checkbox(os.getenv("APP_DRY_RUN") or os.getenv("DRY_RUN") or "false") == "true"
    options["DINGTALK_TRIAL_MODE"] = "true" if dry_run or options["APPROVAL_WRITE_MODE"] == "disabled" else "false"
    if pipeline == "workbuddy":
        from workbuddy_headless import workbuddy_dispatch_mode, workbuddy_headless_auto_pass_allowed
        headless_blocks_auto_pass = (
            workbuddy_dispatch_mode(workbuddy) == "headless"
            and not workbuddy_headless_auto_pass_allowed(workbuddy)
        )
        options["WORKBUDDY_AUTO_PASS"] = options["AUTO_PASS"] = (
            "true" if (options["DINGTALK_TRIAL_MODE"] == "false" and not headless_blocks_auto_pass) else "false")
    if pipeline == "workbuddy" and options["DINGTALK_TRIAL_MODE"] == "false":
        if not workbuddy.get("write_enabled", False):
            raise ValueError("WorkBuddy 正式写入尚未启用。")
        if options["ERP_WRITE_BACKEND"] != "api_write_with_web_verify":
            raise ValueError("WorkBuddy 正式回写需要接口写入后端 api_write_with_web_verify。")
        erp_api = settings.get("erp_api", {}) or {}
        if erp_api.get("enabled_for_write") is not True or str((erp_api.get("discovery", {}) or {}).get("status") or "").lower() != "verified":
            raise ValueError("ERP API 尚未验证或未启用写入。")
    return options


def normalize_checkbox(value: str) -> str:
    return "true" if str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"} else "false"


def web_ui_restart_command(*, frozen: bool | None = None) -> tuple[list[str], str]:
    is_frozen = bool(getattr(sys, "frozen", False) if frozen is None else frozen)
    if is_frozen:
        return [sys.executable], str(ROOT_DIR)

    host = os.getenv("WEB_UI_HOST", "127.0.0.1")
    port = os.getenv("WEB_UI_PORT", "8000")
    return (
        [
            sys.executable,
            "-m", "web_server_control",
            "--host", host,
            "--port", port,
        ],
        str(SOURCE_ROOT / "src"),
    )


def _check_program_shutdown_ready() -> None:
    if not callable(getattr(app.state, "request_server_shutdown", None)):
        raise HTTPException(status_code=409, detail="当前为开发热重载模式，请在启动终端停止程序。")
    if manager.status(light=True).get("running") or _pending_workbuddy_shutdown():
        raise HTTPException(status_code=409, detail="任务仍在运行或 WorkBuddy 结果待核对，请先安全停止并核对。")


def _pending_workbuddy_shutdown() -> bool:
    from workbuddy_bridge import WorkBuddyBridge

    bridge = None

    def failed_requires_review(task: dict[str, Any]) -> bool:
        nonlocal bridge
        if bridge is None:
            bridge = WorkBuddyBridge(ROOT_DIR, load_settings())
        return bridge.failed_dispatch_requires_review(task)

    return manager._unsettled_workbuddy_startup() or TaskControl(ROOT_DIR).has_unresolved_workbuddy(failed_requires_review)


def _begin_program_shutdown(*, restart: bool) -> None:
    _check_program_shutdown_ready()
    if not manager.begin_shutdown():
        raise HTTPException(status_code=409, detail="任务状态已变化或程序正在退出，请刷新后重试。")
    try:
        if restart:
            schedule_web_ui_restart()
        shutdown = app.state.request_server_shutdown
        threading.Timer(0.5, shutdown).start()
    except (OSError, RuntimeError) as error:
        manager.cancel_shutdown()
        raise HTTPException(status_code=500, detail=f"程序操作未启动：{error}") from error


def schedule_web_ui_restart() -> None:
    command, cwd = web_ui_restart_command()
    host = os.getenv("WEB_UI_HOST", "127.0.0.1")
    port = os.getenv("WEB_UI_PORT", "8000")
    log_path = LOG_DIR / "web_ui_restart.log"
    helper = [sys.executable]
    if not getattr(sys, "frozen", False):
        helper += ["-m", "web_server_control"]
    helper += ["--restart-after", "--host", host, "--port", port,
               "--command", json.dumps(command), "--cwd", cwd, "--log", str(log_path)]
    flags = 0
    if os.name == "nt":
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS | subprocess.CREATE_NO_WINDOW
    with log_path.open("a", encoding="utf-8") as output:
        subprocess.Popen(helper, cwd=cwd, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                         creationflags=flags, close_fds=True)


def delayed_exit() -> None:
    time.sleep(1.5)
    os._exit(0)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("web_app:app", host="127.0.0.1", port=8000, reload=True)
