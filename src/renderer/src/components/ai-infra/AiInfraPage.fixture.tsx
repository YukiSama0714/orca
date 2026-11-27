import { defineFixture } from '../../component-fixtures/component-fixture'
import { AiInfraRunForm } from './AiInfraRunForm'
import { AiInfraRunDetail } from './AiInfraRunDetail'
import type { AiInfraRun } from '../../../../shared/ai-infra/workflow'

export const newRun = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunForm workspaceId="fixture-workspace" busy={false} onCreate={async () => {}} />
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
  gate: { id: 'G2', token: 'fixture-g2', choices: ['develop', 'supplement', 'stop'] },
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
    }
  ]
}

export const developmentDecision = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail run={baseline} busy={false} onAdvance={() => {}} onDecide={() => {}} />
    </div>
  )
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
            ...baseline.stages,
            {
              id: 's014-code_review',
              role: 'code_review',
              model: 'gpt-6.2-sol',
              status: 'running',
              artifacts: []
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
        onAdvance={() => {}}
        onDecide={() => {}}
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
        onAdvance={() => {}}
        onDecide={() => {}}
      />
    </div>
  )
})
