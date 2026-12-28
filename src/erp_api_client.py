from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any
from urllib.parse import urljoin

from playwright.sync_api import Page

from reagent_data_minimizer import is_ignored_reagent_metadata_key


ALLOWED_ERP_WRITE_BACKENDS = {"web_ui", "api_read_web_write", "api_write_with_web_verify"}


def normalize_erp_write_backend(value: Any, *, default: str = "web_ui") -> str:
    normalized = str(value or "").strip().lower()
    if normalized in ALLOWED_ERP_WRITE_BACKENDS:
        return normalized
    return default if default in ALLOWED_ERP_WRITE_BACKENDS else "web_ui"


@dataclass
class ApiWriteResult:
    attempted: bool
    saved: bool
    verified: bool
    detail: str = ""
    fallback_to_web: bool = True
    record_id: str = ""


class ErpApiUnsupported(RuntimeError):
    pass


class ErpListNotPending(ErpApiUnsupported):
    """Confirmed non-pending state, detected before issuing any match write."""


def require_pending_match_records(records: list[dict[str, Any]]) -> None:
    states = {str(row.get("_erp_parent_state") or "").strip() for row in records}
    if not records or len(states) != 1 or "" in states:
        raise ErpApiUnsupported("ERP matching cannot confirm one nonempty list and its state.")
    if states != {"wait"}:
        raise ErpListNotPending(f"ERP list is no longer pending: {next(iter(states))}")


class ErpRpcError(ErpApiUnsupported):
    def __init__(self, model: str, method: str, error: dict[str, Any]):
        data = error.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        self.exception_name = str(data.get("name") or "")
        self.business_message = str(data.get("message") or error.get("message") or "Unknown ERP error")
        super().__init__(f"ERP {model}.{method}: {self.business_message}")


class ErpApiClient:
    """Configuration-driven ERP API adapter.

    The adapter fails closed until real ERP endpoints and field mappings have
    been discovered and explicitly enabled. It reuses Playwright's logged-in
    request context, so it does not bypass ERP permissions.
    """

    DEFAULT_RECORD_ID_FIELDS = ("id", "recordId", "record_id", "detailId", "detail_id", "reagentId", "reagent_id")
    DEFAULT_RECORD_LIST_KEYS = ("records", "rows", "data", "list", "items")
    DEFAULT_PROPERTY_FIELDS = ("物化特性", "physicochemicalProperty", "property", "propertyName")
    DEFAULT_ODOO_LINE_FIELDS = (
        "id", "name", "cas_code", "box_num", "spec", "spec_unit_id", "type", "desc",
        "phchproperty_id", "refer_single_price", "approval_desc", "is_danger",
        "reagent_list_id", "price_approval_desc", "price_state", "phchproperty_name", "sequence",
    )

    def __init__(self, page: Page, settings: dict[str, Any] | None = None):
        self.page = page
        self.settings = settings or {}
        self.api_settings = self.settings.get("erp_api") or {}
        self.endpoints = self.api_settings.get("endpoints") or {}
        self.field_mapping = self.api_settings.get("field_mapping") or {}
        self.protocol = str(self.api_settings.get("protocol") or "rest").strip().lower()
        self.rpc_settings = self.api_settings.get("rpc") or {}
        self._property_id_cache: dict[str, int] = {}
        self.include_workbuddy_formulation = False

    def configuration_status(self) -> dict[str, Any]:
        missing = []
        for name in ("reagent_detail", "save_property"):
            if not self._endpoint(name):
                missing.append(f"endpoints.{name}")
        if not self._record_id_fields():
            missing.append("record_id_fields")
        if not self._property_fields():
            missing.append("property_fields")
        discovery_status = str((self.api_settings.get("discovery") or {}).get("status") or "disabled").strip()
        return {
            "configured": not missing,
            "write_enabled": self.write_enabled(),
            "write_verified": discovery_status == "verified",
            "discovery_status": discovery_status,
            "missing": missing,
        }

    def write_enabled(self) -> bool:
        discovery = self.api_settings.get("discovery") or {}
        return bool(
            self.api_settings.get("enabled_for_write") is True
            and str(discovery.get("status") or "").strip().lower() == "verified"
        )

    def fetch_todo_tasks(self, *, all_pages: bool = False) -> list[dict[str, Any]]:
        if self.protocol == "odoo_jsonrpc":
            records = []
            page_size = max(1, int(self.rpc_settings.get("todo_limit") or 50))
            offset = 0
            seen: set[str] = set()
            while True:
                page_records = self._rpc_search_read(
                    self._rpc_model("list_model", "reagent.list"),
                    [["state", "=", "wait"]],
                    ["name", "state", "approval_schedule"],
                    limit=page_size, offset=offset, order="id DESC",
                )
                for record in page_records:
                    key = str(record.get("id") or record.get("name") or "")
                    if key in seen:
                        raise ErpApiUnsupported("ERP todo pagination returned duplicate records.")
                    seen.add(key)
                records.extend(page_records)
                if not all_pages or len(page_records) < page_size:
                    break
                offset += len(page_records)
            return [self.normalize_record(record) for record in records]
        payload = self._get_json_endpoint("todo_tasks")
        return [self.normalize_record(record) for record in self._extract_records(payload)]

    def fetch_reagent_detail(self, list_number: str) -> list[dict[str, Any]]:
        if self.protocol == "odoo_jsonrpc":
            return self._fetch_odoo_reagent_detail(list_number)
        endpoint = self._endpoint("reagent_detail")
        if not endpoint:
            raise ErpApiUnsupported("ERP API reagent_detail endpoint is not configured.")

        records: list[dict[str, Any]] = []
        pagination = self.api_settings.get("pagination") or {}
        page_param = str(pagination.get("page_param") or "pageNum")
        page_size_param = str(pagination.get("page_size_param") or "pageSize")
        list_number_param = str(pagination.get("list_number_param") or "listNumber")
        page_size = int(pagination.get("page_size") or 200)
        max_pages = int(pagination.get("max_pages") or 50)

        for page_number in range(1, max_pages + 1):
            params = {
                list_number_param: list_number,
                page_param: page_number,
                page_size_param: page_size,
            }
            method = str(self.api_settings.get("reagent_detail_method") or "GET").strip().upper()
            if method not in {"GET", "POST"}:
                raise ErpApiUnsupported(f"Unsupported ERP API reagent detail method: {method}")
            payload = self._request_json(method, endpoint, **({"params": params} if method == "GET" else {"data": params}))
            page_records = self._extract_records(payload)
            records.extend(self.normalize_record(record) for record in page_records)
            if not self._has_next_page(payload, page_number, page_size, len(page_records)):
                break
        return records

    def match_reagent_list(self, list_number: str) -> dict[str, Any]:
        """Invoke the ERP list-level button once and return its read-back changes."""
        if self.protocol != "odoo_jsonrpc" or not self.write_enabled():
            raise ErpApiUnsupported("ERP matching requires verified Odoo API writes.")
        before = self.fetch_reagent_detail(list_number)
        require_pending_match_records(before)
        if any(not self.record_id_from_record(r) or "phchproperty_id" not in r for r in before):
            raise ErpApiUnsupported("ERP matching requires stable line ids and category fields.")
        parent_ids = {str(r.get("_erp_parent_id") or "") for r in before}
        if len(parent_ids) != 1 or not next(iter(parent_ids)).isdigit():
            raise ErpApiUnsupported("ERP matching needs one stable parent id.")
        self._rpc_call(self._rpc_model("list_model", "reagent.list"),
                       "get_phchproperty_nature", [int(next(iter(parent_ids)))],
                       {"context": self._odoo_rpc_context()})
        after = self.fetch_reagent_detail(list_number)
        old = {self.record_id_from_record(r): r for r in before}
        new = {self.record_id_from_record(r): r for r in after}
        if (len(old) != len(before) or len(new) != len(after) or set(old) != set(new)
                or any(r.get("_erp_parent_state") != "wait" or "phchproperty_id" not in r for r in after)):
            raise ErpApiUnsupported("ERP list changed during matching; stopped for reconciliation.")
        changes = [{"record_id": key, "before": self._odoo_property_identity(old[key]),
                    "after": self._odoo_property_identity(new[key])}
                   for key in old if self._odoo_property_identity(old[key]) != self._odoo_property_identity(new[key])]
        if any(c["before"][0] for c in changes):
            raise ErpApiUnsupported(f"ERP matching changed existing categories; reconciliation required: {changes}")
        return {"list_number": list_number, "changes": changes, "records": after}

    def generate_reagent_library_by_id(self, record_id: str, identity: dict[str, Any], category: str) -> dict[str, Any]:
        """Never confirms the ERP's separate existing-library overwrite operation."""
        if self.protocol != "odoo_jsonrpc" or not self.write_enabled():
            raise ErpApiUnsupported("ERP library generation requires verified Odoo API writes.")
        record = self._read_odoo_line_record(record_id)
        if (not record or not identity.get("试剂名称")
                or self._text(identity.get("试剂名称")) != self._text(record.get("name"))
                or self._normalize_cas(identity.get("CAS号")) != self._normalize_cas(record.get("cas_code"))
                or not self.identity_matches_record(identity, self.normalize_record(record))):
            raise ErpApiUnsupported("ERP library generation blocked: line identity changed.")
        if self._odoo_property_identity(record)[1] != category:
            raise ErpApiUnsupported("ERP library generation blocked: saved category differs.")
        parent = record.get("reagent_list_id")
        parent_id = parent[0] if isinstance(parent, (list, tuple)) and parent else None
        if not parent_id:
            raise ErpApiUnsupported("ERP library generation blocked: parent identity/state changed.")
        parents = self._rpc_search_read(self._rpc_model("list_model", "reagent.list"),
                                       [["id", "=", parent_id]],
                                       ["name", "state"], limit=2)
        if (len(parents) != 1 or parents[0].get("id") != parent_id
                or str(parents[0].get("name") or "") != str(identity.get("试剂清单号") or "")):
            raise ErpApiUnsupported("ERP library generation blocked: parent identity/state changed.")
        if parents[0].get("state") == "yes":
            return {"status": "skipped_list_approved", "detail": "ERP 清单已通过，未补写试剂库。"}
        if parents[0].get("state") != "wait":
            raise ErpApiUnsupported("ERP library generation blocked: parent identity/state changed.")
        name, cas = record.get("name"), record.get("cas_code") or False
        domain = [["name", "=", name], ["cas_code", "=", cas]]
        model = "reagent.cas"
        before = self._rpc_search_read(model, domain, ["name", "cas_code", "phchproperty_id"], limit=100)
        try:
            result = self._rpc_call(self._rpc_model("line_model", "reagent.list.line"),
                                    "add_reagent_cas", [int(record_id)], {"context": self._odoo_rpc_context()})
        except ErpRpcError as error:
            if (error.exception_name == "odoo.exceptions.ValidationError"
                    and "试剂库已存在，并且没有修改项" in error.business_message):
                return {"status": "existing_unchanged", "detail": error.business_message}
            raise
        if isinstance(result, dict) and result.get("reagent_id"):
            return {"status": "needs_confirmation", "detail": "ERP 试剂库已存在且需要修改确认；未覆盖。",
                    "library_id": result["reagent_id"]}
        after = self._rpc_search_read(model, domain, ["name", "cas_code", "phchproperty_id"], limit=100)
        old_ids = {r["id"] for r in before}
        created = [r for r in after if r["id"] not in old_ids and self._odoo_property_identity(r) == self._odoo_property_identity(record)]
        if result and len(created) == 1:
            return {"status": "created_verified", "detail": "试剂库新建成功并已回读核对。", "library_id": created[0]["id"]}
        return {"status": "unverified", "detail": "生成请求已返回，但未确认唯一新建记录；不自动重试。"}

    def recheck_reagent_library_by_id(
        self, record_id: str, identity: dict[str, Any], library_id: Any,
    ) -> dict[str, Any]:
        """Read back an operator-resolved library prompt; issue no ERP mutation."""
        if self.protocol != "odoo_jsonrpc":
            raise ErpApiUnsupported("试剂库重新核对需要 Odoo 读取接口。")
        if not str(library_id or "").isdigit():
            raise ErpApiUnsupported("缺少原试剂库记录 ID，不能确认关联关系。")
        record = self._read_odoo_line_record(record_id)
        if (not record or str(record.get("id")) != str(record_id)
                or not self._text(identity.get("试剂名称"))
                or self._text(record.get("name")) != self._text(identity.get("试剂名称"))
                or self._normalize_cas(record.get("cas_code")) != self._normalize_cas(identity.get("CAS号"))
                or not self.identity_matches_record(identity, self.normalize_record(record))
                or any(self._text(record.get(k)) != self._text(identity.get(k)) for k in ("type", "desc"))):
            raise ErpApiUnsupported("重新核对失败：ERP 明细身份或判定相关信息已变化。")
        parent = record.get("reagent_list_id")
        parent_id = parent[0] if isinstance(parent, (list, tuple)) and parent else None
        parents = self._rpc_search_read(self._rpc_model("list_model", "reagent.list"),
            [["id", "=", parent_id]], ["name", "state"], limit=2)
        if (len(parents) != 1 or parents[0].get("state") != "wait"
                or parents[0].get("name") != identity.get("试剂清单号")):
            raise ErpApiUnsupported("重新核对失败：清单身份或待审批状态已变化。")
        libraries = self._rpc_search_read("reagent.cas", [["id", "=", int(library_id)]],
            ["name", "cas_code", "phchproperty_id"], limit=2)
        if (len(libraries) != 1 or str(libraries[0].get("id")) != str(library_id)
                or self._text(libraries[0].get("name")) != self._text(record.get("name"))
                or self._normalize_cas(libraries[0].get("cas_code")) != self._normalize_cas(record.get("cas_code"))
                or not self._odoo_property_identity(record)[0]
                or self._odoo_property_identity(libraries[0]) != self._odoo_property_identity(record)):
            raise ErpApiUnsupported("重新核对失败：ERP 明细与原试剂库记录的身份或分类不一致。")
        return {"status": "existing_unchanged", "library_id": int(library_id),
                "erp_category": self._odoo_property_identity(record)[1],
                "detail": "已重新回读确认 ERP 明细与原试剂库记录一致；未执行覆盖。"}

    def resolve_reagent_record_id(
        self,
        suggestion: dict[str, Any],
        records: list[dict[str, Any]] | None = None,
    ) -> tuple[str, dict[str, Any]]:
        candidates = records
        if candidates is None:
            list_number = str(suggestion.get("试剂清单号") or suggestion.get("清单号") or "").strip()
            if not list_number:
                raise ErpApiUnsupported("ERP API record lookup needs a list number.")
            candidates = self.fetch_reagent_detail(list_number)

        expected_sequence = self._text(suggestion.get("序号"))
        expected_name = self._text(
            suggestion.get("试剂名称")
            or suggestion.get("ERP原始名")
            or suggestion.get("清洗后名称")
            or suggestion.get("标准化名称")
        )
        expected_cas = self._normalize_cas(suggestion.get("CAS号"))

        best: tuple[int, dict[str, Any]] | None = None
        for record in candidates:
            score = 0
            record_sequence = self._text(record.get("序号") or record.get("sequence"))
            record_name = self._text(record.get("试剂名称") or record.get("name") or record.get("reagent_name"))
            record_cas = self._normalize_cas(record.get("CAS号") or record.get("cas"))
            if expected_sequence and record_sequence == expected_sequence:
                score += 10
            if expected_name and record_name and (expected_name == record_name or expected_name in record_name or record_name in expected_name):
                score += 4
            if expected_cas and record_cas and expected_cas == record_cas:
                score += 3
            if score and (best is None or score > best[0]):
                best = (score, record)

        if not best or best[0] < 10:
            raise ErpApiUnsupported("ERP API could not resolve a stable reagent record id from detail records.")

        record_id = self.record_id_from_record(best[1])
        if not record_id:
            raise ErpApiUnsupported("ERP API detail record matched identity but does not contain a stable record id.")
        return record_id, best[1]

    def record_id_from_record(self, record: dict[str, Any]) -> str:
        for key in self._record_id_fields():
            value = record.get(key)
            if value not in (None, ""):
                return str(value).strip()
        return ""

    def save_physicochemical_property(
        self,
        suggestion: dict[str, Any],
        erp_category: str,
        *,
        allow_canary: bool = False,
    ) -> ApiWriteResult:
        if not self._endpoint("save_property"):
            return ApiWriteResult(
                attempted=False,
                saved=False,
                verified=False,
                detail="ERP API save_property endpoint is not configured.",
                fallback_to_web=True,
            )
        if not self.write_enabled() and not allow_canary:
            return ApiWriteResult(
                attempted=False,
                saved=False,
                verified=False,
                detail="ERP API write is disabled by erp_api.enabled_for_write=false.",
                fallback_to_web=True,
            )
        if not self._identity_is_complete(suggestion):
            return ApiWriteResult(
                attempted=True,
                saved=False,
                verified=False,
                detail="ERP API write blocked because reagent identity is incomplete.",
                fallback_to_web=True,
            )
        try:
            record_id = str(suggestion.get("_erp_record_id") or "").strip()
            record = suggestion.get("_erp_record")
            if not record_id or not isinstance(record, dict):
                records = self.fetch_reagent_detail(
                    str(suggestion.get("试剂清单号") or suggestion.get("清单号") or "").strip()
                )
                record_id, record = self.resolve_reagent_record_id(suggestion, records)
            return self.save_physicochemical_property_by_id(
                record_id, erp_category, suggestion, record, allow_canary=allow_canary
            )
        except ErpApiUnsupported as error:
            return ApiWriteResult(
                attempted=True,
                saved=False,
                verified=False,
                detail=str(error),
                fallback_to_web=True,
            )

    def save_physicochemical_property_by_id(
        self,
        record_id: str,
        erp_category: str,
        identity: dict[str, Any],
        record: dict[str, Any] | None = None,
        *,
        allow_canary: bool = False,
    ) -> ApiWriteResult:
        if not self.write_enabled() and not allow_canary:
            return ApiWriteResult(
                attempted=False,
                saved=False,
                verified=False,
                detail="ERP API write is disabled by erp_api.enabled_for_write=false.",
                fallback_to_web=True,
                record_id=record_id,
            )
        endpoint = self._endpoint("save_property")
        if not endpoint:
            return ApiWriteResult(False, False, False, "ERP API save_property endpoint is not configured.", True, record_id)
        if record and not self.identity_matches_record(identity, record):
            return ApiWriteResult(True, False, False, "ERP API write blocked because identity does not match detail record.", True, record_id)

        if self.protocol == "odoo_jsonrpc":
            return self._save_odoo_property(record_id, erp_category, identity, record, allow_canary=allow_canary)

        payload = self._save_payload(record_id, erp_category, identity)
        method = str(self.api_settings.get("save_method") or "POST").strip().upper()
        if method not in {"POST", "PUT", "PATCH"}:
            return ApiWriteResult(True, False, False, f"Unsupported ERP API save method: {method}", True, record_id)
        response_payload = self._request_json(method, endpoint, **self._save_request_kwargs(payload))
        if not self._response_successful(response_payload):
            return ApiWriteResult(True, False, False, "ERP API save_property response did not match success indicators.", True, record_id)
        verified = self.verify_physicochemical_property(record_id, erp_category, identity)
        return ApiWriteResult(True, True, verified, "ERP API write saved and verified." if verified else "ERP API write saved but verify failed.", True, record_id)

    def verify_physicochemical_property(
        self,
        record_id: str,
        expected: str,
        identity: dict[str, Any] | None = None,
    ) -> bool:
        if self.protocol == "odoo_jsonrpc":
            expected_id = self._odoo_property_id(expected)
            attempts = max(1, int(self.api_settings.get("verify_attempts") or 3))
            configured_delays = self.api_settings.get("verify_delays_seconds") or [0.5, 1.0, 2.0]
            delays: list[float] = []
            for value in configured_delays:
                try:
                    delays.append(max(0.0, float(value)))
                except (TypeError, ValueError):
                    continue
            for attempt in range(attempts):
                record = self._read_odoo_line_property(record_id)
                if record is not None:
                    actual_id, actual_name = self._odoo_property_identity(record)
                    if actual_id == expected_id or self._text(actual_name) == self._text(expected):
                        return True
                if attempt < attempts - 1:
                    time.sleep(delays[min(attempt, len(delays) - 1)] if delays else 0.5)
            return False
        endpoint = self._endpoint("verify_property") or self._endpoint("reagent_detail")
        if not endpoint:
            return False
        params = {"id": record_id}
        if identity:
            list_number = str(identity.get("试剂清单号") or identity.get("清单号") or "").strip()
            if list_number:
                params["listNumber"] = list_number
        method = str(self.api_settings.get("reagent_detail_method") or "GET").strip().upper()
        if method not in {"GET", "POST"}:
            return False
        payload = self._request_json(method, endpoint, **({"params": params} if method == "GET" else {"data": params}))
        records = [self.normalize_record(record) for record in self._extract_records(payload)]
        if not records and isinstance(payload, dict):
            records = [self.normalize_record(payload)]
        for record in records:
            if self.record_id_from_record(record) and self.record_id_from_record(record) != str(record_id):
                continue
            value = self._record_property_value(record)
            if self._text(value) == self._text(expected):
                return True
        return False

    def confirm_property_twice_by_id(self, record_id: str, expected: str, identity: dict[str, Any]) -> bool:
        """Require two independent stable-id reads before accepting an API save."""
        if self.protocol != "odoo_jsonrpc":
            return self.verify_physicochemical_property(record_id, expected, identity) and self.verify_physicochemical_property(record_id, expected, identity)
        expected_id = self._odoo_property_id(expected)
        for attempt in range(2):
            record = self._read_odoo_line_property(record_id)
            if not record or not record.get("sequence") or not record.get("name") or not self.identity_matches_record(identity, record):
                return False
            actual_id, actual_name = self._odoo_property_identity(record)
            if actual_id != expected_id or (actual_name and self._text(actual_name) != self._text(expected)):
                return False
            if attempt == 0:
                time.sleep(0.5)
        return True

    def update_cas_by_id(
        self,
        record_id: str,
        candidate_cas: str,
        identity: dict[str, Any],
        *,
        allow_canary: bool = False,
    ) -> ApiWriteResult:
        """Fill a missing/invalid CAS through the stable Odoo line record.

        This deliberately has no broad REST fallback: the discovered REST
        protocol currently verifies only physicochemical properties.  A CAS
        update must fail closed rather than infer an unverified payload shape.
        """
        candidate = self._normalize_cas(candidate_cas)
        if not self._valid_cas(candidate):
            return ApiWriteResult(True, False, False, "Candidate CAS failed format/checksum validation.", False, record_id)
        if not self.write_enabled() and not allow_canary:
            return ApiWriteResult(False, False, False, "ERP API CAS write is disabled by erp_api.enabled_for_write=false.", False, record_id)
        if self.protocol != "odoo_jsonrpc":
            return ApiWriteResult(False, False, False, "CAS auto-fill requires the verified Odoo JSON-RPC write protocol.", False, record_id)
        try:
            fresh_record = self._read_odoo_line_record(record_id)
            if fresh_record is None:
                return ApiWriteResult(True, False, False, "ERP API could not read the target line before CAS update.", False, record_id)
            normalized = self.normalize_record(fresh_record)
            if not self.identity_matches_record(identity, normalized):
                return ApiWriteResult(True, False, False, "ERP CAS update blocked because stable record identity changed.", False, record_id)
            current_cas = self._normalize_cas(fresh_record.get("cas_code"))
            if self._valid_cas(current_cas):
                return ApiWriteResult(True, False, False, "ERP CAS update blocked because the current CAS is already valid.", False, record_id)
            parent = fresh_record.get("reagent_list_id")
            parent_id = parent[0] if isinstance(parent, (list, tuple)) and parent else parent
            if parent_id in (None, ""):
                return ApiWriteResult(True, False, False, "ERP CAS update has no stable parent record id.", False, record_id)
            configured = self.rpc_settings.get("line_write_fields") or self.DEFAULT_ODOO_LINE_FIELDS
            values = {
                str(field): self._odoo_write_value(fresh_record.get(str(field)))
                for field in configured
                if str(field) in fresh_record
            }
            values["cas_code"] = candidate
            result = self._rpc_call(
                self._rpc_model("list_model", "reagent.list"),
                "write",
                [[int(parent_id)], {"reagent_list_line_ids": [[1, int(record_id), values]]}],
                {"context": self._odoo_rpc_context()},
            )
            if result is not True:
                return ApiWriteResult(True, False, False, "ERP JSON-RPC CAS update did not return true.", False, record_id)
            verified = self.confirm_cas_twice_by_id(record_id, candidate, identity)
            return ApiWriteResult(
                True,
                True,
                verified,
                "ERP CAS update saved and verified." if verified else "ERP CAS update saved but double read-back failed.",
                False,
                record_id,
            )
        except Exception as error:  # noqa: BLE001 - an ERP mutation must fail closed.
            return ApiWriteResult(True, False, False, f"ERP CAS update failed: {error}", False, record_id)

    def confirm_cas_twice_by_id(self, record_id: str, expected: str, identity: dict[str, Any]) -> bool:
        candidate = self._normalize_cas(expected)
        for attempt in range(2):
            record = self._read_odoo_line_property(record_id)
            if not record or not self.identity_matches_record(identity, self.normalize_record(record)):
                return False
            if self._normalize_cas(record.get("cas_code")) != candidate:
                return False
            if attempt == 0:
                time.sleep(0.5)
        return True

    @staticmethod
    def _valid_cas(value: str) -> bool:
        import re

        candidate = str(value or "").strip()
        if not re.fullmatch(r"\d{2,7}-\d{2}-\d", candidate):
            return False
        digits = candidate.replace("-", "")
        return sum(int(digit) * index for index, digit in enumerate(reversed(digits[:-1]), start=1)) % 10 == int(digits[-1])

    def _read_odoo_line_property(self, record_id: str) -> dict[str, Any] | None:
        """Read one ERP line by stable id; verification must not scan the full list."""
        try:
            parsed_id = int(str(record_id).strip())
        except (TypeError, ValueError):
            return None
        records = self._rpc_search_read(
            self._rpc_model("line_model", "reagent.list.line"),
            [["id", "=", parsed_id]],
            ["phchproperty_id", "phchproperty_name", "sequence", "name", "cas_code", "reagent_list_id"],
            limit=1,
        )
        return records[0] if len(records) == 1 else None

    def _read_odoo_line_record(self, record_id: str) -> dict[str, Any] | None:
        try:
            parsed_id = int(str(record_id).strip())
        except (TypeError, ValueError):
            return None
        configured = self.rpc_settings.get("line_write_fields") or self.DEFAULT_ODOO_LINE_FIELDS
        fields = list(dict.fromkeys(str(value) for value in configured if str(value).strip()))
        records = self._rpc_search_read(
            self._rpc_model("line_model", "reagent.list.line"),
            [["id", "=", parsed_id]],
            fields,
            limit=1,
        )
        return records[0] if len(records) == 1 else None

    @staticmethod
    def _odoo_write_value(value: Any) -> Any:
        if isinstance(value, (list, tuple)) and value:
            return value[0]
        return value

    def _odoo_line_write_values(self, record: dict[str, Any], property_id: int) -> dict[str, Any]:
        configured = self.rpc_settings.get("line_write_fields") or self.DEFAULT_ODOO_LINE_FIELDS
        values = {
            str(field): self._odoo_write_value(record.get(str(field)))
            for field in configured
            if str(field) in record
        }
        values["phchproperty_id"] = property_id
        return values

    def _odoo_rpc_context(self) -> dict[str, Any]:
        context = getattr(self.page, "_erp_runtime_rpc_context", {}) or {}
        if not isinstance(context, dict):
            return {}
        return {key: context[key] for key in ("lang", "tz", "uid") if context.get(key) not in (None, "")}

    @staticmethod
    def _odoo_property_identity(record: dict[str, Any]) -> tuple[int | None, str]:
        value = record.get("phchproperty_id")
        if isinstance(value, (list, tuple)):
            try:
                property_id = int(value[0]) if value else None
            except (TypeError, ValueError):
                property_id = None
            property_name = str(value[1] if len(value) > 1 else record.get("phchproperty_name") or "").strip()
            return property_id, property_name
        try:
            property_id = int(value) if value not in (None, "", False) else None
        except (TypeError, ValueError):
            property_id = None
        return property_id, str(record.get("phchproperty_name") or "").strip()

    def identity_matches_record(self, identity: dict[str, Any], record: dict[str, Any]) -> bool:
        expected_sequence = self._text(identity.get("序号"))
        record_sequence = self._text(record.get("序号") or record.get("sequence"))
        if expected_sequence and record_sequence and expected_sequence != record_sequence:
            return False
        expected_name = self._text(identity.get("试剂名称") or identity.get("ERP原始名"))
        record_name = self._text(record.get("试剂名称") or record.get("name") or record.get("reagent_name"))
        if expected_name and record_name and expected_name not in record_name and record_name not in expected_name:
            return False
        expected_cas = self._normalize_cas(identity.get("CAS号"))
        record_cas = self._normalize_cas(record.get("CAS号") or record.get("cas"))
        if expected_cas and record_cas and expected_cas != record_cas:
            return False
        return True

    def normalize_record(self, record: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(record)
        for standard_key, source_keys in self.field_mapping.items():
            if standard_key in normalized:
                continue
            for source_key in self._as_list(source_keys):
                if source_key in record:
                    normalized[standard_key] = record.get(source_key)
                    break
        record_id = self.record_id_from_record(normalized)
        if record_id:
            normalized["_erp_record_id"] = record_id
        return normalized

    def _save_payload(self, record_id: str, erp_category: str, identity: dict[str, Any]) -> dict[str, Any]:
        payload_mapping = self.api_settings.get("save_payload_mapping") or {}
        id_key = str(payload_mapping.get("record_id") or "id")
        property_key = str(payload_mapping.get("property") or "physicochemicalProperty")
        payload: dict[str, Any] = {}
        self._set_payload_path(payload, id_key, record_id)
        self._set_payload_path(payload, property_key, erp_category)
        optional_sources = {
            "list_number": identity.get("试剂清单号") or identity.get("清单号"),
            "sequence": identity.get("序号"),
            "name": identity.get("试剂名称") or identity.get("ERP原始名"),
            "cas": identity.get("CAS号"),
        }
        for logical_key, value in optional_sources.items():
            target_key = payload_mapping.get(logical_key)
            if target_key and value not in (None, ""):
                self._set_payload_path(payload, str(target_key), value)
        static_payload = self.api_settings.get("save_static_payload") or {}
        if isinstance(static_payload, dict):
            payload.update(static_payload)
        return payload

    def _save_request_kwargs(self, payload: dict[str, Any]) -> dict[str, Any]:
        content_type = str(self.api_settings.get("save_content_type") or "application/json").lower()
        if "application/x-www-form-urlencoded" in content_type:
            return {"form": payload}
        if "multipart/form-data" in content_type:
            return {"multipart": payload}
        return {"data": payload}

    @staticmethod
    def _set_payload_path(payload: dict[str, Any], dotted_key: str, value: Any) -> None:
        parts = [part for part in str(dotted_key or "").split(".") if part]
        if not parts or any(part.isdigit() for part in parts):
            raise ErpApiUnsupported(f"Unsupported ERP API payload path: {dotted_key}")
        target = payload
        for part in parts[:-1]:
            child = target.get(part)
            if not isinstance(child, dict):
                child = {}
                target[part] = child
            target = child
        target[parts[-1]] = value

    def _record_property_value(self, record: dict[str, Any]) -> Any:
        for key in self._property_fields():
            if key in record:
                return record.get(key)
        return ""

    def _get_json_endpoint(self, name: str) -> Any:
        endpoint = self._endpoint(name)
        if not endpoint:
            raise ErpApiUnsupported(f"ERP API {name} endpoint is not configured.")
        return self._request_json("GET", endpoint)

    def _request_json(self, method: str, endpoint: str, **kwargs: Any) -> Any:
        url = self._absolute_url(endpoint)
        runtime_headers = getattr(self.page, "_erp_runtime_headers", {}) or {}
        if runtime_headers:
            headers = dict(kwargs.pop("headers", {}) or {})
            headers.update(runtime_headers)
            kwargs["headers"] = headers
        response = self.page.context.request.fetch(url, method=method, **kwargs)
        if not response.ok:
            raise ErpApiUnsupported(f"ERP API {method} {endpoint} returned HTTP {response.status}.")
        try:
            payload = response.json()
        except Exception:
            payload = {}
        if isinstance(payload, dict):
            payload = dict(payload)
            payload.setdefault("_erp_http_status", response.status)
        return payload

    def _endpoint(self, name: str) -> str:
        return str(self.endpoints.get(name) or "").strip()

    def _absolute_url(self, endpoint: str) -> str:
        if endpoint.startswith(("http://", "https://")):
            return endpoint
        base_url = str(self.api_settings.get("base_url") or "").strip()
        if not base_url:
            base_url = self.page.url
        return urljoin(base_url, endpoint)

    def _record_id_fields(self) -> list[str]:
        values = self.api_settings.get("record_id_fields") or self.DEFAULT_RECORD_ID_FIELDS
        return [str(value) for value in self._as_list(values) if str(value).strip()]

    def _property_fields(self) -> list[str]:
        values = self.api_settings.get("property_fields") or self.DEFAULT_PROPERTY_FIELDS
        return [str(value) for value in self._as_list(values) if str(value).strip()]

    def _has_next_page(self, payload: Any, page_number: int, page_size: int, page_record_count: int) -> bool:
        if page_record_count <= 0:
            return False
        if page_record_count < page_size:
            return False
        if not isinstance(payload, dict):
            return False
        total = self._first_int(payload, ("total", "totalCount", "count"))
        if total is not None:
            return page_number * page_size < total
        pages = self._first_int(payload, ("pages", "totalPages", "pageCount"))
        if pages is not None:
            return page_number < pages
        return False

    @classmethod
    def _extract_records(cls, payload: Any) -> list[dict[str, Any]]:
        if isinstance(payload, list):
            return [item for item in payload if isinstance(item, dict)]
        if not isinstance(payload, dict):
            return []
        for key in cls.DEFAULT_RECORD_LIST_KEYS:
            value = payload.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
            if isinstance(value, dict):
                nested = cls._extract_records(value)
                if nested:
                    return nested
        return []

    def _response_successful(self, payload: Any) -> bool:
        indicators = self.api_settings.get("success_indicators") or [
            {"field": "success", "value": True},
            {"field": "ok", "value": True},
            {"field": "code", "value": 0},
            {"field": "code", "value": "0"},
        ]
        if not isinstance(payload, dict):
            return False
        if payload.get("result") is True and "error" not in payload:
            return True
        for indicator in indicators:
            if not isinstance(indicator, dict):
                continue
            field = str(indicator.get("field") or "").strip()
            if not field:
                continue
            expected = indicator.get("value")
            if self._nested_get(payload, field) == expected:
                return True
        return False

    @staticmethod
    def _nested_get(payload: dict[str, Any], dotted_key: str) -> Any:
        value: Any = payload
        for part in dotted_key.split("."):
            if not isinstance(value, dict) or part not in value:
                return None
            value = value[part]
        return value

    @staticmethod
    def _identity_is_complete(suggestion: dict[str, Any]) -> bool:
        return bool(
            str(suggestion.get("序号") or "").strip()
            and str(suggestion.get("试剂名称") or suggestion.get("ERP原始名") or "").strip()
            and str(suggestion.get("最终建议类别") or suggestion.get("规则判定类别") or "").strip()
        )

    @staticmethod
    def _as_list(value: Any) -> list[Any]:
        if isinstance(value, (list, tuple)):
            return list(value)
        return [value]

    @staticmethod
    def _text(value: Any) -> str:
        return str(value or "").strip()

    @staticmethod
    def _normalize_cas(value: Any) -> str:
        return str(value or "").strip().replace(" ", "")

    @staticmethod
    def _first_int(payload: dict[str, Any], keys: tuple[str, ...]) -> int | None:
        for key in keys:
            value = payload.get(key)
            try:
                if value not in (None, ""):
                    return int(value)
            except (TypeError, ValueError):
                continue
        return None

    def _rpc_endpoint(self) -> str:
        return str(self.rpc_settings.get("endpoint") or self._endpoint("reagent_detail") or "").strip()

    def _rpc_model(self, key: str, default: str) -> str:
        models = self.rpc_settings.get("models") or {}
        return str(models.get(key) or default).strip()

    def _rpc_call(self, model: str, method: str, args: list[Any], kwargs: dict[str, Any]) -> Any:
        endpoint = self._rpc_endpoint()
        if not endpoint:
            raise ErpApiUnsupported("ERP Odoo JSON-RPC endpoint is not configured.")
        payload = {"params": {"model": model, "method": method, "args": args, "kwargs": kwargs}}
        response = self._request_json("POST", endpoint, data=payload)
        if isinstance(response, dict) and response.get("error"):
            raise ErpRpcError(model, method, response["error"])
        if not isinstance(response, dict) or "result" not in response:
            raise ErpApiUnsupported(f"ERP Odoo JSON-RPC {model}.{method} returned no result.")
        return response.get("result")

    def _rpc_search_read(
        self,
        model: str,
        domain: list[Any],
        fields: list[str],
        *,
        limit: int,
        offset: int = 0,
        order: str = "",
    ) -> list[dict[str, Any]]:
        kwargs: dict[str, Any] = {
            "domain": domain,
            "fields": fields,
            "limit": limit,
            "offset": offset,
        }
        if order:
            kwargs["order"] = order
        result = self._rpc_call(model, "web_search_read", [], kwargs)
        records = result.get("records") if isinstance(result, dict) else None
        if not isinstance(records, list):
            return []
        return [record for record in records if isinstance(record, dict)]

    def _fetch_odoo_reagent_detail(self, list_number: str) -> list[dict[str, Any]]:
        if not list_number:
            raise ErpApiUnsupported("ERP API reagent detail needs a list number.")
        list_model = self._rpc_model("list_model", "reagent.list")
        line_model = self._rpc_model("line_model", "reagent.list.line")
        parents = self._rpc_search_read(
            list_model,
            [["name", "=", list_number]],
            ["name", "reagent_list_line_ids", "state"],
            limit=2,
        )
        exact = [record for record in parents if str(record.get("name") or "").strip() == list_number]
        if len(exact) != 1:
            raise ErpApiUnsupported(f"ERP API expected one reagent list for {list_number}, found {len(exact)}.")
        parent = exact[0]
        parent_id = parent.get("id")
        line_ids = parent.get("reagent_list_line_ids") or []
        if not parent_id or not isinstance(line_ids, list):
            raise ErpApiUnsupported("ERP reagent list response does not contain stable parent/line ids.")
        configured_fields = self.rpc_settings.get("line_fields") or [
            "name", "cas_code", "type", "phchproperty_id", "phchproperty_name", "sequence", "reagent_list_id",
        ]
        fields = [str(value) for value in configured_fields if not is_ignored_reagent_metadata_key(value)]
        if self.include_workbuddy_formulation:
            fields = list(dict.fromkeys([*fields, "desc", "spec", "spec_unit_id"]))
        page_size = max(1, int((self.api_settings.get("pagination") or {}).get("page_size") or 200))
        records: list[dict[str, Any]] = []
        for start in range(0, len(line_ids), page_size):
            chunk = line_ids[start:start + page_size]
            records.extend(self._rpc_search_read(line_model, [["id", "in", chunk]], fields, limit=len(chunk)))
        expected_ids = {str(identity) for identity in line_ids}
        actual_ids = [str(record.get("id") or "") for record in records]
        if len(expected_ids) != len(line_ids) or len(actual_ids) != len(expected_ids) or set(actual_ids) != expected_ids:
            raise ErpApiUnsupported("ERP reagent detail response is incomplete or contains duplicate/unexpected line ids.")
        normalized: list[dict[str, Any]] = []
        for record in records:
            item = self.normalize_record(record)
            item["清单号"] = list_number
            item["_erp_parent_id"] = str(parent_id)
            item["_erp_parent_state"] = str(parent.get("state") or "")
            normalized.append(item)
        return normalized

    def _odoo_property_id(self, category: str) -> int:
        if not self._property_id_cache:
            property_model = self._rpc_model("property_model", "reagent.phchproperty")
            result = self._rpc_call(
                property_model,
                "name_search",
                [],
                {"args": [["name", "like", ""]]},
            )
            if isinstance(result, list):
                for item in result:
                    if isinstance(item, (list, tuple)) and len(item) >= 2:
                        try:
                            self._property_id_cache[str(item[1]).strip()] = int(item[0])
                        except (TypeError, ValueError):
                            continue
        property_id = self._property_id_cache.get(str(category or "").strip())
        if property_id is None:
            raise ErpApiUnsupported(f"ERP property category is not available through JSON-RPC: {category}")
        return property_id

    def _save_odoo_property(
        self,
        record_id: str,
        erp_category: str,
        identity: dict[str, Any],
        record: dict[str, Any] | None,
        *,
        allow_canary: bool,
    ) -> ApiWriteResult:
        if not self.write_enabled() and not allow_canary:
            return ApiWriteResult(False, False, False, "ERP API write is disabled.", True, record_id)
        parent_id = str((record or {}).get("_erp_parent_id") or "").strip()
        if not parent_id:
            return ApiWriteResult(True, False, False, "ERP API write has no stable parent record id.", True, record_id)
        try:
            property_id = self._odoo_property_id(erp_category)
            fresh_record = self._read_odoo_line_record(record_id)
            if fresh_record is None:
                return ApiWriteResult(True, False, False, "ERP API could not read the target line before writing.", False, record_id)
            normalized_fresh = self.normalize_record(fresh_record)
            if "_expected_property" in identity:
                previous_id, previous_name = self._odoo_property_identity(fresh_record)
                if (str(fresh_record.get("id")) != str(record_id)
                        or self._text(fresh_record.get("name")) != identity.get("试剂名称")
                        or self._text(fresh_record.get("cas_code") or "") != identity.get("CAS号")
                        or self._text(fresh_record.get("sequence")) != identity.get("序号")
                        or not fresh_record.get("reagent_list_id")):
                    return ApiWriteResult(False, False, False, "ERP correction identity changed.", False, record_id)
                if (not previous_id or previous_name != identity["_expected_property"]
                        or previous_id != identity.get("_expected_property_id")):
                    return ApiWriteResult(False, False, False, "ERP original property changed.", False, record_id)
            if not self.identity_matches_record(identity, normalized_fresh):
                return ApiWriteResult(True, False, False, "ERP API write blocked because fresh line identity changed.", False, record_id)
            if self.include_workbuddy_formulation:
                from workbuddy_aqueous import formulation_spec

                if (formulation_spec(identity) != formulation_spec(fresh_record)
                        or self._text(identity.get("desc")) != self._text(fresh_record.get("desc"))):
                    return ApiWriteResult(True, False, False, "ERP API write blocked because fresh formulation changed.", False, record_id)
            fresh_parent = fresh_record.get("reagent_list_id")
            if isinstance(fresh_parent, (list, tuple)) and fresh_parent:
                fresh_parent = fresh_parent[0]
            if fresh_parent not in (None, "") and str(fresh_parent) != parent_id:
                return ApiWriteResult(True, False, False, "ERP API write blocked because parent record changed.", False, record_id)
            line_values = self._odoo_line_write_values(fresh_record, property_id)
            result = self._rpc_call(
                self._rpc_model("list_model", "reagent.list"),
                "write",
                [[int(parent_id)], {"reagent_list_line_ids": [[1, int(record_id), line_values]]}],
                {"context": self._odoo_rpc_context()},
            )
            if result is not True:
                return ApiWriteResult(True, False, False, "ERP JSON-RPC write did not return true.", True, record_id)
            verified = self.verify_physicochemical_property(record_id, erp_category, identity)
            final_record = None if verified else self._read_odoo_line_property(record_id)
            fallback_is_safe = final_record is not None
            return ApiWriteResult(
                True,
                True,
                verified,
                "ERP JSON-RPC write saved and verified." if verified else "ERP JSON-RPC write saved but verify failed.",
                fallback_is_safe,
                record_id,
            )
        except (ErpApiUnsupported, TypeError, ValueError) as error:
            return ApiWriteResult(True, False, False, str(error), True, record_id)
