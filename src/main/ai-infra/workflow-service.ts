import { randomUUID } from 'node:crypto'
import {
  activeWorkflowStages,
  aiInfraRun,
  type AiInfraCreate,
  type AiInfraDecision,
  type AiInfraFork,
  type AiInfraRun
} from '../../shared/ai-infra/workflow'
import { errorMessage } from '../../shared/errors/error-message'
import { resolveContainedProfileDirectory } from './profile-file-store'
import { freezeStrictPair, isStrictPairPlatformSupported } from './strict-pair-config'
import {
  readWorkflowAdmissionRecord,
  type BoundFork,
  type WorkflowAdmission
} from './workflow-admission-record'
import { admitWorkflow } from './workflow-entry-store'
import { engine, runIds, runSegments } from './workflow-engine'
import { bindFork, executeFork, prepareFork, StaleForkError } from './workflow-fork-admission'
import {
  assertRunIdentity,
  currentView,
  initializingView,
  recoverView,
  reportedView,
  reportFailures,
  terminalAdmissionView,
  trySaveView
} from './workflow-run-view'

export { compareFamilyWorkflow } from './workflow-engine'

const inFlightTail = new Map<string, Promise<unknown>>()
const inFlightAdvance = new Map<string, Promise<AiInfraRun>>()
const timers = new Map<string, ReturnType<typeof setTimeout>>()

const warnedPending = new Set<string>()
let quitting = false

function queueOperation<T>(id: string, operation: () => Promise<T>): Promise<T> {
  const tail = inFlightTail.get(id) ?? Promise.resolve()
  const queued = tail.then(operation, operation).finally(() => {
    if (inFlightTail.get(id) === queued) {
      inFlightTail.delete(id)
    }
  })
  inFlightTail.set(id, queued)
  return queued
}

function queueMutation(id: string, operation: () => Promise<AiInfraRun>) {
  inFlightAdvance.delete(id)
  return queueOperation(id, operation)
}

function clearTimer(id: string) {
  clearTimeout(timers.get(id))
  timers.delete(id)
}

function schedule(run: AiInfraRun, delayMs?: number) {
  if (run.status !== 'running' || quitting || timers.has(run.id)) {
    return
  }
  const active = activeWorkflowStages(run)
  const pollingReceiptsOnly = active.length > 0 && active.every((stage) => stage.wait)
  const timer = setTimeout(
    () => {
      timers.delete(run.id)
      void advanceWorkflow(run.id).catch(() => {})
    },
    delayMs ?? (pollingReceiptsOnly ? 30_000 : 5000)
  )
  timer.unref()
  timers.set(run.id, timer)
}

export function stopWorkflowMonitor() {
  quitting = true
  for (const timer of timers.values()) {
    clearTimeout(timer)
  }
  timers.clear()
}

export async function resumeWorkflowMonitor() {
  for (const id of await runIds()) {
    await queueOperation(id, async () => {
      try {
        const admission = await readWorkflowAdmissionRecord(id)
        if (admission.kind === 'fork' && admission.record.state === 'pending_bind') {
          if (!warnedPending.has(id)) {
            warnedPending.add(id)
            console.warn('[AI Infra] Preserving a fork with an interrupted coordinator bind', id)
          }
          return
        }
        schedule(await recoverView(id, admission))
      } catch (error) {
        reportFailures.set(id, errorMessage(error))
      }
    })
  }
}

export async function listWorkflows(workspaceId: string) {
  const ids = await runIds()
  const rows = await Promise.allSettled(
    ids.map((id) =>
      queueOperation(id, async () => {
        const admission = await readWorkflowAdmissionRecord(id)
        if (admission.kind === 'fork' && admission.record.state === 'pending_bind') {
          return undefined
        }
        if (
          admission.kind !== 'missing' &&
          admission.record.workspaceId !== undefined &&
          admission.record.workspaceId !== workspaceId
        ) {
          return undefined
        }
        return reportedView(id, admission)
      })
    )
  )
  return rows
    .flatMap((row, index) => {
      if (row.status === 'fulfilled') {
        return row.value ? [row.value] : []
      }
      console.warn('[AI Infra] Could not read run', ids[index], row.reason)
      return []
    })
    .filter((row) => row.workspaceId === workspaceId)
    .sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))
}

export function getWorkflow(id: string): Promise<AiInfraRun> {
  return queueOperation(id, async () => reportedView(id, await readWorkflowAdmissionRecord(id)))
}

export function createWorkflow(input: AiInfraCreate) {
  const id = randomUUID()
  return queueMutation(id, async () => {
    const { admission, spec } = await admitWorkflow(id, input)
    return updateWorkflowView(id, admission, 'create', spec).catch((error: unknown) => {
      reportFailures.set(id, errorMessage(error))
      throw error
    })
  })
}

export async function forkWorkflow(input: AiInfraFork) {
  const prepared = await prepareFork(input)
  const id = randomUUID()
  return queueMutation(id, async () => {
    const { bound, published } = await bindFork(id, input, prepared)
    const initial = initializingView(id, bound, bound.location, bound.updatedAt)
    await trySaveView(id, initial)
    try {
      return await publishFork(bound, { bound, published, runtime: prepared.runtime })
    } catch (error: unknown) {
      if (error instanceof StaleForkError) {
        throw error
      }
      const message = errorMessage(error)
      const admission: WorkflowAdmission = { kind: 'fork', record: bound }
      try {
        const recovered = await recoverView(id, admission)
        if (recovered.phase !== 'initialize') {
          schedule(recovered)
          return recovered
        }
        reportFailures.set(id, message)
        return { ...recovered, status: 'blocked', error: message }
      } catch {
        reportFailures.set(id, message)
        return { ...initial, status: 'blocked', error: message }
      }
    }
  })
}

async function publishFork(
  record: BoundFork,
  attempt?: Awaited<ReturnType<typeof bindFork>> & {
    runtime: Awaited<ReturnType<typeof prepareFork>>['runtime']
  }
) {
  const reply = await executeFork(record, attempt?.runtime, attempt?.published)
  if (reply.kind === 'stale') {
    clearTimer(record.id)
    return reply.run
  }
  return publishRun(record.id, { kind: 'fork', record }, reply.raw)
}

export function advanceWorkflow(id: string): Promise<AiInfraRun> {
  const inflight = inFlightAdvance.get(id)
  if (inflight) {
    return inflight
  }
  const work = queueOperation(id, async () => {
    try {
      const admission = await readWorkflowAdmissionRecord(id)
      const before = await currentView(id, admission)
      if (before.errorCode === 'stale_fork_source') {
        return before
      }
      if (before.phase === 'initialize') {
        if (admission.kind === 'fork' && admission.record.state === 'bound') {
          return await publishFork(admission.record)
        }
        if (admission.kind === 'creation') {
          return await updateWorkflowView(id, admission, 'create', admission.raw)
        }
        throw new Error('The AI Infra run has no initialization request.')
      }
      return await updateWorkflowView(id, admission, 'collect')
    } catch (error) {
      reportFailures.set(id, errorMessage(error))
      throw error
    }
  }).finally(() => {
    if (inFlightAdvance.get(id) === work) {
      inFlightAdvance.delete(id)
    }
  })
  inFlightAdvance.set(id, work)
  return work
}

function mutateRun(id: string, action: string, delayMs?: number) {
  return queueMutation(id, async () => {
    if (action === 'pause') {
      clearTimer(id)
    }
    const admission = await readWorkflowAdmissionRecord(id)
    return (
      terminalAdmissionView(admission) ??
      updateWorkflowView(id, admission, action, undefined, delayMs)
    )
  })
}

export function pauseWorkflow(id: string) {
  clearTimer(id)
  return mutateRun(id, 'pause')
}

export function resumeWorkflow(id: string) {
  return mutateRun(id, 'resume', 0)
}

export function decideWorkflow(id: string, input: AiInfraDecision) {
  return queueMutation(id, () => applyDecision(id, input))
}

export function distillWorkflowLessons(id: string) {
  return mutateRun(id, 'meta-review')
}

async function applyDecision(id: string, input: AiInfraDecision) {
  const admission = await readWorkflowAdmissionRecord(id)
  const terminal = terminalAdmissionView(admission)
  if (terminal) {
    return terminal
  }
  if (
    isStrictPairPlatformSupported() &&
    (input.designRoute === 'strict' ||
      input.decision === 'retry' ||
      input.decision === 'approve' ||
      input.decision === 'develop')
  ) {
    const live = await recoverView(id, admission)
    if (live.gate?.token === input.token && live.gate.id === input.gate) {
      const designRoute =
        input.designRoute ??
        live.designRoute ??
        (admission.kind === 'missing' ? undefined : admission.record.designRoute)
      if (designRoute === 'strict' || input.gate === 'isolation') {
        const directory = await resolveContainedProfileDirectory(runSegments(id))
        await freezeStrictPair(
          directory.path,
          input.gate === 'isolation' && input.decision === 'retry'
        )
      }
    }
  }
  return updateWorkflowView(id, admission, 'decide', input)
}

async function updateWorkflowView(
  id: string,
  admission: WorkflowAdmission,
  action: string,
  input?: unknown,
  delayMs?: number
) {
  return publishRun(id, admission, await engine(id, action, input), delayMs)
}

async function publishRun(
  id: string,
  admission: WorkflowAdmission,
  raw: unknown,
  delayMs?: number
) {
  const run = assertRunIdentity(id, admission, aiInfraRun.parse(raw))
  reportFailures.delete(id)
  await trySaveView(id, run)
  schedule(run, delayMs)
  return run
}
