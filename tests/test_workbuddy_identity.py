from pathlib import Path
import json
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from workbuddy_identity import identity_result_issue, parse_identity_assessment, verified_local_identity


def assessment(status="verified", searched=True, source_url="https://example.test/sds", **extra):
    return "身份核验：" + json.dumps(dict(status=status, reason="已核对可信来源", searched=searched,
                                       source_url=source_url, **extra), ensure_ascii=False) + "\n按本批规则判定。"


@pytest.mark.parametrize("searched", [False, True])
def test_optional_query_verification_accepts_unverified_category_without_claiming_identity(searched):
    record = {"试剂名称": "乙醇"}
    basis = assessment("input_only", searched, "", verification_basis="model_knowledge")
    assert identity_result_issue(record, "普通类", basis)
    assert not identity_result_issue(record, "普通类", basis, require_query_verification=False)
    for rejected in (assessment("unavailable", False, ""), assessment("ambiguous", False, ""),
                     assessment("input_only", False, "", verification_basis="model_knowledge", verified_cas="64-17-5")):
        assert identity_result_issue(record, "普通类", rejected, require_query_verification=False)


@pytest.mark.parametrize(("indent", "separator"), [(2, "\n"), (None, " ")])
def test_identity_json_layout_preserves_explanation_and_cas_validation(indent, separator):
    from workbuddy_evidence import raw_assessment

    fields = dict(status="verified", reason="已核对", searched=True,
                  source_url="https://example.test/sds", verified_cas="67-56-1")
    basis = "身份核验：" + json.dumps(fields, ensure_ascii=False, indent=indent) + separator + "按本批规则判定。"
    assert parse_identity_assessment(basis) == raw_assessment(basis) == fields
    assert not identity_result_issue({"试剂名称": "甲醇", "CAS号": "67-56-1"}, "易燃类", basis)
    assert "CAS不一致" in identity_result_issue({"试剂名称": "乙醇", "CAS号": "64-17-5"}, "易燃类", basis)


@pytest.mark.parametrize("name", ["三甲沙林", "Trioxsalen", "4,5′,8-三甲基补骨脂素"])
def test_verified_trioxsalen_is_available_with_provenance(name):
    root = Path(__file__).resolve().parents[1]
    found = verified_local_identity(root, {}, {"试剂名称": name})
    assert found["cas"] == "3902-71-4"
    assert found["drug_dictionary_match"] is True
    assert found["source_url"].startswith("https://www.sigmaaldrich.cn/")
    assert identity_result_issue({"试剂名称": name}, "普通类", assessment(), found) == ""
    assert identity_result_issue({"试剂名称": name}, "未知类", assessment("unresolved"), found) == ""


def test_eb_is_not_bound_and_existing_cas_is_not_replaced():
    root = Path(__file__).resolve().parents[1]
    assert verified_local_identity(root, {}, {"试剂名称": "EB"}) is None
    assert verified_local_identity(root, {}, {"试剂名称": "三甲沙林", "CAS号": "64-17-5"}) is None


@pytest.mark.parametrize("name", ["EB", "4-溴异丁基", "", "没写", "三甲沙林"])
def test_completed_unknown_identity_can_use_unknown_category(name):
    assert identity_result_issue({"试剂名称": name}, "未知类", assessment("unresolved", source_url="")) == ""
    assert identity_result_issue({"试剂名称": name}, "普通类", assessment("unresolved", source_url=""))


@pytest.mark.parametrize("status,searched", [("unresolved", False), ("ambiguous", False)])
def test_model_unknown_is_exempt_but_other_categories_still_require_identity(status, searched):
    basis = assessment(status, searched, source_url="")
    assert identity_result_issue({"试剂名称": "EB"}, "未知类", basis) == ""
    assert identity_result_issue({"试剂名称": "EB"}, "普通类", basis)


def test_unavailable_lookup_cannot_be_saved_as_unknown():
    for category in ("未知类", "普通类", "需人工复核"):
        assert "查询未完成" in identity_result_issue(
            {"试剂名称": "EB"}, category, assessment("unavailable", False, source_url=""))


def test_negated_words_do_not_override_structured_verified_identity():
    basis = assessment() + "命名不规范的说法已被排除；不是无法唯一确认的片段。"
    assert identity_result_issue({"试剂名称": "三甲沙林"}, "普通类", basis) == ""
    assert identity_result_issue({"试剂名称": "三甲沙林"}, "普通类", "已排除命名不规范，按药品规则判定。") == ""


@pytest.mark.parametrize("basis", ["身份核验：{bad json", '身份核验：{"status":"verified"}',
                                 assessment(source_url=""), assessment(searched="true")])
def test_invalid_structured_assessment_is_blocked(basis):
    assert parse_identity_assessment(basis)["status"] == "invalid"
    assert identity_result_issue({"试剂名称": "EB"}, "普通类", basis)


def test_formulation_unknown_must_explain_incomplete_identity():
    record = {"试剂名称": "某复配试剂盒"}
    assert identity_result_issue(record, "未知类", assessment())
    assert not identity_result_issue(record, "未知类", assessment(composition_status="unknown"))
    unavailable = assessment(composition_status="unknown").replace("已核对可信来源", "查询失败")
    assert identity_result_issue(record, "未知类", unavailable)


def test_confirmed_product_with_unknown_composition_retains_unknown_path():
    assert identity_result_issue({"试剂名称": "商品A"}, "未知类", assessment(composition_status="unknown")) == ""


@pytest.mark.parametrize("name", ["未知白色粉末(可能是某种盐类)", "未知绿色固体粉末"])
@pytest.mark.parametrize("searched", [False, True])
def test_explicit_unknown_name_is_a_local_decision_without_web_identity(name, searched):
    basis = assessment("input_only", searched=searched, source_url="", verification_basis="insufficient")
    assert identity_result_issue({"试剂名称": name}, "未知类", basis) == ""
    assert identity_result_issue({"试剂名称": name}, "普通类", basis)


def test_explicit_unknown_rule_and_missing_evidence_are_distinct():
    from workbuddy_identity import explicit_unknown_name_rule
    assert not explicit_unknown_name_rule({"试剂名称": "未知氨基酸"})
    assert explicit_unknown_name_rule({"试剂名称": "未知物质（疑似氨基酸）"})
    assert identity_result_issue({"试剂名称": "乙醇"}, "未知类",
                                 assessment("input_only", False, source_url="")) == ""
    assert identity_result_issue({"试剂名称": "未知粉末"}, "未知类", "身份核验：{bad json")


def test_complete_label_reference_must_exist_in_input():
    basis = assessment(source_url="", source_ref="input.desc")
    assert identity_result_issue({"试剂名称": "EB", "desc": "厂家标签：Ethidium bromide，CAS 1239-45-8"}, "溴碘类", basis) == ""
    assert identity_result_issue({"试剂名称": "EB", "desc": ""}, "溴碘类", basis)


def test_actual_http_public_sources_are_valid_without_rewriting_the_url():
    basis = assessment(source_url="http://www.ichemistry.cn/chemistry/327-51-5.htm")
    assert parse_identity_assessment(basis)["source_url"] == "http://www.ichemistry.cn/chemistry/327-51-5.htm"
    assert identity_result_issue({"试剂名称": "1,4-二溴-2,5-二氟苯"}, "溴碘类", basis) == ""


def test_unknown_waives_only_source_requirement_not_json_shape():
    assert identity_result_issue({"试剂名称": "标签不清"}, "未知类", assessment(source_url="")) == ""
    assert identity_result_issue({"试剂名称": "标签不清"}, "未知类", '身份核验：{"status":"verified"}')
    assert identity_result_issue({"试剂名称": "标签不清"}, "未知类", assessment(searched="false"))


@pytest.mark.parametrize("url", ["file:///tmp/source", "javascript:alert(1)", "https://", "https://user:password@example.test/source"])
def test_non_web_or_credential_urls_are_not_evidence(url):
    assert parse_identity_assessment(assessment(source_url=url))["status"] == "invalid"
