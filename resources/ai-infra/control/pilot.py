"""One checked entry point for the local Orca baseline workflow."""
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
from tempfile import NamedTemporaryFile, TemporaryDirectory

BUNDLE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BUNDLE / 'tooling'))
import admission
import dispatch_lineage
from evidence import MANIFEST, check_unprofiled, required_ids
from materials import checked_name, digest, immutable, install_inputs, physical_subdir, tree_files
import plan_head
import development
from comparison import IDENTITY_FIELDS
from stage_catalog import (
    ALL_REFERENCES, BUSINESS_REVIEWS, CAPABILITIES, ENGINE_GUIDE, ENGINE_GUIDE_STAGES,
    FOLLOW_PREDECESSORS, FORK_CAPABILITY, MEASUREMENT_KINDS, POST_G2_KINDS, PROFILE_FILES, ROLES,
    SMOKE_AUTHORS, SMOKE_REVIEWERS, STAGE_REFERENCES, SWARM_DESIGN_CAPABILITY, SWARM_DESIGN_GUIDE,
    SWARM_DESIGN_STAGES, design_swarm_enabled, has_capability, model_effort, profile_claim_names,
    remote_kind, stage_parent_bounds,
)
from stage_prompts import render_stage_prompt

REMOTE_HELPERS = ('remote_experiment.py', 'remote_worker.py', 'ssh_target.py', 'materials.py')


def now():
    return datetime.now(timezone.utc).isoformat()


def load(path):
    return json.loads(path.read_bytes())


def encoded(obj):
    return (json.dumps(obj, ensure_ascii=False, indent=2) + '\n').encode()


def require(ok, message):
    if not ok:
        raise ValueError(message)


def stage_id(value):
    require(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_-]{0,62}', value), 'invalid stage/Run ID')
    return value


def log_once(path, record):
    if path.exists():
        prior = load(path)
        require({k: v for k, v in prior.items() if k != 'at'} == record, f'changed decision: {path}')
    else:
        immutable(path, encoded(dict(record, at=now())))


def replace_unlocked(path, data):
    require(not path.parent.is_symlink() and not path.is_symlink(), 'symlink in unfinished initialization: '+str(path))
    temp = NamedTemporaryFile(dir=path.parent, delete=False)
    draft = Path(temp.name)
    try:
        with temp:
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(draft, path)
    finally:
        draft.unlink(missing_ok=True)


def identity_of(source):
    return {k: source[k] for k in ('run', 'task', 'dispatch')}


def fsync_directory(path):
    try:
        fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except (AttributeError, OSError):
        pass


def reserve_work_area(work, owner, *, require_owner_for_existing=False):
    require(not any(p.is_symlink() for p in (work.parent.parent, work.parent, work)),
            "workspace run directory cannot be a symlink")
    work.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = work.parent / ".work-locks.sqlite"
    require(not lock.is_symlink(), "workspace reservation database cannot be a symlink")
    with closing(sqlite3.connect(lock, timeout=15)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        require(not work.is_symlink() and (not os.path.lexists(work) or work.is_dir()),
                "workspace work area must be a physical directory")
        if not os.path.lexists(work):
            with tempfile.TemporaryDirectory(dir=work.parent, prefix=f".{work.name}.init.") as tmp:
                staged = Path(tmp) / work.name
                staged.mkdir(mode=0o700)
                with (staged / ".run-owner.json").open("wb") as file:
                    file.write(admission.encode(owner))
                    file.flush()
                    os.fsync(file.fileno())
                fsync_directory(staged)
                require(not os.path.lexists(work), "destination workspace work area already exists")
                os.rename(staged, work)
                fsync_directory(work.parent)
        elif os.path.lexists(work / ".run-owner.json"):
            require(load(admission.safe_file(work, ".run-owner.json")) == owner,
                    "destination workspace work area belongs to another Run")
        else:
            require(not require_owner_for_existing,
                    "destination workspace work area already exists without matching fork ownership")


class Pilot:
    def __init__(self, root, native=None, bundle=BUNDLE):
        self.root = Path(root).resolve()
        self.control = self.root / 'control'
        request = load(self.root/'origin/request.json')
        workspace = Path(request['workspace']).resolve(strict=True)
        self.work = workspace / '.orca' / 'ai-infra' / stage_id(request['id'])
        require(all(not path.is_symlink() for path in (self.work,self.work.parent,self.work.parent.parent)), 'workspace run directory cannot be a symlink')
        self.store = self.control / 'store'
        self.bundle = Path(bundle)
        self.native = native

    def initialize(self, meta, goal, facts, roles, reuse_request=None, ssh_target=None, *,
                   baseline_fork=None, source_goal=None):
        require(stage_id(meta['run']) and meta['terminal'], 'missing Run or coordinator terminal')
        require(Path(meta['workspace']).is_dir(), 'Orca project workspace is unavailable')
        fact_files = tree_files(facts)
        require(fact_files or meta.get('factsConversation'), 'facts directory is empty')
        goal_bytes = goal.read_bytes()
        target = None
        if ssh_target is not None:
            from ssh_target import validate_target
            if isinstance(ssh_target, bytes) and baseline_fork is not None:
                validate_target(json.loads(ssh_target))
                target = ssh_target
            else:
                target = encoded(validate_target(ssh_target))
        request = dict(meta=meta, goal_sha256=digest(goal_bytes), facts={k:digest(v) for k,v in fact_files.items()},
                       reuse_request=reuse_request, execution_target_sha256=digest(target) if target is not None else None)
        if baseline_fork is not None:
            parsed = admission.validate_baseline_fork(json.loads(baseline_fork))
            require(request["facts"] == parsed["facts_sha256"], "fork facts differ from frozen baseline")
            require(request["execution_target_sha256"] == parsed["source_execution_target_sha256"],
                    "SSH target differs from frozen baseline")
            require(source_goal is not None and digest(source_goal) == parsed["source_goal_sha256"],
                    "fork source goal differs from frozen baseline")
            request.update(baseline_fork_sha256=digest(baseline_fork), source_goal_sha256=digest(source_goal))
        else:
            require(source_goal is None, "source goal requires a baseline fork")
        lock_path = self.control/'input-lock.json'
        resume = lock_path.exists() or lock_path.is_symlink()
        initialized = self.control/'initialized.json'
        require(resume or not (initialized.exists() or initialized.is_symlink()), 'initialized Run is missing its input lock')
        anchor_path = self.store/'anchor/anchor.json'
        if anchor_path.exists() or anchor_path.is_symlink():
            require(load(admission.safe_file(self.root, 'control/store/anchor/anchor.json')).get('workflow_version') == '1.9',
                    'use the original pilot for this older Run or initialize a new Run')

        def bundle_file(name):
            return admission.safe_file(self.bundle, name).read_bytes()

        def frozen_file(name, source, expected):
            path = self.root / name
            raw = None
            if path.exists() or path.is_symlink():
                raw = admission.safe_file(self.root, name).read_bytes()
            elif source is not None and ((self.bundle / source).exists() or (self.bundle / source).is_symlink()):
                raw = bundle_file(source)
            require(raw is not None and digest(raw) == expected,
                    'cannot resume interrupted initialization: frozen artifact does not match input-lock.json')
            return raw

        def helper_source(name):
            return ('control/' if name == 'record.py' else 'tooling/') + stage_id(name.removesuffix('.py')) + '.py'

        role_dir = roles.relative_to(self.bundle).as_posix() + '/'
        if resume:
            lock_bytes = admission.safe_file(self.root, 'control/input-lock.json').read_bytes()
            lock = json.loads(lock_bytes)
            require(lock.get('workflow_version') == '1.9',
                    'use the original pilot for this older Run or initialize a new Run')
            require(all(lock.get(k) == v for k, v in request.items()), 'initialization request differs from input-lock.json')
            require(("baseline_fork_sha256" in lock) == (baseline_fork is not None)
                    and ("source_goal_sha256" in lock) == (source_goal is not None),
                    "initialization fork fields differ from input-lock.json")
            if baseline_fork is not None:
                frozen_file("control/store/anchor/baseline-fork.json", None, lock["baseline_fork_sha256"])
                frozen_file("control/source-goal.md", None, lock["source_goal_sha256"])
            if initialized.exists() or initialized.is_symlink():
                require(load(admission.safe_file(self.root, 'control/initialized.json'))['input_lock_sha256'] == digest(lock_bytes),
                        'run input lock changed')
            workflow = frozen_file('control/store/anchor/workflow.md', 'AGENTS.md', lock['workflow_sha256'])
            helpers = {name:frozen_file('control/'+name, helper_source(name), sha) for name, sha in lock['helpers'].items()}
            role_files = {role:frozen_file('control/roles/'+role+'.md', role_dir+role+'.md', sha)
                          for role, sha in lock['roles'].items()}
            references = {name:frozen_file('control/references/'+name, 'references/'+name, sha)
                          for name, sha in lock.get('references', {}).items()}
        else:
            workflow = bundle_file('AGENTS.md')
            helper_names = ('record.py', 'evidence.py', *(REMOTE_HELPERS if target is not None else ()))
            helpers = {name:bundle_file(helper_source(name)) for name in helper_names}
            role_files = {role:bundle_file(role_dir+role+'.md') for _,role,_,_ in ROLES.values()
                          if role != 'facts' or meta.get('factsConversation')}
            references = {name:bundle_file('references/'+name) for name in ALL_REFERENCES}
            extra_capabilities = []
            if baseline_fork is not None:
                extra_capabilities.append(FORK_CAPABILITY)
            if design_swarm_enabled(meta):
                references[SWARM_DESIGN_GUIDE] = bundle_file('references/'+SWARM_DESIGN_GUIDE)
                extra_capabilities.append(SWARM_DESIGN_CAPABILITY)
            lock = dict(request, workflow_version='1.9', workflow_sha256=digest(workflow),
                        capabilities=sorted((*CAPABILITIES, *extra_capabilities)) if extra_capabilities else CAPABILITIES,
                        helpers={k:digest(v) for k,v in helpers.items()}, roles={k:digest(v) for k,v in role_files.items()},
                        references={k:digest(v) for k,v in references.items()})
            if target is None:
                lock.pop('execution_target_sha256')
            lock_bytes = encoded(lock)

        require(bool(workflow.strip()), 'AGENTS.md is empty')
        reserve_work_area(self.work, {"root": str(self.root), "id": self.work.name, "runId": meta["run"]},
                          require_owner_for_existing=baseline_fork is not None)
        physical_subdir(self.root, 'control')
        store = physical_subdir(self.control, 'store')
        require(not (store/'anchor').is_symlink(), 'store anchor cannot be a symlink')
        install_inputs(self.work/'facts', fact_files)
        install_control = immutable if resume else replace_unlocked
        role_path = physical_subdir(self.control, 'roles')
        for name, data in role_files.items():
            install_control(role_path/checked_name(name+'.md'),data)
        if references:
            reference_path = physical_subdir(self.control, 'references')
            for name, content in references.items():
                install_control(reference_path/checked_name(name),content)
        frozen_goal = physical_subdir(self.work, 'common')/'goal.md'
        immutable(frozen_goal, goal_bytes)
        for name,content in helpers.items():
            install_control(self.control/checked_name(name),content)
        if source_goal is not None:
            install_control(self.control / "source-goal.md", source_goal)
        anchor = admission.init(store, meta['run'], frozen_goal, workflow, target, restore_missing=resume,
                                baseline_fork=baseline_fork)
        immutable(lock_path, lock_bytes)
        immutable(self.control/'run-meta.json', encoded(meta))
        log_once(self.control/'initialized.json', dict(anchor, input_lock_sha256=digest(lock_bytes)))
        return anchor

    def lock(self):
        raw = admission.safe_file(self.root, 'control/input-lock.json').read_bytes()
        data = json.loads(raw)
        require(data.get('workflow_version')=='1.9','use the original pilot for this older Run or initialize a new Run')
        require(load(self.control/'initialized.json')['input_lock_sha256']==digest(raw),'run input lock changed')
        require(data['meta']==load(self.control/'run-meta.json'),'run metadata changed')
        require(("baseline_fork_sha256" in data) == os.path.lexists(self.store / "anchor/baseline-fork.json")
                == ("source_goal_sha256" in data) == has_capability(data, FORK_CAPABILITY),
                "baseline fork differs from input lock")
        swarm = design_swarm_enabled(data['meta'])
        require(swarm == has_capability(data, SWARM_DESIGN_CAPABILITY)
                and (not swarm or SWARM_DESIGN_GUIDE in data.get('references', {})),
                "swarm design settings differ from input lock")
        if "baseline_fork_sha256" in data:
            fork, _ = admission.load_baseline_fork(self.store, data["baseline_fork_sha256"])
            require(data["source_goal_sha256"] == fork["source_goal_sha256"], "frozen source goal differs from input lock")
        confirmation = self.control/'fact-confirmation.json'
        if data['meta'].get('factsConversation') and confirmation.exists():
            ref = load(confirmation)
            decision = admission.safe_file(self.root/'decisions', stage_id(ref['token'])+'.json').read_bytes()
            require(digest(decision)==ref['decisionSha256'], 'shared facts decision changed')
            record = json.loads(decision)
            require((record['gate'], record['decision'], record['token'])==('facts', 'confirm', ref['token']),
                    'shared facts require user confirmation')
            data['facts']['BRIEF.md'] = record['briefSha256']
        return data

    def transport(self):
        if self.native is None:
            from strict_transport import DraftRouter
            self.native=DraftRouter(self)
        return self.native

    def spec_file(self, stage):
        return self.control/'specs'/(stage_id(stage)+'.json')

    def initial_inputs(self, data, kind):
        role=ROLES[kind][1]
        if data['meta'].get('factsConversation') and kind not in ('facts', 'meta_review'):
            require('BRIEF.md' in data['facts'], 'confirm the shared facts before dispatching research')
        facts=tree_files(self.work/'facts')
        require({k:digest(v) for k,v in facts.items()}==data['facts'], 'frozen facts changed')
        role_bytes=admission.safe_file(self.control/'roles',role+'.md').read_bytes()
        goal=admission.safe_file(self.store/'anchor','goal.md').read_bytes()
        workflow=admission.safe_file(self.store/'anchor','workflow.md').read_bytes()
        require(digest(workflow)==data['workflow_sha256'],'frozen workflow rules changed')
        require(digest(role_bytes)==data['roles'][role] and digest(goal)==data['goal_sha256'],'frozen role or goal changed')
        inputs = {'role.md':role_bytes,'goal.md':goal,**{'facts/'+k:v for k,v in facts.items()}}
        if data.get("source_goal_sha256") and data["source_goal_sha256"] != data["goal_sha256"]:
            source = admission.safe_file(self.root, "control/source-goal.md").read_bytes()
            require(digest(source) == data["source_goal_sha256"], "frozen source goal changed")
            inputs["source-goal.md"] = source
        if not has_capability(data, 'single_workflow_copy'):
            inputs['workflow.md'] = workflow
        if has_capability(data, 'reference_guides'):
            for name in STAGE_REFERENCES.get(kind, ()):
                inputs['references/'+name] = self.reference_guide(data, name)
        if has_capability(data, 'inference_engine_guardrails') and kind in ENGINE_GUIDE_STAGES:
            inputs['references/'+ENGINE_GUIDE] = self.reference_guide(data, ENGINE_GUIDE)
        if data.get('execution_target_sha256') and remote_kind(kind, has_capability(data, 'design_smoke')):
            target=admission.safe_file(self.store/'anchor','execution-target.json').read_bytes()
            require(digest(target)==data['execution_target_sha256'], 'frozen SSH target changed')
            inputs['execution-target.json'] = target
        return inputs

    def reference_guide(self, data, name):
        raw = admission.safe_file(self.root, 'control/references/'+name).read_bytes()
        require(digest(raw) == data['references'][name], 'frozen reference guide changed: '+name)
        return raw

    def inputs(self, data, spec, extra):
        require(spec.get("baseline_fork_sha256") == data.get("baseline_fork_sha256"), "assignment baseline fork changed")
        mounted=self.initial_inputs(data,spec['kind'])
        if data.get("baseline_fork_sha256"):
            require(not mounted.keys() & extra.keys(), "extra inputs shadow frozen inputs")
        guides = has_capability(data, 'reference_guides')
        if guides or has_capability(data, 'inference_engine_guardrails') or has_capability(data, SWARM_DESIGN_CAPABILITY):
            require(not any(name.startswith('references/') for name in extra), 'reference guides must come from the input lock')
        mounted.update(extra)
        if guides and spec['kind'] in ('plan', 'design') and 'arbiter' in spec['parents']:
            mounted['references/arbiter-graft-guide.md'] = self.reference_guide(data, 'arbiter-graft-guide.md')
        if spec.get('design_swarm') is True and spec['kind'] in ('plan', 'design'):
            mounted['references/' + SWARM_DESIGN_GUIDE] = self.reference_guide(data, SWARM_DESIGN_GUIDE)
        for alias,ref in spec['parents'].items():
            parent='stages/'+stage_id(ref['stage'])+'/'
            receipt_raw = admission.safe_file(self.store, parent+'receipt.json').read_bytes()
            require(digest(receipt_raw) == ref['sha256'], "parent receipt changed during projection")
            if spec['kind']=='replication' and alias=='baseline':
                mounted['baseline-reference.json']=encoded(ref)
                continue
            for filename,expected in json.loads(receipt_raw)['files'].items():
                content=admission.safe_file(self.store,parent+'files/'+filename).read_bytes()
                require(digest(content)==expected,'parent changed during projection: '+filename)
                mounted[alias+'/'+filename]=content
        return mounted

    def start(self, stage, kind, parents, follow=None, fix='', repair=None, supplied=None, *,
              route=None, blind_proposals=None, source_base=None, lock=None):
        stage_id(stage)
        data=self.lock() if lock is None else lock
        fork = None
        if data.get("baseline_fork_sha256"):
            fork, fork_sha = admission.load_baseline_fork(self.store, data["baseline_fork_sha256"])
            require(kind in POST_G2_KINDS, "role cannot be dispatched on a frozen baseline")
            require(not any(s in fork["imported_stages"] for s in (stage, follow, repair)),
                    "cannot dispatch, follow or repair an imported stage")
        profile,role,_,extra_files=ROLES[kind]
        requires, allowed = stage_parent_bounds(kind, parents, data, follow=follow, repair=repair,
                                               blind_proposals=blind_proposals)
        if kind=='metrics' and 'codebase' in requires:
            require(has_capability(data, 'direct_scout_metrics'), 'Run does not use direct scout metrics')
            profile='astra'
        require(set(requires)<=set(parents)<=allowed,'missing or unapproved upstream input')
        for parent in parents.values():stage_id(parent)
        refs={a:{'stage':p,'sha256':digest(admission.safe_file(self.store, 'stages/'+p+'/receipt.json').read_bytes())}
              for a,p in parents.items()}
        spec=dict(workflow_version=data['workflow_version'],workflow_sha256=data['workflow_sha256'],
                  stage=stage,run=data['meta']['run'],kind=kind,parents=refs,requires=requires,
                  goal_sha256=data['goal_sha256'],role_sha256=data['roles'][role],
                  files=['report.md','handoff.json',*extra_files],evidence_required=required_ids(kind))
        if fork is not None:
            spec["baseline_fork_sha256"] = fork_sha
        if kind in BUSINESS_REVIEWS and has_capability(data, 'review_proof_basis'):
            spec['review_proof_basis'] = True
        if has_capability(data, SWARM_DESIGN_CAPABILITY) and kind in SWARM_DESIGN_STAGES and not repair:
            spec['design_swarm'] = True
        if kind=='design_arbiter':
            if has_capability(data, 'arbiter_pick_graft'):
                spec['arbiter_pick_graft'] = True
            stage_id(blind_proposals['pair'])
            for slot in ('proposal_a','proposal_b'):
                require(digest(supplied[slot+'/report.md'])==blind_proposals[slot+'_sha256'], 'blind proposal digest differs')
            spec['blind_proposals']=blind_proposals
        if kind in ('gemini_draft','opus_draft') and has_capability(data, 'design_arbiter'):
            spec['blind_draft']=True
        design_smoke = kind in ('design','design_review') and has_capability(data, 'design_smoke')
        if design_smoke:
            spec['design_smoke']=True
            spec['evidence_required'].append('author-smoke' if kind=='design' else 'reviewer-smoke')
            if kind=='design_review':
                spec['files'].append('smoke-log.json')
        if spec['evidence_required'] or not has_capability(data, 'optional_text_evidence'):
            spec['files'].insert(2, MANIFEST)
        remote = data.get('execution_target_sha256') and remote_kind(kind, design_smoke)
        if 'template' in data['meta']:
            spec['template'] = data['meta']['template']
            if kind in ('plan', 'review', 'baseline', 'replication'):
                spec['result_contract'] = (
                    {'array': 'measurements', 'identity_fields': list(IDENTITY_FIELDS), 'numeric_field': 'value'}
                    if spec['template']=='vllm' else {'protocol': 'inputs/facts/FCFS-CONTRACT.md'}
                )
        if supplied and "criteria.json" in supplied:
            spec["criteria_ids"]=[r["id"] for r in json.loads(supplied["criteria.json"])]
        if has_capability(data, 'inference_engine_guardrails'):
            spec['inference_engine_guardrails'] = True
            if kind == 'baseline' and spec.get('template') == 'vllm' and remote:
                budget = admission.sealed_handoff(self.store, refs['plan']).get('profile_budget')
                approved = admission.sealed_handoff(self.store, refs['approval']).get('profile_budget_approved')
                if isinstance(budget, dict) and budget == approved and budget.get('enabled') is True:
                    try:
                        admission.validate_profile_budget(budget, spec.get('criteria_ids', []))
                    except ValueError:
                        pass
                    else:
                        spec.update(profile_enabled=True, profile_max_seconds=budget['max_seconds'])
        if data.get('execution_target_sha256'):
            spec['execution_target_sha256'] = data['execution_target_sha256']
            if remote:
                spec['execution_facts_sha256'] = data['facts']
            if design_smoke:
                require(source_base and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', source_base), 'missing frozen smoke base')
                spec['source_base']=source_base
            if kind in ('review','baseline','replication'):
                plan=load(self.store/'stages'/parents['plan']/'receipt.json')
                spec['execution_bench_sha256'] = plan['files']['bench.py']
            if design_smoke and kind=='design_review':
                design=load(self.store/'stages'/parents['design']/'receipt.json')
                spec['execution_bench_sha256']=design['files']['verify.py']
                require(design['remote_execution']['source_base']==source_base, 'design review uses a different frozen base')
            if kind in ('baseline','replication','candidate_verification'):
                spec['files'].append('remote-execution.json')
        correction={}
        if repair:
            old=load(self.spec_file(repair))
            failure=load(self.control/'rejected'/repair/'decision.json')
            require(old['kind']==kind and old['parents']==refs and old['run']==spec['run'], 'repair would change assigned inputs or role')
            require(not (self.store/'stages'/repair).exists(), 'original has already been accepted')
            if old.get('effort'):
                spec['effort']=old['effort']
            spec['technical_repair']={k:failure[k] for k in ('stage','task','dispatch','session','reason','files')}
            if spec.get('profile_enabled') and 'profile_source' in failure:
                original = failure['profile_source']
                require(original['run']==spec['run'] and original['session']==failure['session']
                        and original['files']=={n:failure['files'][n] for n in PROFILE_FILES}
                        and original == old.get('profile_source', original),
                        'rejected profile identity or bytes changed')
                admission.profile_proof(self.store,old,original['files'],original)
                spec['profile_source']=original
            snap=self.control/'rejected'/repair/'files'
            for n,sha in failure['files'].items():
                if spec.get('inference_engine_guardrails') and n in PROFILE_FILES and 'profile_source' not in spec:
                    continue
                b=admission.safe_file(snap,n).read_bytes()
                require(digest(b)==sha,'rejected submission changed')
                correction['prior-delivery/'+n]=b
            if old.get('continue_from') or old.get('revision_predecessor'):
                spec['revision_predecessor']=old.get('continue_from') or old['revision_predecessor']
            if kind in ('baseline','replication') or (kind=='candidate_verification' and data.get('execution_target_sha256')):
                require('measurement_source' in failure and 'results.json' in failure['files'],
                        'raw measurement missing, incomplete or from a different identity; an explicitly approved new measurement is needed')
                spec['measurement_source']=failure['measurement_source']
                if spec.get('execution_target_sha256'):
                    from remote_experiment import receipt_bytes
                    verified = load(admission.safe_file(self.store/'remote-verifications', repair+'.json'))['receipt']
                    require(verified['raw_sha256']==failure['files']['results.json'],
                            'rejected local result differs from the remote original; a formal evidence decision is needed')
                    correction['prior-delivery/remote-execution.json'] = receipt_bytes(verified)
            follow=repair
        elif follow:
            expected=FOLLOW_PREDECESSORS.get(kind)
            require(expected and parents.get(expected)==follow,'follow must address the author of the previous version')
            spec['continue_from']=expected
            follow_spec=self.spec_file(follow)
            if follow_spec.is_file() and (prior_effort := load(follow_spec).get('effort')):
                spec['effort']=prior_effort
        elif effort := model_effort(data['meta'], route or profile):
            spec['effort']=effort
        if kind=='plan' and 'previous_plan' in parents:
            require(follow and 'previous_review' in parents,'revision requires the previous author and review')

        if kind=='review':
            current_plan=load(self.store/'stages'/parents['plan']/'receipt.json')
            require(current_plan['parents'].get('previous_review')==refs.get('previous_review'),
                    'review must bind the previous reviewer of this exact plan revision')
            if 'previous_review' in parents:
                require(follow and (repair or follow==parents['previous_review']),'review revision must use the original reviewer')
        correction.update(supplied or {})
        if supplied and "checkout.json" in supplied:
            spec["checkout"]=json.loads(supplied["checkout.json"])
        if design_smoke and not remote:
            require(spec.get('checkout', {}).get('base')==source_base and source_base, 'missing frozen smoke checkout')
        if kind=='candidate_verification' and data.get('execution_target_sha256'):
            candidate=load(self.store/'stages'/parents['candidate']/'files/handoff.json')
            spec['candidate']={'commit':candidate['candidate_sha'],'base':candidate['base_sha'],'tree':candidate['candidate_tree'],'patch_sha256':load(self.store/'stages'/parents['candidate']/'receipt.json')['files']['candidate.patch']}
            spec['execution_bench_sha256']=load(self.store/'stages'/parents['design']/'receipt.json')['files']['verify.py']
            spec['files'].append('results.json')
        pre=admission.preflight(self.store,spec)
        native_intent=self.control/'native'/(stage+'.intent.json')
        already_started=native_intent.is_file() and (self.control/'native'/(stage+'.start.json')).is_file()
        head=(load(self.control/'preflight'/(stage+'.json'))['plan_head'] if already_started else plan_head.check(self.store,spec))
        spec_path = self.spec_file(stage)
        if spec_path.exists():
            assignment = spec_path.read_bytes()
            require(json.loads(assignment) == spec, 'existing assignment differs from the dispatch')
        else:
            assignment = encoded(spec)
        immutable(spec_path, assignment)
        job=physical_subdir(physical_subdir(self.work, 'jobs'), stage)
        immutable(job/'assignment.json',assignment)
        immutable(job/'AGENTS.md',admission.safe_file(self.store/'anchor','workflow.md').read_bytes())
        immutable(job/'CLAUDE.md',b'@AGENTS.md\n')
        for name,expected in data['helpers'].items():
            if name in REMOTE_HELPERS and (not remote or (repair and kind in MEASUREMENT_KINDS)):
                continue
            content=admission.safe_file(self.control,name).read_bytes()
            require(digest(content)==expected,'frozen task helper changed: '+name)
            immutable(job/name,content)
        physical_subdir(job, 'out')
        projected=self.inputs(data,spec,correction)
        mounted=install_inputs(job/'inputs',projected)
        log_once(self.control/'mounts'/(stage+'.json'),dict(stage=stage,files=mounted,when='before_native_dispatch',
                                                           spec_sha256=digest(assignment)))
        log_once(self.control/'preflight'/(stage+'.json'),dict(pre,plan_head=head,goal_sha256=spec['goal_sha256'],
                                                              mounts_sha256=digest((self.control/'mounts'/(stage+'.json')).read_bytes())))
        prompt_path = self.control/'specs'/(stage+'.txt')
        if not prompt_path.exists():
            prompt = render_stage_prompt(job, spec, data, repair=repair, remote=remote, fix=fix)
            immutable(prompt_path, prompt.encode())
        dispatch_lineage.check(self.store,spec,reserve=True)
        native_deps = [s for s in dict.fromkeys(parents.values()) if fork is None or s not in fork["imported_stages"]]
        return self.transport().dispatch(stage,route or profile,prompt_path,native_deps,follow)

    def reject(self, spec, job, done, error):
        from remote_experiment import RemoteFormalFailure

        stage=spec['stage']
        dest=self.control/'rejected'/stage
        dest.mkdir(parents=True,exist_ok=True)
        # Save only assigned outputs and evidence explicitly identified by this producer.
        names=set(spec['files'])
        guarded = spec.get('inference_engine_guardrails') is True
        if spec.get('execution_target_sha256') and (spec['kind'] in SMOKE_AUTHORS or spec['kind'] in SMOKE_REVIEWERS):
            names.update(('remote-smoke.json','remote-smoke-execution.json'))
        try:
            manifest = admission.safe_file(job, 'out/'+MANIFEST)
            names.add(MANIFEST)
            for link in load(manifest)['items']:
                checked_name(link['path'])
                names.add(link['path'])
        except (ValueError,OSError,KeyError,TypeError):
            pass
        if guarded and spec.get('profile_enabled') is True and profile_claim_names(job/'out', names):
            names.update(PROFILE_FILES)
        files={}
        for name in sorted(names):
            try:
                b=admission.safe_file(job,'out/'+name).read_bytes()
            except (ValueError,OSError):continue
            immutable(dest/'files'/name,b)
            files[name]=digest(b)
        row={k:done[k] for k in ('run','stage','task','dispatch','session')}
        row.update(reason=str(error),files=files)
        if spec['kind'] in MEASUREMENT_KINDS and 'results.json' in files and not isinstance(error, RemoteFormalFailure):
            original=spec.get('measurement_source') or {k:row[k] for k in ('run','task','dispatch','session')}
            try:
                raw=load(dest/'files/results.json')
                ok=isinstance(raw,dict) and raw.get('identity')==identity_of(original) and raw.get('mode')=='full' and raw.get('status')=='complete'
                if guarded:
                    check_unprofiled(spec, raw)
                    if spec.get('execution_target_sha256'):
                        checkpoint = load(admission.safe_file(self.store, 'remote-verifications/'+stage+'.json'))
                        ok = (ok and checkpoint['assignment_sha256']==digest(admission.encode(spec))
                              and checkpoint['receipt']['raw_sha256']==files['results.json'])
                prior=spec.get('technical_repair')
                if ok and (not prior or prior['files']['results.json']==files['results.json']):
                    row['measurement_source']=original
            except (KeyError, OSError, ValueError, TypeError):
                pass
        if guarded and spec.get('profile_enabled') is True and set(PROFILE_FILES) <= files.keys():
            original = spec.get('profile_source') or row
            try:
                profile_files = {name:files[name] for name in PROFILE_FILES}
                admission.profile_proof(self.store,spec,profile_files,original)
                require(not spec.get('technical_repair') or spec.get('profile_source', {}).get('files')==profile_files,
                        'profile is outside the verified repair chain')
                row['profile_source'] = {**identity_of(original), 'session':original['session'], 'files':profile_files}
            except (KeyError, OSError, ValueError, TypeError):
                pass
        log_once(dest/'decision.json',row)

    def _remote_origin(self, spec, done, source, *, profile=False):
        original, native = spec, done
        identity = identity_of(source)
        while identity_of(native) != identity:
            rejected = original.get('technical_repair')
            require(rejected and rejected['session']==done['session'],
                    'claimed remote execution is outside this technical repair chain')
            original = load(self.spec_file(rejected['stage']))
            native = {'run':original['run'], **{k:rejected[k] for k in ('task','dispatch','session')}}
            require(not profile or all(original.get(k)==spec.get(k) for k in (
                'run', 'kind', 'parents', 'execution_target_sha256', 'execution_bench_sha256', 'profile_max_seconds',
            )), 'profile repair changed its original assignment')
        return original

    def _build_remote_projection(self, data, origin, kind, job, target_bytes, facts, projection):
        require(digest(target_bytes)==data['execution_target_sha256'],'frozen SSH target changed')
        require({n:digest(b) for n,b in facts.items()}==data['facts'],'frozen facts changed')
        immutable(projection/'assignment.json',encoded(origin))
        immutable(projection/'inputs/execution-target.json',target_bytes)
        install_inputs(projection/'inputs/facts',facts)
        if kind in SMOKE_AUTHORS:
            filename=SMOKE_AUTHORS[kind]
            immutable(projection/'out'/filename,admission.safe_file(job/'out',filename).read_bytes())
        else:
            key='design' if kind=='candidate_verification' else SMOKE_REVIEWERS.get(kind,'plan')
            filename=SMOKE_AUTHORS[key]
            ref = origin['parents'][key]
            plan = self.store/'stages'/ref['stage']
            require(digest((plan/'receipt.json').read_bytes())==ref['sha256'],'approved plan changed')
            script = admission.safe_file(plan/'files',filename).read_bytes()
            require(digest(script)==origin['execution_bench_sha256'],'approved script changed')
            immutable(projection/'inputs'/key/filename,script)
        if kind=='candidate_verification':
            candidate_ref=origin['parents']['candidate']
            patch=admission.safe_file(self.store/'stages'/candidate_ref['stage']/'files','candidate.patch').read_bytes()
            immutable(projection/'inputs/candidate/candidate.patch',patch)

    def _fetch_remote(self, data, spec, job, done, mode, source=None):
        from remote_experiment import collect_profile, fetch_result

        source = source or done
        origin = self._remote_origin(spec, done, source, profile=mode=='profile')
        require(origin['kind']==spec['kind'] and origin['parents']==spec['parents']
                and origin['execution_target_sha256']==data['execution_target_sha256'],
                'remote source has different role, target, or input plan')
        target_bytes=admission.safe_file(self.store/'anchor','execution-target.json').read_bytes()
        facts=tree_files(self.work/'facts')
        with TemporaryDirectory(dir=self.control,prefix='.remote-collect-') as tmp:
            projection=Path(tmp)
            self._build_remote_projection(data,origin,spec['kind'],job,target_bytes,facts,projection)
            try:
                target, identity = json.loads(target_bytes), identity_of(source)
                if mode=='profile':
                    return collect_profile(projection,target,identity)
                return fetch_result(projection,target,identity,mode=mode)
            except OSError as exc:
                raise RuntimeError('SSH collection unavailable; retry settle for this stage: '+str(exc)) from exc

    def _confirm_profile(self, data, spec, job, done, assignment_hash):
        from remote_experiment import receipt_bytes, unpack

        out = job/'out'
        manifest_paths = []
        try:
            manifest = load(admission.safe_file(job,'out/'+MANIFEST))
            manifest_paths = [item['path'] for item in manifest['items']]
        except (KeyError, OSError, ValueError, TypeError):
            pass
        claimed = profile_claim_names(out, manifest_paths)
        checkpoint = self.store/'remote-verifications'/(spec['stage']+'.profile.json')
        source = spec.get('profile_source')

        def local_files():
            require(claimed <= set(PROFILE_FILES), 'profile evidence requires canonical filenames')
            return {name:digest(admission.safe_file(job,'out/'+name).read_bytes()) for name in PROFILE_FILES}

        if checkpoint.exists() or checkpoint.is_symlink():
            require(load(admission.safe_file(self.store,'remote-verifications/'+checkpoint.name))['assignment_sha256']
                    == assignment_hash, 'different profile assignment was already verified')
            if claimed:
                admission.profile_proof(self.store,spec,local_files(),source or done)
            return
        if spec.get('technical_repair'):
            if not claimed:
                return
            require(source, 'technical repair cannot introduce new profile evidence')
            require(source['run']==spec['run'] and source['session']==done['session'],
                    'profile repair lost its original author')
        contract, reply = self._fetch_remote(data,spec,job,done,'profile',source)
        if not claimed:
            return
        require(reply['state']=='complete', 'claimed profile is '+reply['state']+': '+reply.get('reason','no completed diagnostic'))
        raw, remote = unpack(contract,reply)
        proof_bytes = receipt_bytes(remote)
        files = local_files()
        require(files==dict(zip(PROFILE_FILES,(digest(raw),digest(proof_bytes))))
                and (not source or files==source['files']), 'profile evidence differs from verified diagnostic bytes')
        immutable(checkpoint,encoded({'assignment_sha256':assignment_hash,'receipt':remote,'receipt_sha256':digest(proof_bytes)}))

    def confirm_remote(self, data, spec, job, done):
        from remote_experiment import receipt_bytes
        kind = spec['kind']
        if kind in SMOKE_REVIEWERS and load(admission.safe_file(job,'out/handoff.json')).get('verdict')=='changes_requested':
            return
        checkpoint = self.store/'remote-verifications'/(spec['stage']+'.json')
        assignment_hash = digest(admission.encode(spec))
        smoke = kind in SMOKE_AUTHORS or kind in SMOKE_REVIEWERS
        recover = not smoke and not spec.get('technical_repair')
        missing = []
        if recover:
            require(not job.parent.is_symlink() and not job.is_symlink() and not (job/'out').is_symlink()
                    and (job/'out').is_dir(), 'remote recovery requires the original physical output directory')
            for name in ('results.json','remote-execution.json'):
                path = job/'out'/name
                if not path.exists() and not path.is_symlink():
                    missing.append(name)
        verified = checkpoint.exists() or checkpoint.is_symlink()
        if verified:
            require(load(admission.safe_file(self.store,'remote-verifications/'+checkpoint.name))['assignment_sha256']
                    == assignment_hash, 'different remote assignment was already verified')
        if not verified or missing:
            source = spec.get('measurement_source')
            if smoke:
                source = load(admission.safe_file(job,'out/remote-smoke-execution.json'))['identity']
            raw, remote = self._fetch_remote(data,spec,job,done,'smoke' if smoke else 'full',source)
            require(digest(raw)==remote['raw_sha256'],'remote collection returned inconsistent bytes')
            proof_bytes = receipt_bytes(remote)
            immutable(checkpoint,encoded({'assignment_sha256':assignment_hash,'receipt':remote,'receipt_sha256':digest(proof_bytes)}))
            recovered = {'results.json':raw,'remote-execution.json':proof_bytes}
            for name in missing:
                immutable(job/'out'/name,recovered[name])
        if spec.get('inference_engine_guardrails') is True and spec.get('profile_enabled') is True:
            self._confirm_profile(data,spec,job,done,assignment_hash)

    def settle(self, stage, *, lock=None):
        data=self.lock() if lock is None else lock
        if data.get("baseline_fork_sha256"):
            fork, _ = admission.load_baseline_fork(self.store, data["baseline_fork_sha256"])
            require(stage not in fork["imported_stages"], "cannot settle an imported stage")
        spec_path = self.spec_file(stage)
        assignment = admission.safe_file(self.control, "specs/" + spec_path.name).read_bytes()
        spec = json.loads(assignment)
        job=self.work/'jobs'/stage
        frozen=self.store/'stages'/stage
        require(not frozen.is_symlink() and not frozen.parent.is_symlink(), "sealed stage cannot be a symlink")
        admitted = self.control/'admitted'/(stage+'.json')
        require(spec.get("baseline_fork_sha256") == data.get("baseline_fork_sha256"), "assignment baseline fork changed")
        require(spec["stage"] == stage and spec["run"] == data["meta"]["run"]
                and spec["goal_sha256"] == data["goal_sha256"], "assignment identity changed")
        require(spec.get('workflow_version')==data['workflow_version'] and spec.get('workflow_sha256')==data['workflow_sha256'],
                'assignment does not match the frozen workflow rules')
        require(spec.get('execution_target_sha256')==data.get('execution_target_sha256'),'assignment SSH target changed')
        require(admission.safe_file(self.work, "jobs/" + stage + "/assignment.json").read_bytes() == assignment,
                "worker assignment changed after dispatch")
        mounts_raw = admission.safe_file(self.control, "mounts/" + stage + ".json").read_bytes()
        mounts = json.loads(mounts_raw)
        if data.get("baseline_fork_sha256"):
            preflight = load(admission.safe_file(self.control, "preflight/" + stage + ".json"))
            require(digest(mounts_raw) == preflight["mounts_sha256"] and digest(assignment) == mounts["spec_sha256"]
                    and preflight["stage"] == mounts["stage"] == stage, "assignment or frozen mount proof changed")
        if frozen.is_dir() and os.path.lexists(admitted):
            body=admission.safe_file(frozen,'receipt.json').read_bytes()
            sha=digest(body)
            admission_record = load(admission.safe_file(self.control, "admitted/" + admitted.name))
            require((admission_record["stage"], admission_record["sha256"]) == (stage, sha), "admitted receipt changed")
            admission.anchor_for(self.store, spec)
            packages=admission.checked_parents(self.store,{**spec,'stage':':resume:','parents':{'sealed':{'stage':stage,'sha256':sha}}})
            require(packages['sealed']['parents']==spec['parents'] and packages['sealed']['kind']==spec['kind'],'sealed task differs from its assignment')
            if spec['kind']=='plan':
                previous=spec['parents'].get(spec.get('continue_from') or spec.get('revision_predecessor'))
                plan_head.advance(self.store,{'stage':stage,'sha256':sha},previous)
            log_once(self.control/'admitted'/(stage+'.json'),{'stage':stage,'sha256':sha})
            return {'stage':stage,'sha256':sha,'path':str(frozen),'status':'already_frozen'}
        expected=mounts['files']
        actual={k:digest(v) for k,v in tree_files(job/'inputs').items()}
        require(actual==expected,'frozen material changed in the worker directory')
        require(digest(admission.safe_file(job, 'AGENTS.md').read_bytes()) == data['workflow_sha256'],
                'worker workflow rules changed after dispatch')
        if 'workflow.md' in expected:
            require(expected['workflow.md'] == data['workflow_sha256'], 'legacy worker workflow rules changed')
        remote = spec.get('execution_target_sha256') and remote_kind(spec['kind'], spec.get('design_smoke'))
        if remote:
            target=admission.safe_file(job/'inputs','execution-target.json').read_bytes()
            require(digest(target)==data['execution_target_sha256'], 'mounted SSH target changed')
        done=self.transport().status(stage)
        if done.get('state') in ('pending','await_native_settlement'):return done
        if (not done.get('state') and (done.get('native_status')!='completed' or done.get('outcome')!='succeeded')
                and spec.get('inference_engine_guardrails') is True and remote
                and spec['kind'] in MEASUREMENT_KINDS and 'technical_repair' not in spec):
            from remote_experiment import RemoteFormalFailure, RemotePending

            require((done.get('run'),done.get('stage'))==(spec['run'],stage) and done.get('task') and done.get('dispatch'),
                    'native failure completion missing bound identity')
            require(not (self.control/'rejected'/stage/'decision.json').exists(), 'stage already rejected')
            try:
                self._fetch_remote(data,spec,job,done,'full')
            except RemotePending:
                return {'state':'pending','task':done['task'],'dispatch':done['dispatch']}
            except RemoteFormalFailure as exc:
                self.reject(spec,job,done,exc)
                raise
            raise RuntimeError('Native worker failed despite a complete remote result; retry settlement for this stage')
        require(not done.get('state') and done.get('native_status')=='completed' and done.get('outcome')=='succeeded','native task not successfully settled: '+str(done))
        require((done['run'],done['stage'])==(spec['run'],stage),'native completion belongs to different Run/stage')
        done={**done,'completed':True,'message_id':done['mail_id']}
        if (self.control/'rejected'/stage/'decision.json').exists():
            raise ValueError('stage already rejected; use repair NEW_STAGE '+stage)
        if not (self.control/'admitted'/(stage+'.json')).is_file():
            plan_head.check(self.store,spec)
        prior=spec.get('technical_repair')
        if prior:
            require(done.get('follow_up_of')==prior['dispatch'] and done['session']==prior['session']
                    and done['task']!=prior['task'] and done['dispatch']!=prior['dispatch'],'technical correction lost original author')
        try:
            subject = SMOKE_REVIEWERS.get(spec['kind'])
            if subject and spec.get('review_proof_basis'):
                handoff = load(admission.safe_file(job, 'out/handoff.json'))
                require(isinstance(handoff, dict), 'review handoff must be a JSON record')
                if handoff.get('verdict') == 'smoke_unavailable':
                    expected = {k:spec[k] for k in ('run','stage','goal_sha256','parents')}
                    expected.update(task=done['task'], dispatch=done['dispatch'],
                                    subject_sha256=spec['parents'][subject]['sha256'])
                    require(all(handoff.get(k) == v for k, v in expected.items()), 'smoke outage handoff identity differs')
                    reason = handoff.get('operational_reason')
                    require(isinstance(reason, str) and reason.strip() and len(reason) <= 1000,
                            'smoke outage requires a nonblank operational_reason of at most 1000 characters')
                    smoke = load(admission.safe_file(job, 'out/smoke-log.json'))
                    require(isinstance(smoke, dict) and smoke.get('status') == 'not_run'
                            and isinstance(smoke.get('reason'), str) and smoke['reason'].strip(),
                            'smoke outage requires a not_run smoke log with a reason')
                    raise ValueError('operational smoke unavailable: '+reason)
            if remote:
                from remote_experiment import RemotePending
                try:
                    self.confirm_remote(data,spec,job,done)
                except RemotePending:
                    return {'state':'pending','task':done['task'],'dispatch':done['dispatch']}
            if spec['kind'] in ('baseline','replication') or (spec['kind']=='candidate_verification' and spec.get('execution_target_sha256')):
                b=admission.safe_file(job/'out','results.json').read_bytes()
                source=spec.get('measurement_source') or done
                if spec.get('measurement_source'):
                    require(digest(b)==prior['files']['results.json'],'technical correction altered original measured bytes')
                expected={k:source[k] for k in ('run','task','dispatch')}
                measured=json.loads(b)
                require(isinstance(measured,dict) and measured.get('identity')==expected,'raw data identity differs from original measurement')
                require(measured.get('mode')=='full' and measured.get('status')=='complete','raw data is not a complete full measurement')
                check_unprofiled(spec, measured)
            result=admission.freeze(self.store,spec,job/'out',done,stage_validator=development.validate)
        except (ValueError,OSError,KeyError,TypeError) as exc:
            if not (self.store/'stages'/stage).exists():
                self.reject(spec,job,done,exc)
            raise
        if spec['kind']=='plan':
            previous=spec['parents'].get(spec.get('continue_from') or spec.get('revision_predecessor'))
            plan_head.advance(self.store,{'stage':stage,'sha256':result['sha256']},previous)
        log_once(self.control/'admitted'/(stage+'.json'),{'stage':stage,'sha256':result['sha256']})
        return result
