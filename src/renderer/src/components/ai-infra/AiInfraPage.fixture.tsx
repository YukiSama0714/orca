import { defineFixture } from '../../component-fixtures/component-fixture'
import { AiInfraRunForm } from './AiInfraRunForm'
import { AiInfraRunDetail } from './AiInfraRunDetail'
import {
  discardEntryDraft,
  openClonedEntrySession,
  openFreshEntrySession
} from './ai-infra-entry-draft-store'
import type { AiInfraRun } from '../../../../shared/ai-infra/workflow'

export const newRun = defineFixture({
  width: 720,
  setup: () => {
    discardEntryDraft('fixture-workspace')
    openFreshEntrySession('fixture-workspace')
  },
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunForm workspaceId="fixture-workspace" />
    </div>
  )
})

export const newRunPreflightIssues = defineFixture({
  width: 720,
  setup: () => {
    openClonedEntrySession('fixture-preflight', {
      template: 'vllm',
      designRoute: 'strict',
      opusProvider: 'claude',
      skipFacts: true,
      goal: 'Measure the latency cost of long requests in an FCFS queue.',
      facts: 'Use the vLLM checkout in this workspace.'
    })
  },
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunForm
        workspaceId="fixture-preflight"
        initialPreflight={{
          ready: false,
          checks: [
            {
              agent: 'antigravity',
              model: 'gemini-4-neon',
              roleIds: ['gemini'],
              status: 'missing_model'
            },
            { agent: 'claude', model: 'opus', roleIds: ['opus'], status: 'ready' },
            { agent: 'codex', model: 'gpt-6.2-sol', roleIds: ['sol'], status: 'ready' },
            { agent: 'codex', model: 'gpt-6.2-astra', roleIds: ['astra'], status: 'ready' }
          ],
          strictPair: { status: 'invalid', reasonCode: 'invalid_schema' }
        }}
      />
    </div>
  )
})

const baseline: AiInfraRun = {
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

export const developmentDecision = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={baseline}
        busy={false}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  ),
  interact: (frame) => {
    const select = frame.querySelector('select')
    if (select) {
      select.value = 'amend_criteria'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    }
  }
})

export const deliveryDecision = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          ...baseline,
          phase: 'G3',
          hasExperimentLedger: true,
          gate: {
            id: 'G3',
            token: 'fixture-g3',
            choices: ['deliver', 'revise', 'revise_design', 'archive'],
            currentCriteria: baseline.gate?.currentCriteria,
            summary:
              'Code review approved candidate 70e052d929ef with no findings. All acceptance criteria met.',
            analysisStageId: 's015-candidate_verification'
          },
          stages: [
            ...baseline.stages,
            {
              id: 's015-candidate_verification',
              role: 'candidate_verification',
              model: 'gpt-6.2-sol',
              status: 'sealed',
              artifacts: ['report.md', 'delivery-summary.md']
            }
          ]
        }}
        busy={false}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  ),
  interact: async (frame) => {
    const select = frame.querySelector('select')
    if (select) {
      select.value = 'revise_design'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    }
    await new Promise(requestAnimationFrame)
    frame.querySelector<HTMLElement>('#infra-amend-criteria')?.click()
  }
})

export const parallelCandidateChecks = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          ...baseline,
          phase: 'candidate_checks',
          status: 'running',
          gate: undefined,
          stages: [
            {
              id: 's001-facts',
              role: 'facts',
              model: 'gemini-4-neon',
              status: 'sealed',
              artifacts: []
            },
            {
              id: 's014-code_review',
              role: 'code_review',
              model: 'gpt-6.2-astra',
              status: 'running',
              artifacts: [],
              wait: { kind: 'stalled', endedAt: Date.UTC(2026, 10, 27), stalled: true }
            },
            {
              id: 's015-candidate_verification',
              role: 'candidate_verification',
              model: 'gpt-6.2-sol',
              status: 'running',
              artifacts: [],
              wait: { kind: 'waiting_worker_receipt', endedAt: Date.UTC(2026, 10, 27) }
            }
          ]
        }}
        busy={false}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  )
})

export const pausedRun = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          id: 'paused-research',
          workspaceId: baseline.workspaceId,
          goal: baseline.goal,
          location: baseline.location,
          updatedAt: baseline.updatedAt,
          phase: 'research',
          status: 'paused',
          stages: [
            {
              id: 's001-research_codebase',
              role: 'research_codebase',
              model: 'gpt-6.2-sol',
              status: 'running',
              artifacts: []
            },
            {
              id: 's002-research_external',
              role: 'research_external',
              model: 'gemini-4-neon',
              status: 'ready',
              artifacts: []
            }
          ]
        }}
        busy={false}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  )
})

export const reviewBudget = defineFixture({
  width: 520,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          ...baseline,
          phase: 'review_budget',
          gate: {
            id: 'review_budget',
            token: 'fixture-review-budget',
            choices: ['revise', 'revise_design', 'amend_criteria', 'stop'],
            currentCriteria: baseline.gate?.currentCriteria,
            summary:
              'Both reviews found that cancelling a queued request can change request order. Update the design and verify.py to cover cancellation before the next implementation.',
            recommendation: 'revise_design',
            triageStageId: 's018-deadlock_triage'
          },
          decisions: [
            ...(baseline.decisions ?? []),
            { id: 'fixture-g2-accepted', gate: 'G2', decision: 'develop', note: '', subjects: {} }
          ],
          stages: [
            ...baseline.stages,
            {
              id: 's018-deadlock_triage',
              role: 'deadlock_triage',
              model: 'gemini-4-neon',
              status: 'sealed',
              artifacts: ['report.md', 'handoff.json']
            }
          ]
        }}
        busy={false}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  )
})

export const factsDiscussion = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          id: 'vllm-facts',
          workspaceId: 'fixture-workspace',
          location: 'local',
          goal: 'Find a vLLM experiment using scheduler PRs and OS scheduling mechanisms.',
          phase: 'facts',
          status: 'awaiting_decision',
          updatedAt: '2026-11-27T10:00:00Z',
          gate: {
            id: 'facts',
            token: 'fixture-facts',
            choices: ['confirm', 'clarify', 'stop'],
            draft:
              'The target is the vLLM checkout in this workspace.\nCPU experiments can run locally. The GPU budget is unknown.',
            questions: 'Should the first round prioritize topics that can be tested on a CPU?'
          },
          stages: [
            {
              id: 's001-facts',
              role: 'facts',
              model: 'Gemini 4-Neon',
              status: 'sealed',
              artifacts: ['report.md']
            }
          ]
        }}
        busy={false}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  )
})

export const stoppedRun = defineFixture({
  width: 520,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          ...baseline,
          status: 'stopped',
          phase: 'stop',
          gate: undefined,
          canDistillLessons: true,
          decisions: [
            ...(baseline.decisions ?? []),
            { id: 'fixture-g2-stop', gate: 'G2', decision: 'stop', note: '', subjects: {} }
          ]
        }}
        busy={false}
        onReuse={() => {}}
        onAdvance={() => {}}
        onPause={() => {}}
        onResume={() => {}}
        onDecide={() => {}}
        onDistillLessons={() => {}}
      />
    </div>
  )
})
