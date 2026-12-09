"""Offline, read-only replay of the five approved source-binding regression cases.

Writes a separate report only. Never calls a model, ERP, or reagent memory writer.
"""
from __future__ import annotations

import argparse
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import re
from pathlib import Path
import sys

import yaml

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'src'))
from rule_engine import RuleEngine
from workbuddy_decision import classify
from workbuddy_identity import verified_local_identity, identity_result_issue
from workbuddy_sources import source_index

TARGETS={"696711":"高毒类","696712":"强反应性","696713":"强反应性","696600":"普通类","696607":"普通类"}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch-id',default='20261207_150915_d1c9c836')
    parser.add_argument('--output',default='outputs/replays/source_fixes_20261208.json')
    args=parser.parse_args()
    if not re.fullmatch(r"20\d{6}_\d{6}_[a-f0-9]{8}",args.batch_id):
        raise ValueError('Invalid batch ID')
    path=ROOT/'data/workbuddy'/args.batch_id
    output=(ROOT/args.output).resolve()
    if not output.is_relative_to((ROOT/'outputs/replays').resolve()):
        raise ValueError('Replay output must be separate from business records under outputs/replays')
    hashes={str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in path.rglob('*') if p.is_file()}
    state=json.loads((path/'state.json').read_text(encoding='utf-8'))
    decisions=json.loads((path/'rule_decisions.json').read_text(encoding='utf-8'))
    initial=json.loads((path/'evidence_initial.json').read_text(encoding='utf-8'))
    settings=yaml.safe_load((ROOT/'config/settings.yaml').read_text(encoding='utf-8'))
    engine=RuleEngine.from_structured_excel(path/'rules.xlsx')
    trace=[]
    for name in ['evidence_web_initial.json','evidence_repair_web.json']:
        trace.extend(json.loads((path/name).read_text(encoding='utf-8')))
    receipts=source_index(trace)
    report=[]
    for original in state['items']:
        identity=original['input']['_erp_record_id']
        if identity not in TARGETS:
            continue
        item=deepcopy(original)
        local=verified_local_identity(ROOT,settings,item['input'])
        if local: item['identity_evidence']=local
        candidates=initial['judgments'] if identity in {'696600','696607'} else decisions['model_rows']
        row=next(r for r in candidates if r['记录ID']==item['key'])
        final,audit=classify(engine,item,row,trace,settings,source_records=receipts)
        issue=identity_result_issue(item['input'],final['物化特性类别'],final['判断依据'],local,settings=settings)
        report.append({'erp_id':identity,'list_number':item['input']['试剂清单号'],
            'sequence':item['input']['序号'],'name':item['input']['试剂名称'],
            'previous_status':original['status'],'original_model_category':row['物化特性类别'],
            'replay_category':final['物化特性类别'],'expected':TARGETS[identity],
            'identity_validation_issue':issue,'passed':final['物化特性类别']==TARGETS[identity] and not issue,
            'audit':audit})
    unchanged=all(hashlib.sha256(Path(p).read_bytes()).hexdigest()==v for p,v in hashes.items())
    if {r['erp_id'] for r in report}!=set(TARGETS) or not unchanged:
        raise ValueError('Replay scope or original audit integrity failed')
    result={'checked_at':datetime.now(timezone.utc).isoformat(),'batch_id':args.batch_id,
            'offline_only':True,'original_batch_files_unchanged':unchanged,'erp_writes':0,'model_calls':0,
            'memory_writes':0,'passed':sum(r['passed'] for r in report),'total':len(report),'records':report}
    output.parent.mkdir(parents=True,exist_ok=True)
    output.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if k!='records'},ensure_ascii=False))
    if result['passed']!=len(TARGETS):
        raise SystemExit(1)


if __name__=='__main__':
    main()
