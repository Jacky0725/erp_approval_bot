from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from reagent_name_catalog import exact_identity, load_catalog, search_hints
from name_normalizer import NameNormalizer
from workbuddy_identity import identity_result_issue
from reagent_memory import ReagentMemory

ROOT = Path(__file__).resolve().parents[1]


def test_curated_catalog_has_legal_cas_and_no_conflicting_alias_bindings():
    from reagent_name_catalog import name_key
    import re
    seen = {}
    catalog = load_catalog(ROOT)
    for group in catalog["verified_groups"]:
        cas = group["cas"]
        assert re.fullmatch(r"[0-9]{2,7}-[0-9]{2}-[0-9]", cas)
        digits = cas.replace("-", "")
        assert sum(int(d) * i for i, d in enumerate(reversed(digits[:-1]), 1)) % 10 == int(digits[-1])
        for alias in group["aliases"]:
            key = name_key(alias)
            assert key not in seen or seen[key] == cas
            seen[key] = cas
    assert not set(seen).intersection(name_key(term) for term in catalog["ambiguous_terms"])


def test_runtime_seeds_catalog_but_preserves_operator_edits(tmp_path, monkeypatch):
    from runtime_paths import ensure_runtime_layout

    source, runtime = tmp_path / "source", tmp_path / "runtime"
    (source / "config").mkdir(parents=True)
    (source / "config/reagent_name_catalog.yaml").write_text("version: initial\n", encoding="utf-8")
    monkeypatch.setenv("REAGENT_APPROVAL_SOURCE_ROOT", str(source))
    monkeypatch.setenv("REAGENT_APPROVAL_RUNTIME_ROOT", str(runtime))
    ensure_runtime_layout()
    target = runtime / "config/reagent_name_catalog.yaml"
    assert target.read_text(encoding="utf-8") == "version: initial\n"
    target.write_text("version: operator-edit\n", encoding="utf-8")
    ensure_runtime_layout()
    assert target.read_text(encoding="utf-8") == "version: operator-edit\n"


@pytest.mark.parametrize("alias,cas", [("DMSO", "67-68-5"), ("甘油", "56-81-5"),
    ("醋酸乙酯", "141-78-6"), ("火碱", "1310-73-2"), ("dimethyl ketone", "67-64-1")])
def test_exact_reviewed_aliases_have_traceable_identity(alias, cas):
    catalog = load_catalog(ROOT)
    entry = exact_identity(catalog, alias)
    assert entry["cas"] == cas and entry["source_url"].startswith("https://")
    result = NameNormalizer(root_dir=ROOT, enable_llm=False).normalize(alias)
    assert result["cas"] == cas


@pytest.mark.parametrize("original,candidate", [("氟化氨", "氟化铵"), ("氢氧化纳", "氢氧化钠"),
    ("硫代乙酰氨", "硫代乙酰胺"), ("硫代乙酰铵", "硫代乙酰胺"),
    ("硫带乙酰胺", "硫代乙酰胺"), ("硫带乙酰铵", "硫代乙酰胺"),
    ("乙酸乙脂", "乙酸乙酯"), ("异丙淳", "异丙醇"), ("依来洛蓝黑", "依来铬蓝黑R"),
    ("氟化氨40%水溶液", "氟化铵40%水溶液")])
def test_spelling_suggestions_never_become_confirmed_names_or_cas(original, candidate):
    result = NameNormalizer(root_dir=ROOT, enable_llm=False).normalize(original)
    assert candidate in result["candidate_names"]
    assert result["standard_name"] == result["cleaned_name"]
    assert result["cas"] == "" and result["need_manual_review"]
    assert result["name_search_hints"]["advisory_only"] is True
    assert result["name_search_hints"]["scope_confirmed"] is False


@pytest.mark.parametrize("name", ["硫酸钠", "硫酸钾", "氟化铵二水合物", "氟化铵六水合物",
                                "二氯甲烷水溶液", "氯化亚铁", "氯化铁", "DMSO/水"])
def test_catalog_does_not_merge_salts_hydrates_valences_or_mixtures(name):
    catalog = load_catalog(ROOT)
    assert exact_identity(catalog, name) is None
    assert search_hints(catalog, name) == {}


@pytest.mark.parametrize("term", ["EB", "TEA"])
def test_ambiguous_abbreviations_only_produce_search_hints(term):
    normalizer = NameNormalizer(root_dir=ROOT, enable_llm=False)
    result = normalizer.normalize(term)
    assert result["cas"] == "" and result["standard_name"] == term
    assert len(result["name_search_hints"]["candidate_names"]) >= 2


def consensus():
    return {"status": "category_consensus", "reason": "完整目录列出全部产品变体，逐项规则结论一致", "searched": True,
        "source_url": "https://supplier.test/catalog", "candidate_scope": {
            "basis": "manufacturer_catalog", "complete": True, "source_url": "https://supplier.test/catalog",
            "evidence_text": "依来铬蓝黑产品系列仅包含：依来铬蓝黑R、依来铬蓝黑B。"},
        "candidates": [{"name": "依来铬蓝黑R", "cas": "2538-85-4", "category": "普通类",
                        "rule_ids": ["BUS-NOR-KNOWN-NOMATCH-001"], "source_url": "https://supplier.test/r", "all_rules_checked": True},
                       {"name": "依来铬蓝黑B", "cas": "3564-14-5", "category": "普通类",
                        "rule_ids": ["BUS-NOR-KNOWN-NOMATCH-001"], "source_url": "https://supplier.test/b", "all_rules_checked": True}]}


def basis(value):
    return "身份核验：" + json.dumps(value, ensure_ascii=False) + "\n保留歧义，仅采用共同类别。"


def issue(value, name="依来铬蓝黑"):
    return identity_result_issue({"试剂名称": name}, "普通类", basis(value), rule_ids={"BUS-NOR-KNOWN-NOMATCH-001"})


def test_bounded_candidates_can_share_category_without_choosing_identity():
    assert issue(consensus()) == ""
    assert issue(consensus(), name="依来洛蓝黑")  # A guessed typo is not proof of family membership.


def test_consensus_cannot_replace_an_existing_verified_cas_or_mislabel_rule_category():
    assert identity_result_issue({"试剂名称": "依来铬蓝黑", "CAS号": "2538-85-4"}, "普通类", basis(consensus()),
                                 rule_ids={"BUS-NOR-KNOWN-NOMATCH-001": "普通类"})
    assert identity_result_issue({"试剂名称": "依来铬蓝黑"}, "普通类", basis(consensus()),
                                 rule_ids={"BUS-NOR-KNOWN-NOMATCH-001": "高毒类"})


@pytest.mark.parametrize("change", ["scope", "scope_source", "quote", "different_category", "invalid_cas",
    "same_cas", "missing_source", "unchecked", "disabled_rule", "missing_candidate", "network"])
def test_consensus_cannot_bypass_scope_evidence_rules_or_category_checks(change):
    value = consensus()
    if change == "scope": value["candidate_scope"]["complete"] = False
    if change == "scope_source": value["candidate_scope"]["source_url"] = ""
    if change == "quote": value["candidate_scope"]["evidence_text"] = "搜索只返回两个产品。"
    if change == "different_category": value["candidates"][0]["category"] = "高毒类"
    if change == "invalid_cas": value["candidates"][0]["cas"] = "2538-85-5"
    if change == "same_cas": value["candidates"][0]["cas"] = "3564-14-5"
    if change == "missing_source": value["candidates"][0]["source_url"] = ""
    if change == "unchecked": value["candidates"][0]["all_rules_checked"] = False
    if change == "disabled_rule": value["candidates"][0]["rule_ids"] = ["DISABLED-OR-INVENTED"]
    if change == "missing_candidate": value["candidates"].pop()
    if change == "network": value["searched"] = False
    assert issue(value)


def test_consensus_memory_reuses_category_for_exact_name_without_cas(tmp_path):
    memory = ReagentMemory(tmp_path)
    identity = {"试剂名称": "依来铬蓝黑", "CAS号": "2538-85-4"}
    result = {"物化特性类别": "普通类", "判断依据": basis(consensus())}
    memory.record_workbuddy_result("batch", "key", identity, result)
    memory.record_workbuddy_result("batch", "key", identity, result, synced=True)
    with closing(memory._connect()) as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM reagent_memory").fetchone()
    assert row["cas"] == "" and row["cas_key"] == "" and row["reusable"] == 1
    assert "候选类别一致" in row["reason"] and "2538-85-4" in row["reason"]
    assert memory.lookup(raw_name="依来铬蓝黑")["final_category"] == "普通类"
    assert memory.lookup(standard_name="依来铬蓝黑") is None
    assert memory.lookup(raw_name="依来铬蓝黑", record={"desc": "不同配方"}) is None
    assert memory.is_unsafe_reusable_evidence(dict(row)) is False
    assert memory.is_unsafe_reusable_evidence({**dict(row), "source": "verified_erp_write"}) is True


@pytest.mark.parametrize("matching", [True, False])
def test_consensus_goes_through_existing_erp_writer_and_memory_gate(tmp_path, matching):
    import shutil
    from workbuddy_bridge import WorkBuddyBridge
    from test_workbuddy_bridge import Client, records, results

    (tmp_path / "config").mkdir()
    shutil.copy2(ROOT / "config/rules_structured.xlsx", tmp_path / "config/rules_structured.xlsx")
    bridge = WorkBuddyBridge(tmp_path, {})
    source = records(1)
    source[0]["试剂名称"] = "依来铬蓝黑"
    state = bridge.prepare(source)
    value = consensus()
    if not matching:
        value["candidates"][1]["category"] = "高毒类"
    rows = results(bridge, state)
    rows[0]["判断依据"] = basis(value)
    import pandas as pd
    pd.DataFrame(rows).to_excel(bridge.batch_path(state) / "result.xlsx", index=False)
    client = Client(source)
    memory = ReagentMemory(tmp_path)
    bridge.process(state, client, memory, dry_run=False)
    assert client.writes == (["1"] if matching else [])
    assert state["items"][0]["status"] == ("saved" if matching else "review")
    assert source[0]["CAS号"] == "" and client.records[0]["CAS号"] == ""
    match = memory.lookup(raw_name="依来铬蓝黑")
    assert bool(match) == matching
    if match:
        assert match["final_category"] == "普通类" and match["cas"] == ""
