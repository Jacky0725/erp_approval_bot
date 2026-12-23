from pathlib import Path
import json
import sys

import pytest

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from workbuddy_sources import source_index,resolve_source,segments,locate,rule_atoms,bind_identity
from workbuddy_identity import identity_query_name,verified_local_identity
from rule_engine import RuleEngine


@pytest.mark.parametrize("name", [
    "硫酸铜五水合物", "五水硫酸铜", "硫酸铜（五水）", "CuSO₄・5H₂O", "copper sulfate pentahydrate",
])
def test_hydrate_form_rejects_distinct_forms_even_with_matching_receipt_cas(name):
    from workbuddy_sources import hydrate_form, same_hydrate_sources

    assert hydrate_form(name) == 5
    sources = [
        {"title": "Copper sulfate pentahydrate", "cas_numbers": ["7758-99-8"]},
        {"title": "Copper sulfate anhydrous", "cas_numbers": ["7758-99-8"]},
        {"title": "Copper sulfate trihydrate", "cas_numbers": ["7758-99-8"]},
        {"title": "Copper sulfate", "cas_numbers": ["7758-99-8"]},
    ]
    assert same_hydrate_sources(sources, name, "7758-99-8") == [sources[0], sources[3]]
    assert same_hydrate_sources(sources, name, "") == [sources[0]]


def search(*pages):
    text='# Search Results for "query H330 CAS 64-17-5"\n\n'
    for n,(url,title,body) in enumerate(pages,1):
        text+=f'## {n}. [{title}]({url})\n\n{body}\n\n**URL:** {url}\n\n---\n\n'
    return [{'tool':'WebSearch','output':json.dumps({'type':'text','text':text},ensure_ascii=False)}]


def test_larger_batch_preserves_dose_at_end_of_search_excerpt():
    from workbuddy_headless import _receipt_limit
    from workbuddy_evidence import web_trace
    assert _receipt_limit(1) == 80000
    assert _receipt_limit(1000) == 240000
    pages = search(*[(f"https://example.org/{i}", "样品", "x" * 950 + " LD50:148mg/kg(大鼠经口)")
                     for i in range(5)])
    event = dict(type="function_call_result", name="WebSearch", status="completed", output=pages[0]["output"])
    trace = web_trace([event] * 23, limit=_receipt_limit(17))
    assert all(any("148mg/kg(大鼠经口)" in atom["quote"] for atom in rule_atoms(s))
               for s in trace[0]["source_records"])
    assert len(trace[0]["source_records"]) == 5


def test_keep_explicit_r14_water_label_without_inventing_text():
    text = "R14(遇水反应剧烈), R14, R140"
    source = source_index(search(("https://example.org/ref", "样品", text)))[0]
    atoms = rule_atoms(source)
    assert [a["quote"] for a in atoms] == ["R14(遇水反应剧烈)", "R14"]
    assert all(text[a["start"]:a["end"]] == a["quote"] for a in atoms)
    negated = source_index(search(("https://example.org/ref", "样品", "不含R14(遇水反应剧烈)")))[0]
    assert rule_atoms(negated) == []


def test_search_results_are_independent_and_query_is_not_evidence():
    index=source_index(search(('https://a.test/ethanol','乙醇','CAS 64-17-5 无危险代码'),
                              ('https://b.test/toxic','另一个物质','CAS 1750-12-5 H330')))
    a=resolve_source(index,{'source_url':'https://a.test/ethanol'})[0]
    assert 'H330' not in a['text'] and a['cas_numbers']==['64-17-5']
    assert not rule_atoms(a)


def test_balanced_url_unicode_and_source_ids_round_trip():
    url='https://www.example.test/sudan-iv-(c-i-26105)/p/0327.2'
    index=source_index(search((url,'苏丹Ⅳ','苏丹红Ⅳ CAS 85-83-6 H319')))
    assert index[0]['url']==url
    assert resolve_source(index,{'source_id':index[0]['source_id']})==index
    assert resolve_source(index,{'source_url':url+'#section'})==index
    assert not resolve_source(index,{'source_url':url.replace('www.','')})
    a,why=bind_identity({'status':'input_only'}, {'试剂名称':'苏丹红IV','CAS号':''},None,index)
    assert a['verified_cas']=='85-83-6' and why=='actual_source_receipt'


def test_link_variant_recovers_via_actual_entity_without_claiming_unseen_url():
    index=source_index(search(('https://example.test/page','苏丹红IV','苏丹红IV CAS 85-83-6')))
    a,why=bind_identity({'status':'verified','source_url':'https://www.example.test/page',
                        'verified_cas':'85-83-6'}, {'试剂名称':'苏丹红IV','CAS号':''},None,index)
    assert why=='actual_source_receipt' and a['source_url']=='https://example.test/page'


def test_observed_redirect_is_supported_but_not_invented():
    trace=[{'tool':'WebFetch','output':{'url':'http://example.test/a','final_url':'https://example.test/a',
                                      'content':'乙醇 CAS 64-17-5 H225'}}]
    index=source_index(trace)
    assert resolve_source(index,{'source_url':'http://example.test/a'})==index
    assert index[0]['url']=='https://example.test/a'


def test_multi_fragments_are_separate_actual_spans_not_a_joined_fake_quote():
    source=source_index(search(('https://a.test','试剂','CAS 1750-12-5 中间不同的说明文本 危险代码 H330')))[0]
    parts=segments({'quote':'CAS 1750-12-5 ... 危险代码 H330'})
    assert len(parts)==2
    assert all(locate(source,part) for part in parts)
    assert not locate(source,'CAS 1750-12-5 危险代码 H330')


def test_fragment_cannot_turn_a_partial_number_or_sku_into_a_hazard():
    s=source_index(search(('https://a.test','试剂','CAS 64-17-5 SKU AH3300 oral LD50 2000 mg/kg 危险代码H225')))[0]
    assert not locate(s,'H330')
    assert not locate(s,'20')
    assert locate(s,'H225')
    assert [a['quote'] for a in rule_atoms(s) if a['basis']=='source_code']==['H225']


def test_reference_url_bag_does_not_prove_a_page_or_expose_other_content():
    index=source_index([{'tool':'WebSearch','output':'malformed search content H330',
                         'reference_urls':['https://a.test','https://b.test']}])
    assert index==[]


def test_ambiguous_cas_and_outage_never_become_verified():
    index=source_index(search(('https://a.test','苏丹红IV','苏丹红IV CAS 85-83-6 以及 CAS 64-17-5')))
    row={'试剂名称':'苏丹红IV','CAS号':''}
    a,_=bind_identity({'status':'input_only'},row,None,index)
    assert a['status']=='input_only'
    a,_=bind_identity({'status':'unavailable'},row,None,index)
    assert a['status']=='unavailable'


def test_name_fragment_or_solvent_mention_cannot_confirm_another_product():
    for title,body in [('苯乙醇','苯乙醇 CAS 60-12-8'),
                       ('另一种产品','产品 CAS 60-12-8 物理化学性质 溶解度 溶于乙醇')]:
        index=source_index(search(('https://a.test',title,body)))
        a,_=bind_identity({'status':'input_only'},{'试剂名称':'乙醇','CAS号':''},None,index)
        assert a['status']=='input_only'


@pytest.mark.parametrize('name,query', [('二甲基亚砜,ACS,99.9%','二甲基亚砜'),('硫酸AR','硫酸'),
    ('硫酸98%','硫酸98%'),('氯化钾1mol/L水溶液','氯化钾1mol/L水溶液'),
    ('硫酸铜五水合物,AR','硫酸铜五水合物'),('硫酸铁(III),GR','硫酸铁(III)')])
def test_grade_cleaning_does_not_remove_concentration_or_chemical_state(name,query):
    result=identity_query_name(name)
    assert result['query_name']==query and result['original_name']==name


def test_purity_suffixed_local_identity_is_real_and_input_remains_unchanged():
    record={'试剂名称':'二甲基亚砜,ACS,99.9%','CAS号':''}
    found=verified_local_identity(ROOT,{},record)
    assert found['cas']=='67-68-5'
    assert found['name_normalization']['purity']=='99.9%'
    assert record['试剂名称']=='二甲基亚砜,ACS,99.9%'
    assert verified_local_identity(ROOT,{}, {**record,'CAS号':'64-17-5'}) is None


def test_thousands_and_adjacent_routes_do_not_create_zero_or_wrong_route():
    values=RuleEngine._toxicity_values('LD50 oral (rat) 14,500 mg/kg LD50 skin (rabbit) 40,000 mg/kg')
    assert [v[0] for v in values]==[14500,40000]
    assert RuleEngine._toxicity_route_flags(values[0][2])[:2]==(True,False)
    assert RuleEngine._toxicity_route_flags(values[1][2])[:2]==(False,True)
    assert not RuleEngine._toxicity_values('oral LD50 0,500 mg/kg')


def test_negated_codes_are_not_positive_hazards_and_lower_flashpoint_text_is_not_value():
    s=source_index(search(('https://a.test','试剂','CAS 64-17-5 No H330; H260 not applicable; 闪点较低，沸点20°C')))[0]
    assert rule_atoms(s)==[]


def test_fetch_receipt_uses_only_observed_request_url_not_headers_or_read_output():
    from workbuddy_evidence import web_trace
    events=[{'type':'function_call','name':'WebFetch','call_id':'fetch-1',
             'arguments':json.dumps({'url':'https://actual.test','headers':{'authorization':'SECRET'}})},
            {'type':'function_call_result','name':'WebFetch','call_id':'fetch-1','status':'completed',
             'output':{'text':'乙醇 CAS 64-17-5 H225'}},
            {'type':'function_call_result','name':'Read','status':'completed','output':'SECRET'}]
    receipts=web_trace(events)
    assert 'SECRET' not in json.dumps(receipts)
    assert source_index(receipts)[0]['url']=='https://actual.test'
