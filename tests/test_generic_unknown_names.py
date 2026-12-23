from pathlib import Path
import json
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from reagent_name_rules import direct_unknown_name_reason, unknown_reagent_name_reason
from rule_engine import RuleEngine
from workbuddy_identity import identity_result_issue
from workbuddy_evidence import evidence_issue


@pytest.fixture(scope='module')
def engine():
    return RuleEngine.from_settings({'paths': {'structured_rules_excel': 'config/rules_structured.xlsx',
                                             'rules_excel': 'config/rules.xlsx'}}, ROOT)


@pytest.mark.parametrize('name', ['未知白色粉末', '未知固体', '未知液体', '某种粉末', '绿色固体',
                                  '无色液体', '有机物', '某种盐类', '粉末', '固体', '液体',
                                  '某种有机物', '白色结晶性粉末', '未知样品（疑似氨基酸）', '标签不清', '无法辨识', '标签腐烂', '无标签'])
def test_generic_or_explicit_unknown_is_local_unknown_without_search(engine, name):
    assert direct_unknown_name_reason(name)
    assert unknown_reagent_name_reason(name)
    decision = engine.classify({'reagent_name': name})
    assert decision['final_category'] == '未知类'
    assert decision['need_manual_review'] is False
    assert decision['matched_rule_ids'] == ['BUS-UNK-GENERIC-NAME-001']
    basis = '身份核验：' + json.dumps({'status':'input_only', 'searched':False, 'source_url':'',
        'verification_basis':'erp_input', 'reason':'按名称泛称规则直接未知'}, ensure_ascii=False)
    record = {'试剂名称':name}
    assert identity_result_issue(record, '未知类', basis) == ''
    assert evidence_issue(basis, record=record, category='未知类') == ''
    assert identity_result_issue(record, '普通类', basis)


@pytest.mark.parametrize('name', ['镍粉', '镍粉200目', '氯化钠固体', '乙醇液体', '石墨烯粉末',
                                  '丙三醇', '硫酸铜蓝色粉末', '有机物标准溶液', '聚乙烯固体', '氨基酸', '未知浓度叠氮化钠'])
def test_identified_chemicals_are_not_generic_unknown(name):
    assert direct_unknown_name_reason(name) == ''


def test_workbook_contains_the_enabled_policy_and_verification_exception():
    from openpyxl import load_workbook
    workbook = load_workbook(ROOT/'config/rules_structured.xlsx', read_only=True)
    try:
        rows = {row[0]:row for row in list(workbook['rules'].values)[1:]}
        assert rows['BUS-UNK-GENERIC-NAME-001'][1] == '未知类'
        assert rows['BUS-UNK-GENERIC-NAME-001'][8] == 'true'
        assert 'BUS-UNK-GENERIC-NAME-001' in rows['BUS-UNK-IDENTITY-COMPOSITION-001'][5]
    finally:
        workbook.close()
