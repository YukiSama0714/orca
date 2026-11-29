"""Inspect the actual raw semantic evidence, source identity, and work checks from the accepted vLLM plan."""
import hashlib,json
from pathlib import Path
def verify(store, facts, stage, *, read_file=Path.read_bytes):
    load=lambda p:json.loads(read_file(p))
    sha=lambda p:hashlib.sha256(read_file(p)).hexdigest()
    ref=load(store/'stages'/stage/'receipt.json')['parents']['plan']
    record=load(store/'stages'/stage/'files/results.json')
    source=load(facts/'provenance.json');source_hashes={p:v['sha256'] for p,v in source['files'].items()}
    assert record['status']=='complete' and record['source_verified_before_and_after']
    assert record['source_sha256']==source_hashes and record['facts_provenance_sha256']==sha(facts/'provenance.json')
    assert record['bench_sha256']==sha(store/'stages'/ref['stage']/'files/bench.py')
    assert record['environment']['pinned_commit']==source['commit'] and record['environment']['gpu_budget']==0
    sem=record['semantics'];cases={x['case']:x for x in sem['cases']}
    expected={'empty_list':(None,['u','r','v']),'missing_batch':(None,['u','r','v']),'missing_single':('ValueError',['u','r','v']),'duplicate_input':(None,['u','v']),'duplicate_residency_batch':(None,['u','v']),'duplicate_residency_single':(None,['u','v','r'])}
    assert sem['all_checks_passed'] and not sem['generic_replacement_equivalent']
    for k,(error,remaining) in expected.items():
        c=cases[k];step=c['steps'][0]
        assert step['exception']==error and step['survivor_ids']==remaining and c['final_pop_identity_order_check_passed']
    total=0
    for c in record['cells']:
        assert c['warmup_verified'] and c['all_survivor_checks_passed']
        assert len(c['warmup'])>=3 and len(c['pair_checks'])==len(c['pairs'])==15
        for row in [*c['warmup'],*c['pair_checks']]:
            for method in ['A','B']:
                checks=row[method]
                assert checks['length']==c['n']-1 and all(checks[name] is True for name in ('length_check_passed','survivor_identity_order_check_passed','pop_identity_order_check_passed','target_absent_check_passed','initial_unique_residency_check_passed'))
                total+=1
    return dict(stage=stage,semantics=len(cases),checked_operations_including_warmup=total,source_hashes=source_hashes,script_sha256=record['bench_sha256'])
