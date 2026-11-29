import { defineFixture } from '../../component-fixtures/component-fixture'
import { AiInfraRunDetail } from './AiInfraRunDetail'

export const recoveryRequiredRun = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          id: 'recovery-baseline',
          workspaceId: 'fixture-workspace',
          goal: 'Measure the latency cost of long requests in an FCFS queue.',
          location: 'gpu-lab',
          updatedAt: '2026-11-27T10:00:00Z',
          phase: 'baseline',
          status: 'recovery_required',
          recoveryRequired: true,
          recoveryReason:
            'Workflow was active when Orca restarted and was not relaunched automatically. Recover or resume it explicitly.',
          stages: [
            {
              id: 's005-baseline',
              role: 'baseline',
              model: 'GPT-6.2-Sol',
              status: 'running',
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

export const g1StructuredGate = defineFixture({
  width: 720,
  render: () => (
    <div className="bg-background p-6 text-foreground">
      <AiInfraRunDetail
        run={{
          id: 'g1-structured',
          workspaceId: 'fixture-workspace',
          goal: 'Measure the latency cost of long requests in an FCFS queue.',
          location: 'gpu-lab',
          updatedAt: '2026-11-27T10:00:00Z',
          phase: 'G1',
          status: 'awaiting_decision',
          gate: {
            id: 'G1',
            token: 'fixture-g1',
            choices: ['approve', 'revise', 'stop'],
            summary: 'Propose testing chunked prefill scheduling against FCFS on long-tail traffic.'
          },
          stages: [
            {
              id: 's002-metrics',
              role: 'metrics',
              model: 'GPT-6.2-Astra',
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
  ),
  interact: async (frame) => {
    const select = frame.querySelector('select')
    if (select) {
      select.value = 'approve'
      select.dispatchEvent(new Event('change', { bubbles: true }))
    }
    await new Promise(requestAnimationFrame)
    frame.querySelector<HTMLElement>('#infra-structured-gate')?.click()
  }
})
