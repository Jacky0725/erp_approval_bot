"""Reviewed exact aliases and bounded, non-authoritative spelling suggestions."""
from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any
import re
import unicodedata

import yaml


def name_key(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return re.sub(r"\s+", "", text).translate(str.maketrans({"–": "-", "−": "-", "’": "′"}))


@lru_cache(maxsize=8)
def _read(path: str, modified: int, size: int) -> dict[str, Any]:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}


def load_catalog(root: Path, settings: dict[str, Any] | None = None) -> dict[str, Any]:
    path = root / ((settings or {}).get("paths") or {}).get("reagent_name_catalog_yaml", "config/reagent_name_catalog.yaml")
    if not path.exists():
        return {}
    stat = path.stat()
    return deepcopy(_read(str(path.resolve()), stat.st_mtime_ns, stat.st_size))


def exact_identity(catalog: dict[str, Any], name: str) -> dict[str, Any] | None:
    key = name_key(name)
    if key in {name_key(item) for item in (catalog.get("ambiguous_terms") or {})}:
        return None
    matches = [group for group in catalog.get("verified_groups", [])
               if key and key in {name_key(item) for item in group["aliases"]}]
    if len({group["cas"] for group in matches}) != 1:
        return None
    return matches[0]


def search_hints(catalog: dict[str, Any], name: str) -> dict[str, Any]:
    key = name_key(name)
    for term, entry in (catalog.get("ambiguous_terms") or {}).items():
        if key == name_key(term):
            return {"candidate_names": list(entry["names"]), "sources": entry["sources"],
                    "catalog_version": catalog.get("version", ""), "advisory_only": True,
                    "scope_confirmed": False, "reason": "缩写含义不唯一，须按标签/型号消歧。"}
    if exact_identity(catalog, name):
        return {}
    pairs = {frozenset(pair) for pair in catalog.get("confusable_characters", [])}
    form = re.fullmatch(r"(.+?)(\d+(?:\.\d+)?(?:%|mol/l))?(水溶液|溶液|滴定液)", key)
    spelling_key = form[1] if form else key
    preserved_suffix = ((form[2] or "") + form[3]) if form else ""

    def spelling_candidate(target: str) -> bool:
        target_key = name_key(target)
        if len(spelling_key) != len(target_key):
            return False
        differences = [(a, b) for a, b in zip(spelling_key, target_key) if a != b]
        return (1 <= len(differences) <= (2 if len(target_key) >= 5 else 1)
                and all(frozenset(pair) in pairs for pair in differences))

    candidates = []
    for group in catalog.get("verified_groups", []):
        if any(spelling_candidate(alias) for alias in group["aliases"]):
            candidates.append(group["standard_name"] + preserved_suffix)
    sources = []
    for family, entry in (catalog.get("search_only_families") or {}).items():
        if (key == name_key(family) and not entry.get("spelling_only")) or spelling_candidate(family):
            candidates.extend(item + preserved_suffix for item in entry["names"])
            sources.extend(entry["sources"])
    return ({"candidate_names": list(dict.fromkeys(candidates))[:3], "sources": sources,
             "catalog_version": catalog.get("version", ""),
             "advisory_only": True, "scope_confirmed": False,
             "reason": "相近字或物质族搜索候选；未经来源确认，不得替换名称或CAS。"} if candidates else {})
