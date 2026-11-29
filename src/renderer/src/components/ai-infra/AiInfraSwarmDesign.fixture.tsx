import { defineFixture } from '../../component-fixtures/component-fixture'
import { baseline } from './AiInfraFrozenBaselineFixture'
import { AiInfraRunDetail } from './AiInfraRunDetail'
import { AiInfraRunForm } from './AiInfraRunForm'
import { openClonedEntrySession } from './ai-infra-entry-draft-store'

export const swarmRunForm = defineFixture({
  width: 720,
  setup: () => {
    openClonedEntrySession('fixture-swarm', {
      template: 'vllm',
      designRoute: 'single',
      opusProvider: 'antigravity_swarm',
      skipFacts: true,
      goal: 'Evaluate chunked prefill scheduling impact on tail TTFT.',
      facts: 'Use the local vLLM checkout.'
    })
  },
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunForm
        workspaceId="fixture-swarm"
        initialPreflight={{
          ready: true,
          checks: [
            {
              agent: 'antigravity',
              model: 'gemini-4-neon',
              roleIds: ['gemini', 'opus'],
              status: 'ready'
            },
            { agent: 'codex', model: 'gpt-6.2-astra', roleIds: ['astra'], status: 'ready' },
            { agent: 'codex', model: 'gpt-6.2-sol', roleIds: ['sol'], status: 'ready' }
          ]
        }}
      />
    </div>
  )
})

export const swarmDesignRun = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          ...baseline,
          status: 'running',
          phase: 'plan',
          gate: undefined,
          opusProvider: 'antigravity_swarm',
          stages: [
            {
              id: 's003-plan',
              role: 'plan',
              provider: 'antigravity',
              model: 'gemini-4-neon',
              designSwarm: true,
              status: 'running',
              artifacts: []
            },
            ...baseline.stages.slice(0, 1)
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
