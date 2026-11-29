"""Render the worker instructions from the frozen stage contract."""
from evidence import MANIFEST
from stage_catalog import SMOKE_AUTHORS, SMOKE_REVIEWERS


PLAN_OUTPUT = {
    'vllm': ' 本 Run 选定通用推理研究模板。results.json 的 measurements 数组包含 metric、cohort、unit、statistic 字符串和有限 value 数值。使用用户批准的负载规模和队列语义。',
    'fcfs': ' 本 Run 选定 vLLM FCFS 取消微基准模板。依 inputs/facts/FCFS-CONTRACT.md 及随附模板脚本的六格协议生成 results.json。',
    None: ' 通用实验在 results.json 的 measurements 数组写 metric、cohort、unit、statistic 字符串和有限 value 数值，便于自动对账。FCFS 模板使用其原生六格格式。',
}


def render_stage_prompt(job, spec, data, *, repair, remote, fix):
    kind = spec['kind']
    if repair:
        action = ('本单为技术补件。读取 assignment.json 的 technical_repair 拒收原因和 inputs/prior-delivery/，'
                  '从原交付恢复完整交付包。只修复拒收事项，为新 handoff 使用本次 Task 和 Dispatch。')
        if kind in ('baseline', 'replication'):
            action += (' 将 inputs/prior-delivery/results.json 逐字节复制到 out/results.json，保留原测量身份。'
                       '本单正式测量次数为 0。只从已有原件生成缺少的校验清单或引用。原件无法恢复时报告阻断。')
        elif kind in SMOKE_AUTHORS or kind in SMOKE_REVIEWERS:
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
        if kind == 'candidate_verification':
            if repair:
                action += ' 补交验证报告时保留原候选远端测量，禁止新增测量。'
            else:
                action += ' 在本任务目录运行 python3 -B remote_experiment.py run --task 本任务Task --dispatch 本任务Dispatch，随后完成独立正确性检验。'
        elif kind in ('baseline', 'replication'):
            if repair:
                action += ' 将 prior-delivery 中协调器核对的 remote-execution.json 和原 results.json 一起复制到 out/。'
            else:
                action = ('在本机本单目录执行 python3 -B remote_experiment.py run --task 本任务Task --dispatch 本任务Dispatch。'
                          '获批脚本在 inputs/execution-target.json 指定的 SSH 主机执行，输出 out/results.json、'
                          'out/remote-execution.json 和 out/SHA256SUMS。SSH 异常时用 collect 读取同一任务的状态。'
                          '避免另建正式测量或在本机替跑。复验者只读本单授权材料。')
        else:
            subject = SMOKE_REVIEWERS.get(kind)
            script = ('inputs/' + subject + '/' + SMOKE_AUTHORS[subject] if subject else
                      'out/' + SMOKE_AUTHORS[kind])
            action += (f' 本轮在指定 SSH 主机验证 {script}。'
                       '在任务目录运行 python3 -B remote_experiment.py smoke --mode smoke --task 本任务Task --dispatch 本任务Dispatch。'
                       '保留 out/remote-smoke.json 和 out/remote-smoke-execution.json，'
                       '在本阶段证明中写实际命令、退出码和检查项。' if not repair else
                       ' 对已有合格烟测，复用 prior-delivery 的 remote-smoke.json 与 remote-smoke-execution.json；'
                       '若确需新烟测，使用当前身份和远端 smoke 命令。')
            if not repair and not spec.get('review_proof_basis'):
                action += '审核无法烟测可据实退回。'
    if kind in SMOKE_REVIEWERS and spec.get('review_proof_basis'):
        action += '\n烟测环境不可用且无已证实的阻断项时，用 smoke_unavailable、operational_reason 和 not_run 烟测日志提交技术补件。'
    if spec.get('profile_enabled') is True:
        if repair:
            action += (' 若 prior-delivery 有已核验的 remote-profile.json 和 remote-profile-execution.json，'
                       '可将两份逐字节复制到 out/，也可一并省略并删除 evidence.json 和 report.md 内的对应引用。'
                       '本单禁止启动新的 profile。')
        elif remote:
            action += (f' 已批准独立诊断 profiling，上限 {spec["profile_max_seconds"]} 秒。'
                       '需要时运行 python3 -B remote_experiment.py profile --task 本任务Task --dispatch 本任务Dispatch。'
                       '提交诊断时，用 evidence.py 登记 remote-profile.json 并在 report.md 引用。'
                       'remote-profile-execution.json 会一同封存。')
    if spec.get('design_swarm') is True:
        if kind == 'opus_draft':
            action += (
                '\n本阶段显式启用 Antigravity Swarm 协作起草独立方案（等价于用户授权 /swarm）。'
                '使用 swarm 工具组建 2 人只读小队（architect 负责核心架构与权衡、critic 负责边界条件与风险质疑），'
                '所有成员使用 workspace:"inherit"（禁止编辑仓库或写入 out/，禁止创建 monitor 或 narrator）。'
                '首回合调用 swarm add 后直接结束本回合以加载消息板工具并等待 [swarm] 唤醒，'
                '后续用 read_board/post_message/swarm_wait 收敛意见；提交 record.py 前必须对所有成员执行 swarm kill。'
                '严格遵守盲审隔离：成员与成稿均不得读取另一作者目录，out/report.md 不得提及模型名称、提供方或 swarm 协作过程。'
            )
        else:
            action += (
                '\n本阶段显式启用 Antigravity Swarm 协作设计（等价于用户授权 /swarm）。'
                '先读取 inputs/references/antigravity-swarm-design-guide.md 并按其中的 2–3 人只读小队流程执行；'
                '所有成员使用 workspace:"inherit"（只读分析，禁止编辑仓库或直接写 out/），由你统一汇总写入 out/；'
                '运行 record.py 前必须对所有已创建的 swarm 成员执行 swarm kill。'
            )
    proof = ('没有随包证据时可省略 evidence.json。' if MANIFEST not in spec['files']
             else '按 assignment.json 提交证据清单。')
    if not spec['evidence_required'] and MANIFEST in spec['files']:
        proof += ' 无证据时可提交空清单。'
    return f"""进入任务目录 {job}。读取 AGENTS.md、assignment.json、inputs/goal.md 和 inputs/role.md。
{action.strip()}
{fix.strip()}
按 assignment.json 将交付写到 out/。{proof}
用 python3 -B evidence.py create --work out [--item ID=相对路径 ...] 登记随包证据，并在报告中使用工具输出的引用。
用 python3 -B record.py --task 本任务Task --dispatch 本任务Dispatch [--data 业务字段JSON] 生成交接并发送 worker_done。
Placement: local Orca workspace. Only approved experiments use the selected SSH target."""
