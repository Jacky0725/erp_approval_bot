from pathlib import Path
from unittest.mock import Mock
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from approval_flow import ApprovalFlowMixin
from aqueous_solution import aqueous_solute, concentration_acid_identity, concentration_sensitive
from rule_engine import RuleEngine


@pytest.mark.parametrize("name,solute", [
    ("25%乙二醛水溶液", "乙二醛"), ("乙二醛25％水溶液", "乙二醛"),
    ("乙醇水溶液", "乙醇"), ("氢氧化钾1mol/L水溶液", "氢氧化钾"),
    ("10%硫酸AR水溶液", "硫酸"),
    ("氟化铵乙醇水溶液", ""), ("氯化钠/乙醇水溶液", ""),
    ("某复合试剂水溶液", ""), ("乙二醛溶液", ""),
])
def test_single_aqueous_solute(name, solute):
    assert aqueous_solute(name) == solute


def test_acid_memory_reuse_respects_concentration_exceptions():
    memory = Mock()
    assert ApprovalFlowMixin.lookup_reusable_memory(memory, raw_name="10%硫酸水溶液") is None
    memory.lookup.assert_not_called()
    assert concentration_sensitive("硝酸") and concentration_sensitive("高氯酸")
    assert concentration_acid_identity("Sulfuric acid") == concentration_acid_identity("硫酸")


@pytest.mark.parametrize("extra,expected", [(False, "刺激性"), (True, "高毒类")])
def test_worker_classifies_pure_evidence_and_compares_other_components(extra, expected):
    engine = RuleEngine.from_structured_excel(Path(__file__).resolve().parents[1] / "config/rules_structured.xlsx")

    class Bot(ApprovalFlowMixin):
        settings = {}

        def extract_and_classify_worker(self, item, rules):
            if item["reagent"]["试剂名称"] == "乙二醛":
                assert item["reagent"]["CAS号"] == ""
                return {}, rules.classify({"reagent_name": "乙二醛", "toxicity": "oral LD50 200 mg/kg"})
            return super().extract_and_classify_worker(item, rules)

    bot = Bot()
    bot._run_chemical_searcher = Mock()
    bot._run_chemical_searcher.search.return_value = {"identity_status": "name_verified", "url": "https://example.test/pure"}
    original = {"raw_text": "产品资料", "component_results": []}
    if extra:
        original["component_results"] = [{
            "name": "其他确认组分", "identity_status": "cas_verified",
            "need_manual_review": False, "raw_text": "H330",
        }]
    item = {"reagent": {"试剂名称": "25%乙二醛水溶液", "CAS号": "107-22-2"}, "search_result": original, "progress": "test"}
    _, decision = bot.extract_and_classify_worker(item, engine)
    bot._run_chemical_searcher.search.assert_called_once_with("乙二醛", cas="")
    assert decision["final_category"] == expected
    assert not decision["need_manual_review"]
    assert item["reagent"]["试剂名称"] == "25%乙二醛水溶液"
    assert item["search_result"]["aqueous_pure_component"] == "乙二醛"


@pytest.mark.parametrize("source", [{"identity_status": "unresolved"}, {"identity_status": "name_verified", "is_mixture": True}])
def test_missing_pure_identity_cannot_auto_approve(source):
    class Bot(ApprovalFlowMixin):
        settings = {}

        def extract_and_classify_worker(self, item, rules):
            return {}, {"final_category": "普通类", "need_manual_review": False}

    bot = Bot()
    bot._run_chemical_searcher = Mock()
    bot._run_chemical_searcher.search.return_value = source
    engine = RuleEngine.from_structured_excel(Path(__file__).resolve().parents[1] / "config/rules_structured.xlsx")
    item = {"reagent": {"试剂名称": "某物质水溶液"}, "search_result": {}}
    _, decision = bot.classify_aqueous_by_pure_component(item, engine, "某物质")
    assert decision["need_manual_review"]
