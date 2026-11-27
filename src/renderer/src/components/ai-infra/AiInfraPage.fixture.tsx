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
