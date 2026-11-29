import type { AiInfraApi, AiInfraRun } from '../../../../shared/ai-infra/workflow'
import { AiInfraRunDetail } from './AiInfraRunDetail'

export const baseline: AiInfraRun = {
  id: 'fcfs-pilot',
  workspaceId: 'fixture-workspace',
  location: 'gpu-lab',
  goal: 'Measure the latency cost of long requests in an FCFS queue.',
  phase: 'G2',
  status: 'awaiting_decision',
  updatedAt: '2026-11-27T10:00:00Z',
  gate: {
    id: 'G2',
    token: 'fixture-g2',
    choices: ['develop', 'replan_baseline', 'amend_criteria', 'supplement', 'stop'],
    summary:
      'The replication confirmed request order, but queue latency varied at the longest load. Repeat with a fixed arrival rate.',
    recommendation: 'replan_baseline',
    currentCriteria: 'Preserve exact request order at both queue lengths.',
    proposedAmendment: 'State the arrival rate for each queue length before comparing latency.',
    analysisStageId: 's007-baseline_analysis'
  },
  decisions: [
    {
      id: 'fixture-g1-accepted',
      gate: 'G1',
      decision: 'approve',
      at: '2026-11-27T09:00:00Z',
      note: 'SIMULATED · Approved this local CPU fixture.',
      criteria: 'Preserve exact request order at both queue lengths.',
      subjects: {
        's002-metrics': '2cb4979b247e5322836e39c0c64d690b73454a3256b81fb1d491c868baff364a'
      }
    }
  ],
  stages: [
    {
      id: 's005-baseline',
      role: 'baseline',
      model: 'GPT-6.2-Sol',
      status: 'sealed',
      artifacts: ['report.md', 'results.json']
    },
    {
      id: 's006-replication',
      role: 'replication',
      model: 'GPT-6.2-Sol',
      status: 'sealed',
      artifacts: ['report.md', 'results.json']
    },
    {
      id: 's007-baseline_analysis',
      role: 'baseline_analysis',
      model: 'GPT-6.2-Astra',
      status: 'sealed',
      artifacts: ['report.md']
    }
  ]
}

export const frozenSource: AiInfraRun = {
  ...baseline,
  id: '105dcd0d-dcd6-43f2-841f-9f439f4b078b',
  template: 'fcfs',
  designRoute: 'single',
  opusProvider: 'claude',
  canForkBaseline: true,
  baselineFamilyKey: 'fixture-fcfs-family'
}
export const g2Fork: AiInfraRun = {
  ...frozenSource,
  id: '53254865-107b-45c9-b598-1c7e80e95838',
  goal: 'Reduce queue delay under mixed request lengths.',
  decisions: [],
  gate: {
    id: 'G2',
    token: 'fixture-fork-g2',
    choices: ['develop', 'amend_criteria', 'stop'],
    currentCriteria: 'Preserve exact request order at both queue lengths.'
  },
  forkedFrom: {
    sourceRun: 'native-baseline-run',
    parentRunId: frozenSource.id,
    rootRunId: frozenSource.id
  },
  stages: frozenSource.stages.slice(0, 2).map((stage) => ({ ...stage, imported: true }))
}
export const verifiedFork: AiInfraRun = {
  ...g2Fork,
  phase: 'G3',
  status: 'completed',
  gate: undefined,
  hasVariantComparison: true,
  stages: [
    ...g2Fork.stages,
    {
      id: 's012-candidate_verification',
      role: 'candidate_verification',
      model: 'GPT-6.2-Sol',
      status: 'sealed',
      dispatchId: 'fixture-verification',
      artifacts: ['report.md', 'results.json']
    }
  ]
}

const fixtureApi: AiInfraApi = {
  list: async () => [verifiedFork, frozenSource],
  get: async (id) => (id === frozenSource.id ? frozenSource : verifiedFork),
  getDefaults: async () => null,
  getRunDraft: async () => ({
    goal: frozenSource.goal,
    template: 'fcfs',
    designRoute: 'single',
    opusProvider: 'claude'
  }),
  preflight: async () => ({
    ready: true,
    checks: [
      { agent: 'antigravity', model: 'gemini-4-neon', roleIds: ['gemini'], status: 'ready' },
      { agent: 'claude', model: 'opus', roleIds: ['opus'], status: 'ready' },
      { agent: 'codex', model: 'gpt-6.2-sol', roleIds: ['sol'], status: 'ready' },
      { agent: 'codex', model: 'gpt-6.2-astra', roleIds: ['astra'], status: 'ready' }
    ]
  }),
  create: async () => frozenSource,
  fork: async () => g2Fork,
  compareFamily: async () => ({
    baselineFamilyKey: 'fixture-fcfs-family',
    variantCount: 2,
    text: '# Baseline family comparison\n\nSource: pending\nCandidate: passed'
  }),
  advance: async () => verifiedFork,
  pause: async () => ({ ...g2Fork, status: 'paused' }),
  resume: async () => g2Fork,
  decide: async () => verifiedFork,
  distillLessons: async () => verifiedFork,
  readArtifact: async () => '# Variant comparison\n\nThe candidate passed independent validation.',
  readTaskContext: async () => ({ prompt: '', materials: [] }),
  readTaskMaterial: async () => '',
  readIsolatedChat: async () => ({ messages: [], nextCursor: null }),
  probe: async () => ({ hostname: 'gpu-lab', python: '3.12' })
}

export function FrozenBaselineRunFixture({ run }: { run: AiInfraRun }) {
  return (
    <div className="bg-background p-4 text-foreground">
      <AiInfraRunDetail
        run={run}
        api={fixtureApi}
        busy={false}
        parentRunExists
        comparableFamilyRuns={[run, run.id === frozenSource.id ? verifiedFork : frozenSource]}
        onFork={fixtureApi.fork}
        onSelectRun={() => {}}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  )
}
