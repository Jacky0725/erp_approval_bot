"""Build a reviewed successor, never publish over a live approval snapshot."""
from __future__ import annotations

import argparse
import hashlib
from io import BytesIO
from pathlib import Path
import sys

from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from rule_workbook_validator import validate_rule_workbook

BASE = "951c67da38d24125506fd13d4a540a23ac83bd927e1fd12c63e9d413251b94c7"
FAMILY = ("仅具体品种、浓度、纯度或包装规格未知且物质族明确时，优先执行适用的已启用物质族规则。"
          "未知氨基酸、未知浓度氨基酸按氨基酸判定。疑似、衍生物、额外组分不明时不套用。"
          "浓度专项及更高优先级规则保留。")


def candidate(payload: bytes) -> bytes:
    if hashlib.sha256(payload).hexdigest() != BASE:
        raise ValueError("规则基线已变化，请重新审阅。")
    book = load_workbook(BytesIO(payload))
    rules, examples, notes = (book[name] for name in ("rules", "examples", "notes"))
    for row in (60, 61, 62):
        rules[f"I{row}"] = False  # legacy descriptions already skipped by RuleEngine
    for row in (114, 138, 140):
        rules[f"H{row}"] = FAMILY + rules[f"H{row}"].value
    notes["B2"] = "钢瓶类若为压力容器则拒收，若无压力则可接收。收集全部命中项，以 categories.priority 升序取最高优先级。"
    notes["B25"].value += (" 无头模式关闭全量查询核验且 ERP 无有效 CAS 的 identity_alternatives 例外，"
                     "只比较候选启用规则与映射类别。同类取共同类别，异类归未知类，不据此认定身份。")
    notes["B26"] = FAMILY + notes["B26"].value
    if notes["B4"].value != notes["B9"].value:
        raise ValueError("重复说明已变化")
    notes["D9"] = False
    for row in (28, 42):
        examples[f"G{row}"] = "剧毒品"  # both internal labels map to 拒收类
    examples["G238"] = "高毒类"
    # Preserve row numbers and provenance, never broaden fragments into substring rules.
    for row in (49, 124, 206, 351, 358):
        examples[f"B{row}"] = examples[f"B{row}"].value.removesuffix("等")
        examples[f"C{row}"] = "exact"
    for row, name in {81:"锂", 359:"聚乙二醇", 360:"聚乙烯", 362:"甲基橙", 363:"酚酞"}.items():
        examples[f"B{row}"] = name
        examples[f"C{row}"] = "exact"
    for row in (80, 82, *range(365, 375), 304):
        examples[f"D{row}"] = False
    examples["F447"] = "合并原 rules.xlsx 范例 304。 " + examples["F447"].value
    result = BytesIO()
    book.save(result)
    book.close()
    return result.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    output = parser.parse_args().output
    payload = candidate((ROOT / "config/rules_structured.xlsx").read_bytes())
    with output.open("xb") as stream:
        stream.write(payload)
    report = validate_rule_workbook(output)
    if not report.valid:
        raise ValueError(report.errors)
    print(report.summary, hashlib.sha256(payload).hexdigest())


if __name__ == "__main__":
    main()
