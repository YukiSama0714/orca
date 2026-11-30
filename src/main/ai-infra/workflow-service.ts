import { randomUUID } from 'node:crypto'
import {
  aiInfraRun,
  type AiInfraCreate,
  type AiInfraDecision,
  type AiInfraFork,
  type AiInfraRun
} from '../../shared/ai-infra/workflow'
import { errorMessage } from '../../shared/errors/error-message'
import { resolveContainedProfileDirectory } from './profile-file-store'
import {
  freezeWorkflowDecisionProtocol,
  syncWorkflowOfflineAssessment
} from './workflow-evaluation-sync'
import { freezeStrictPair, isStrictPairPlatformSupported } from './strict-pair-config'
import {
  readWorkflowAdmissionRecord,
  type BoundFork,
  type WorkflowAdmission
} from './workflow-admission-record'
import { admitWorkflow } from './workflow-entry-store'
import { runWithWorkflowCoordinator } from './workflow-coordinator'
import { engine, runIds, runSegments } from './workflow-engine'
import { bindFork, executeFork, prepareFork, StaleForkError } from './workflow-fork-admission'
import {
  clearWorkflowTimer,
  resumeWorkflowStartupMonitor,
  scheduleWorkflowPoll
} from './workflow-poll-scheduler'
import {
  assertRunIdentity,
  currentView,
  initializingView,
  markRecoveryRequired,
  persistBlockedRecovery,
  readCachedView,
  recoverView,
  reportedView,
  terminalAdmissionView,
  trySaveView
} from './workflow-run-view'

export { compareFamilyWorkflow } from './workflow-engine'
export { stopWorkflowPollMonitor as stopWorkflowMonitor } from './workflow-poll-scheduler'

const inFlightTail = new Map<string, Promise<unknown>>()
const inFlightAdvance = new Map<string, Promise<AiInfraRun>>()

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

function schedule(run: AiInfraRun, delayMs?: number) {
  scheduleWorkflowPoll(run, advanceWorkflow, delayMs)
}

export function resumeWorkflowMonitor() {
  return resumeWorkflowStartupMonitor(queueOperation)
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
    return updateWorkflowView(id, admission, 'create', spec).catch(async (error: unknown) => {
      const initial = initializingView(id, input, spec.executionTarget?.destination ?? 'local')
      await trySaveView(id, markRecoveryRequired(initial, errorMessage(error)))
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
        return await persistBlockedRecovery(id, recovered, message)
      } catch {
        return persistBlockedRecovery(id, initial, message)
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
    clearWorkflowTimer(record.id)
    return reply.run
  }
  return publishRun(record.id, { kind: 'fork', record }, reply.raw)
}

function initializeWorkflowRun(id: string, admission: WorkflowAdmission, delayMs?: number) {
  if (admission.kind === 'fork' && admission.record.state === 'bound') {
    return publishFork(admission.record)
  }
  if (admission.kind === 'creation') {
    return updateWorkflowView(id, admission, 'create', admission.raw, delayMs)
  }
  throw new Error('The AI Infra run has no initialization request.')
}

export function advanceWorkflow(id: string): Promise<AiInfraRun> {
  const inflight = inFlightAdvance.get(id)
  if (inflight) {
    return inflight
  }
  const work = queueOperation(id, async () => {
    const admission = await readWorkflowAdmissionRecord(id)
    const before = await currentView(id, admission)
    if (before.errorCode === 'stale_fork_source') {
      return before
    }
    try {
      return before.phase === 'initialize'
        ? await initializeWorkflowRun(id, admission)
        : await updateWorkflowView(id, admission, 'collect', undefined, undefined, before)
    } catch (error) {
      clearWorkflowTimer(id)
      await trySaveView(id, markRecoveryRequired(before, errorMessage(error)))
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
      clearWorkflowTimer(id)
    }
    const admission = await readWorkflowAdmissionRecord(id)
    return (
      terminalAdmissionView(admission) ??
      updateWorkflowView(id, admission, action, undefined, delayMs)
    )
  })
}

export function pauseWorkflow(id: string) {
  clearWorkflowTimer(id)
  return mutateRun(id, 'pause')
}

export function resumeWorkflow(id: string) {
  return queueMutation(id, async () => {
    const admission = await readWorkflowAdmissionRecord(id)
    const terminal = terminalAdmissionView(admission)
    if (terminal) {
      return terminal
    }
    const cached = await readCachedView(id)
    if (cached?.phase === 'initialize') {
      return initializeWorkflowRun(id, admission, 0)
    }
    try {
      return await updateWorkflowView(id, admission, 'resume', undefined, 0)
    } catch (error) {
      if (
        cached?.status === 'recovery_required' &&
        errorMessage(error).includes('only a paused workflow can be resumed')
      ) {
        return updateWorkflowView(id, admission, 'collect', undefined, 0, cached)
      }
      throw error
    }
  })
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
  const run = await updateWorkflowView(id, admission, 'decide', input)
  await freezeWorkflowDecisionProtocol(id, admission, input, run)
  return run
}

async function updateWorkflowView(
  id: string,
  admission: WorkflowAdmission,
  action: string,
  input?: unknown,
  delayMs?: number,
  before?: AiInfraRun
) {
  const raw = await runWithWorkflowCoordinator(id, admission, action, before, (env) =>
    engine(id, action, input, env ? { env } : undefined)
  )
  return publishRun(id, admission, raw, delayMs)
}

async function publishRun(
  id: string,
  admission: WorkflowAdmission,
  raw: unknown,
  delayMs?: number
) {
  const verified = assertRunIdentity(id, admission, aiInfraRun.parse(raw))
  const run = await syncWorkflowOfflineAssessment(id, verified)
  await trySaveView(id, run)
  schedule(run, delayMs)
  return run
}
