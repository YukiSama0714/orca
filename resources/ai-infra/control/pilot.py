"""One checked entry point for the local Orca baseline workflow."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory

BUNDLE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BUNDLE / 'tooling'))
import admission
import dispatch_lineage
from evidence import MANIFEST, required_ids
from materials import checked_name, digest, immutable, install_inputs, physical_subdir, tree_files
import plan_head
import development
from comparison import IDENTITY_FIELDS
import evidence

REMOTE_HELPERS = ('remote_experiment.py', 'remote_worker.py', 'ssh_target.py', 'materials.py')


ROLES = {
    'research': ('gemini', 'research', {}, []),
    'metrics': ('sol', 'metrics', {'research': 'research'}, []),
    'plan': ('opus', 'baseline-plan', {'research': 'research', 'metrics': 'metrics'}, ['bench.py']),
    'review': ('astra', 'baseline-plan-review', {'plan': 'plan'}, ['smoke-log.json']),
    'baseline': ('sol', 'baseline-execution', {'plan': 'plan', 'approval': 'review'}, ['results.json']),
    'replication': ('sol', 'verification', {'plan': 'plan', 'approval': 'review', 'baseline': 'baseline'}, ['results.json']),
}
PLAN_OUTPUT = {
    'vllm': ' 本 Run 选定通用推理研究模板。results.json 的 measurements 数组包含 metric、cohort、unit、statistic 字符串和有限 value 数值。使用用户批准的负载规模和队列语义。',
    'fcfs': ' 本 Run 选定 vLLM FCFS 取消微基准模板。依 inputs/facts/FCFS-CONTRACT.md 及随附模板脚本的六格协议生成 results.json。',
    None: ' 通用实验在 results.json 的 measurements 数组写 metric、cohort、unit、statistic 字符串和有限 value 数值，便于自动对账。FCFS 模板使用其原生六格格式。',
}
ROLES.update(development.ROLES)
evidence.REQUIRED.update(development.REQUIRED)


LEGACY_CAPABILITIES = {
    'amend_criteria': ('research-codebase',),
    'baseline_analysis': ('baseline-analysis',),
    'deadlock_triage': ('deadlock-triage',),
    'design_arbiter': ('design-arbiter',),
    'design_smoke': ('baseline-analysis',),
    'meta_review': ('meta-review',),
    'parallel_research': ('research-codebase', 'research-external'),
}
CAPABILITIES = sorted((*LEGACY_CAPABILITIES, 'baseline_analysis_followup', 'direct_g3_on_clean_pass',
                       'direct_scout_metrics', 'optional_text_evidence', 'single_workflow_copy'))


def has_capability(lock_data, name):
    if 'capabilities' in lock_data:
        return name in lock_data['capabilities']
    roles = LEGACY_CAPABILITIES.get(name)
    return roles is not None and set(roles) <= lock_data['roles'].keys()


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

    def initialize(self, meta, goal, facts, roles, reuse_request=None, ssh_target=None):
        require(stage_id(meta['run']) and meta['terminal'], 'missing Run or coordinator terminal')
        require(Path(meta['workspace']).is_dir(), 'Orca project workspace is unavailable')
        lock_path=self.control/'input-lock.json'
        for binding in (lock_path,self.store/'anchor/anchor.json'):
            if binding.exists():
                require(load(binding).get('workflow_version')=='1.9', 'use the original pilot for this older Run or initialize a new Run')
        workflow=admission.safe_file(self.bundle,'AGENTS.md').read_bytes()
        require(bool(workflow.strip()), 'AGENTS.md is empty')
        fact_files = tree_files(facts)
        require(fact_files or meta.get('factsConversation'), 'facts directory is empty')
        role_files = {role: admission.safe_file(roles, role+'.md').read_bytes() for _,role,_,_ in ROLES.values()
                      if role != 'facts' or meta.get('factsConversation')}
        self.control.mkdir(parents=True, exist_ok=True)
        self.work.mkdir(parents=True, exist_ok=True)
        # A partially initialized run can only be resumed with the same selection.
        helpers = {'record.py': (self.bundle/'control/record.py').read_bytes(),
                   'evidence.py': (self.bundle/'tooling/evidence.py').read_bytes()}
        target = None
        if ssh_target is not None:
            from ssh_target import validate_target
            target = encoded(validate_target(ssh_target))
            helpers.update({name:(self.bundle/'tooling'/name).read_bytes() for name in REMOTE_HELPERS})
        lock = dict(meta=meta, workflow_version='1.9', workflow_sha256=digest(workflow),
                    helpers={name:digest(content) for name,content in helpers.items()}, goal_sha256=digest(goal.read_bytes()), facts={k:digest(v) for k,v in fact_files.items()},
                    roles={k:digest(v) for k,v in role_files.items()}, reuse_request=reuse_request, capabilities=CAPABILITIES)
        if target is not None:
            lock['execution_target_sha256'] = digest(target)
        immutable(lock_path,encoded(lock))
        immutable(self.control/'run-meta.json',encoded(meta))
        install_inputs(self.work/'facts', fact_files)
        for name, data in role_files.items():
            immutable(self.control/'roles'/(name+'.md'),data)
        immutable(physical_subdir(self.work, 'common')/'goal.md',goal.read_bytes())
        for name,content in helpers.items():
            immutable(self.control/name,content)
        anchor=admission.init(self.store,meta['run'],self.work/'common/goal.md',workflow,target)
        log_once(self.control/'initialized.json',dict(anchor, input_lock_sha256=digest((self.control/'input-lock.json').read_bytes())))
        return anchor

    def lock(self):
        path=self.control/'input-lock.json'
        data=load(path)
        require(data.get('workflow_version')=='1.9','use the original pilot for this older Run or initialize a new Run')
        require(load(self.control/'initialized.json')['input_lock_sha256']==digest(path.read_bytes()),'run input lock changed')
        require(data['meta']==load(self.control/'run-meta.json'),'run metadata changed')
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
        if not has_capability(data, 'single_workflow_copy'):
            inputs['workflow.md'] = workflow
        if data.get('execution_target_sha256') and admission.remote_kind(kind, has_capability(data, 'design_smoke')):
            target=admission.safe_file(self.store/'anchor','execution-target.json').read_bytes()
            require(digest(target)==data['execution_target_sha256'], 'frozen SSH target changed')
            inputs['execution-target.json'] = target
        return inputs

    def inputs(self, data, spec, extra):
        mounted=self.initial_inputs(data,spec['kind'])
        mounted.update(extra)
        for alias,ref in spec['parents'].items():
            if spec['kind']=='replication' and alias=='baseline':
                mounted['baseline-reference.json']=encoded(ref)
                continue
            parent=self.store/'stages'/ref['stage']
            for filename,expected in load(parent/'receipt.json')['files'].items():
                content=admission.safe_file(parent/'files',filename).read_bytes()
                require(digest(content)==expected,'parent changed during projection: '+filename)
                mounted[alias+'/'+filename]=content
        return mounted

    def start(self, stage, kind, parents, follow=None, fix='', repair=None, supplied=None, *,
              route=None, blind_proposals=None, source_base=None):
        stage_id(stage)
        data=self.lock()
        profile,role,requires,extra_files=ROLES[kind]
        allowed=set(requires) | {'gemini_draft','opus_draft','previous_design','previous_design_review','previous_candidate','previous_code_review','previous_verification','assessment'}
        if kind=='facts':allowed.add('previous_facts')
        if kind=='research':allowed={'codebase','external'}
        if kind in ('metrics', 'plan'):
            requires = admission.research_dependencies(parents)
            if kind == 'plan':
                allowed.update(('codebase', 'external'))
                requires['metrics'] = 'metrics'
            else:
                allowed = set(requires)
                if 'codebase' in requires:
                    require(has_capability(data, 'direct_scout_metrics'), 'Run does not use direct scout metrics')
                    profile = 'astra'
        if kind=='meta_review':allowed=set(development.META_REVIEW_PARENTS)
        if kind=='plan':allowed.update(('previous_plan','previous_review'))
        if kind=='review':allowed.add('previous_review')
        if kind in ('plan','design'):allowed.update(('arbiter','baseline_analysis'))
        if kind=='plan' and (follow or repair):allowed.update(('baseline','replication','supplement'))
        if kind in ('plan','design','implementation') and (follow or repair):allowed.add('triage')
        if kind=='deadlock_triage':allowed={'subject','previous_subject','review','previous_review','verification'}
        if kind=='baseline_analysis':
            allowed = set(requires)
            if has_capability(data, 'baseline_analysis_followup'):
                allowed.add('previous_analysis')
        if kind=='design_arbiter':
            require(blind_proposals and blind_proposals.get('target_phase') in ('plan','design'), 'missing blind proposals')
            if blind_proposals['target_phase'] == 'plan':
                requires = {**admission.research_dependencies(parents), 'metrics': 'metrics'}
            else:
                requires = {alias: alias for alias in ('baseline', 'replication', 'metrics')}
                if 'baseline_analysis' in parents:
                    requires['baseline_analysis'] = 'baseline_analysis'
            allowed = set(requires)
        require(set(requires)<=set(parents)<=allowed,'missing or unapproved upstream input')
        for parent in parents.values():stage_id(parent)
        refs={a:{'stage':p,'sha256':digest((self.store/'stages'/p/'receipt.json').read_bytes())} for a,p in parents.items()}
        spec=dict(workflow_version=data['workflow_version'],workflow_sha256=data['workflow_sha256'],
                  stage=stage,run=data['meta']['run'],kind=kind,parents=refs,requires=requires,
                  goal_sha256=data['goal_sha256'],role_sha256=data['roles'][role],
                  files=['report.md','handoff.json',*extra_files],evidence_required=required_ids(kind))
        if kind=='design_arbiter':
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
        remote = data.get('execution_target_sha256') and admission.remote_kind(kind, design_smoke)
        if 'template' in data['meta']:
            spec['template'] = data['meta']['template']
            if kind in ('plan', 'review', 'baseline', 'replication'):
                spec['result_contract'] = (
                    {'array': 'measurements', 'identity_fields': list(IDENTITY_FIELDS), 'numeric_field': 'value'}
                    if spec['template']=='vllm' else {'protocol': 'inputs/facts/FCFS-CONTRACT.md'}
                )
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
            spec['technical_repair']={k:failure[k] for k in ('stage','task','dispatch','session','reason','files')}
            snap=self.control/'rejected'/repair/'files'
            for n,sha in failure['files'].items():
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
            expected={'facts':'previous_facts','baseline_analysis':'previous_analysis','plan':'previous_plan','review':'previous_review','design':'previous_design','design_review':'previous_design_review','implementation':'previous_candidate','code_review':'previous_code_review','candidate_verification':'previous_verification'}.get(kind)
            require(expected and parents.get(expected)==follow,'follow must address the author of the previous version')
            spec['continue_from']=expected
        if kind=='plan' and 'previous_plan' in parents:
            require(follow and 'previous_review' in parents,'revision requires the previous author and review')

        if kind=='review':
            current_plan=load(self.store/'stages'/parents['plan']/'receipt.json')
            require(current_plan['parents'].get('previous_review')==refs.get('previous_review'),
                    'review must bind the previous reviewer of this exact plan revision')
            if 'previous_review' in parents:
                require(follow and (repair or follow==parents['previous_review']),'review revision must use the original reviewer')
        correction.update(supplied or {})
        if supplied and "criteria.json" in supplied:
            spec["criteria_ids"]=[r["id"] for r in json.loads(supplied["criteria.json"])]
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
        assignment = encoded(spec)
        if spec_path.exists():
            require(load(spec_path) == spec, 'existing assignment differs from the dispatch')
            assignment = spec_path.read_bytes()
        immutable(spec_path, assignment)
        job=physical_subdir(physical_subdir(self.work, 'jobs'), stage)
        immutable(job/'assignment.json',assignment)
        immutable(job/'AGENTS.md',admission.safe_file(self.store/'anchor','workflow.md').read_bytes())
        immutable(job/'CLAUDE.md',b'@AGENTS.md\n')
        for name,expected in data['helpers'].items():
            if name in REMOTE_HELPERS and (not remote or (repair and kind in admission.MEASUREMENT_KINDS)):
                continue
            content=admission.safe_file(self.control,name).read_bytes()
            require(digest(content)==expected,'frozen task helper changed: '+name)
            immutable(job/name,content)
        out=physical_subdir(job, 'out')
        projected=self.inputs(data,spec,correction)
        mounted=install_inputs(job/'inputs',projected)
        log_once(self.control/'mounts'/(stage+'.json'),dict(stage=stage,files=mounted,when='before_native_dispatch',
                                                           spec_sha256=digest(assignment)))
        log_once(self.control/'preflight'/(stage+'.json'),dict(pre,plan_head=head,goal_sha256=spec['goal_sha256'],
                                                              mounts_sha256=digest((self.control/'mounts'/(stage+'.json')).read_bytes())))
        if repair:
            action = ('本单为技术补件。读取 assignment.json 的 technical_repair 拒收原因和 inputs/prior-delivery/，'
                      '从原交付恢复完整交付包。只修复拒收事项，为新 handoff 使用本次 Task 和 Dispatch。')
            if kind in ('baseline', 'replication'):
                action += (' 将 inputs/prior-delivery/results.json 逐字节复制到 out/results.json，保留原测量身份。'
                           '本单正式测量次数为 0。只从已有原件生成缺少的校验清单或引用。原件无法恢复时报告阻断。')
            elif kind in admission.SMOKE_AUTHORS or kind in admission.SMOKE_REVIEWERS:
                action += (' 沿用可追溯的原始证据。审核裁决与问题矛盾时，由原审核者按 inputs/role.md 校正。'
                           '若缺失的证据必须重新取得，只执行相应的不计时 smoke 或命令检查，记录本次身份与结果。'
                           '其他无法恢复的凭据报给协调器。')
        else:
            action = PLAN_OUTPUT[data['meta'].get('template')] if kind == 'plan' else ''
            if kind == 'supplement':
                action = '按 inputs/decisions.json 的 G2 补证备注分析已有数据，说明仍需的测量或预算。'
        if 'capabilities' not in data:
            action += ' 只写 out/、自己的临时目录和获准的源码副本。'
            if kind in ('design_review', 'code_review'):
                action += ' 复审 resolutions 在 status 中填 closed、still_open 或 reopened。'
            if kind == 'plan' and not repair:
                action += ' 在新目录检查旧输出拒写。记录脚本摘要、实际命令和退出码，设计阶段不测正式性能。'
        if kind in ('review', 'design_review', 'code_review', 'deadlock_triage', 'baseline_analysis'):
            action += ' 若证据支持修订验收口径，可提交 proposed_amendment（最多 4000 字符）。'
        if remote:
            if kind=='candidate_verification':
                if repair:action += ' 补交验证报告时保留原候选远端测量，禁止新增测量。'
                else:action += ' 在本任务目录运行 python3 -B remote_experiment.py run --task 本任务Task --dispatch 本任务Dispatch，随后完成独立正确性检验。'
            elif kind in ('baseline','replication'):
                if repair:
                    action += ' 将 prior-delivery 中协调器核对的 remote-execution.json 和原 results.json 一起复制到 out/。'
                else:
                    action = ('在本机本单目录执行 python3 -B remote_experiment.py run --task 本任务Task --dispatch 本任务Dispatch。'
                              '获批脚本在 inputs/execution-target.json 指定的 SSH 主机执行，输出 out/results.json、'
                              'out/remote-execution.json 和 out/SHA256SUMS。SSH 异常时用 collect 读取同一任务的状态。'
                              '避免另建正式测量或在本机替跑。复验者只读本单授权材料。')
            else:
                subject = admission.SMOKE_REVIEWERS.get(kind)
                script = ('inputs/' + subject + '/' + admission.SMOKE_AUTHORS[subject] if subject else
                          'out/' + admission.SMOKE_AUTHORS[kind])
                action += (f' 本轮在指定 SSH 主机验证 {script}。'
                           '在任务目录运行 python3 -B remote_experiment.py smoke --mode smoke --task 本任务Task --dispatch 本任务Dispatch。'
                           '保留 out/remote-smoke.json 和 out/remote-smoke-execution.json，'
                           '在本阶段证明中写实际命令、退出码和检查项。'
                           '审核无法烟测可据实退回。' if not repair else
                           ' 对已有合格烟测，复用 prior-delivery 的 remote-smoke.json 与 remote-smoke-execution.json；'
                           '若确需新烟测，使用当前身份和远端 smoke 命令。')
        prompt_path = self.control/'specs'/(stage+'.txt')
        if not prompt_path.exists():
            proof = ('没有随包证据时可省略 evidence.json。' if MANIFEST not in spec['files']
                     else '按 assignment.json 提交证据清单。')
            if not spec['evidence_required'] and MANIFEST in spec['files']:
                proof += ' 无证据时可提交空清单。'
            prompt = f"""进入任务目录 {job}。读取 AGENTS.md、assignment.json、inputs/goal.md 和 inputs/role.md。
{action.strip()}
{fix.strip()}
按 assignment.json 将交付写到 out/。{proof}
用 python3 -B evidence.py create --work out [--item ID=相对路径 ...] 登记随包证据，并在报告中使用工具输出的引用。
用 python3 -B record.py --task 本任务Task --dispatch 本任务Dispatch [--data 业务字段JSON] 生成交接并发送 worker_done。
Placement: local Orca workspace. Only approved experiments use the selected SSH target."""
            immutable(prompt_path, prompt.encode())
        dispatch_lineage.check(self.store,spec,reserve=True)
        return self.transport().dispatch(stage,route or profile,prompt_path,list(dict.fromkeys(parents.values())),follow)

    def reject(self, spec, job, done, error):
        stage=spec['stage']
        dest=self.control/'rejected'/stage
        dest.mkdir(parents=True,exist_ok=True)
        # Save only assigned outputs and evidence explicitly identified by this producer.
        names=set(spec['files'])
        if spec.get('execution_target_sha256') and (spec['kind'] in admission.SMOKE_AUTHORS or spec['kind'] in admission.SMOKE_REVIEWERS):
            names.update(('remote-smoke.json','remote-smoke-execution.json'))
        manifest = job/'out'/MANIFEST
        if manifest.is_file() and not manifest.is_symlink():
            names.add(MANIFEST)
            try:
                for link in load(manifest)['items']:
                    checked_name(link['path'])
                    names.add(link['path'])
            except (ValueError,KeyError,TypeError):
                pass
        files={}
        for name in sorted(names):
            try:
                b=admission.safe_file(job/'out',name).read_bytes()
            except (ValueError,OSError):continue
            immutable(dest/'files'/name,b)
            files[name]=digest(b)
        row={k:done[k] for k in ('run','stage','task','dispatch','session')}
        row.update(reason=str(error),files=files)
        if spec['kind'] in ('baseline','replication','candidate_verification') and 'results.json' in files:
            original=spec.get('measurement_source') or {k:row[k] for k in ('run','task','dispatch','session')}
            try:
                raw=load(dest/'files/results.json')
                ok=isinstance(raw,dict) and raw.get('identity')=={k:original[k] for k in ('run','task','dispatch')} and raw.get('mode')=='full' and raw.get('status')=='complete'
                prior=spec.get('technical_repair')
                if ok and (not prior or prior['files']['results.json']==files['results.json']):
                    row['measurement_source']=original
            except (ValueError,TypeError):
                pass
        log_once(dest/'decision.json',row)

    def confirm_remote(self, data, spec, job, done):
        from remote_experiment import fetch_result, receipt_bytes
        kind = spec['kind']
        if kind in admission.SMOKE_REVIEWERS and load(admission.safe_file(job/'out','handoff.json')).get('verdict')=='changes_requested':
            return
        checkpoint = self.store/'remote-verifications'/(spec['stage']+'.json')
        assignment_hash = digest(admission.encode(spec))
        smoke = kind in admission.SMOKE_AUTHORS or kind in admission.SMOKE_REVIEWERS
        recover = not smoke and not spec.get('technical_repair')
        missing = []
        if recover:
            require(not job.parent.is_symlink() and not job.is_symlink() and not (job/'out').is_symlink()
                    and (job/'out').is_dir(), 'remote recovery requires the original physical output directory')
            for name in ('results.json','remote-execution.json'):
                path = job/'out'/name
                if not path.exists() and not path.is_symlink():
                    missing.append(name)
        if checkpoint.exists():
            require(load(checkpoint)['assignment_sha256']==assignment_hash,'different remote assignment was already verified')
            if not missing:
                return
        identity_keys=('run','task','dispatch')
        source = spec.get('measurement_source') or done
        if smoke:
            proof = load(admission.safe_file(job/'out','remote-smoke-execution.json'))
            source = proof['identity']
        identity = {k:source[k] for k in identity_keys}
        origin, native = spec, done
        while any(native[k]!=identity[k] for k in identity_keys):
            rejected = origin.get('technical_repair')
            require(rejected and rejected['session']==done['session'],
                    'claimed remote execution is outside this technical repair chain')
            origin = load(self.spec_file(rejected['stage']))
            native = {'run':origin['run'], **{k:rejected[k] for k in ('task','dispatch','session')}}
        require(origin['kind']==kind and origin['parents']==spec['parents']
                and origin['execution_target_sha256']==data['execution_target_sha256'],
                'remote source has different role, target, or input plan')
        target_bytes=admission.safe_file(self.store/'anchor','execution-target.json').read_bytes()
        require(digest(target_bytes)==data['execution_target_sha256'],'frozen SSH target changed')
        facts=tree_files(self.work/'facts')
        require({n:digest(b) for n,b in facts.items()}==data['facts'],'frozen facts changed')
        with TemporaryDirectory(dir=self.control,prefix='.remote-collect-') as tmp:
            projection=Path(tmp)
            immutable(projection/'assignment.json',encoded(origin))
            immutable(projection/'inputs/execution-target.json',target_bytes)
            install_inputs(projection/'inputs/facts',facts)
            if kind in admission.SMOKE_AUTHORS:
                # The independent remote receipt must match the script finally offered for publication.
                filename=admission.SMOKE_AUTHORS[kind]
                immutable(projection/'out'/filename,admission.safe_file(job/'out',filename).read_bytes())
            else:
                key='design' if kind=='candidate_verification' else admission.SMOKE_REVIEWERS.get(kind,'plan')
                filename=admission.SMOKE_AUTHORS[key]
                plan = self.store/'stages'/spec['parents'][key]['stage']
                require(digest((plan/'receipt.json').read_bytes())==spec['parents'][key]['sha256'],'approved plan changed')
                script = admission.safe_file(plan/'files',filename).read_bytes()
                require(digest(script)==origin['execution_bench_sha256'],'approved script changed')
                immutable(projection/'inputs'/key/filename,script)
            if kind=='candidate_verification':
                candidate_ref=origin['parents']['candidate']
                patch=admission.safe_file(self.store/'stages'/candidate_ref['stage']/'files','candidate.patch').read_bytes()
                immutable(projection/'inputs/candidate/candidate.patch',patch)
            try:
                raw, remote=fetch_result(projection,json.loads(target_bytes),identity, mode='smoke' if smoke else 'full')
            except OSError as exc:
                raise RuntimeError('SSH collection unavailable; retry settle for this stage: '+str(exc)) from exc
        require(digest(raw)==remote['raw_sha256'],'remote collection returned inconsistent bytes')
        proof_bytes = receipt_bytes(remote)
        immutable(checkpoint,encoded({'assignment_sha256':assignment_hash,'receipt':remote,'receipt_sha256':digest(proof_bytes)}))
        recovered = {'results.json':raw,'remote-execution.json':proof_bytes}
        for name in missing:
            immutable(job/'out'/name,recovered[name])

    def settle(self, stage):
        data=self.lock()
        spec=load(self.spec_file(stage))
        job=self.work/'jobs'/stage
        frozen=self.store/'stages'/stage
        if frozen.is_dir():
            body=admission.safe_file(frozen,'receipt.json').read_bytes()
            sha=digest(body)
            packages=admission.checked_parents(self.store,{**spec,'stage':':resume:','parents':{'sealed':{'stage':stage,'sha256':sha}}})
            require(packages['sealed']['parents']==spec['parents'] and packages['sealed']['kind']==spec['kind'],'sealed task differs from its assignment')
            if spec['kind']=='plan':
                previous=spec['parents'].get(spec.get('continue_from') or spec.get('revision_predecessor'))
                plan_head.advance(self.store,{'stage':stage,'sha256':sha},previous)
            log_once(self.control/'admitted'/(stage+'.json'),{'stage':stage,'sha256':sha})
            return {'stage':stage,'sha256':sha,'path':str(frozen),'status':'already_frozen'}
        require(spec.get('workflow_version')==data['workflow_version'] and spec.get('workflow_sha256')==data['workflow_sha256'],
                'assignment does not match the frozen workflow rules')
        expected=load(self.control/'mounts'/(stage+'.json'))['files']
        actual={k:digest(v) for k,v in tree_files(job/'inputs').items()}
        require(actual==expected,'frozen material changed in the worker directory')
        require(digest(admission.safe_file(job, 'AGENTS.md').read_bytes()) == data['workflow_sha256'],
                'worker workflow rules changed after dispatch')
        if 'workflow.md' in expected:
            require(expected['workflow.md'] == data['workflow_sha256'], 'legacy worker workflow rules changed')
        require(spec.get('execution_target_sha256')==data.get('execution_target_sha256'),'assignment SSH target changed')
        remote = spec.get('execution_target_sha256') and admission.remote_kind(spec['kind'], spec.get('design_smoke'))
        if remote:
            target=admission.safe_file(job/'inputs','execution-target.json').read_bytes()
            require(digest(target)==data['execution_target_sha256'], 'mounted SSH target changed')
        done=self.transport().status(stage)
        if done.get('state') in ('pending','await_native_settlement'):return done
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
            result=admission.freeze(self.store,spec,job/'out',done)
        except (ValueError,OSError,KeyError,TypeError) as exc:
            if not (self.store/'stages'/stage).exists():
                self.reject(spec,job,done,exc)
            raise
        if spec['kind']=='plan':
            previous=spec['parents'].get(spec.get('continue_from') or spec.get('revision_predecessor'))
            plan_head.advance(self.store,{'stage':stage,'sha256':result['sha256']},previous)
        log_once(self.control/'admitted'/(stage+'.json'),{'stage':stage,'sha256':result['sha256']})
        return result
