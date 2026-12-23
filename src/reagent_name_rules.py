from __future__ import annotations

import re
from typing import Any


UNKNOWN_CATEGORY = "未知类"

# Match the whole description: named reagents such as 镍粉/氯化钠固体
# must not be classified from their physical form alone.
GENERIC_UNIDENTIFIED_NAME_PATTERN = r"^(?:(?:某种|某|一种|不明|不明成分|成分不明|不详)?(?:无色|白色|黑色|灰色|绿色|红色|黄色|蓝色|棕色|褐色|透明|不透明|浅绿色|淡黄色|深绿色)?(?:结晶性|结晶|固体|液体|固态|液态)?(?:粉末|粉体|粉状物|固体|液体|有机物|无机物|盐类|化学品|物质|样品))$"


def identity_label(raw_name: str) -> str:
    """Strip only explicit missing attributes. Never discard an unknown component."""
    name = re.sub(r"\s+", "", str(raw_name or ""))
    cleaned = re.sub(r"[（(]?(?:(?:浓度|纯度|规格)(?:未知|不明)|未知(?:浓度|纯度|规格))[）)]?", "", name)
    cleaned = cleaned.strip("，,、-") or name
    if cleaned.endswith("氨基酸水溶液"):
        cleaned = cleaned.removesuffix("水溶液") + "溶液"
    return cleaned


def direct_unknown_name_reason(raw_name: str) -> str:
    name = re.sub(r"\s+", "", str(raw_name or ""))
    if name in {"标签不清", "标签模糊", "标签腐烂", "标签损坏", "无法辨识", "无法识别", "无标签", "标签缺失"}:
        return "名称仅说明标签不清或无法辨识物质，直接判未知类，无需身份核验或补查。"
    identity_name = identity_label(name)
    if known_family_rule(identity_name):
        return ""
    if "未知" in identity_name:
        return "试剂名称明确标注未知，按本地名称规则直接判未知类，无需身份核验或补查。"
    if re.fullmatch(GENERIC_UNIDENTIFIED_NAME_PATTERN, identity_name):
        return "试剂名称仅描述颜色、形态或物质大类，未指明具体物质，直接判未知类，无需身份核验或补查。"
    return ""


def name_identity_hold_reason(raw_name: str) -> str:
    """Return a hold reason only for an ERP name that cannot identify a reagent."""
    # Explicit unknown-name business rules are decisions, not invalid-name holds.
    if unknown_reagent_name_reason(raw_name):
        return ""
    name = re.sub(r"\s+", "", str(raw_name or "")).strip()
    if not name or name.lower() in {"-", "--", "?", "？", "无", "未知", "不详", "没写", "待确认", "unknown", "n/a", "none"}:
        return "试剂名称缺失或仅为占位文字，无法确认物质身份。"
    if re.match(r"(?i)^lot\s*[#:：]", name):
        return "试剂名称仅为批号，无法确认物质身份。"
    if name in {"白瓶", "红盖", "白盖", "无标签", "红盖白瓶"}:
        return "试剂名称仅描述容器，无法确认物质身份。"
    if any(token in name for token in ("未知", "不明", "无标签", "白瓶红盖")):
        return "试剂名称为未知物或容器描述，无法确认物质身份。"
    if name == "自制溶液":
        return "试剂名称未说明溶质或组成，无法确认物质身份。"
    return ""
AMINO_ACID_FAMILY_LABEL = r"(?:(?:未知|不明|混合|复合)?氨基酸(?:类)?(?:混合物|混合液|溶液|标准品|标准溶液)?(?:[（(]?(?:种类|品种|具体品种)?(?:不明|未知)[）)]?)?|(?:unknown)?aminoacids?(?:mixture|solution|standard)?)"


def is_amino_acid_family_label(raw_name: str) -> bool:
    return bool(re.fullmatch(AMINO_ACID_FAMILY_LABEL, identity_label(raw_name), re.I))

# Full labels only. Neither a suspected family nor "unknown ingredient + X" qualifies.
FAMILY_LABELS = {
    "BUS-NOR-BIO-CULTURE-001": r"培养基|琼脂|培养液|肉汤|蛋白胨",
    "BUS-NOR-BIO-MACRO-001": r"抗体|蛋白质?|酶(?:制剂)?|多肽|核酸|质粒",
    "BUS-NOR-BIO-BUFFER-001": r"缓冲液|磷酸盐缓冲液",
    "BUS-NOR-POLYMER-MATERIAL-001": r"聚合物|橡胶|树脂|高分子材料",
}


def known_family_rule(raw_name: str) -> str:
    name = identity_label(raw_name)
    if is_amino_acid_family_label(name):
        return "BUS-NOR-AMINO-ACID-001"
    for rule_id, pattern in FAMILY_LABELS.items():
        if re.fullmatch(rf"(?:(?:品种|种类)?(?:未知|不明))?(?:{pattern})(?:[（(]?(?:品种|种类)(?:未知|不明)[）)]?)?", name):
            return rule_id
    return ""


UNKNOWN_REAGENT_NAME_PATTERNS = (
    "\u672a\u77e5",
    "未知药品",
    "未知成分",
    "自制化学品",
    "白瓶",
    "红盖",
    "白盖",
    "Lot#",
    "LOT#",
)

BUSINESS_NORMAL_NAME_PATTERNS = (
    "\u6e05\u6d17\u6db2",
    "\u6807\u51c6",
    "\u6807\u51c6\u6db2",
    "\u6807\u51c6\u6eb6\u6db2",
    "ICP",
    "\u8bd5\u5242",
    "\u7f13\u51b2\u6db2",
    "\u86cb\u767d",
    "\u7ec6\u80de",
    "\u75c5\u6bd2",
    "\u514d\u75ab",
    "\u6297\u4f53",
    "\u67d3\u8272",
    "\u6807\u6db2",
    "\u6807\u5b9a",
    "\u6821\u51c6",
    "\u836f\u7269",
    "\u4e00\u6b21\u6027",
)

LOW_PRIORITY_BUSINESS_NORMAL_NAME_PATTERNS = (
    "\u7eb3\u7c73",
    "\u5355\u4f53",
    "\u62c5\u4f53",
    "\u52a9\u6ee4",
    "\u8131\u8272",
    "\u6a21\u62df",
    "\u50ac\u5316",
    "\u4eba\u5de5",
)

PHARMACEUTICAL_NORMAL_NAME_PATTERNS = (
    "\u5361\u9a6c\u897f\u5e73",
    "\u6587\u62c9\u6cd5\u8f9b",
    "\u76d0\u9178\u6587\u62c9\u6cd5\u8f9b",
    "carbamazepine",
    "venlafaxine",
    "venlafaxinehydrochloride",
)


def business_normal_name_reason(raw_name: str, *extra_values: Any) -> str:
    text = " ".join(str(value or "") for value in (raw_name, *extra_values))
    normalized = re.sub(r"\s+", "", text).lower()
    if any(token in normalized for token in ("\u65e0\u6807\u7b7e", "\u6a21\u62df\u8bd5\u5242", "\u5b8c\u5168\u4e0d\u5b58\u5728")):
        return ""
    for pattern in BUSINESS_NORMAL_NAME_PATTERNS:
        if pattern == "ICP" and not re.search(r"(?<![a-z])icp(?![a-z])", text, re.I):
            continue
        if pattern.lower() in normalized:
            return (
                "\u8bd5\u5242\u540d\u79f0\u547d\u4e2d\u666e\u901a\u7c7b\u4e1a\u52a1\u5173\u952e\u8bcd"
                "\uff08\u6e05\u6d17\u6db2/\u6807\u51c6/\u6807\u51c6\u6db2/\u6807\u51c6\u6eb6\u6db2/ICP/"
                "\u8bd5\u5242/\u7f13\u51b2\u6db2/\u86cb\u767d/\u7ec6\u80de/\u75c5\u6bd2/\u514d\u75ab/\u6297\u4f53/"
                "\u67d3\u8272/\u6807\u6db2/\u6807\u5b9a/\u6821\u51c6/\u836f\u7269/\u4e00\u6b21\u6027\uff09\uff0c\u6309\u666e\u901a\u7c7b\u5904\u7406\u3002"
            )
    for pattern in PHARMACEUTICAL_NORMAL_NAME_PATTERNS:
        if pattern.lower() in normalized:
            return "\u8bd5\u5242\u540d\u79f0\u547d\u4e2d\u836f\u7269/API\u7c7b\u666e\u901a\u7c7b\u540d\u79f0\u89c4\u5219\uff0c\u6309\u666e\u901a\u7c7b\u5904\u7406\u3002"
    return ""


def low_priority_business_normal_name_reason(raw_name: str, *extra_values: Any) -> str:
    text = " ".join(str(value or "") for value in (raw_name, *extra_values))
    normalized = re.sub(r"\s+", "", text).lower()
    for pattern in LOW_PRIORITY_BUSINESS_NORMAL_NAME_PATTERNS:
        if pattern.lower() in normalized:
            return (
                "\u8bd5\u5242\u540d\u79f0\u547d\u4e2d\u4f4e\u4f18\u5148\u7ea7\u666e\u901a\u7c7b\u4e1a\u52a1\u5173\u952e\u8bcd"
                "\uff08\u7eb3\u7c73/\u5355\u4f53/\u62c5\u4f53/\u52a9\u6ee4/\u8131\u8272/"
                "\u6a21\u62df/\u50ac\u5316/\u4eba\u5de5\uff09\uff1b\u82e5\u540c\u65f6\u547d\u4e2d"
                "\u5176\u5b83\u7c7b\u522b\u89c4\u5219\uff0c\u4f18\u5148\u6309\u5176\u5b83\u7c7b\u522b\u5904\u7406\u3002"
            )
    return ""


def unknown_reagent_name_reason(raw_name: str, *extra_values: Any) -> str:
    direct_reason = direct_unknown_name_reason(raw_name)
    if direct_reason:
        return direct_reason
    if known_family_rule(raw_name):
        return ""
    raw_name = identity_label(raw_name)
    text = " ".join(str(value or "") for value in (raw_name, *extra_values))
    normalized = re.sub(r"\s+", "", text).lower()
    for pattern in UNKNOWN_REAGENT_NAME_PATTERNS:
        if pattern.lower() in normalized:
            return f"试剂名称包含“{pattern}”，属于未知/非标准试剂描述，按业务规则判定为未知类。"
    return ""


def looks_like_unknown_reagent_name(raw_name: str, *extra_values: Any) -> bool:
    return bool(unknown_reagent_name_reason(raw_name, *extra_values))


def looks_like_business_normal_name(raw_name: str, *extra_values: Any) -> bool:
    return bool(business_normal_name_reason(raw_name, *extra_values))


def looks_like_low_priority_business_normal_name(raw_name: str, *extra_values: Any) -> bool:
    return bool(low_priority_business_normal_name_reason(raw_name, *extra_values))
