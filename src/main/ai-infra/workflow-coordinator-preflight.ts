import { finishedListingIds } from '../../shared/agent-session/options/model-catalog/structured-agent-session-listing-verified-ids'
import type {
  AiInfraPreflight,
  AiInfraPreflightCheck,
  AiInfraPreflightRequest,
  AiInfraPreflightStrictPair
} from '../../shared/ai-infra/workflow'
import { withTimeout } from '../../shared/concurrency/promise-timeout-fallback'
import {
  decideWorkerStartMode,
  readWorkerStartModeSettings,
  resolveWorkerStartModeOnHost
} from '../runtime/rpc/methods/orchestration/structured-workers/orchestration-worker-start-mode'
import { mainProcessState } from '../startup/main-process-state'
import { AGENT_MODEL_CATALOG_PICKER_WAIT_MS } from '../native-chat/agent-model-catalog/agent-model-catalog-listing-waiters'
import { inspectStrictPairConfig } from './strict-pair-config'
import {
  listedModelsSatisfyRoute,
  loadWorkflowModelRoutes,
  type WorkflowModelRoute,
  type WorkflowOpusProvider,
  type WorkflowRouteAgent
} from './workflow-model-routes'

const PREFLIGHT_TOTAL_BUDGET_MS = 3500
const PREFLIGHT_PHASE_BUDGET_MS = 2500
const catalogUnavailable = { error: 'catalog_unavailable' } as const
const setupErrors = {
  runtime_unavailable: 'The local Orca_plus runtime is unavailable.',
  workspace_not_local:
    'Select a local coordination workspace. A remote experiment node can be selected under SSH.',
  catalog_unavailable: 'The local agent model catalog is unavailable.'
}
type Runtime = NonNullable<typeof mainProcessState.core.runtime>
export type PreparedLocalCoordinator = {
  runtime: Runtime
  selector: string
  workspace: string
  opusModel: string
}
type Settings = ReturnType<typeof readWorkerStartModeSettings>
type Observation = Pick<AiInfraPreflight, 'checks' | 'runtimeErrorCode'> & {
  prepared?: PreparedLocalCoordinator
}

let latestGeneration = 0
const inFlight = new Map<string, { generation: number; result: Promise<Observation> }>()

function launchSettings(runtime: Runtime | null, opusProvider: WorkflowOpusProvider): Settings {
  const settings = runtime ? readWorkerStartModeSettings(runtime) : null
  return {
    agentDefaultSurface: settings?.agentDefaultSurface,
    nativeChatProviders: {
      antigravity: settings?.nativeChatProviders?.antigravity,
      codex: settings?.nativeChatProviders?.codex,
      ...(opusProvider === 'claude' ? { claude: settings?.nativeChatProviders?.claude } : {})
    }
  }
}

async function coordinatorSetup(input: AiInfraPreflightRequest, runtime: Runtime | null) {
  const opusProvider = input.opusProvider ?? 'claude'
  const { opusModel, routes } = await loadWorkflowModelRoutes(opusProvider)
  if (!runtime) {
    return { error: 'runtime_unavailable' } as const
  }
  const selector = `id:${input.workspaceId}`
  const workspace = await runtime.resolveStructuredAgentSessionLocalWorkspacePath(selector)
  if (!workspace) {
    return { error: 'workspace_not_local' } as const
  }
  const catalog = await runtime.structuredAgentModelCatalog()
  if (!catalog) {
    return catalogUnavailable
  }
  return { prepared: { runtime, selector, workspace, opusModel }, catalog, routes }
}

type Catalog = NonNullable<Awaited<ReturnType<Runtime['structuredAgentModelCatalog']>>>

function phaseBudget(deadline: number): number {
  return Math.max(1, Math.min(deadline - Date.now(), PREFLIGHT_PHASE_BUDGET_MS))
}

function boundedProviderPhase<T>(work: Promise<T>, deadline: number) {
  return withTimeout(
    work.catch(() => null),
    phaseBudget(deadline),
    undefined
  )
}

function inspectStrictPairBounded(deadline: number): Promise<AiInfraPreflightStrictPair> {
  const fallback = { status: 'invalid', reasonCode: 'validation_failed' } as const
  const remaining = phaseBudget(deadline)
  return deadline <= Date.now()
    ? Promise.resolve(fallback)
    : withTimeout(inspectStrictPairConfig(remaining), remaining, fallback)
}

async function checkProvider(
  { runtime, selector, workspace }: PreparedLocalCoordinator,
  catalog: Catalog,
  input: AiInfraPreflightRequest,
  settings: Settings,
  agent: WorkflowRouteAgent,
  models: WorkflowModelRoute[],
  deadline?: number
) {
  const list = () =>
    catalog.read({
      agent,
      workspacePath: workspace,
      waitForListing: true,
      deadline:
        deadline === undefined
          ? Date.now() + AGENT_MODEL_CATALOG_PICKER_WAIT_MS
          : Math.min(deadline, Date.now() + PREFLIGHT_PHASE_BUDGET_MS),
      ...(deadline !== undefined && input.relist === true ? { relist: true as const } : {})
    })
  const resolveMode = () =>
    resolveWorkerStartModeOnHost(
      runtime,
      decideWorkerStartMode({
        params: { agent, worktree: selector },
        settings: deadline === undefined ? readWorkerStartModeSettings(runtime) : settings
      }),
      { worktreeId: input.workspaceId },
      agent
    )
  const [listing, mode] =
    deadline === undefined
      ? [await list(), await resolveMode()]
      : await Promise.all([
          boundedProviderPhase(list(), deadline),
          boundedProviderPhase(resolveMode(), deadline)
        ])
  const ids = listing ? finishedListingIds(listing) : undefined
  const unavailable = (route: WorkflowModelRoute): AiInfraPreflightCheck['status'] => {
    if (listing === undefined || mode === undefined) {
      return 'listing_pending'
    }
    if (mode && mode.mode !== 'structured') {
      return mode.reason === 'user_default' ? 'chat_surface_disabled' : 'chat_surface_unsupported'
    }
    if (!listing || !mode || listing.origin === 'unknown' || !ids) {
      return !ids && (listing?.listingInProgress || listing?.waitExpired)
        ? 'listing_pending'
        : 'listing_unavailable'
    }
    return listedModelsSatisfyRoute(agent, listing.models, ids, route) ? 'ready' : 'missing_model'
  }
  const checks: AiInfraPreflightCheck[] = models.map((route) => ({
    agent,
    model: route.model,
    roleIds: route.roleIds,
    status: unavailable(route),
    ...(mode && mode.mode !== 'structured' ? { launchReason: mode.reason } : {})
  }))
  if (deadline !== undefined) {
    return { checks }
  }
  const admissionError =
    mode && mode.mode !== 'structured'
      ? `${agent}: enable the Chat launch surface in Settings for ${models.flatMap((m) => m.roles).join(', ')}`
      : models
          .filter((_, index) => checks[index].status !== 'ready')
          .map(({ model, roles, efforts }) =>
            [
              roles.join(', '),
              agent,
              efforts.length ? `${model} (${efforts.join(', ')})` : model
            ].join(' / ')
          )
          .join(', ')
  return { checks, admissionError }
}

async function inspectModels(
  input: AiInfraPreflightRequest,
  runtime: Runtime | null,
  settings: Settings,
  deadline?: number
): Promise<Observation> {
  const work = coordinatorSetup(input, runtime)
  const setup =
    deadline === undefined
      ? await work
      : await withTimeout(work, Math.max(1, deadline - Date.now()), catalogUnavailable)
  if (setup.error) {
    if (deadline === undefined) {
      throw new Error(setupErrors[setup.error])
    }
    return { runtimeErrorCode: setup.error, checks: [] }
  }
  const { prepared, catalog, routes } = setup
  const results = await Promise.all(
    Array.from(routes, ([agent, models]) =>
      checkProvider(prepared, catalog, input, settings, agent, models, deadline)
    )
  )
  const missingDescription = results
    .map((result) => result.admissionError)
    .filter(Boolean)
    .join(' / ')
  if (missingDescription) {
    throw new Error(`Confirm the following models in Orca_plus Settings: ${missingDescription}`)
  }
  return { checks: results.flatMap((result) => result.checks), prepared }
}

function coalescedChecks(input: AiInfraPreflightRequest, deadline: number) {
  const runtime = mainProcessState.core.runtime
  const opusProvider = input.opusProvider ?? 'claude'
  const settings = launchSettings(runtime, opusProvider)
  const settingsFingerprint = JSON.stringify(settings)
  const key = `${input.workspaceId}\0${opusProvider}\0${settingsFingerprint}`
  const active = inFlight.get(key)
  if (active && input.relist !== true) {
    return active.result
  }
  const generation = ++latestGeneration
  const result = inspectModels(input, runtime, settings, deadline).finally(() => {
    if (inFlight.get(key)?.generation === generation) {
      inFlight.delete(key)
    }
  })
  inFlight.set(key, { generation, result })
  return result
}

export async function inspectLocalCoordinator(
  input: AiInfraPreflightRequest,
  mode: 'preflight' | 'prepare'
): Promise<{ preflight: AiInfraPreflight; prepared?: PreparedLocalCoordinator }> {
  const deadline = Date.now() + PREFLIGHT_TOTAL_BUDGET_MS
  if (mode === 'preflight' && input.scope === 'strict') {
    return {
      preflight: { ready: false, checks: [], strictPair: await inspectStrictPairBounded(deadline) }
    }
  }
  const [{ checks, runtimeErrorCode, prepared }, strictPair] = await Promise.all([
    mode === 'preflight'
      ? coalescedChecks(input, deadline)
      : inspectModels(input, mainProcessState.core.runtime, null),
    mode === 'preflight' && input.designRoute === 'strict'
      ? inspectStrictPairBounded(deadline)
      : undefined
  ])
  const ready =
    !runtimeErrorCode &&
    checks.length > 0 &&
    checks.every((c) => c.status === 'ready') &&
    (!strictPair || strictPair.status === 'ready')
  return { preflight: { ready, checks, runtimeErrorCode, strictPair }, prepared }
}

export async function prepareLocalCoordinator(
  workspaceId: string,
  opusProvider: WorkflowOpusProvider
) {
  const { prepared } = await inspectLocalCoordinator({ workspaceId, opusProvider }, 'prepare')
  if (!prepared) {
    throw new Error(setupErrors.runtime_unavailable)
  }
  return prepared
}
