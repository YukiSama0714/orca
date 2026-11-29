import { lstat, readdir, rmdir, unlink } from 'node:fs/promises'
import { join } from 'node:path'
import { z } from 'zod'
import type { AiInfraFork } from '../../shared/ai-infra/workflow'
import { errorMessage } from '../../shared/errors/error-message'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { mainProcessState } from '../startup/main-process-state'
import {
  CREATION_REQUEST_MAX_BYTES,
  publishContainedDirectoryWithFile,
  resolveContainedProfileDirectory,
  writeContainedPrivateFile
} from './profile-file-store'
import {
  buildForkEnginePayload,
  forkCreationRecord,
  inspectedBaseline,
  readWorkflowAdmissionRecord,
  type BoundFork,
  type ForkCreationRecord
} from './workflow-admission-record'
import {
  bindWorkflowRun,
  prepareLocalCoordinator,
  retireCoordinatorTerminal,
  WorkflowBindError
} from './workflow-coordinator'
import { engine, isMissing, runSegments } from './workflow-engine'
import { workflowProfileDirectory } from './workflow-process'
import {
  reportFailures,
  staleView,
  statusReply,
  terminalAdmissionView,
  trySaveView
} from './workflow-run-view'

type PublishedDirectory = Awaited<ReturnType<typeof publishContainedDirectoryWithFile>>
type Retirement = Awaited<ReturnType<typeof retireCoordinatorTerminal>>
const forkFile = 'fork-creation.json'
const attemptFiles = new Set([forkFile, 'draft.json', 'view.json', 'workflow.sqlite'])
export class StaleForkError extends Error {}

const forkStaleReply = lazyZodSchema(() =>
  z.strictObject({ staleSnapshot: z.literal(true), error: z.string().min(1) })
)

async function writeForkRecord(record: ForkCreationRecord, expectedProfile?: string) {
  await writeContainedPrivateFile(
    runSegments(record.id),
    forkFile,
    Buffer.from(JSON.stringify(forkCreationRecord.parse(record))),
    CREATION_REQUEST_MAX_BYTES,
    { expectedProfile }
  )
}

async function ownedForkDirectory(id: string, published: PublishedDirectory) {
  const directory = await resolveContainedProfileDirectory(runSegments(id), {
    expectedProfile: published.profileCanonical
  })
  if (
    directory.canonical !== published.canonical ||
    (process.platform !== 'win32' &&
      (directory.stats.ino === 0n ||
        directory.stats.ino !== published.stats.ino ||
        directory.stats.dev !== published.stats.dev))
  ) {
    throw new Error('The fork attempt directory has changed.')
  }
  return directory
}

async function removeOwnedForkAttempt(id: string, published: PublishedDirectory) {
  try {
    const directory = await ownedForkDirectory(id, published)
    const admission = await readWorkflowAdmissionRecord(id, {
      expectedProfile: published.profileCanonical
    })
    if (admission.kind !== 'fork' || admission.record.id !== id) {
      return
    }
    const entries = await readdir(directory.path, { withFileTypes: true })
    if (entries.some((entry) => !entry.isFile() || !attemptFiles.has(entry.name))) {
      return
    }
    const db = entries.find((entry) => entry.name === 'workflow.sqlite')
    if (db && (await lstat(join(directory.path, db.name))).size !== 0) {
      const status = statusReply.parse(await engine(id, 'status', { allowUninitialized: true }))
      if (!('uninitialized' in status)) {
        return
      }
    }
    const remaining = await readdir(directory.path, { withFileTypes: true })
    if (
      remaining.some((entry) => !entry.isFile() || !attemptFiles.has(entry.name)) ||
      remaining.length !== entries.length
    ) {
      return
    }
    await ownedForkDirectory(id, published)
    for (const entry of remaining) {
      await unlink(join(directory.path, entry.name))
    }
    await rmdir(directory.path)
  } catch (error) {
    console.warn('[AI Infra] Preserving fork attempt during cleanup', id, error)
  }
}

async function recordBindFailure(
  id: string,
  published: PublishedDirectory,
  original: unknown,
  native: { terminal?: string; runId?: string },
  retirement?: Retirement
) {
  console.warn(
    '[AI Infra] Fork coordinator retirement is unconfirmed',
    id,
    native,
    retirement,
    original
  )
  try {
    await ownedForkDirectory(id, published)
    await writeContainedPrivateFile(
      runSegments(id),
      'fork-bind-diagnostic.json',
      Buffer.from(
        JSON.stringify({
          id,
          ...native,
          error: errorMessage(original),
          ptyStopVerdict: retirement?.close?.ptyStopVerdict,
          ptyKilled: retirement?.close?.ptyKilled,
          closeError: retirement?.error === undefined ? undefined : errorMessage(retirement.error)
        })
      ),
      CREATION_REQUEST_MAX_BYTES,
      { expectedProfile: published.profileCanonical }
    )
  } catch (error) {
    console.warn('[AI Infra] Could not save fork bind diagnostic', id, error)
  }
}

export async function prepareFork(input: AiInfraFork) {
  const sourceAdmission = await readWorkflowAdmissionRecord(input.sourceRunId)
  if (terminalAdmissionView(sourceAdmission)) {
    throw new Error('The source run has no frozen baseline.')
  }
  const baseline = inspectedBaseline.parse(await engine(input.sourceRunId, 'inspect-baseline'))
  if (
    baseline.id !== input.sourceRunId ||
    baseline.workspaceId !== input.workspaceId ||
    (sourceAdmission.kind !== 'missing' &&
      sourceAdmission.record.workspaceId !== undefined &&
      sourceAdmission.record.workspaceId !== baseline.workspaceId)
  ) {
    throw new Error('The source baseline belongs to a different run or workspace.')
  }
  const { runtime, ...preparedValues } = await prepareLocalCoordinator(
    input.workspaceId,
    input.opusProvider ?? baseline.opusProvider
  )
  return { baseline, runtime, preparedValues }
}

export async function bindFork(
  id: string,
  input: AiInfraFork,
  { baseline, runtime, preparedValues }: Awaited<ReturnType<typeof prepareFork>>
) {
  const pending = {
    ...baseline,
    id,
    sourceRunId: baseline.id,
    sourceGoal: baseline.goal,
    goal: input.goal ?? baseline.goal,
    workspace: preparedValues.workspace,
    opusModel: preparedValues.opusModel,
    designRoute: input.designRoute,
    opusProvider: input.opusProvider ?? baseline.opusProvider,
    updatedAt: new Date().toISOString(),
    state: 'pending_bind'
  } satisfies Extract<ForkCreationRecord, { state: 'pending_bind' }>
  const published = await publishContainedDirectoryWithFile(
    runSegments(id),
    forkFile,
    Buffer.from(JSON.stringify(forkCreationRecord.parse(pending))),
    CREATION_REQUEST_MAX_BYTES
  )
  let native: Awaited<ReturnType<typeof bindWorkflowRun>>
  try {
    native = await bindWorkflowRun({ runtime, ...preparedValues }, pending.goal)
  } catch (error) {
    const bind = error instanceof WorkflowBindError ? error : undefined
    const original = bind ? bind.cause : error
    await (bind?.spawnAttempted === false || bind?.retirement?.retired === true
      ? removeOwnedForkAttempt(id, published)
      : recordBindFailure(id, published, original, { terminal: bind?.terminal }, bind?.retirement))
    throw original
  }
  const bound: BoundFork = { ...pending, ...native, state: 'bound' }
  try {
    await writeForkRecord(bound, published.profileCanonical)
  } catch (error) {
    const retirement = await retireCoordinatorTerminal(runtime, native.terminal)
    await (retirement.retired
      ? removeOwnedForkAttempt(id, published)
      : recordBindFailure(id, published, error, native, retirement))
    throw error
  }
  return { bound, published }
}

export async function executeFork(
  record: BoundFork,
  runtime?: Parameters<typeof retireCoordinatorTerminal>[0],
  published?: PublishedDirectory
) {
  const { id } = record
  const sourceRoot = join(workflowProfileDirectory(), z.uuid().parse(record.sourceRunId))
  await resolveContainedProfileDirectory(runSegments(record.sourceRunId)).catch(
    (error: unknown) => {
      if (!isMissing(error)) {
        throw error
      }
    }
  )
  const raw = await engine(id, 'fork', buildForkEnginePayload(record, sourceRoot))
  const stale = forkStaleReply.safeParse(raw)
  if (!stale.success) {
    return { kind: 'engine', raw } as const
  }
  const saved = {
    ...record,
    state: 'stale_snapshot',
    error: stale.data.error,
    updatedAt: new Date().toISOString()
  } satisfies ForkCreationRecord
  await writeForkRecord(saved, published?.profileCanonical)
  const run = staleView(saved)
  reportFailures.delete(id)
  await trySaveView(id, run)
  const coordinator = runtime ?? mainProcessState.core.runtime
  const retirement = coordinator
    ? await retireCoordinatorTerminal(coordinator, record.terminal)
    : undefined
  if (published) {
    if (retirement?.retired) {
      await removeOwnedForkAttempt(id, published)
    }
    throw new StaleForkError(saved.error)
  }
  return { kind: 'stale', run } as const
}
