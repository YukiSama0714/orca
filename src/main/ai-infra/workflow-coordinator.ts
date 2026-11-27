import { finishedListingIds } from '../../shared/agent-session/options/model-catalog/structured-agent-session-listing-verified-ids'
import { listedModelDescribing } from '../../shared/agent-session/options/model-catalog/structured-agent-session-listed-model'
import {
  decideWorkerStartMode,
  readWorkerStartModeSettings,
  resolveWorkerStartModeOnHost
} from '../runtime/rpc/methods/orchestration/structured-workers/orchestration-worker-start-mode'
import { mainProcessState } from '../startup/main-process-state'
import { resolveOrchestrationCaller } from '../runtime/rpc/methods/orchestration/runs/run-scope'
import { createBoundRun } from '../runtime/rpc/methods/orchestration/runs/runs'
import { AGENT_MODEL_CATALOG_PICKER_WAIT_MS } from '../native-chat/agent-model-catalog/agent-model-catalog-listing-waiters'
import { verifyClaudeLiteralModel } from './claude-literal-model-probe'

export async function prepareLocalCoordinator(
  workspaceId: string,
  opusProvider: 'antigravity' | 'claude'
) {
  const routes = new Map<'antigravity' | 'claude' | 'codex', { id: string; roles: string }[]>([
    ['antigravity', [{ id: 'gemini-4-neon', roles: 'Research and independent design' }]],
    [
      'codex',
      [
        { id: 'gpt-6.2-astra', roles: 'Plan review' },
        { id: 'gpt-6.2-sol', roles: 'Metrics, implementation and verification' }
      ]
    ]
  ])
  routes.set(opusProvider, [
    ...(routes.get(opusProvider) ?? []),
    { id: 'claude-opus-5-5', roles: 'Baseline and implementation design' }
  ])
  const runtime = mainProcessState.core.runtime
  if (!runtime) {
    throw new Error('The local Orca_plus runtime is unavailable.')
  }
  const selector = `id:${workspaceId}`
  const workspace = await runtime.resolveStructuredAgentSessionLocalWorkspacePath(selector)
  if (!workspace) {
    throw new Error(
      'Select a local coordination workspace. A remote experiment node can be selected under SSH.'
    )
  }
  const catalog = await runtime.structuredAgentModelCatalog()
  if (!catalog) {
    throw new Error('The local agent model catalog is unavailable.')
  }
  const unavailable = await Promise.all(
    Array.from(routes, async ([agent, models]) => {
      const listing = await catalog.read({
        agent,
        workspacePath: workspace,
        waitForListing: true,
        deadline: Date.now() + AGENT_MODEL_CATALOG_PICKER_WAIT_MS
      })
      const ids = finishedListingIds(listing)
      const missing = models.filter(
        ({ id }) =>
          listing.unavailable ||
          listing.origin === 'unknown' ||
          !ids ||
          !listedModelDescribing(listing.models, ids, id)
      )
      const mode = await resolveWorkerStartModeOnHost(
        runtime,
        decideWorkerStartMode({
          params: { agent, worktree: selector },
          settings: readWorkerStartModeSettings(runtime)
        }),
        { worktreeId: workspaceId },
        agent
      )
      if (mode.mode !== 'structured') {
        return `${agent}: enable the Chat launch surface in Settings for ${models
          .map((m) => m.roles)
          .join(', ')}`
      }
      if (!missing.length) {
        return ''
      }
      if (
        agent === 'claude' &&
        missing.length === 1 &&
        !listing.unavailable &&
        ids &&
        listing.origin !== 'unknown'
      ) {
        const exact = missing[0].id
        if (await verifyClaudeLiteralModel(runtime, workspace, exact).catch(() => false)) {
          return ''
        }
      }
      return missing.map(({ id, roles }) => [roles, agent, id].join(' / ')).join(', ')
    })
  )
  if (unavailable.some(Boolean)) {
    throw new Error(
      `Confirm the following models in Orca_plus Settings: ${unavailable
        .filter(Boolean)
        .join(' / ')}`
    )
  }
  return { runtime, selector, workspace }
}

export async function bindWorkflowRun(
  prepared: Awaited<ReturnType<typeof prepareLocalCoordinator>>,
  goal: string
) {
  const { runtime, selector } = prepared
  const terminal = await runtime.createTerminal(selector, {
    title: 'AI Infra · Coordinator',
    focus: false,
    activate: false,
    surfaceOwner: false
  })
  try {
    const caller = resolveOrchestrationCaller(runtime, {
      callerTerminalHandle: terminal.handle,
      callerSession: undefined,
      requireStablePane: true
    })
    const run = createBoundRun(runtime, caller, terminal.handle, goal)
    return { terminal: terminal.handle, runId: run.id }
  } catch (error) {
    await runtime.closeTerminal(terminal.handle)
    throw error
  }
}
