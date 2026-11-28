import { freezeStrictPair } from './strict-pair-config'
import { randomUUID } from 'node:crypto'
import { mkdir, readdir, readFile, rename, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { z } from 'zod'
import {
  aiInfraRun,
  aiInfraTaskContext,
  aiInfraIsolatedChatPage,
  type AiInfraCreate,
  type AiInfraDecision,
  type AiInfraRun
} from '../../shared/ai-infra/workflow'
import { bindWorkflowRun, prepareLocalCoordinator } from './workflow-coordinator'
import { freezeExperimentTarget } from './workflow-ssh'
import { runWorkflowProgram, workflowProfileDirectory } from './workflow-process'

const pending = new Map<string, Promise<AiInfraRun>>()
const timers = new Map<string, ReturnType<typeof setTimeout>>()
const reportFailures = new Map<string, string>()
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
  await writeFile(tmp, JSON.stringify(run), { mode: 0o600, flag: 'wx' })
  await rename(tmp, view)
  return run
}

async function cachedView(id: string) {
  try {
    return aiInfraRun.parse(JSON.parse(await readFile(join(runDirectory(id), 'view.json'), 'utf8')))
  } catch {
    return recoverView(id)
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
    return {
      id,
      workspaceId: spec.workspaceId,
      goal: spec.goal,
      phase: 'initialize',
      status: 'running',
      updatedAt: new Date().toISOString(),
      location: spec.executionTarget?.destination ?? 'local',
      stages: []
    }
  }
}

function schedule(run: AiInfraRun) {
  if (run.status !== 'running' || quitting || timers.has(run.id)) {
    return
  }
  const active = run.stages.filter(
    (stage) =>
      (stage.status === 'ready' || stage.status === 'running') &&
      (run.phase !== 'meta_review' || stage.role === 'meta_review')
  )
  const pollingReceiptsOnly = active.length > 0 && active.every((stage) => stage.wait)
  const timer = setTimeout(
    () => {
      timers.delete(run.id)
      void advanceWorkflow(run.id).catch((e: unknown) => {
        reportFailures.set(run.id, e instanceof Error ? e.message : String(e))
      })
    },
    pollingReceiptsOnly ? 30_000 : 5000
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
      reportFailures.set(id, error instanceof Error ? error.message : String(error))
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
  const prepared = await prepareLocalCoordinator(input.workspaceId, input.opusProvider ?? 'claude')
  const executionTarget = input.ssh ? await freezeExperimentTarget(input.ssh) : undefined
  const id = randomUUID()
  const parent = workflowProfileDirectory()
  await mkdir(parent, { recursive: true, mode: 0o700 })
  const native = await bindWorkflowRun(prepared, input.goal)
  const spec = {
    id,
    workspace: prepared.workspace,
    workspaceId: input.workspaceId,
    goal: input.goal,
    facts: input.facts,
    opusProvider: input.opusProvider ?? 'claude',
    opusModel: prepared.opusModel,
    template: input.template ?? 'vllm',
    designRoute: input.designRoute,
    executionTarget,
    ...native
  }
  await mkdir(runDirectory(id), { mode: 0o700 })
  // The bound Run survives a failed Python initialization and can be retried without another coordinator.
  await writeFile(join(runDirectory(id), 'creation.json'), JSON.stringify(spec), {
    mode: 0o600,
    flag: 'wx'
  })
  await saveView({
    id,
    workspaceId: input.workspaceId,
    goal: input.goal,
    phase: 'initialize',
    status: 'running',
    updatedAt: new Date().toISOString(),
    location: input.ssh?.host || 'local',
    stages: []
  })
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
    reportFailures.set(id, error instanceof Error ? error.message : String(error))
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

export function decideWorkflow(id: string, input: AiInfraDecision) {
  const before = pending.get(id)
  return trackMutation(
    id,
    (before ?? Promise.resolve()).then(() => applyDecision(id, input))
  )
}

export function distillWorkflowLessons(id: string) {
  const before = pending.get(id)
  return trackMutation(
    id,
    (before ?? Promise.resolve()).then(() => updateWorkflowView(id, 'meta-review'))
  )
}

async function applyDecision(id: string, input: AiInfraDecision) {
  if (
    input.designRoute === 'strict' ||
    input.decision === 'retry' ||
    input.decision === 'approve' ||
    input.decision === 'develop'
  ) {
    const selection = z
      .object({ designRoute: z.string() })
      .parse(JSON.parse(await readFile(join(runDirectory(id), 'creation.json'), 'utf8')))
    if (
      input.designRoute === 'strict' ||
      input.gate === 'isolation' ||
      (!input.designRoute && selection.designRoute === 'strict')
    ) {
      await freezeStrictPair(
        runDirectory(id),
        input.gate === 'isolation' && input.decision === 'retry'
      )
    }
  }
  return updateWorkflowView(id, 'decide', input)
}

async function updateWorkflowView(id: string, action: string, input?: unknown) {
  const run = aiInfraRun.parse(await engine(id, action, input))
  await saveView(run)
  reportFailures.delete(id)
  schedule(run)
  return run
}

export async function readWorkflowArtifact(id: string, stageId: string, name: string) {
  const result = await engine(id, 'artifact', { stageId, name })
  return z.object({ text: z.string() }).parse(result).text
}

export async function readWorkflowTaskContext(id: string, stageId: string) {
  return aiInfraTaskContext.parse(await engine(id, 'context', { stageId }))
}

export async function readWorkflowTaskMaterial(id: string, stageId: string, name: string) {
  const result = await engine(id, 'context-material', { stageId, name })
  return z.object({ text: z.string() }).parse(result).text
}

export async function readWorkflowIsolatedChat(id: string, stageId: string, cursor?: string) {
  return aiInfraIsolatedChatPage.parse(await engine(id, 'isolated-chat', { stageId, cursor }))
}
