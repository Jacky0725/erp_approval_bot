"""Exact list-scoped chemical identities; never infer chemical aliases."""
from __future__ import annotations

from typing import Any


def reagent_group_key(record: dict[str, Any]) -> tuple[str, ...] | None:
    def value(*keys: str) -> str:
        for key in keys:
            raw = record.get(key)
            if raw is not None and raw is not False and str(raw).strip():
                return str(raw).strip()
        return ""

    number, name = value("试剂清单号", "清单号"), value("试剂名称", "name")
    if not number or not name:
        return None
    from workbuddy_aqueous import formulation_spec

    return number, name, value("CAS号", "cas_code"), value("type"), value("desc"), formulation_spec(record)


def classification_key(record: dict[str, Any]) -> tuple[str, ...] | None:
    """Share identical classification inputs, never ERP keys or saved decisions."""
    key = reagent_group_key(record)
    if not key:
        return None
    # Descriptions can contain product identifiers. Never collapse labels,
    # formulations or unknowns on the strength of a shared CAS alone.
    return key[1:]


def conflicting_groups(records: list[tuple[dict[str, Any], str]]) -> set[tuple[str, ...]]:
    groups: dict[tuple[str, ...], set[str]] = {}
    for record, category in records:
        key = reagent_group_key(record)
        if key is not None:
            groups.setdefault(key, set()).add(category)
    return {key for key, categories in groups.items() if len(categories) > 1}
