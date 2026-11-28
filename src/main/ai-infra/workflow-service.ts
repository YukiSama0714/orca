import { freezeStrictPair } from './strict-pair-config'
import { randomUUID } from 'node:crypto'
import { mkdir, readdir, readFile, realpath, rename, rm, writeFile } from 'node:fs/promises'
import { dirname, join } from 'node:path'
import { z } from 'zod'
import {
  activeWorkflowStages,
  aiInfraRun,
  aiInfraTaskContext,
  aiInfraIsolatedChatPage,
  type AiInfraCreate,
  type AiInfraDecision,
  type AiInfraRun
} from '../../shared/ai-infra/workflow'
import { errorMessage } from '../../shared/errors/error-message'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { CREATION_REQUEST_MAX_BYTES } from './profile-file-store'
import { bindWorkflowRun, prepareLocalCoordinator } from './workflow-coordinator'
import {
  publishWorkflowDraft,
  publishWorkspaceDefaults,
  reserveWorkspaceDefaultsOrder
} from './workflow-entry-store'
import { freezeExperimentTarget, projectNormalizedSsh } from './workflow-ssh'
import { runWorkflowProgram, workflowProfileDirectory } from './workflow-process'

const pending = new Map<string, Promise<AiInfraRun>>()
const timers = new Map<string, ReturnType<typeof setTimeout>>()
const reportFailures = new Map<string, string>()
const workflowText = lazyZodSchema(() => z.object({ text: z.string() }))
let quitting = false

function runDirectory(id: string) {
  return join(workflowProfileDirectory(), z.uuid().parse(id))
}

async function engine(id: string, action: string, input: unknown = {}) {
  return runWorkflowProgram('engine.py', ['--root', runDirectory(id), action], input)
}

function isMissing(error: unknown) {
  return error instanceof Error && 'code' in error && error.code === 'ENOENT'
}

async function runIds() {
  try {
    const files = await readdir(workflowProfileDirectory(), { withFileTypes: true })
    return files
      .filter((file) => file.isDirectory() && z.uuid().safeParse(file.name).success)
      .map((file) => file.name)
  } catch (error) {
    if (isMissing(error)) {
      return []
    }
    throw error
  }
}

async function saveView(run: AiInfraRun) {
  const view = join(runDirectory(run.id), 'view.json')
  const tmp = `${view}.${randomUUID()}`
  try {
    await writeFile(tmp, JSON.stringify(run), { mode: 0o600, flag: 'wx' })
    await rename(tmp, view)
  } finally {
    await rm(tmp, { force: true }).catch(() => {})
  }
}

async function cachedView(id: string) {
  try {
    return aiInfraRun.parse(JSON.parse(await readFile(join(runDirectory(id), 'view.json'), 'utf8')))
  } catch {
    return recoverView(id)
  }
}

function initializingView(
  id: string,
  { workspaceId, goal }: Pick<AiInfraRun, 'workspaceId' | 'goal'>,
  location: string
): AiInfraRun {
  return {
    id,
    workspaceId,
    goal,
    phase: 'initialize',
    status: 'running',
    updatedAt: new Date().toISOString(),
    location,
    stages: []
  }
}

async function recoverView(id: string): Promise<AiInfraRun> {
  try {
    return aiInfraRun.parse(await engine(id, 'status'))
  } catch {
    const spec = z
      .object({
        workspaceId: z.string(),
        goal: z.string(),
        executionTarget: z.object({ destination: z.string() }).optional()
      })
      .parse(JSON.parse(await readFile(join(runDirectory(id), 'creation.json'), 'utf8')))
    return initializingView(id, spec, spec.executionTarget?.destination ?? 'local')
  }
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
      void advanceWorkflow(run.id).catch((error: unknown) => {
        reportFailures.set(run.id, errorMessage(error))
      })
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
    try {
      const view = await recoverView(id)
      await saveView(view)
      schedule(view)
    } catch (error) {
      reportFailures.set(id, errorMessage(error))
    }
  }
}

export async function listWorkflows(workspaceId: string) {
  const ids = await runIds()
  const rows = await Promise.allSettled(ids.map(getWorkflow))
  return rows
    .flatMap((row, index) => {
      if (row.status === 'fulfilled') {
        return [row.value]
      }
      console.warn('[AI Infra] Could not read run', ids[index], row.reason)
      return []
    })
    .filter((row) => row.workspaceId === workspaceId)
    .sort((a, b) => b.updatedAt.localeCompare(a.updatedAt))
}

export async function getWorkflow(id: string): Promise<AiInfraRun> {
  const run = await cachedView(id)
  const error = reportFailures.get(id)
  return error ? { ...run, status: 'blocked', error } : run
}

export async function createWorkflow(input: AiInfraCreate) {
  const opusProvider = input.opusProvider ?? 'claude'
  const prepared = await prepareLocalCoordinator(input.workspaceId, opusProvider)
  const executionTarget = input.ssh ? await freezeExperimentTarget(input.ssh) : undefined
  const id = randomUUID()
  const parent = workflowProfileDirectory()
  await mkdir(parent, { recursive: true, mode: 0o700 })
  const canonicalProfileDir = dirname(await realpath(parent))
  const native = await bindWorkflowRun(prepared, input.goal)
  const template = input.template ?? 'vllm'
  const skipFacts = input.skipFacts === true ? true : undefined
  const spec = {
    id,
    workspace: prepared.workspace,
    workspaceId: input.workspaceId,
    goal: input.goal,
    facts: input.facts,
    opusProvider,
    opusModel: prepared.opusModel,
    template,
    designRoute: input.designRoute,
    executionTarget,
    skipFacts,
    ...native
  }
  const bytes = Buffer.from(JSON.stringify(spec))
  if (bytes.length > CREATION_REQUEST_MAX_BYTES) {
    throw new Error('The AI Infra run creation request exceeds its size limit.')
  }
  const directory = join(parent, id)
  await mkdir(directory, { mode: 0o700 })
  // The bound Run survives a failed Python initialization and can be retried without another coordinator.
  await writeFile(join(directory, 'creation.json'), bytes, { mode: 0o600, flag: 'wx' })
  const order = reserveWorkspaceDefaultsOrder(canonicalProfileDir, input.workspaceId)
  await saveView(initializingView(id, input, executionTarget?.destination ?? 'local')).catch(() => {
    console.warn('[AI Infra] Could not publish the initial run view.')
  })
  const draft = {
    opusProvider,
    template,
    designRoute: input.designRoute,
    skipFacts,
    ...(executionTarget ? { ssh: projectNormalizedSsh(executionTarget, input.ssh?.savedId) } : {})
  }
  await Promise.all([
    publishWorkflowDraft(canonicalProfileDir, id, draft),
    publishWorkspaceDefaults(canonicalProfileDir, input.workspaceId, order, draft)
  ])
  return advanceWorkflow(id)
}

export function advanceWorkflow(id: string): Promise<AiInfraRun> {
  const inflight = pending.get(id)
  if (inflight) {
    return inflight
  }
  const work = (async () => {
    const before = await cachedView(id)
    const initial = before.phase === 'initialize'
    const request: unknown = initial
      ? JSON.parse(await readFile(join(runDirectory(id), 'creation.json'), 'utf8'))
      : {}
    return updateWorkflowView(id, initial ? 'create' : 'collect', request)
  })().catch((error: unknown) => {
    reportFailures.set(id, errorMessage(error))
    throw error
  })
  return trackMutation(id, work)
}

function trackMutation(id: string, operation: Promise<AiInfraRun>) {
  const work = operation.finally(() => {
    if (pending.get(id) === work) {
      pending.delete(id)
    }
  })
  pending.set(id, work)
  return work
}

function queueMutation(id: string, operation: () => Promise<AiInfraRun>) {
  return trackMutation(id, (pending.get(id) ?? Promise.resolve()).then(operation))
}

export function pauseWorkflow(id: string) {
  clearTimer(id)
  return queueMutation(id, () => {
    clearTimer(id)
    return updateWorkflowView(id, 'pause')
  })
}

export function resumeWorkflow(id: string) {
  return queueMutation(id, () => updateWorkflowView(id, 'resume', undefined, 0))
}

export function decideWorkflow(id: string, input: AiInfraDecision) {
  return queueMutation(id, () => applyDecision(id, input))
}

export function distillWorkflowLessons(id: string) {
  return queueMutation(id, () => updateWorkflowView(id, 'meta-review'))
}

async function applyDecision(id: string, input: AiInfraDecision) {
  if (
    input.designRoute === 'strict' ||
    input.decision === 'retry' ||
    input.decision === 'approve' ||
    input.decision === 'develop'
  ) {
    const designRoute =
      input.designRoute ??
      (await cachedView(id)).designRoute ??
      z
        .object({ designRoute: z.string() })
        .parse(JSON.parse(await readFile(join(runDirectory(id), 'creation.json'), 'utf8')))
        .designRoute
    if (designRoute === 'strict' || input.gate === 'isolation') {
      await freezeStrictPair(
        runDirectory(id),
        input.gate === 'isolation' && input.decision === 'retry'
      )
    }
  }
  return updateWorkflowView(id, 'decide', input)
}

async function updateWorkflowView(id: string, action: string, input?: unknown, delayMs?: number) {
  const run = aiInfraRun.parse(await engine(id, action, input))
  await saveView(run)
  reportFailures.delete(id)
  schedule(run, delayMs)
  return run
}

export async function readWorkflowArtifact(id: string, stageId: string, name: string) {
  return workflowText.parse(await engine(id, 'artifact', { stageId, name })).text
}

export async function readWorkflowTaskContext(id: string, stageId: string) {
  return aiInfraTaskContext.parse(await engine(id, 'context', { stageId }))
}

export async function readWorkflowTaskMaterial(id: string, stageId: string, name: string) {
  return workflowText.parse(await engine(id, 'context-material', { stageId, name })).text
}

export async function readWorkflowIsolatedChat(id: string, stageId: string, cursor?: string) {
  return aiInfraIsolatedChatPage.parse(await engine(id, 'isolated-chat', { stageId, cursor }))
}
