import { readFile } from 'node:fs/promises'
import { z } from 'zod'
import { finishedListingIds } from '../../shared/agent-session/options/model-catalog/structured-agent-session-listing-verified-ids'
import { listedModelDescribing } from '../../shared/agent-session/options/model-catalog/structured-agent-session-listed-model'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import {
  decideWorkerStartMode,
  readWorkerStartModeSettings,
  resolveWorkerStartModeOnHost
} from '../runtime/rpc/methods/orchestration/structured-workers/orchestration-worker-start-mode'
import { mainProcessState } from '../startup/main-process-state'
import { resolveOrchestrationCaller } from '../runtime/rpc/methods/orchestration/runs/run-scope'
import { createBoundRun } from '../runtime/rpc/methods/orchestration/runs/runs'
import { AGENT_MODEL_CATALOG_PICKER_WAIT_MS } from '../native-chat/agent-model-catalog/agent-model-catalog-listing-waiters'
import { workflowResourcePath } from './workflow-process'

const modelRoutes = lazyZodSchema(() => {
  const route = z.strictObject({
    provider: z.enum(['antigravity', 'claude', 'codex']),
    model: z.string().min(1),
    roles: z.string().min(1)
  })
  return z.strictObject({
    gemini: route,
    opus: route.extend({
      providerModels: z.strictObject({
        claude: z.string().min(1),
        antigravity: z.string().min(1)
      })
    }),
    sol: route,
    astra: route
  })
})

export async function prepareLocalCoordinator(
  workspaceId: string,
  opusProvider: 'antigravity' | 'claude'
) {
  const { gemini, opus, astra, sol } = modelRoutes.parse(
    JSON.parse(await readFile(workflowResourcePath('model-routes.json'), 'utf8'))
  )
  const opusModel = opus.providerModels[opusProvider]
  const routes = new Map<typeof gemini.provider, { id: string; roles: string }[]>()
  for (const { provider, model, roles } of [
    gemini,
    astra,
    sol,
    { ...opus, provider: opusProvider, model: opusModel }
  ]) {
    routes.set(provider, [...(routes.get(provider) ?? []), { id: model, roles }])
  }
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
          (agent === 'claude' ? !ids.includes(id) : !listedModelDescribing(listing.models, ids, id))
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
      return missing.map(({ id, roles }) => [roles, agent, id].join(' / ')).join(', ')
    })
  )
  const missingDescription = unavailable.filter(Boolean).join(' / ')
  if (missingDescription) {
    throw new Error(`Confirm the following models in Orca_plus Settings: ${missingDescription}`)
  }
  return { runtime, selector, workspace, opusModel }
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
