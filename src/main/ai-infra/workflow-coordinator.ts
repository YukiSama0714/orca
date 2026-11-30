import { join } from 'node:path'
import { z } from 'zod'
import type { AiInfraRun } from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import type { RuntimeTerminalClose } from '../../shared/terminal/runtime/runtime-terminal-contracts'
import type { OrchestrationDb } from '../runtime/orchestration/db/orchestration-db'
import type { RunRow } from '../runtime/orchestration/db/orchestration-records'
import { isEquivalentPaneKey } from '../runtime/orchestration/db/pane-key-match'
import { resolveOrchestrationCaller } from '../runtime/rpc/methods/orchestration/runs/run-scope'
import {
  createBoundRun,
  rebindRunToCoordinator
} from '../runtime/rpc/methods/orchestration/runs/runs'
import { mainProcessState } from '../startup/main-process-state'
import { readContainedRunFile } from './evaluation-assessment-store'
import { resolveContainedProfileDirectory } from './profile-file-store'
import type { WorkflowAdmission } from './workflow-admission-record'
import type { PreparedLocalCoordinator } from './workflow-coordinator-preflight'
import { runSegments } from './workflow-engine'

export { inspectLocalCoordinator, prepareLocalCoordinator } from './workflow-coordinator-preflight'

type Runtime = PreparedLocalCoordinator['runtime']

export type WorkflowCoordinatorEnv = {
  ORCA_AI_INFRA_COORDINATOR_RUN: string
  ORCA_AI_INFRA_COORDINATOR_TERMINAL: string
}

const COORDINATOR_TERMINAL_OPTIONS = {
  title: 'AI Infra · Coordinator',
  focus: false,
  activate: false,
  surfaceOwner: false
} as const
const INACTIVE_RUN_STATUSES = new Set([
  'paused',
  'awaiting_decision',
  'completed',
  'archived',
  'stopped'
])
const COORDINATOR_RETRY_ERRORS = [
  'worker-start needs the coordinator bound to the Run',
  'No terminal matches --from '
] as const
const runMetaSchema = lazyZodSchema(() =>
  z.object({ run: z.string().min(1), workspaceId: z.string().min(1) })
)

export async function retireCoordinatorTerminal(
  runtime: Pick<Runtime, 'closeTerminal'>,
  terminalHandle: string
): Promise<{ retired: boolean; close?: RuntimeTerminalClose; error?: unknown }> {
  try {
    const close = await runtime.closeTerminal(terminalHandle)
    return {
      retired:
        close?.ptyKilled === true &&
        close.ptyStopVerdict !== 'live' &&
        close.ptyStopVerdict !== 'unverifiable',
      close
    }
  } catch (error) {
    return { retired: false, error }
  }
}

export class WorkflowBindError extends Error {
  constructor(
    cause: unknown,
    readonly spawnAttempted: boolean,
    readonly terminal?: string,
    readonly retirement?: Awaited<ReturnType<typeof retireCoordinatorTerminal>>
  ) {
    super(cause instanceof Error ? cause.message : String(cause), { cause })
  }
}

export async function bindWorkflowRun(prepared: PreparedLocalCoordinator, goal: string) {
  const { runtime, selector } = prepared
  let terminal: string | undefined
  let spawnAttempted = false
  try {
    const createTerminal = runtime.createTerminal.bind(runtime)
    spawnAttempted = true
    terminal = (await createTerminal(selector, COORDINATOR_TERMINAL_OPTIONS)).handle
    const caller = resolveOrchestrationCaller(runtime, {
      callerTerminalHandle: terminal,
      callerSession: undefined,
      requireStablePane: true
    })
    const run = createBoundRun(runtime, caller, terminal, goal)
    return { terminal, runId: run.id }
  } catch (error) {
    const retirement = terminal ? await retireCoordinatorTerminal(runtime, terminal) : undefined
    throw new WorkflowBindError(error, spawnAttempted, terminal, retirement)
  }
}

function getOrchestrationDb(runtime: Runtime | null | undefined): OrchestrationDb | undefined {
  try {
    return runtime?.getExistingOrchestrationDb?.() ?? runtime?.getOrchestrationDb?.() ?? undefined
  } catch {
    return undefined
  }
}

async function resolveRunTarget(
  id: string,
  admission: WorkflowAdmission
): Promise<{ runId: string; workspaceId: string } | undefined> {
  let runId: string | undefined
  let workspaceId: string | undefined
  if (admission.kind === 'fork') {
    if (admission.record.state !== 'bound') {
      return undefined
    }
    runId = admission.record.runId
    workspaceId = admission.record.workspaceId
  } else if (admission.kind === 'creation') {
    runId = admission.record.runId
    workspaceId = admission.record.workspaceId
  }
  if (!runId || !workspaceId) {
    const dir = await resolveContainedProfileDirectory(runSegments(id)).catch(() => null)
    const bytes = dir
      ? await readContainedRunFile(dir.path, join(dir.path, 'control', 'run-meta.json')).catch(
          () => null
        )
      : null
    if (bytes) {
      try {
        const parsed = runMetaSchema.safeParse(JSON.parse(Buffer.from(bytes).toString('utf8')))
        if (parsed.success) {
          runId ??= parsed.data.run
          workspaceId ??= parsed.data.workspaceId
        }
      } catch {
        // Ignore malformed legacy metadata and let engine.py report the run state.
      }
    }
  }
  return runId && workspaceId ? { runId, workspaceId } : undefined
}

async function findLiveCoordinatorHandle(
  runtime: Runtime,
  run: RunRow,
  workspaceId: string
): Promise<string | undefined> {
  if (!run.coordinator_pane_key) {
    return undefined
  }
  const candidates = new Set<string>()
  if (run.coordinator_handle) {
    candidates.add(run.coordinator_handle)
  }
  const paneHandle = runtime.getTerminalHandleForPaneKey?.(run.coordinator_pane_key) ?? null
  if (paneHandle) {
    candidates.add(paneHandle)
  }
  for (const handle of candidates) {
    const livePane = runtime.getLiveTerminalPaneKey?.(handle) ?? null
    if (!livePane || !isEquivalentPaneKey(run.coordinator_pane_key, livePane)) {
      continue
    }
    const shown = await runtime.showTerminal?.(handle).catch(() => null)
    if (shown?.worktreeId === workspaceId) {
      return handle
    }
  }
  return undefined
}

async function resolveCoordinatorState(id: string, admission: WorkflowAdmission) {
  const runtime = mainProcessState.core?.runtime
  const db = getOrchestrationDb(runtime)
  if (!runtime || !db) {
    return undefined
  }
  const target = await resolveRunTarget(id, admission)
  if (!target) {
    return undefined
  }
  const run = db.getRun(target.runId)
  if (!run || run.legacy !== 0 || run.home_database === 'remote' || db.getPeerRun(target.runId)) {
    return undefined
  }
  const liveHandle = await findLiveCoordinatorHandle(runtime, run, target.workspaceId)
  return { runtime, target, liveHandle }
}

function isBlockedMissingCoordinator(raw: unknown): boolean {
  if (typeof raw !== 'object' || raw === null || !('status' in raw) || !('error' in raw)) {
    return false
  }
  const error = raw.error
  return (
    raw.status === 'blocked' &&
    typeof error === 'string' &&
    COORDINATOR_RETRY_ERRORS.some((fragment) => error.includes(fragment))
  )
}

export async function ensureWorkflowCoordinatorEnv(
  id: string,
  admission: WorkflowAdmission,
  action: string,
  before?: AiInfraRun,
  options?: { forceRebind?: boolean }
): Promise<WorkflowCoordinatorEnv | undefined> {
  if (
    (action !== 'collect' && action !== 'advance') ||
    (before && INACTIVE_RUN_STATUSES.has(before.status))
  ) {
    return undefined
  }
  const state = await resolveCoordinatorState(id, admission)
  if (!state) {
    return undefined
  }
  const { runtime, target, liveHandle } = state
  if (liveHandle) {
    return {
      ORCA_AI_INFRA_COORDINATOR_RUN: target.runId,
      ORCA_AI_INFRA_COORDINATOR_TERMINAL: liveHandle
    }
  }
  const needsDispatch =
    options?.forceRebind === true ||
    before === undefined ||
    before.status === 'blocked' ||
    before.status === 'recovery_required' ||
    (before.status === 'running' && before.stages.some((stage) => stage.status === 'ready'))
  if (
    !needsDispatch ||
    typeof runtime.resolveStructuredAgentSessionLocalWorkspacePath !== 'function' ||
    typeof runtime.createTerminal !== 'function'
  ) {
    return undefined
  }
  const selector = `id:${target.workspaceId}`
  const localPath = await runtime
    .resolveStructuredAgentSessionLocalWorkspacePath(selector)
    .catch(() => null)
  if (!localPath) {
    return undefined
  }
  let terminal: string | undefined
  try {
    terminal = (await runtime.createTerminal(selector, COORDINATOR_TERMINAL_OPTIONS)).handle
    const caller = resolveOrchestrationCaller(runtime, {
      callerTerminalHandle: terminal,
      callerSession: undefined,
      requireStablePane: true
    })
    rebindRunToCoordinator(runtime, caller, terminal, target.runId)
    return {
      ORCA_AI_INFRA_COORDINATOR_RUN: target.runId,
      ORCA_AI_INFRA_COORDINATOR_TERMINAL: terminal
    }
  } catch (error) {
    if (terminal) {
      await retireCoordinatorTerminal(runtime, terminal)
    }
    console.warn('[AI Infra] Could not rebind coordinator terminal', error)
    return undefined
  }
}

export async function runWithWorkflowCoordinator<T>(
  id: string,
  admission: WorkflowAdmission,
  action: string,
  before: AiInfraRun | undefined,
  execute: (env: WorkflowCoordinatorEnv | undefined) => Promise<T>
): Promise<T> {
  const env = await ensureWorkflowCoordinatorEnv(id, admission, action, before)
  const raw = await execute(env)
  if (action === 'collect' && isBlockedMissingCoordinator(raw)) {
    const state = await resolveCoordinatorState(id, admission)
    if (state && !state.liveHandle) {
      const retryEnv = await ensureWorkflowCoordinatorEnv(id, admission, action, before, {
        forceRebind: true
      })
      if (retryEnv) {
        return execute(retryEnv)
      }
    }
  }
  return raw
}
