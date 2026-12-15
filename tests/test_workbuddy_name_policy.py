import json
from copy import deepcopy
from pathlib import Path
import shutil
from types import SimpleNamespace

import pytest

from rule_engine import RuleEngine
from workbuddy_bridge import WorkBuddyBridge
from workbuddy_decision import engine_for, finalize
from workbuddy_evidence import complete_evidence, raw_assessment
from workbuddy_identity import identity_result_issue
from workbuddy_name_policy import name_rule_decision, name_rule_assessment

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def prepared(tmp_path):
    (tmp_path / 'config').mkdir()
    shutil.copy2(ROOT / 'config/rules_structured.xlsx', tmp_path / 'config/rules_structured.xlsx')
    bridge = WorkBuddyBridge(tmp_path, {'workbuddy': {'rule_first': {'enabled': True}}})
    state = bridge.prepare([{'试剂清单号': 'SJ1', '_erp_record_id': str(i), '试剂名称': name,
                             'CAS号': '', '序号': str(i), '物化特性': '-'}
                            for i, name in enumerate(['肉汤琼脂', '过期胰岛素'], 1)])
    return bridge, state, engine_for(bridge, state)


def input_row(item):
    return {'记录ID': item['key'], '物化特性类别': '普通类', '判断依据':
            '身份核验：' + json.dumps({'status': 'input_only', 'searched': False, 'source_url': '',
                               'reason': '依据名称类别规则，无需查CAS', 'verification_basis': 'erp_input'}, ensure_ascii=False)
            + '\n按规则判普通类。'}


def test_name_exceptions_reach_formal_rules_and_identity_gate_without_lookup(prepared):
    bridge, state, engine = prepared
    assert all(i['name_rule_plan']['identity_check_exempt'] for i in state['items'])
    rows = [input_row(i) for i in state['items']]
    completed, meta = complete_evidence(bridge, state, rows, [], lambda *args: pytest.fail('name rule needs no lookup'))
    assert meta['evidence_repair_count'] == 0
    results = finalize(bridge, state, completed, [])
    for item, row in zip(state['items'], results):
        a = raw_assessment(row['判断依据'])
        assert row['物化特性类别'] == '普通类'
        assert a['status'] == 'input_only' and a['verified_cas'] == '' and not a['searched']
        assert a['name_rule_ids']
        assert not identity_result_issue(item['input'], '普通类', row['判断依据'], name_rule_engine=engine)
        assert identity_result_issue(item['input'], '普通类', row['判断依据'])


@pytest.mark.parametrize('record', [
    # A recognised product family need not have a unique molecular identity;
    # the explicit unknown label, rather than lack of a CAS, blocks this path.
    {'试剂名称': '未知琼脂'}, {'试剂名称': '未知培养基'}, {'试剂名称': '乙醇'},
    {'试剂名称': '过期胰岛素', 'CAS号': '64-17-5'}, {'试剂名称': '肉汤琼脂含汞'},
])
def test_unrelated_unknown_valid_cas_and_hazard_names_do_not_get_exemption(prepared, record):
    assert name_rule_decision(prepared[2], record) is None


def test_web_hazard_and_disabled_rules_are_not_hidden(prepared):
    _, _, engine = prepared
    assert name_rule_decision(engine, {'试剂名称': '肉汤琼脂'}, 'H330') is None
    disabled = deepcopy(engine)
    disabled.rules = [r for r in disabled.rules if r.rule_id != 'BUS-NOR-BIO-CULTURE-001']
    assert name_rule_decision(disabled, {'试剂名称': '肉汤琼脂'}) is None


def test_culture_and_buffer_abbreviations_do_not_match_inside_chemical_names(prepared):
    _, _, engine = prepared
    for name in ("异佛尔酮二异氰酸酯(Isophoronediisocyanate,99%)",
                 "三(2-氨基乙基)胺(Tris(2-Aminoethyl)Amine,99%+)", "Tris (2-carboxyethyl)phosphine",
                 "4-Aminobenzylboronic acid", "mesitylene"):
        assert not name_rule_decision(engine, {"试剂名称": name})
    for name in ("SOC培养基", "LB broth", "RPMI-1640", "1×PBS", "PBS(10X)", "HEPES 1 M", "Tris 1M"):
        assert name_rule_decision(engine, {"试剂名称": name})
    buffer = next(rule for rule in engine.rules if rule.rule_id == "BUS-NOR-BIO-BUFFER-001")
    assert engine._structured_rule_hits(buffer, {"reagent_name": "Tris-HCl缓冲液"})


def test_forged_name_rule_id_and_version_do_not_pass_identity(prepared):
    _, state, engine = prepared
    item = state['items'][0]
    a = name_rule_assessment(name_rule_decision(engine, item['input']))
    for changes in ({'name_rule_ids': ['BUS-NOR-BIO-MACRO-001']}, {'rule_version': 'old'}, {'status': 'verified'}):
        basis = '身份核验：' + json.dumps({**a, **changes}, ensure_ascii=False)
        assert identity_result_issue(item['input'], '普通类', basis, name_rule_engine=engine)


def test_higher_model_hazard_still_requires_proof(prepared):
    bridge, state, engine = prepared
    from workbuddy_decision import classify
    row = {**input_row(state['items'][0]), '物化特性类别': '高毒类'}
    result, audit = classify(engine, state['items'][0], row, [], bridge.settings)
    assert result['物化特性类别'] == '需人工复核'
    assert audit['decision_origin'] == 'higher_model_hazard_without_rule_proof'


def test_name_rule_records_reach_existing_writer_and_reusable_memory(prepared):
    bridge, state, engine = prepared
    from reagent_memory import ReagentMemory
    from workbuddy_headless import freeze_and_publish_headless_result
    rows = finalize(bridge, state, [input_row(i) for i in state['items']], [])
    freeze_and_publish_headless_result(bridge, state, rows)
    records = [{**i['input'], '_erp_parent_state': 'wait', '物化特性': '-'} for i in state['items']]
    writes = []
    def save(key, category, *args):
        writes.append(key)
        next(r for r in records if r['_erp_record_id'] == key)['物化特性'] = category
        return SimpleNamespace(saved=True, verified=True, detail='saved and verified')
    client = SimpleNamespace(fetch_reagent_detail=lambda number: deepcopy(records),
                             save_physicochemical_property_by_id=save)
    memory = ReagentMemory(bridge.root_dir)
    bridge.process(state, client, memory, dry_run=False)
    assert len(writes) == 2 and all(i['status'] == 'saved' for i in state['items'])
    for item in state['items']:
        found = memory.lookup(raw_name=item['input']['试剂名称'])
        assert found['reusable'] == 1 and found['cas'] == ''


def test_empty_bottle_and_non_reagent_container_exempt_without_lookup(tmp_path):
    (tmp_path / 'config').mkdir()
    shutil.copy2(ROOT / 'config/rules_structured.xlsx', tmp_path / 'config/rules_structured.xlsx')
    bridge = WorkBuddyBridge(tmp_path, {'workbuddy': {'rule_first': {'enabled': True}}})
    state = bridge.prepare([
        {'试剂清单号': 'SJ2', '_erp_record_id': '10', '试剂名称': 'Cycloheximide(空瓶)', 'CAS号': '', '序号': '13', '物化特性': '-'},
        {'试剂清单号': 'SJ2', '_erp_record_id': '11', '试剂名称': 'Cycloheximide(空瓶)', 'CAS号': '66-81-9', '序号': '14', '物化特性': '-'},
        {'试剂清单号': 'SJ2', '_erp_record_id': '12', '试剂名称': '空桶', 'CAS号': '', '序号': '15', '物化特性': '-'},
    ])
    engine = engine_for(bridge, state)
    assert all(i['name_rule_plan']['identity_check_exempt'] for i in state['items'])
    rows = [input_row(i) for i in state['items']]
    completed, meta = complete_evidence(bridge, state, rows, [], lambda *args: pytest.fail('container override needs no lookup'))
    assert meta['evidence_repair_count'] == 0
    results = finalize(bridge, state, completed, [])
    for item, row in zip(state['items'], results):
        a = raw_assessment(row['判断依据'])
        assert row['物化特性类别'] == '普通类'
        assert a['status'] == 'input_only' and a['source_ref'] == 'local_name_rule' and not a['searched']
        assert not identity_result_issue(item['input'], '普通类', row['判断依据'], name_rule_engine=engine)
    assert name_rule_decision(engine, {'试剂名称': '桶内含乙醇', 'CAS号': ''}) is None
    assert name_rule_decision(engine, {'试剂名称': '试剂瓶', 'CAS号': '64-17-5'}) is None
    disabled = deepcopy(engine)
    disabled.rules = [r for r in disabled.rules if r.rule_id != 'BUS-NOR-EMPTY-BOTTLE-001']
    assert name_rule_decision(disabled, {'试剂名称': 'Cycloheximide(空瓶)', 'CAS号': ''}) is None
