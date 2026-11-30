"""Identify a single named aqueous solute and concentration-policy exceptions."""
from __future__ import annotations

import re


def aqueous_solute(name: str) -> str:
    compact = re.sub(r"[\s\u200b\u200c\u200d\ufeff]+", "", str(name or ""))
    strength = r"\d+(?:\.\d+)?(?:[%％]|mmol/l|mol/l|g/l|m)"
    match = re.fullmatch(
        rf"(?:{strength})?(?P<solute>.+?)(?:[（(]?{strength}[）)]?)?水溶(?:液)?",
        compact, re.I,
    )
    if not match:
        return ""
    solute = match.group("solute").strip("-_（）() ")
    solute = re.sub(r"(?:[（(]?(?:AR|GR|CP|ACS|分析纯|优级纯|化学纯)[）)]?)$", "", solute, flags=re.I).strip()
    if re.search(r"[+/、,，;；]|与|和|混合|复合|配方|稳定剂|添加剂|缓冲", solute, re.I):
        return ""
    solvents = ("乙醇", "甲醇", "丙酮", "乙腈", "四氢呋喃")
    if any(solvent in solute and solute != solvent for solvent in solvents):
        return ""
    if re.search(r"\d+(?:\.\d+)?[%％]", solute):
        return ""
    return solute if len(solute) >= 2 else ""


def concentration_acid_identity(solute: str) -> str:
    normalized = re.sub(r"\s+", "", solute).lower()
    for identity, aliases in {
        "硫酸": {"硫酸", "稀硫酸", "浓硫酸", "sulfuricacid", "sulphuricacid", "h2so4"},
        "硝酸": {"硝酸", "稀硝酸", "浓硝酸", "nitricacid", "hno3"},
        "高氯酸": {"高氯酸", "稀高氯酸", "浓高氯酸", "perchloricacid", "hclo4"},
    }.items():
        if normalized in aliases:
            return identity
    return ""


def concentration_sensitive(solute: str) -> bool:
    return bool(concentration_acid_identity(solute))
