"""Recompute the preregistered vLLM baseline decisions from two sealed raw records."""
from pathlib import Path
import argparse
import hashlib
import json
import re
from statistics import median

def read(path, read_file=Path.read_bytes):return json.loads(read_file(path))
def check(expression, message):
    if not expression:raise ValueError(message)
def file_sha(path, read_file=Path.read_bytes):return hashlib.sha256(read_file(path)).hexdigest()
def percent(x,y):return abs(x-y)/max(x,y) if max(x,y) else 0


def remote_environment(store, first, second, read_file=Path.read_bytes):
    if not any("execution_target_sha256" in row for row in (first, second)):
        return None
    environments = []
    for row in (first, second):
        folder = store / "stages" / row["stage"] / "files"
        name = "remote-execution.json"
        check(name in row["files"] and file_sha(folder / name, read_file) == row["files"][name],
              "missing or changed SSH execution receipt")
        remote = read(folder / name, read_file)
        check(remote["target_sha256"] == row.get("execution_target_sha256")
              and remote["raw_sha256"] == row["files"]["results.json"]
              and remote["plan_sha256"] == row["parents"]["plan"]["sha256"],
              "SSH result does not match the target, plan or measured bytes")
        fields = ("target_sha256", "host", "machine", "python", "python_version", "bench_sha256", "facts_sha256")
        check(all(remote.get(k) for k in fields), "incomplete remote environment receipt")
        environments.append({k: remote[k] for k in fields})
    for field in environments[0]:
        check(environments[0][field] == environments[1][field],
              "SSH measurements are not comparable: different " + field)
    return {k: environments[0][k] for k in ("target_sha256", "host", "machine", "python", "python_version")}


def measurement_identity(store, receipt, raw_sha, read_file=Path.read_bytes):
    done = receipt['done']
    keys = ('run', 'task', 'dispatch')
    source = receipt.get('measurement_source')
    prior = receipt.get('technical_repair')
    if source is None and prior is None:
        return {key: done[key] for key in keys}
    check(isinstance(source, dict) and isinstance(prior, dict), 'incomplete repair provenance')
    check(source['run'] == done['run'] == receipt['run'] and source['session'] == done['session'],
          'measurement and correction do not share the Run and original author')
    control = store.parent
    used = set()
    current = done
    while prior:
        stage = prior['stage']
        check(isinstance(stage,str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]*',stage) and stage not in used,
              'invalid prior stage in repair history')
        used.add(stage)
        folder = control/'rejected'/stage
        rejection = read(folder/'decision.json', read_file)
        native = read(control/'native'/(stage+'.done.json'), read_file)
        check(native['native_status']=='completed' and native['outcome']=='succeeded' and native['mail_id'],
              'missing original native completion')
        check(all(rejection[k] == native[k] for k in (*keys,'session','stage')) and
              all(rejection[k] == prior[k] for k in ('stage','task','dispatch','session','reason','files')),
              'correction points to different rejected delivery')
        check(current['follow_up_of']==native['dispatch'] and current['session']==native['session'] and
              current['task']!=native['task'] and rejection['measurement_source']==source,
              'correction did not continue original author or used different measurement')
        check(rejection['files']['results.json']==raw_sha==file_sha(folder/'files/results.json', read_file),
              'original rejected measurement bytes changed')
        current=native
        prior=read(control/'specs'/(stage+'.json'), read_file).get('technical_repair')
    check(all(source[k]==current[k] for k in (*keys,'session')), 'measurement origin is not the first executed task')
    return {key:source[key] for key in keys}

def dataset(store, stage, expected_role, read_file=Path.read_bytes):
    folder=store/'stages'/stage
    receipt=read(folder/'receipt.json', read_file)
    check(receipt['kind']==expected_role,'wrong role '+stage)
    raw=folder/'files/results.json'
    check(file_sha(raw, read_file)==receipt['files']['results.json'],'raw changed '+stage)
    results=read(raw, read_file)
    identity=measurement_identity(store,receipt,receipt['files']['results.json'], read_file)
    check(results['identity']==identity,'wrong run identity '+stage)
    check(receipt['done']['completed'] is True and receipt['done']['outcome']=='succeeded','task incomplete')
    check(results.get('status')=='complete' and results['mode']=='full' and bool(results['source_sha256']) and bool(results['semantics']),'missing mandatory metadata')
    cells={}
    for raw_cell in results['cells']:
        key=raw_cell['n'],raw_cell['position']
        check(key not in cells,'duplicate cell')
        pairs=raw_cell['pairs']
        check(len(pairs)==15,'not 15 registered pairs')
        orders=[p['order'] for p in pairs]
        check(set(orders)=={'AB','BA'} and all(i!=j for i,j in zip(orders,orders[1:])), 'order not interleaved')
        for pair in pairs:
            for k in ('a_ns','b_ns'):
                check(type(pair[k]) is int and pair[k]>0,'invalid latency')
        a=[p['a_ns'] for p in pairs];b=[p['b_ns'] for p in pairs]
        cells[key]={'a_ns':median(a),'b_ns':median(b),'a_range_ns':[min(a),max(a)],'b_range_ns':[min(b),max(b)],'n_pairs':len(pairs),'ab_pairs':orders.count('AB'),'ba_pairs':orders.count('BA')}
    check(set(cells)=={(n,p) for n in (128,4096) for p in ('head','middle','tail')},'incorrect cells')
    return receipt,results,cells
def reconcile(store, first, second, *, read_file=Path.read_bytes):
    r1,raw1,first_cells=dataset(store,first,'baseline',read_file)
    r2,raw2,second_cells=dataset(store,second,'replication',read_file)
    check(r1['run']==r2['run'] and r1['goal_sha256']==r2['goal_sha256'],'changed goal/run')
    check(r1['parents']['plan']==r2['parents']['plan'] and r1['parents']['approval']==r2['parents']['approval'],'changed plan/approval')
    check(r2['parents']['baseline']=={'stage':first,'sha256':file_sha(store/'stages'/first/'receipt.json', read_file)},'wrong source for replay')
    check(r1['done']['session']!=r2['done']['session'],'same native session')
    environment = remote_environment(store, r1, r2, read_file)
    check(raw1['source_sha256']==raw2['source_sha256'],'observed source differs')
    cells=[];large=[];small=[];stability=[]
    for n in (128,4096):
        for p in ('head','middle','tail'):
            one,two=first_cells[(n,p)],second_cells[(n,p)]
            for val in (one,two):
                val['delta_a_minus_b_ns']=val['a_ns']-val['b_ns'];val['ratio_a_over_b']=val['a_ns']/val['b_ns']
            diffs={k:percent(one[k],two[k]) for k in ('a_ns','b_ns')}
            cell={'n':n,'position':p,'formal':one,'replay':two,'relative_differences':diffs}
            if n==4096:
                benefit=all(v['ratio_a_over_b']>=2 and v['delta_a_minus_b_ns']>=10000 for v in (one,two))
                cell['both_hit_benefit']=benefit
                large.append(benefit);stability.extend(diffs.values())
            else:
                guard=all(v['b_ns']-v['a_ns']<=2000 for v in (one,two))
                cell['small_guard_met']=guard;small.append(guard)
            cells.append(cell)
    result = {'run':r1['run'],'plan':r1['parents']['plan'],'cells':cells,'pairs_per_run':sum(c['formal']['n_pairs'] for c in cells),'benefiting_large_positions':sum(large),'at_least_two_large_positions':sum(large)>=2,'all_small_guards_met':all(small),'worst_large_relative_difference':max(stability),'all_large_cells_stable':max(stability)<=.3,'numerical_screen_met':sum(large)>=2 and all(small) and max(stability)<=.3,'sources':raw1['source_sha256']}
    if environment:
        result['remote_environment'] = environment
    return result
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('store',type=Path);p.add_argument('--baseline',default='S05');p.add_argument('--replication',default='S06')
    p.add_argument('--facts',type=Path,help='Also check the FCFS source, semantic cases, and per-operation correctness against these frozen facts')
    args=p.parse_args()
    result=reconcile(args.store,args.baseline,args.replication)
    if args.facts is not None:
        from check_raw import verify
        result['raw_checks']=[verify(args.store,args.facts,stage) for stage in (args.baseline,args.replication)]
    print(json.dumps(result,ensure_ascii=False,indent=2))
