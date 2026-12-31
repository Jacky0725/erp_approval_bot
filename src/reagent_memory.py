from __future__ import annotations

import sqlite3
import os
from threading import RLock
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from category_mapper import to_erp_property
from reagent_name_rules import UNKNOWN_CATEGORY, name_identity_hold_reason, unknown_reagent_name_reason
from workbuddy_identity import parse_identity_assessment


_SCHEMA_LOCK = RLock()
_SCHEMA_CACHE: dict[tuple[int, str], tuple[int, int, int]] = {}


RAW_NAME_KEY = "\u8bd5\u5242\u540d\u79f0"
UNKNOWN_NAME_ONLY = "[仅原名复用未知分类]"
WORKBUDDY_CATEGORY_ONLY = "[仅按原名复用类别]"
CAS_KEY = "CAS\u53f7"
FINAL_CATEGORY_KEY = "\u6700\u7ec8\u5efa\u8bae\u7c7b\u522b"
CONFIDENCE_KEY = "\u7f6e\u4fe1\u5ea6"
MANUAL_REVIEW_KEY = "\u9700\u4eba\u5de5\u590d\u6838"
RULE_REASON_KEY = "\u89c4\u5219\u539f\u56e0"
SOURCE_KEY = "\u67e5\u8be2\u6765\u6e90"
URL_KEY = "\u67e5\u8be2URL"
STANDARD_NAME_KEY = "\u6807\u51c6\u5316\u540d\u79f0"
CLEANED_NAME_KEY = "\u6e05\u6d17\u540e\u540d\u79f0"
SPECIFICATION_KEY = "\u89c4\u683c"
UNIT_KEY = "\u89c4\u683c\u5355\u4f4d"


@dataclass
class ReagentMemory:
    root_dir: Path
    settings: dict[str, Any] | None = None

    @classmethod
    def from_settings(cls, settings: dict[str, Any] | None, root_dir: Path) -> "ReagentMemory":
        return cls(root_dir=Path(root_dir), settings=settings or {})

    @property
    def path(self) -> Path:
        paths = (self.settings or {}).get("paths", {}) or {}
        configured = paths.get("reagent_memory_sqlite", "data/reagent_memory.sqlite")
        return self.root_dir / configured

    @staticmethod
    def can_reuse_unknown(row, raw_name, cas="", record=None):
        """Match an explicitly scoped Unknown decision against the same unqualified name."""
        record = record or {}
        from reagent_name_rules import known_family_rule
        if known_family_rule(raw_name):
            return False
        details = ("_formulation_spec", "spec", "规格", "规格单位", "spec_unit_id", "desc", "配方",
                   "成分", "浓度", "溶剂", "备注", "composition", "concentration", "solvent")
        return bool(
            row["final_category"] == UNKNOWN_CATEGORY and str(row["source"]).startswith("workbuddy:")
            and str(row["reason"] or "").startswith((UNKNOWN_NAME_ONLY, WORKBUDDY_CATEGORY_ONLY))
            and raw_name and raw_name.strip() == row["raw_name"]
            and not row["cas"] and not ReagentMemory._norm_cas(cas)
            and not any(ReagentMemory._norm_cas(record.get(k)) for k in ("CAS号", "cas_code", "cas"))
            and not any(record.get(k) for k in details)
            and (not record.get("type") or record["type"] == row["specification"])
        )

    @staticmethod
    def matches_workbuddy_category(row, raw_name, cas="", record=None):
        record = record or {}
        from workbuddy_aqueous import formulation_spec

        return bool(
            raw_name and raw_name.strip() == row["raw_name"]
            and not row["cas"] and not ReagentMemory._norm_cas(cas)
            and not any(ReagentMemory._norm_cas(record.get(k)) for k in ("CAS号", "cas_code", "cas"))
            and not formulation_spec(record)
            and not any(record.get(k) for k in ("desc", "配方", "成分", "浓度", "溶剂", "备注", "composition", "concentration", "solvent"))
            and str(record.get("type") or "") == str(row["specification"] or "")
        )

    def lookup(
        self,
        *,
        cas: str = "",
        standard_name: str = "",
        cleaned_name: str = "",
        raw_name: str = "",
        record: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        values = {
            "cas": self._norm_cas(cas),
            "standard_name": self._norm(standard_name),
            "cleaned_name": self._norm(cleaned_name),
            "raw_name": self._norm(raw_name),
        }
        clauses = []
        params: list[str] = []
        for column, value in values.items():
            if value:
                clauses.append(f"{column}_key = ?")
                params.append(value)
        if not clauses:
            return None

        def eligible(row):
            if str(row["source"]).startswith("workbuddy:") and str(row["reason"]).startswith(WORKBUDDY_CATEGORY_ONLY):
                if row["final_category"] == UNKNOWN_CATEGORY:
                    return self.can_reuse_unknown(row, raw_name, cas, record)
                return self.matches_workbuddy_category(row, raw_name, cas, record)
            if self.is_unsafe_reusable_evidence(row):
                return False
            return (not str(row["reason"] or "").startswith(UNKNOWN_NAME_ONLY)
                    or self.can_reuse_unknown(row, raw_name, cas, record))

        sql = f"""
            SELECT *
            FROM reagent_memory
            WHERE reusable = 1
              AND need_manual_review = 0
              AND conflict = 0
              AND ({' OR '.join(clauses)})
            ORDER BY manual_verified DESC, confidence DESC, updated_at DESC, id DESC
            LIMIT 20
        """
        with closing(self._connect()) as conn:
            with conn:
                # An ERP-verified product may share a normalized standard name
                # with another vendor product.  Prefer its exact ERP name so a
                # broad standard-name collision cannot suppress reuse.
                raw_name_key = values["raw_name"]
                if raw_name_key:
                    raw_candidates = [
                        candidate
                        for candidate in conn.execute(
                            sql.replace(f"({' OR '.join(clauses)})", "raw_name_key = ?"),
                            [raw_name_key],
                        ).fetchall()
                        if eligible(candidate)
                    ]
                    if raw_candidates:
                        raw_values = {"cas": "", "standard_name": "", "cleaned_name": "", "raw_name": raw_name_key}
                        if self._lookup_candidates_have_category_conflict(raw_candidates, raw_values):
                            ids = [int(candidate["id"]) for candidate in raw_candidates]
                            conn.executemany(
                                "UPDATE reagent_memory SET conflict = 1, reusable = 0, need_manual_review = 1, updated_at = ? WHERE id = ?",
                                [(self._now(), record_id) for record_id in ids],
                            )
                            return None
                        row = raw_candidates[0]
                        conn.execute(
                            "UPDATE reagent_memory SET use_count = use_count + 1, last_used_at = ? WHERE id = ?",
                            (self._now(), row["id"]),
                        )
                        return dict(row)
                candidates = [
                    candidate
                    for candidate in conn.execute(sql, params).fetchall()
                    if eligible(candidate)
                ]
                if not candidates:
                    return None
                if self._lookup_candidates_have_category_conflict(candidates, values):
                    ids = [int(candidate["id"]) for candidate in candidates]
                    conn.executemany(
                        "UPDATE reagent_memory SET conflict = 1, reusable = 0, need_manual_review = 1, updated_at = ? WHERE id = ?",
                        [(self._now(), record_id) for record_id in ids],
                    )
                    return None
                row = candidates[0]
                conn.execute(
                    """
                    UPDATE reagent_memory
                    SET use_count = use_count + 1, last_used_at = ?
                    WHERE id = ?
                    """,
                    (self._now(), row["id"]),
                )
                return dict(row)

    def record_workbuddy_result(
        self, batch_id: str, item_key: str, identity: dict[str, Any],
        result: dict[str, Any], *, synced: bool = False, verified_spelling: dict | None = None,
        category_only: bool = False, conflict: bool = False,
    ) -> None:
        """Save the decision independently of ERP sync and hold disagreements for review."""
        source = f"workbuddy:{batch_id}:{item_key}"
        now = self._now()
        name = str(identity.get("试剂名称") or "").strip()
        cas = str(identity.get("CAS号") or "").strip()
        assessment = parse_identity_assessment(str(result.get("判断依据") or ""))
        category_consensus = bool(assessment and assessment.get("status") == "category_consensus")
        name_rule_only = bool(assessment and assessment.get("verification_basis") == "name_rule")
        mixture_components = bool(assessment and assessment.get("source_ref") == "mixture_components")
        category = str(result.get("物化特性类别") or "").strip()
        mapped_category = to_erp_property(category, self.settings)
        unresolved = not mapped_category
        category_only = bool(category_only or category_consensus or mapped_category == UNKNOWN_CATEGORY)
        if category_only or name_rule_only or mixture_components:
            cas = ""
        reason = (
            f"{result.get('判断依据') or ''}\n"
            f"WorkBuddy 独立判定；ERP同步={'成功' if synced else '待同步'}；未经人工核实。"
        )
        if category_consensus:
            reason += "\n候选类别一致；身份未唯一确认；不保存候选CAS，不允许自动身份复用。"
        if name_rule_only:
            reason += "\n按ERP原名及本地名称类别规则分类；不声称唯一分子身份，不保存CAS。"
        if category_only:
            reason = WORKBUDDY_CATEGORY_ONLY + "\n" + reason
        with closing(self._connect()) as conn:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute("SELECT * FROM reagent_memory WHERE source = ? LIMIT 1", (source,)).fetchone()
                if existing:
                    preserve_decision = existing["manual_verified"] or (
                        not synced and "ERP同步=成功" in str(existing["reason"] or "")
                    )
                    if preserve_decision:
                        if conflict:
                            conn.execute(
                                "UPDATE reagent_memory SET conflict=1, reusable=0, need_manual_review=1, updated_at=? WHERE id=?",
                                (now, existing["id"]),
                            )
                        return
                    conflict = conflict or bool(existing["conflict"])
                    conn.execute(
                        """UPDATE reagent_memory SET updated_at=?, reason=?, final_category=?, cas=?, cas_key=?,
                           need_manual_review=?, conflict=?, reusable=0 WHERE id=?""",
                        (now, reason, category, cas, self._norm_cas(cas), int(unresolved or conflict), int(conflict), existing["id"]),
                    )
                    record_id = int(existing["id"])
                else:
                    cursor = conn.execute(
                        """INSERT INTO reagent_memory
                        (created_at, updated_at, raw_name, raw_name_key, cas, cas_key,
                         final_category, reason, source, need_manual_review, conflict, specification)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (now, now, name, self._norm(name), cas, self._norm_cas(cas), category, reason, source,
                         int(unresolved or conflict), int(conflict), str(identity.get("type") or "")),
                    )
                    record_id = int(cursor.lastrowid)
                if unresolved:
                    return
                row = conn.execute("SELECT * FROM reagent_memory WHERE id=?", (record_id,)).fetchone()
                conflicting_ids = self._identity_conflict_ids(conn, row)
                if conflict or conflicting_ids:
                    ids = [record_id, *conflicting_ids]
                    conn.executemany(
                        "UPDATE reagent_memory SET conflict=1, reusable=0, need_manual_review=1, updated_at=? WHERE id=?",
                        [(now, candidate_id) for candidate_id in ids],
                    )
                    return
                conn.execute(
                    "UPDATE reagent_memory SET reusable=1, need_manual_review=0, updated_at=? WHERE id=?",
                    (now, record_id),
                )
                if synced and verified_spelling and not category_only:
                    fixed = verified_spelling["name"]
                    verified_cas = verified_spelling["cas"]
                    # Same transaction as successful sync. Never overwrite an existing identity.
                    conn.execute(
                        """INSERT INTO reagent_identity_memory
                        (created_at,updated_at,raw_name,raw_name_key,standard_name,standard_name_key,
                         cas,cas_key,source,url,reason)
                        SELECT ?,?,?,?,?,?,?,?,'workbuddy_spelling',?,?
                        WHERE NOT EXISTS (SELECT 1 FROM reagent_identity_memory
                                          WHERE raw_name_key=? AND standard_name_key=? AND cas_key=?)""",
                        (now, now, name, self._norm(name), fixed, self._norm(fixed), verified_cas,
                         verified_cas, verified_spelling["url"], source + ":" + verified_spelling["source_id"],
                         self._norm(name), self._norm(fixed), verified_cas),
                    )

    def verified_batch_sources(self, names: list[str]) -> dict[str, dict]:
        """Read-only candidates. Callers must rebind the frozen evidence and reclassify."""
        keys = {self._norm(name) for name in names if name}
        if not keys or not self.path.is_file():
            return {}
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""SELECT raw_name, raw_name_key, source, reason, final_category, cas,
                           conflict, reusable, need_manual_review
                    FROM reagent_memory WHERE raw_name_key IN ({','.join('?' for _ in keys)})
                    ORDER BY updated_at DESC, id DESC""", tuple(keys))
            candidates, blocked = {}, set()
            for row in rows:
                name = row["raw_name"]
                if row["conflict"]:
                    blocked.add(name)
                if not row["reusable"] or row["need_manual_review"]:
                    continue
                previous = candidates.get(name)
                if previous and previous["final_category"] != row["final_category"]:
                    blocked.add(name)
                if (not previous and str(row["source"]).startswith("workbuddy:")
                        and "ERP同步=成功" in str(row["reason"])
                        and not str(row["reason"]).startswith(WORKBUDDY_CATEGORY_ONLY)
                        and not self.is_unsafe_reusable_evidence(row)):
                    candidates[name] = dict(row)
        return {name: row for name, row in candidates.items() if name not in blocked}

    def spelling_hints(self, names: list[str]) -> dict[str, dict]:
        """One indexed read per batch. Ambiguous histories never supply a suggestion."""
        keys = {self._norm(n): n for n in names if n}
        if not keys or not self.path.is_file():
            return {}
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""SELECT raw_name_key,standard_name,cas,url FROM reagent_identity_memory
                    WHERE raw_name_key IN ({','.join('?' for _ in keys)})
                    GROUP BY raw_name_key
                    HAVING COUNT(*)=1 AND MAX(source)='workbuddy_spelling'""", tuple(keys)
            ).fetchall()
        return {keys[r["raw_name_key"]]: dict(r) for r in rows}

    def _identity_conflict_ids(self, conn: sqlite3.Connection, row: sqlite3.Row) -> list[int]:
        category = to_erp_property(str(row["final_category"] or ""), self.settings)
        if not category:
            return []
        conflicting: set[int] = set()
        for column in ("raw_name_key", "cleaned_name_key", "standard_name_key", "cas_key"):
            value = str(row[column] or "")
            if not value:
                continue
            for other in conn.execute(
                f"SELECT id, final_category, conflict FROM reagent_memory WHERE {column}=? AND id!=?",
                (value, row["id"]),
            ):
                other_category = to_erp_property(str(other["final_category"] or ""), self.settings)
                if int(other["conflict"] or 0) or (other_category and other_category != category):
                    conflicting.add(int(other["id"]))
        return sorted(conflicting)

    def _lookup_candidates_have_category_conflict(
        self,
        candidates: list[sqlite3.Row],
        lookup_values: dict[str, str],
    ) -> bool:
        if len(candidates) < 2:
            return False
        categories_by_identity: dict[tuple[str, str], set[str]] = {}
        for candidate in candidates:
            raw_category = str(candidate["final_category"] or "").strip()
            category = to_erp_property(raw_category, self.settings) or raw_category
            if not category:
                continue
            for field in ("cas", "standard_name", "cleaned_name", "raw_name"):
                value = lookup_values.get(field, "")
                if not value or str(candidate[f"{field}_key"] or "") != value:
                    continue
                categories_by_identity.setdefault((field, value), set()).add(category)
        return any(len(categories) > 1 for categories in categories_by_identity.values())

    def find_any(
        self,
        *,
        cas: str = "",
        standard_name: str = "",
        cleaned_name: str = "",
        raw_name: str = "",
        final_category: str = "",
    ) -> dict[str, Any] | None:
        clauses = []
        params: list[Any] = []
        for column, value in {
            "cas": self._norm_cas(cas),
            "standard_name": self._norm(standard_name),
            "cleaned_name": self._norm(cleaned_name),
            "raw_name": self._norm(raw_name),
        }.items():
            if value:
                clauses.append(f"{column}_key = ?")
                params.append(value)
        if not clauses:
            return None
        if final_category:
            clauses.append("final_category = ?")
            params.append(final_category)
        sql = f"""
            SELECT *
            FROM reagent_memory
            WHERE {' AND '.join(clauses)}
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
        """
        with closing(self._connect()) as conn:
            row = conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def find_by_id(self, record_id: int) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM reagent_memory WHERE id = ?",
                (int(record_id),),
            ).fetchone()
            return dict(row) if row else None

    def remember_suggestion(self, suggestion: dict[str, Any]) -> bool:
        final_category = str(suggestion.get(FINAL_CATEGORY_KEY) or "").strip()
        if not final_category:
            return False
        if final_category == UNKNOWN_CATEGORY and name_identity_hold_reason(suggestion.get(RAW_NAME_KEY, "")):
            return False
        unknown_reason = unknown_reagent_name_reason(
            suggestion.get(RAW_NAME_KEY, ""),
            suggestion.get(CLEANED_NAME_KEY, ""),
            suggestion.get(STANDARD_NAME_KEY, ""),
        )
        if unknown_reason:
            return self.add_record(
                raw_name=str(suggestion.get(RAW_NAME_KEY) or "").strip(),
                cleaned_name=str(suggestion.get(CLEANED_NAME_KEY) or "").strip(),
                standard_name=str(suggestion.get(STANDARD_NAME_KEY) or "").strip(),
                cas=str(suggestion.get(CAS_KEY) or "").strip(),
                final_category=UNKNOWN_CATEGORY,
                confidence=1.0,
                reason=unknown_reason,
                source=str(suggestion.get(SOURCE_KEY) or "").strip() or "approval_flow",
                url=str(suggestion.get(URL_KEY) or "").strip(),
                specification="",
                unit="",
                need_manual_review=False,
                manual_verified=True,
            )
        if self._truthy(suggestion.get(MANUAL_REVIEW_KEY)):
            return False
        confidence = self._float(suggestion.get(CONFIDENCE_KEY), 0.0)
        if confidence < self.min_confidence:
            return False
        source = str(suggestion.get(SOURCE_KEY) or "").strip() or "approval_flow"
        reason = str(suggestion.get(RULE_REASON_KEY) or "").strip()
        if self.is_unsafe_reusable_evidence({"source": source, "reason": reason}):
            return False

        return self.add_record(
            raw_name=str(suggestion.get(RAW_NAME_KEY) or "").strip(),
            cleaned_name=str(suggestion.get(CLEANED_NAME_KEY) or "").strip(),
            standard_name=str(suggestion.get(STANDARD_NAME_KEY) or "").strip(),
            cas=str(suggestion.get(CAS_KEY) or "").strip(),
            final_category=final_category,
            confidence=confidence,
            reason=reason,
            source=source,
            url=str(suggestion.get(URL_KEY) or "").strip(),
            specification="",
            unit="",
            need_manual_review=False,
            manual_verified=False,
        )

    def remember_verified_identity(
        self,
        *,
        raw_name: str,
        cleaned_name: str = "",
        standard_name: str = "",
        cas: str,
        source: str,
        url: str = "",
        reason: str = "",
    ) -> bool:
        """Store a source-verified identity without creating a category decision."""
        cas_key = self._norm_cas(cas)
        if not cas_key:
            return False
        raw_key = self._norm(raw_name)
        cleaned_key = self._norm(cleaned_name)
        standard_key = self._norm(standard_name)
        if not any((raw_key, cleaned_key, standard_key)):
            return False
        now = self._now()
        with closing(self._connect()) as conn:
            with conn:
                existing = conn.execute(
                    """
                    SELECT id FROM reagent_identity_memory
                    WHERE cas_key = ? AND raw_name_key = ? AND cleaned_name_key = ? AND standard_name_key = ?
                    LIMIT 1
                    """,
                    (cas_key, raw_key, cleaned_key, standard_key),
                ).fetchone()
                values = (now, raw_name.strip(), raw_key, cleaned_name.strip(), cleaned_key,
                          standard_name.strip(), standard_key, str(cas).strip(), cas_key,
                          source.strip(), url.strip(), reason.strip())
                if existing:
                    conn.execute(
                        """
                        UPDATE reagent_identity_memory
                        SET updated_at = ?, raw_name = ?, raw_name_key = ?, cleaned_name = ?, cleaned_name_key = ?,
                            standard_name = ?, standard_name_key = ?, cas = ?, cas_key = ?, source = ?, url = ?, reason = ?
                        WHERE id = ?
                        """,
                        (*values, int(existing["id"])),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO reagent_identity_memory (
                            created_at, updated_at, raw_name, raw_name_key, cleaned_name, cleaned_name_key,
                            standard_name, standard_name_key, cas, cas_key, source, url, reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (now, *values),
                    )
        return True

    def lookup_verified_identity(
        self,
        *,
        raw_name: str = "",
        cleaned_name: str = "",
        standard_name: str = "",
    ) -> dict[str, Any] | None:
        """Return an identity only when supplied names map to one remembered CAS."""
        clauses, params = [], []
        for column, value in (("raw_name", raw_name), ("cleaned_name", cleaned_name), ("standard_name", standard_name)):
            normalized = self._norm(value)
            if normalized:
                clauses.append(f"{column}_key = ?")
                params.append(normalized)
        if not clauses:
            return None
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"SELECT * FROM reagent_identity_memory WHERE {' OR '.join(clauses)} ORDER BY updated_at DESC, id DESC",
                params,
            ).fetchall()
        cas_values = {str(row["cas_key"] or "") for row in rows}
        return dict(rows[0]) if len(cas_values) == 1 and rows else None

    def list_records(
        self,
        *,
        query: str = "",
        category: str = "",
        reusable: str = "",
        conflict: str = "",
        limit: int = 200,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        where_sql, params = self._record_filter_sql(
            query=query,
            category=category,
            reusable=reusable,
            conflict=conflict,
        )
        safe_limit = max(1, min(1000, int(limit or 200)))
        safe_offset = max(0, int(offset or 0))
        sql = f"""
            SELECT *
            FROM reagent_memory
            WHERE {where_sql}
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            OFFSET ?
        """
        params.extend([safe_limit, safe_offset])
        with closing(self._connect()) as conn:
            rows = conn.execute(sql, params).fetchall()
            return [dict(row) for row in rows]

    def count_records(
        self,
        *,
        query: str = "",
        category: str = "",
        reusable: str = "",
        conflict: str = "",
    ) -> int:
        where_sql, params = self._record_filter_sql(
            query=query,
            category=category,
            reusable=reusable,
            conflict=conflict,
        )
        with closing(self._connect()) as conn:
            row = conn.execute(
                f"SELECT COUNT(*) AS count FROM reagent_memory WHERE {where_sql}",
                params,
            ).fetchone()
            return int(row["count"] if row else 0)

    def list_categories(self) -> list[str]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT final_category
                FROM reagent_memory
                WHERE final_category IS NOT NULL AND final_category != ''
                ORDER BY final_category
                """
            ).fetchall()
            return [str(row["final_category"]) for row in rows if str(row["final_category"] or "")]

    def _record_filter_sql(
        self,
        *,
        query: str = "",
        category: str = "",
        reusable: str = "",
        conflict: str = "",
    ) -> tuple[str, list[Any]]:
        clauses = ["1 = 1"]
        params: list[Any] = []
        query = str(query or "").strip()
        if query:
            like = f"%{query}%"
            clauses.append(
                """
                (
                    raw_name LIKE ?
                    OR cleaned_name LIKE ?
                    OR standard_name LIKE ?
                    OR cas LIKE ?
                    OR final_category LIKE ?
                    OR reason LIKE ?
                )
                """
            )
            params.extend([like, like, like, like, like, like])
        if category:
            clauses.append("final_category = ?")
            params.append(category)
        if reusable in {"0", "1"}:
            clauses.append("reusable = ?")
            params.append(int(reusable))
        if conflict in {"0", "1"}:
            clauses.append("conflict = ?")
            params.append(int(conflict))
        return " AND ".join(clauses), params

    def update_record(self, record_id: int, updates: dict[str, Any]) -> dict[str, Any]:
        allowed = {
            "raw_name",
            "cleaned_name",
            "standard_name",
            "cas",
            "specification",
            "unit",
            "final_category",
            "confidence",
            "reason",
            "source",
            "url",
            "need_manual_review",
            "manual_verified",
            "conflict",
            "reusable",
        }
        cleaned: dict[str, Any] = {key: value for key, value in updates.items() if key in allowed}
        if not cleaned:
            raise ValueError("No editable memory fields were provided.")

        for key in ("need_manual_review", "manual_verified", "conflict", "reusable"):
            if key in cleaned:
                cleaned[key] = int(self._truthy(cleaned[key]))
        if "confidence" in cleaned:
            cleaned["confidence"] = self._float(cleaned["confidence"], 0.0)
        if "final_category" in cleaned:
            cleaned["final_category"] = self._normalize_final_category(cleaned["final_category"])

        for name_field, key_field in (
            ("raw_name", "raw_name_key"),
            ("cleaned_name", "cleaned_name_key"),
            ("standard_name", "standard_name_key"),
            ("cas", "cas_key"),
        ):
            if name_field in cleaned:
                cleaned[key_field] = (
                    self._norm_cas(cleaned[name_field])
                    if name_field == "cas"
                    else self._norm(cleaned[name_field])
                )

        current = self.find_by_id(record_id) or {}
        raw_name = cleaned.get("raw_name", current.get("raw_name", ""))
        cleaned_name = cleaned.get("cleaned_name", current.get("cleaned_name", ""))
        standard_name = cleaned.get("standard_name", current.get("standard_name", ""))
        unknown_reason = unknown_reagent_name_reason(raw_name, cleaned_name, standard_name)
        if unknown_reason:
            previous_reason = str(cleaned.get("reason") or current.get("reason") or "").strip()
            cleaned["final_category"] = UNKNOWN_CATEGORY
            cleaned["confidence"] = 1.0
            cleaned["reusable"] = int(self._truthy(cleaned.get("reusable", current.get("reusable", True))))
            cleaned["conflict"] = 0
            cleaned["need_manual_review"] = 0
            cleaned["manual_verified"] = 1
            if unknown_reason not in previous_reason:
                cleaned["reason"] = f"{previous_reason}\n{unknown_reason}".strip()
            else:
                cleaned["reason"] = previous_reason

        if str(current.get("source") or "").startswith("workbuddy:"):
            category = cleaned.get("final_category", current["final_category"])
            conflict = self._truthy(updates.get("conflict", current["conflict"]))
            if conflict or to_erp_property(category, self.settings):
                cleaned.update(conflict=int(conflict), reusable=int(not conflict), need_manual_review=int(conflict))

        cleaned["updated_at"] = self._now()
        assignments = ", ".join(f"{column} = ?" for column in cleaned)
        params = [*cleaned.values(), int(record_id)]
        with closing(self._connect()) as conn:
            with conn:
                conn.execute(f"UPDATE reagent_memory SET {assignments} WHERE id = ?", params)
                row = conn.execute("SELECT * FROM reagent_memory WHERE id = ?", (int(record_id),)).fetchone()
                if not row:
                    raise ValueError(f"Memory record not found: {record_id}")
                return dict(row)

    def delete_record(self, record_id: int) -> bool:
        with closing(self._connect()) as conn:
            with conn:
                cursor = conn.execute("DELETE FROM reagent_memory WHERE id = ?", (int(record_id),))
                return cursor.rowcount > 0

    def delete_conflicting_records(self) -> int:
        with closing(self._connect()) as conn:
            with conn:
                cursor = conn.execute(
                    """
                    DELETE FROM reagent_memory
                    WHERE conflict = 1
                    """
                )
                return int(cursor.rowcount or 0)

    def delete_non_reusable_records(self, backup_path: Path) -> int:
        with closing(self._connect()) as conn, conn:
            conn.execute("BEGIN IMMEDIATE")
            count = conn.execute("SELECT COUNT(*) FROM reagent_memory WHERE reusable = 0").fetchone()[0]
            if not count:
                return 0
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            # A separate read connection snapshots committed WAL data while the writer lock holds.
            with closing(sqlite3.connect(self.path, timeout=15.0)) as source, closing(sqlite3.connect(backup_path, timeout=15.0)) as backup:
                source.backup(backup)
            conn.execute("DELETE FROM reagent_memory WHERE reusable = 0")
            return int(count)

    def deduplicate_conflicting_records(self) -> dict[str, int]:
        deleted = 0
        cleared = 0
        with closing(self._connect()) as conn:
            with conn:
                for identity_column in ("cas_key", "standard_name_key", "cleaned_name_key", "raw_name_key"):
                    rows = conn.execute(
                        f"""
                        SELECT {identity_column} AS identity_key, final_category
                        FROM reagent_memory
                        WHERE conflict = 1
                          AND {identity_column} != ''
                        GROUP BY {identity_column}, final_category
                        HAVING COUNT(*) > 1
                        """
                    ).fetchall()
                    for row in rows:
                        duplicates = conn.execute(
                            f"""
                            SELECT id
                            FROM reagent_memory
                            WHERE conflict = 1
                              AND {identity_column} = ?
                              AND final_category = ?
                            ORDER BY manual_verified DESC, confidence DESC, updated_at DESC, id DESC
                            """,
                            (row["identity_key"], row["final_category"]),
                        ).fetchall()
                        keep_ids = {int(duplicates[0]["id"])} if duplicates else set()
                        delete_ids = [int(item["id"]) for item in duplicates if int(item["id"]) not in keep_ids]
                        if delete_ids:
                            placeholders = ", ".join("?" for _ in delete_ids)
                            cursor = conn.execute(
                                f"DELETE FROM reagent_memory WHERE id IN ({placeholders})",
                                delete_ids,
                            )
                            deleted += int(cursor.rowcount or 0)

                conflict_groups = conn.execute(
                    """
                    SELECT identity_key
                    FROM (
                        SELECT cas_key AS identity_key, final_category
                        FROM reagent_memory
                        WHERE conflict = 1 AND cas_key != ''
                        GROUP BY cas_key, final_category
                        UNION ALL
                        SELECT standard_name_key AS identity_key, final_category
                        FROM reagent_memory
                        WHERE conflict = 1 AND cas_key = '' AND standard_name_key != ''
                        GROUP BY standard_name_key, final_category
                        UNION ALL
                        SELECT cleaned_name_key AS identity_key, final_category
                        FROM reagent_memory
                        WHERE conflict = 1 AND cas_key = '' AND standard_name_key = '' AND cleaned_name_key != ''
                        GROUP BY cleaned_name_key, final_category
                        UNION ALL
                        SELECT raw_name_key AS identity_key, final_category
                        FROM reagent_memory
                        WHERE conflict = 1
                          AND cas_key = ''
                          AND standard_name_key = ''
                          AND cleaned_name_key = ''
                          AND raw_name_key != ''
                        GROUP BY raw_name_key, final_category
                    )
                    GROUP BY identity_key
                    HAVING COUNT(DISTINCT final_category) = 1
                    """
                ).fetchall()
                for row in conflict_groups:
                    identity_key = str(row["identity_key"] or "")
                    if not identity_key:
                        continue
                    cursor = conn.execute(
                        """
                        UPDATE reagent_memory
                        SET conflict = 0,
                            reusable = CASE
                                WHEN need_manual_review = 0 AND confidence >= ? THEN 1
                                ELSE 0
                            END,
                            updated_at = ?
                        WHERE conflict = 1
                          AND need_manual_review = 0
                          AND (
                              cas_key = ?
                              OR standard_name_key = ?
                              OR cleaned_name_key = ?
                              OR raw_name_key = ?
                          )
                        """,
                        (self.min_confidence, self._now(), identity_key, identity_key, identity_key, identity_key),
                    )
                    cleared += int(cursor.rowcount or 0)
        return {"deleted": deleted, "cleared": cleared}

    def count_conflicting_records(self) -> int:
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS count
                FROM reagent_memory
                WHERE conflict = 1
                """
            ).fetchone()
            return int(row["count"] if row else 0)

    def add_record(
        self,
        *,
        raw_name: str,
        cleaned_name: str = "",
        standard_name: str = "",
        cas: str = "",
        final_category: str,
        confidence: float = 1.0,
        reason: str = "",
        source: str = "manual",
        url: str = "",
        specification: str = "",
        unit: str = "",
        need_manual_review: bool = False,
        manual_verified: bool = False,
        track_conflicts: bool = True,
        force_reusable: bool = False,
    ) -> bool:
        final_category = self._normalize_final_category(final_category)
        unknown_reason = unknown_reagent_name_reason(raw_name, cleaned_name, standard_name)
        if unknown_reason:
            final_category = UNKNOWN_CATEGORY
            confidence = max(confidence, 1.0)
            reason = f"{reason}\n{unknown_reason}".strip()
            need_manual_review = False
            manual_verified = True
        now = self._now()
        with closing(self._connect()) as conn:
            with conn:
                identity_rows = self._identity_rows(conn, cas, standard_name, cleaned_name, raw_name)
                conflict = bool(
                    not unknown_reason
                    and track_conflicts
                    and any(str(row["final_category"] or "").strip() != final_category for row in identity_rows)
                )
                reusable = bool(
                    force_reusable
                    or (
                        final_category
                        and not need_manual_review
                        and not conflict
                        and confidence >= self.min_confidence
                        and not self.is_unsafe_reusable_evidence({"source": source, "reason": reason})
                    )
                )
                existing = next(
                    (
                        row
                        for row in identity_rows
                        if str(row["final_category"] or "").strip() == final_category
                    ),
                    None,
                )
                if existing:
                    self._update_existing_record(
                        conn,
                        existing=dict(existing),
                        now=now,
                        raw_name=raw_name,
                        cleaned_name=cleaned_name,
                        standard_name=standard_name,
                        cas=cas,
                        specification=specification,
                        unit=unit,
                        final_category=final_category,
                        confidence=confidence,
                        reason=reason,
                        source=source,
                        url=url,
                        need_manual_review=need_manual_review,
                        manual_verified=manual_verified,
                        conflict=conflict,
                        reusable=reusable,
                        force_reusable=force_reusable,
                    )
                    if conflict:
                        self._mark_conflicts(conn, cas, standard_name, cleaned_name, raw_name)
                    return reusable

                conn.execute(
                    """
                    INSERT INTO reagent_memory (
                        created_at, updated_at, last_used_at, use_count,
                        raw_name, raw_name_key, cleaned_name, cleaned_name_key,
                        standard_name, standard_name_key, cas, cas_key,
                        specification, unit, final_category, confidence,
                        reason, source, url, need_manual_review, manual_verified,
                        conflict, reusable
                    )
                    VALUES (?, ?, ?, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now,
                        now,
                        "",
                        raw_name,
                        self._norm(raw_name),
                        cleaned_name,
                        self._norm(cleaned_name),
                        standard_name,
                        self._norm(standard_name),
                        cas,
                        self._norm_cas(cas),
                        specification,
                        unit,
                        final_category,
                        float(confidence),
                        reason,
                        source,
                        url,
                        int(bool(need_manual_review)),
                        int(bool(manual_verified)),
                        int(bool(conflict)),
                        int(bool(reusable)),
                    ),
                )
                if conflict:
                    self._mark_conflicts(conn, cas, standard_name, cleaned_name, raw_name)
        return reusable

    @property
    def min_confidence(self) -> float:
        memory_settings = ((self.settings or {}).get("memory", {}) or {})
        return self._float(memory_settings.get("min_confidence"), 0.8)

    def _has_conflict(
        self,
        *,
        cas: str,
        standard_name: str,
        cleaned_name: str,
        raw_name: str,
        final_category: str,
    ) -> bool:
        existing = self.lookup(
            cas=cas,
            standard_name=standard_name,
            cleaned_name=cleaned_name,
            raw_name=raw_name,
        )
        return bool(existing and str(existing.get("final_category") or "").strip() != final_category)

    def _identity_rows(
        self,
        conn: sqlite3.Connection,
        cas: str,
        standard_name: str,
        cleaned_name: str,
        raw_name: str,
    ) -> list[sqlite3.Row]:
        identity = self._strongest_identity(cas, standard_name, cleaned_name, raw_name)
        if not identity:
            return []
        column, value = identity
        return conn.execute(
            f"""
            SELECT *
            FROM reagent_memory
            WHERE {column} = ?
            ORDER BY manual_verified DESC, confidence DESC, updated_at DESC, id DESC
            """,
            (value,),
        ).fetchall()

    def _update_existing_record(
        self,
        conn: sqlite3.Connection,
        *,
        existing: dict[str, Any],
        now: str,
        raw_name: str,
        cleaned_name: str,
        standard_name: str,
        cas: str,
        specification: str,
        unit: str,
        final_category: str,
        confidence: float,
        reason: str,
        source: str,
        url: str,
        need_manual_review: bool,
        manual_verified: bool,
        conflict: bool,
        reusable: bool,
        force_reusable: bool = False,
    ) -> None:
        merged_reason = str(reason or existing.get("reason") or "").strip()
        old_reason = str(existing.get("reason") or "").strip()
        if old_reason and merged_reason and old_reason != merged_reason and merged_reason not in old_reason:
            merged_reason = f"{old_reason}\n{merged_reason}"
        elif old_reason and not merged_reason:
            merged_reason = old_reason

        merged = {
            "updated_at": now,
            "raw_name": str(raw_name or existing.get("raw_name") or "").strip(),
            "raw_name_key": self._norm(raw_name or existing.get("raw_name")),
            "cleaned_name": str(cleaned_name or existing.get("cleaned_name") or "").strip(),
            "cleaned_name_key": self._norm(cleaned_name or existing.get("cleaned_name")),
            "standard_name": str(standard_name or existing.get("standard_name") or "").strip(),
            "standard_name_key": self._norm(standard_name or existing.get("standard_name")),
            "cas": str(cas or existing.get("cas") or "").strip(),
            "cas_key": self._norm_cas(cas or existing.get("cas")),
            "specification": str(specification or existing.get("specification") or "").strip(),
            "unit": str(unit or existing.get("unit") or "").strip(),
            "final_category": final_category,
            "confidence": max(float(confidence), self._float(existing.get("confidence"), 0.0)),
            "reason": merged_reason,
            "source": str(source or existing.get("source") or "").strip(),
            "url": str(url or existing.get("url") or "").strip(),
            "need_manual_review": int(bool(need_manual_review)),
            "manual_verified": int(bool(manual_verified) or bool(existing.get("manual_verified"))),
            "conflict": int(bool(conflict)),
            "reusable": int(
                bool(force_reusable)
                or (
                    bool(reusable)
                    and not self.is_unsafe_reusable_evidence(
                        {"source": source or existing.get("source"), "reason": merged_reason}
                    )
                )
            ),
        }
        assignments = ", ".join(f"{column} = ?" for column in merged)
        conn.execute(
            f"UPDATE reagent_memory SET {assignments} WHERE id = ?",
            [*merged.values(), int(existing["id"])],
        )

    def _strongest_identity(
        self,
        cas: str,
        standard_name: str,
        cleaned_name: str,
        raw_name: str,
    ) -> tuple[str, str] | None:
        keys = (
            ("cas_key", self._norm_cas(cas)),
            ("standard_name_key", self._norm(standard_name)),
            ("cleaned_name_key", self._norm(cleaned_name)),
            ("raw_name_key", self._norm(raw_name)),
        )
        for column, value in keys:
            if value:
                return column, value
        return None

    def _mark_conflicts(
        self,
        conn: sqlite3.Connection,
        cas: str,
        standard_name: str,
        cleaned_name: str,
        raw_name: str,
    ) -> None:
        identity = self._strongest_identity(cas, standard_name, cleaned_name, raw_name)
        if not identity:
            return
        column, value = identity
        conn.execute(
            f"UPDATE reagent_memory SET conflict = 1, reusable = 0, updated_at = ? WHERE {column} = ?",
            [self._now(), value],
        )

    @staticmethod
    def is_unsafe_reusable_evidence(row: dict[str, Any] | sqlite3.Row) -> bool:
        reason = str(row.get("reason") or "").strip() if hasattr(row, "get") else str(row["reason"] or "").strip()
        source = str(row.get("source") or "").strip() if hasattr(row, "get") else str(row["source"] or "").strip()
        if source.startswith("workbuddy:") and reason.startswith(WORKBUDDY_CATEGORY_ONLY):
            return False  # The lookup enforces exact-name category matching for these rows.
        assessment = parse_identity_assessment(reason)
        if (assessment and assessment.get("status") == "category_consensus") or "候选类别一致；身份未唯一确认" in reason:
            return True
        # Stable-record-ID confirmation after an ERP save is a stronger
        # provenance signal than preliminary web or model evidence.
        if source.lower() == "verified_erp_write":
            return False
        text = f"{source}\n{reason}".lower()
        unsafe_tokens = (
            "网页写入失败",
            "could not select",
            "row still shows",
            "selected 易燃类, but",
            "selected unknown, but",
            "write failure",
            "write_failed",
            "llm knowledge fallback",
            "llm_knowledge",
            "llm知识托底",
            "低置信",
            "仅供复核",
        )
        return any(token.lower() in text for token in unsafe_tokens)

    def _ensure_schema(self) -> None:
        with closing(self._connect()):
            pass

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reagent_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_used_at TEXT NOT NULL DEFAULT '',
                use_count INTEGER NOT NULL DEFAULT 0,
                raw_name TEXT NOT NULL DEFAULT '',
                raw_name_key TEXT NOT NULL DEFAULT '',
                cleaned_name TEXT NOT NULL DEFAULT '',
                cleaned_name_key TEXT NOT NULL DEFAULT '',
                standard_name TEXT NOT NULL DEFAULT '',
                standard_name_key TEXT NOT NULL DEFAULT '',
                cas TEXT NOT NULL DEFAULT '',
                cas_key TEXT NOT NULL DEFAULT '',
                specification TEXT NOT NULL DEFAULT '',
                unit TEXT NOT NULL DEFAULT '',
                final_category TEXT NOT NULL DEFAULT '',
                confidence REAL NOT NULL DEFAULT 0,
                reason TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                need_manual_review INTEGER NOT NULL DEFAULT 0,
                manual_verified INTEGER NOT NULL DEFAULT 0,
                conflict INTEGER NOT NULL DEFAULT 0,
                reusable INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reagent_identity_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                raw_name TEXT NOT NULL DEFAULT '', raw_name_key TEXT NOT NULL DEFAULT '',
                cleaned_name TEXT NOT NULL DEFAULT '', cleaned_name_key TEXT NOT NULL DEFAULT '',
                standard_name TEXT NOT NULL DEFAULT '', standard_name_key TEXT NOT NULL DEFAULT '',
                cas TEXT NOT NULL DEFAULT '', cas_key TEXT NOT NULL DEFAULT '',
                source TEXT NOT NULL DEFAULT '', url TEXT NOT NULL DEFAULT '', reason TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reagent_identity_memory_cas ON reagent_identity_memory(cas_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_reagent_identity_memory_names ON reagent_identity_memory(raw_name_key, cleaned_name_key, standard_name_key)")
        for column in ("cas_key", "standard_name_key", "cleaned_name_key", "raw_name_key"):
            conn.execute(f"CREATE INDEX IF NOT EXISTS idx_reagent_memory_{column} ON reagent_memory({column})")

    def _connect(self) -> sqlite3.Connection:
        # abspath is lexical. Path.resolve() performs extra Windows filesystem
        # probes on every short-lived connection; inode + schema_version below
        # already detect actual database replacement and schema changes.
        path = Path(os.path.abspath(self.path))
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=15.0)
        try:
            conn.row_factory = sqlite3.Row
            # sqlite3's timeout already installs busy_timeout=15000. Foreign
            # keys are connection-local; WAL and tables are database-local.
            conn.execute("PRAGMA foreign_keys = ON")
            with _SCHEMA_LOCK:
                stat = path.stat()
                version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
                identity = (stat.st_dev, stat.st_ino, version)
                key = (os.getpid(), os.path.normcase(str(path)))
                if _SCHEMA_CACHE.get(key) != identity:
                    conn.execute("PRAGMA journal_mode = WAL")
                    with conn:
                        self._create_schema(conn)
                    stat = path.stat()
                    version = int(conn.execute("PRAGMA schema_version").fetchone()[0])
                    _SCHEMA_CACHE[key] = (stat.st_dev, stat.st_ino, version)
            return conn
        except BaseException:
            conn.close()
            raise

    @staticmethod
    def _norm(value: Any) -> str:
        return " ".join(str(value or "").strip().lower().split())

    @staticmethod
    def _norm_cas(value: Any) -> str:
        normalized = ReagentMemory._norm(value)
        return "" if normalized in {"-", "--", "n/a", "na", "none", "null", "无", "未知"} else normalized

    @staticmethod
    def _normalize_final_category(value: Any) -> str:
        category = str(value or "").strip()
        if category == "不建议接收类":
            return "拒收类"
        return category

    @staticmethod
    def _now() -> str:
        return datetime.now().isoformat(timespec="seconds")

    @staticmethod
    def _truthy(value: Any) -> bool:
        return str(value or "").strip().lower() in {"1", "true", "yes", "y", "on"}

    @staticmethod
    def _float(value: Any, default: float) -> float:
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
