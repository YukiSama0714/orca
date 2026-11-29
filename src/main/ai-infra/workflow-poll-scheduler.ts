import { activeWorkflowStages, type AiInfraRun } from '../../shared/ai-infra/workflow'
import { readWorkflowAdmissionRecord } from './workflow-admission-record'
import { runIds } from './workflow-engine'
import { closeWorkflowViewWriters, recoverStartupView } from './workflow-run-view'

const timers = new Map<string, ReturnType<typeof setTimeout>>()
const warnedPending = new Set<string>()
let quitting = false

export function clearWorkflowTimer(id: string): void {
  clearTimeout(timers.get(id))
  timers.delete(id)
}

export function scheduleWorkflowPoll(
  run: AiInfraRun,
  onTick: (id: string) => Promise<unknown>,
  delayMs?: number
): void {
  if (run.status !== 'running' || quitting || timers.has(run.id)) {
    return
  }
  const active = activeWorkflowStages(run)
  const pollingReceiptsOnly = active.length > 0 && active.every((stage) => stage.wait)
  const timer = setTimeout(
    () => {
      timers.delete(run.id)
      void onTick(run.id).catch((error: unknown) => {
        console.warn('[AI Infra] Background poll failed; recovery required', run.id, error)
      })
    },
    delayMs ?? (pollingReceiptsOnly ? 30_000 : 5000)
  )
  timer.unref()
  timers.set(run.id, timer)
}

export function stopWorkflowPollMonitor(): void {
  quitting = true
  for (const timer of timers.values()) {
    clearTimeout(timer)
  }
  timers.clear()
  closeWorkflowViewWriters()
}

export async function resumeWorkflowStartupMonitor(
  queueOperation: <T>(id: string, operation: () => Promise<T>) => Promise<T>
): Promise<void> {
  if (quitting) {
    return
  }
  for (const id of await runIds()) {
    if (quitting) {
      return
    }
    await queueOperation(id, async () => {
      if (quitting) {
        return
      }
      try {
        const admission = await readWorkflowAdmissionRecord(id)
        if (admission.kind === 'fork' && admission.record.state === 'pending_bind') {
          if (!warnedPending.has(id)) {
            warnedPending.add(id)
            console.warn('[AI Infra] Preserving a fork with an interrupted coordinator bind', id)
          }
          return
        }
        await recoverStartupView(id, admission)
      } catch (error) {
        console.warn('[AI Infra] Could not inspect run during startup recovery', id, error)
      }
    })
  }
}
