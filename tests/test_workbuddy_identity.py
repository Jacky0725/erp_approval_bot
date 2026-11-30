from pathlib import Path
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from workbuddy_identity import identity_result_issue, parse_identity_assessment, verified_local_identity


def assessment(status="verified", searched=True, source_url="https://example.test/sds", **extra):
    return "身份核验：" + json.dumps(dict(status=status, reason="已核对可信来源", searched=searched,
                                       source_url=source_url, **extra), ensure_ascii=False) + "\n按本批规则判定。"


@pytest.mark.parametrize("name", ["三甲沙林", "Trioxsalen", "4,5′,8-三甲基补骨脂素"])
def test_verified_trioxsalen_is_available_with_provenance(name):
    root = Path(__file__).resolve().parents[1]
    found = verified_local_identity(root, {}, {"试剂名称": name})
    assert found["cas"] == "3902-71-4"
    assert found["drug_dictionary_match"] is True
    assert found["source_url"].startswith("https://www.sigmaaldrich.cn/")
    assert identity_result_issue({"试剂名称": name}, "普通类", assessment(), found) == ""
    assert identity_result_issue({"试剂名称": name}, "未知类", assessment("unresolved"), found)


def test_eb_is_not_bound_and_existing_cas_is_not_replaced():
    root = Path(__file__).resolve().parents[1]
    assert verified_local_identity(root, {}, {"试剂名称": "EB"}) is None
    assert verified_local_identity(root, {}, {"试剂名称": "三甲沙林", "CAS号": "64-17-5"}) is None


@pytest.mark.parametrize("name", ["EB", "4-溴异丁基", "", "没写", "三甲沙林"])
def test_completed_unknown_identity_can_use_unknown_category(name):
    assert identity_result_issue({"试剂名称": name}, "未知类", assessment("unresolved", source_url="")) == ""
    assert identity_result_issue({"试剂名称": name}, "普通类", assessment("unresolved", source_url=""))


@pytest.mark.parametrize("status,searched", [("unavailable", False), ("unresolved", False), ("ambiguous", False)])
def test_network_failure_cannot_become_unknown_identity(status, searched):
    assert identity_result_issue({"试剂名称": "EB"}, "未知类", assessment(status, searched, source_url=""))


def test_negated_words_do_not_override_structured_verified_identity():
    basis = assessment() + "命名不规范的说法已被排除；不是无法唯一确认的片段。"
    assert identity_result_issue({"试剂名称": "三甲沙林"}, "普通类", basis) == ""
    assert identity_result_issue({"试剂名称": "三甲沙林"}, "普通类", "已排除命名不规范，按药品规则判定。") == ""


@pytest.mark.parametrize("basis", ["身份核验：{bad json", '身份核验：{"status":"verified"}',
                                 assessment(source_url=""), assessment(searched="true")])
def test_invalid_structured_assessment_is_blocked(basis):
    assert parse_identity_assessment(basis)["status"] == "invalid"
    assert identity_result_issue({"试剂名称": "EB"}, "普通类", basis)


def test_confirmed_product_with_unknown_composition_retains_unknown_path():
    assert identity_result_issue({"试剂名称": "商品A"}, "未知类", assessment(composition_status="unknown")) == ""


def test_complete_label_reference_must_exist_in_input():
    basis = assessment(source_url="", source_ref="input.desc")
    assert identity_result_issue({"试剂名称": "EB", "desc": "厂家标签：Ethidium bromide，CAS 1239-45-8"}, "溴碘类", basis) == ""
    assert identity_result_issue({"试剂名称": "EB", "desc": ""}, "溴碘类", basis)
