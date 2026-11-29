import { z } from 'zod'
import { aiInfraRun, type AiInfraRun } from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import {
  readContainedPrivateFile,
  WORKFLOW_VIEW_MAX_BYTES,
  writeContainedPrivateFile
} from './profile-file-store'
import type { ForkCreationRecord, WorkflowAdmission } from './workflow-admission-record'
import { engine, runSegments } from './workflow-engine'

const staleViews = new Set<string>()
const savedInThisProcess = new Set<string>()
export const reportFailures = new Map<string, string>()

export const statusReply = lazyZodSchema(() =>
  z.union([aiInfraRun, z.strictObject({ uninitialized: z.literal(true) })])
)
const rollbackReply = lazyZodSchema(() => z.strictObject({ needsRollback: z.literal(true) }))

export function assertRunIdentity(id: string, admission: WorkflowAdmission, run: AiInfraRun) {
  const workspaceId = admission.kind === 'missing' ? undefined : admission.record.workspaceId
  if (run.id !== id || (workspaceId !== undefined && run.workspaceId !== workspaceId)) {
    throw new Error('The AI Infra run response has a different identity.')
  }
  return run
}

export async function trySaveView(id: string, run: AiInfraRun) {
  try {
    await writeContainedPrivateFile(
      runSegments(id),
      'view.json',
      Buffer.from(JSON.stringify(run)),
      WORKFLOW_VIEW_MAX_BYTES
    )
    staleViews.delete(id)
    savedInThisProcess.add(id)
  } catch (error) {
    staleViews.add(id)
    console.warn('[AI Infra] Could not save run view', id, error)
  }
}

export function initializingView(
  id: string,
  { workspaceId, goal }: Pick<AiInfraRun, 'workspaceId' | 'goal'>,
  location: string,
  updatedAt = new Date().toISOString()
): AiInfraRun {
  return {
    id,
    workspaceId,
    goal,
    phase: 'initialize',
    status: 'running',
    updatedAt,
    location,
    stages: []
  }
}

export function staleView(
  record: Extract<ForkCreationRecord, { state: 'stale_snapshot' }>
): AiInfraRun {
  return {
    ...initializingView(record.id, record, record.location, record.updatedAt),
    phase: 'stale_snapshot',
    status: 'blocked',
    errorCode: 'stale_fork_source',
    staleForkSourceRunId: record.sourceRunId,
    error: record.error
  }
}

export function terminalAdmissionView(admission: WorkflowAdmission) {
  if (admission.kind === 'fork') {
    if (admission.record.state === 'pending_bind') {
      throw new Error('The AI Infra fork did not finish binding its coordinator.')
    }
    if (admission.record.state === 'stale_snapshot') {
      return staleView(admission.record)
    }
  }
  return undefined
}

async function readStatus(id: string) {
  const reply = await engine(id, 'status', { allowUninitialized: true })
  return statusReply.parse(
    rollbackReply.safeParse(reply).success ? await engine(id, 'recover-status') : reply
  )
}

export async function recoverView(id: string, admission: WorkflowAdmission): Promise<AiInfraRun> {
  const terminal = terminalAdmissionView(admission)
  if (terminal) {
    return terminal
  }
  const reply = await readStatus(id)
  let run: AiInfraRun
  if ('uninitialized' in reply) {
    if (admission.kind === 'missing' || admission.record.workspaceId === undefined) {
      throw new Error('The AI Infra run was not initialized and has no valid admission.')
    }
    const { workspaceId, goal } = admission.record
    const location =
      admission.kind === 'fork'
        ? admission.record.location
        : (admission.record.executionTarget?.destination ?? 'local')
    run = initializingView(id, { workspaceId, goal }, location)
  } else {
    run = reply
  }
  assertRunIdentity(id, admission, run)
  if (!('uninitialized' in reply)) {
    reportFailures.delete(id)
  }
  await trySaveView(id, run)
  return run
}

export async function currentView(id: string, admission: WorkflowAdmission) {
  const terminal = terminalAdmissionView(admission)
  if (terminal) {
    return terminal
  }
  if (!staleViews.has(id)) {
    const cached = await readContainedPrivateFile(
      runSegments(id),
      'view.json',
      WORKFLOW_VIEW_MAX_BYTES
    )
    if (cached.kind === 'ready') {
      const run = parseCachedView(cached.bytes)
      if (
        run &&
        run.phase !== 'initialize' &&
        (run.canForkBaseline !== undefined || savedInThisProcess.has(id))
      ) {
        return assertRunIdentity(id, admission, run)
      }
    }
  }
  return recoverView(id, admission)
}

function parseCachedView(bytes: Buffer) {
  try {
    return aiInfraRun.parse(JSON.parse(bytes.toString('utf8')))
  } catch {
    return undefined
  }
}

export async function reportedView(id: string, admission: WorkflowAdmission): Promise<AiInfraRun> {
  const run = await currentView(id, admission)
  const error = reportFailures.get(id)
  return error && !run.errorCode ? { ...run, status: 'blocked', error } : run
}
