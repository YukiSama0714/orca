import { join } from 'node:path'
import { z } from 'zod'
import { aiInfraRun, type AiInfraRun } from '../../shared/ai-infra/workflow'
import { errorMessage } from '../../shared/errors/error-message'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { FileTooLargeError } from '../filesystem/local-file-io/local-regular-file-read'
import { AtomicSnapshotWriter } from '../persistence/atomic-snapshot-writer'
import { requireUnchanged, verifyContainedDirectory } from './contained-profile-directory'
import { attachPersistedOfflineAssessment } from './workflow-evaluation-sync'
import { readContainedPrivateFile, WORKFLOW_VIEW_MAX_BYTES } from './profile-file-store'
import type { ForkCreationRecord, WorkflowAdmission } from './workflow-admission-record'
import { engine, runSegments } from './workflow-engine'

const staleViews = new Set<string>()
const savedInThisProcess = new Set<string>()
const viewWriters = new Map<string, AtomicSnapshotWriter>()

export const RESTART_RECOVERY_REASON =
  'Workflow was active when Orca restarted and was not relaunched automatically. Recover or resume it explicitly.'

export const statusReply = lazyZodSchema(() =>
  z.union([aiInfraRun, z.strictObject({ uninitialized: z.literal(true) })])
)
const rollbackReply = lazyZodSchema(() => z.strictObject({ needsRollback: z.literal(true) }))

function viewWriterFor(viewPath: string): AtomicSnapshotWriter {
  let writer = viewWriters.get(viewPath)
  if (!writer) {
    writer = new AtomicSnapshotWriter(() => viewPath, {
      fileMode: 0o600,
      directoryMode: 0o700
    })
    viewWriters.set(viewPath, writer)
  }
  return writer
}

export function closeWorkflowViewWriters() {
  for (const writer of viewWriters.values()) {
    writer.close()
  }
  viewWriters.clear()
}

export function assertRunIdentity(id: string, admission: WorkflowAdmission, run: AiInfraRun) {
  const workspaceId = admission.kind === 'missing' ? undefined : admission.record.workspaceId
  if (run.id !== id || (workspaceId !== undefined && run.workspaceId !== workspaceId)) {
    throw new Error('The AI Infra run response has a different identity.')
  }
  return run
}

export async function trySaveView(id: string, run: AiInfraRun) {
  try {
    const serialized = JSON.stringify(run)
    if (Buffer.byteLength(serialized, 'utf8') > WORKFLOW_VIEW_MAX_BYTES) {
      throw new FileTooLargeError('AI Infra file exceeds its size limit.')
    }
    const dir = await verifyContainedDirectory(runSegments(id), true, {})
    const viewPath = join(dir.path, 'view.json')
    await requireUnchanged(dir.stamps)
    await viewWriterFor(viewPath).write(() => serialized)
    await requireUnchanged(dir.stamps)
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

export function markRecoveryRequired(run: AiInfraRun, reason: string): AiInfraRun {
  return {
    ...run,
    status: 'recovery_required',
    recoveryRequired: true,
    recoveryReason: reason,
    updatedAt: new Date().toISOString()
  }
}

export async function persistBlockedRecovery(
  id: string,
  base: AiInfraRun,
  message: string
): Promise<AiInfraRun> {
  const halted: AiInfraRun = {
    ...base,
    status: 'blocked',
    error: message,
    recoveryRequired: true,
    recoveryReason: message
  }
  await trySaveView(id, halted)
  return halted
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

export async function readCachedView(id: string): Promise<AiInfraRun | undefined> {
  const cached = await readContainedPrivateFile(
    runSegments(id),
    'view.json',
    WORKFLOW_VIEW_MAX_BYTES
  )
  return cached.kind === 'ready' ? parseCachedView(cached.bytes) : undefined
}

export async function recoverView(
  id: string,
  admission: WorkflowAdmission,
  options: { save?: boolean } = {}
): Promise<AiInfraRun> {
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
  const hydrated = await attachPersistedOfflineAssessment(id, run)
  if (options.save !== false) {
    await trySaveView(id, hydrated)
  }
  return hydrated
}

// Startup recovery never schedules background execution; active runs halt in recovery_required.
export async function recoverStartupView(id: string, admission: WorkflowAdmission): Promise<void> {
  const terminal = terminalAdmissionView(admission)
  if (terminal) {
    return
  }
  const existing = await readCachedView(id)
  try {
    const recovered = await recoverView(id, admission, { save: false })
    const preservedReason =
      existing &&
      (existing.status === 'recovery_required' || existing.recoveryRequired) &&
      existing.recoveryReason
        ? existing.recoveryReason
        : undefined
    const next =
      recovered.status === 'running' || recovered.status === 'recovery_required'
        ? markRecoveryRequired(
            recovered,
            preservedReason ?? recovered.recoveryReason ?? RESTART_RECOVERY_REASON
          )
        : recovered
    await trySaveView(id, next)
  } catch (error) {
    if (existing) {
      assertRunIdentity(id, admission, existing)
      await trySaveView(id, markRecoveryRequired(existing, errorMessage(error)))
    } else {
      console.warn('[AI Infra] Could not inspect run during startup recovery', id, error)
    }
  }
}

export async function currentView(id: string, admission: WorkflowAdmission) {
  const terminal = terminalAdmissionView(admission)
  if (terminal) {
    return terminal
  }
  if (!staleViews.has(id)) {
    const run = await readCachedView(id)
    if (run) {
      if (run.status === 'recovery_required' || run.recoveryRequired) {
        return assertRunIdentity(id, admission, run)
      }
      if (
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
  return currentView(id, admission)
}
