import { mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AgentSessionModelCatalogResult } from '../../../shared/agent-session/agent-session-wire'
import type { AiInfraPreflightCheck, AiInfraRun } from '../../../shared/ai-infra/workflow'
import { OrchestrationDb } from '../../runtime/orchestration/db/orchestration-db'
import { retireCoordinatorPaneRuns } from '../../runtime/orchestration/db/runs/retired-coordinator-runs'
import type * as RunScope from '../../runtime/rpc/methods/orchestration/runs/run-scope'
import type * as RunsModule from '../../runtime/rpc/methods/orchestration/runs/runs'
import { freezeStrictPair, inspectStrictPairConfig } from '../strict-pair-config'
import type { WorkflowAdmission } from '../workflow-admission-record'
import {
  ensureWorkflowCoordinatorEnv,
  inspectLocalCoordinator,
  prepareLocalCoordinator,
  runWithWorkflowCoordinator
} from '../workflow-coordinator'
import type * as profileFileStore from '../profile-file-store'

type Agent = AiInfraPreflightCheck['agent']
type CatalogRequest = { agent: Agent; relist?: true; deadline: number }
type ReadPrivateFile = typeof profileFileStore.readContainedPrivateFile

const fixture = vi.hoisted(() => {
  const state: {
    userData: string
    profileDirectory: string
    chatSettings: { nativeChatProviders: { antigravity: boolean; claude: boolean; codex: boolean } }
    resolveWorkspace: ReturnType<typeof vi.fn<() => Promise<string>>>
    catalogRead: ReturnType<
      typeof vi.fn<(request: CatalogRequest) => Promise<AgentSessionModelCatalogResult>>
    >
    runWorkflowProgram: ReturnType<typeof vi.fn>
    delayedRead: ReturnType<ReadPrivateFile> | undefined
    db: OrchestrationDb | null
    getTerminalPaneKey: ReturnType<typeof vi.fn<(handle: string) => string | null>>
    getLiveTerminalPaneKey: ReturnType<typeof vi.fn<(handle: string) => string | null>>
    getTerminalHandleForPaneKey: ReturnType<typeof vi.fn<(paneKey: string) => string | null>>
    showTerminal: ReturnType<typeof vi.fn<(handle: string) => Promise<{ worktreeId: string }>>>
    createTerminal: ReturnType<
      typeof vi.fn<
        (selector: string, options: Record<string, unknown>) => Promise<{ handle: string }>
      >
    >
    closeTerminal: ReturnType<typeof vi.fn<(handle: string) => Promise<{ ptyKilled: boolean }>>>
    cancelMessageWaiters: ReturnType<typeof vi.fn<(...args: unknown[]) => void>>
    withdrawStaleChatMail: ReturnType<typeof vi.fn<(...args: unknown[]) => void>>
  } = {
    userData: '',
    profileDirectory: '',
    chatSettings: { nativeChatProviders: { antigravity: true, claude: true, codex: true } },
    resolveWorkspace: vi.fn<() => Promise<string>>(),
    catalogRead: vi.fn<(request: CatalogRequest) => Promise<AgentSessionModelCatalogResult>>(),
    runWorkflowProgram: vi.fn(),
    delayedRead: undefined,
    db: null,
    getTerminalPaneKey: vi.fn<(handle: string) => string | null>(),
    getLiveTerminalPaneKey: vi.fn<(handle: string) => string | null>(),
    getTerminalHandleForPaneKey: vi.fn<(paneKey: string) => string | null>(),
    showTerminal: vi.fn<(handle: string) => Promise<{ worktreeId: string }>>(),
    createTerminal:
      vi.fn<(selector: string, options: Record<string, unknown>) => Promise<{ handle: string }>>(),
    closeTerminal: vi.fn<(handle: string) => Promise<{ ptyKilled: boolean }>>(),
    cancelMessageWaiters: vi.fn<(...args: unknown[]) => void>(),
    withdrawStaleChatMail: vi.fn<(...args: unknown[]) => void>()
  }
  return state
})
vi.mock('../../startup/main-process-state', () => ({
  mainProcessState: {
    get activeOrcaProfile() {
      return { profileDirectory: fixture.profileDirectory }
    },
    core: {
      runtime: {
        requireStore: () => ({ getSettings: () => fixture.chatSettings }),
        resolveStructuredAgentSessionLocalWorkspacePath: fixture.resolveWorkspace,
        structuredAgentModelCatalog: async () => ({ read: fixture.catalogRead }),
        getStructuredAgentSessionCreateSupport: async () => ({ supported: true }),
        getExistingOrchestrationDb: () => fixture.db,
        getOrchestrationDb: () => {
          if (!fixture.db) {
            throw new Error('No orchestration DB in this test.')
          }
          return fixture.db
        },
        getTerminalPaneKey: (handle: string) => fixture.getTerminalPaneKey(handle),
        getLiveTerminalPaneKey: (handle: string) => fixture.getLiveTerminalPaneKey(handle),
        getTerminalHandleForPaneKey: (paneKey: string) =>
          fixture.getTerminalHandleForPaneKey(paneKey),
        showTerminal: (handle: string) => fixture.showTerminal(handle),
        createTerminal: (selector: string, options: Record<string, unknown>) =>
          fixture.createTerminal(selector, options),
        closeTerminal: (handle: string) => fixture.closeTerminal(handle),
        cancelMessageWaiters: (...args: unknown[]) => fixture.cancelMessageWaiters(...args),
        withdrawStaleChatMail: (...args: unknown[]) => fixture.withdrawStaleChatMail(...args)
      }
    }
  }
}))
vi.mock('../../orca-profiles/profile-storage-paths', () => ({
  getProfileUserDataPath: () => fixture.userData
}))
vi.mock('../../runtime/rpc/methods/orchestration/runs/run-scope', async (load) => {
  const actual = await load<typeof RunScope>()
  return {
    ...actual,
    resolveOrchestrationCaller: (...args: Parameters<typeof actual.resolveOrchestrationCaller>) => {
      if (!fixture.db) {
        throw new Error('This test starts no coordinator.')
      }
      return actual.resolveOrchestrationCaller(...args)
    }
  }
})
vi.mock('../../runtime/rpc/methods/orchestration/runs/runs', async (load) => {
  const actual = await load<typeof RunsModule>()
  return {
    ...actual,
    createBoundRun: () => {
      throw new Error('This test starts no coordinator.')
    },
    rebindRunToCoordinator: (...args: Parameters<typeof actual.rebindRunToCoordinator>) =>
      actual.rebindRunToCoordinator(...args)
  }
})
vi.mock('../workflow-process', () => ({
  workflowResourcePath: (name: string) => join(process.cwd(), 'resources', 'ai-infra', name),
  runWorkflowProgram: fixture.runWorkflowProgram
}))
vi.mock('../profile-file-store', async (load) => {
  const store = await load<typeof profileFileStore>()
  const read: ReadPrivateFile = (...args) =>
    fixture.delayedRead ?? store.readContainedPrivateFile(...args)
  return { ...store, readContainedPrivateFile: read }
})

function listing(agent: Agent): AgentSessionModelCatalogResult {
  const names = {
    antigravity: ['gemini-4-neon', 'claude-opus-5-5'],
    claude: ['opus'],
    codex: ['gpt-6.2-astra', 'gpt-6.2-sol']
  }
  return {
    origin: 'probe',
    fetchedAt: 1,
    models: names[agent].map((id) => ({ id, label: id, isDefault: false, efforts: [] }))
  }
}

const request = { workspaceId: 'workspace' }
const strictOnly = { ...request, scope: 'strict' } as const
const failedValidation = { status: 'invalid', reasonCode: 'validation_failed' }
let directory: string
let strictConfig: string

beforeEach(async () => {
  fixture.userData = await mkdtemp(join(await realpath(tmpdir()), 'orca-coordinator-'))
  fixture.profileDirectory = join(fixture.userData, 'profiles', 'local')
  directory = join(fixture.profileDirectory, 'ai-infra')
  strictConfig = join(directory, 'strict-pair.json')
  await mkdir(directory, { recursive: true, mode: 0o700 })
  fixture.chatSettings.nativeChatProviders = { antigravity: true, claude: true, codex: true }
  fixture.resolveWorkspace.mockReset().mockResolvedValue(fixture.userData)
  fixture.catalogRead.mockReset().mockImplementation(async ({ agent }) => listing(agent))
  fixture.runWorkflowProgram.mockReset()
  fixture.delayedRead = undefined
  fixture.db = null
  fixture.getTerminalPaneKey.mockReset().mockReturnValue(null)
  fixture.getLiveTerminalPaneKey.mockReset().mockReturnValue(null)
  fixture.getTerminalHandleForPaneKey.mockReset().mockReturnValue(null)
  fixture.showTerminal.mockReset()
  fixture.createTerminal.mockReset()
  fixture.closeTerminal.mockReset().mockResolvedValue({ ptyKilled: true })
  fixture.cancelMessageWaiters.mockReset()
  fixture.withdrawStaleChatMail.mockReset()
})

afterEach(async () => {
  vi.useRealTimers()
  fixture.db?.close()
  fixture.db = null
  await rm(fixture.userData, { recursive: true, force: true })
})

describe.skipIf(process.platform === 'win32')('strict-pair validation and snapshots', () => {
  it('validates exact bytes and keeps a strict-only response partial', async () => {
    const bytes = Buffer.concat([
      Buffer.from([0xef, 0xbb, 0xbf]),
      Buffer.from('{"version": 1.0}\r\n')
    ])
    await writeFile(strictConfig, bytes, { mode: 0o600 })
    fixture.runWorkflowProgram.mockImplementation(
      async (
        script: string,
        args: string[],
        payload: { rawBase64: string },
        options: { timeoutMs: number }
      ) => {
        if (
          script !== 'strict_input.py' ||
          args.join() !== 'validate' ||
          !Buffer.from(payload.rawBase64, 'base64').equals(bytes) ||
          options.timeoutMs > 2500
        ) {
          throw new Error('The validator received a different payload.')
        }
        return { status: 'ready' }
      }
    )
    await expect(inspectLocalCoordinator(strictOnly, 'preflight')).resolves.toEqual({
      preflight: { ready: false, checks: [], strictPair: { status: 'ready' } }
    })
  })

  it.each(['unavailable launcher', 'process timeout', 'malformed response'])(
    'returns validation_failed for %s',
    async (failure) => {
      await writeFile(strictConfig, '{}', { mode: 0o600 })
      if (failure === 'malformed response') {
        fixture.runWorkflowProgram.mockResolvedValue({ status: 'unexpected' })
      } else {
        fixture.runWorkflowProgram.mockRejectedValue(new Error(failure))
      }
      await expect(inspectStrictPairConfig(100)).resolves.toEqual(failedValidation)
    }
  )

  it('preserves the first frozen bytes until an explicit retry and rejects a symlink target', async () => {
    const run = join(directory, randomUUID())
    await mkdir(run, { mode: 0o700 })
    fixture.runWorkflowProgram.mockResolvedValue({ status: 'ready' })
    await freezeStrictPair(run, false)
    await expect(freezeStrictPair(run, true)).rejects.toThrow('before retrying isolation')
    await writeFile(strictConfig, 'original', { mode: 0o600 })
    await freezeStrictPair(run, false)
    await writeFile(strictConfig, 'new')
    await freezeStrictPair(run, false)
    const target = join(run, 'strict-pair.json')
    expect(await readFile(target, 'utf8')).toBe('original')
    await freezeStrictPair(run, true)
    expect(await readFile(target, 'utf8')).toBe('new')
    await rm(target)
    await symlink(strictConfig, target)
    await expect(freezeStrictPair(run, true)).rejects.toThrow('private file')
  })

  it.each(['strict', 'all'] as const)(
    'bounds a stalled profile read in scope %s',
    async (scope) => {
      vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
      const read = Promise.withResolvers<Awaited<ReturnType<ReadPrivateFile>>>()
      fixture.delayedRead = read.promise
      const result = inspectLocalCoordinator(
        { ...request, designRoute: 'strict', scope },
        'preflight'
      )
      try {
        await vi.advanceTimersByTimeAsync(3500)
        const { preflight } = await result
        expect(preflight.ready).toBe(false)
        expect(preflight.strictPair).toEqual(failedValidation)
      } finally {
        read.resolve({ kind: 'missing' })
      }
    }
  )
})

it('times out workspace resolution and pending catalog providers without claiming readiness', async () => {
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'Date'] })
  const workspaceEntered = Promise.withResolvers<void>()
  const workspace = Promise.withResolvers<string>()
  fixture.resolveWorkspace.mockImplementationOnce(() => {
    workspaceEntered.resolve()
    return workspace.promise
  })
  const setup = inspectLocalCoordinator(request, 'preflight')
  await workspaceEntered.promise
  await vi.advanceTimersByTimeAsync(3500)
  await expect(setup).resolves.toMatchObject({
    preflight: { ready: false, runtimeErrorCode: 'catalog_unavailable', checks: [] }
  })
  workspace.resolve('')
  const catalogEntered = Promise.withResolvers<void>()
  const catalog = Promise.withResolvers<AgentSessionModelCatalogResult>()
  fixture.catalogRead.mockImplementation(async ({ agent }) => {
    if (agent === 'codex') {
      catalogEntered.resolve()
      return catalog.promise
    }
    return listing(agent)
  })
  const models = inspectLocalCoordinator(request, 'preflight')
  await catalogEntered.promise
  await vi.advanceTimersByTimeAsync(2500)
  const { preflight } = await models
  expect(preflight.ready).toBe(false)
  expect(
    preflight.checks.filter(({ agent }) => agent === 'codex').map(({ status }) => status)
  ).toEqual(['listing_pending', 'listing_pending'])
  catalog.resolve(listing('codex'))
})

it('observes changed chat settings before the preceding generation settles', async () => {
  const entered = Promise.withResolvers<void>()
  const release = Promise.withResolvers<AgentSessionModelCatalogResult>()
  let first = true
  fixture.catalogRead.mockImplementation(async ({ agent }) => {
    if (first && agent === 'codex') {
      first = false
      entered.resolve()
      return release.promise
    }
    return listing(agent)
  })
  const previous = inspectLocalCoordinator(request, 'preflight')
  await entered.promise
  const sameSettings = inspectLocalCoordinator(request, 'preflight')
  fixture.chatSettings.nativeChatProviders.codex = false
  try {
    const { preflight } = await inspectLocalCoordinator(request, 'preflight')
    expect(preflight.ready).toBe(false)
    expect(
      preflight.checks.filter(({ agent }) => agent === 'codex').map(({ status }) => status)
    ).toEqual(['chat_surface_disabled', 'chat_surface_disabled'])
  } finally {
    release.resolve(listing('codex'))
  }
  await expect(previous).resolves.toMatchObject({ preflight: { ready: true } })
  await expect(sameSettings).resolves.toMatchObject({ preflight: { ready: true } })
  fixture.chatSettings.nativeChatProviders.codex = true
  fixture.catalogRead.mockResolvedValue({ origin: 'unknown' })
  await expect(inspectLocalCoordinator(request, 'preflight')).resolves.toMatchObject({
    preflight: { ready: false }
  })
})

it('keeps the forced generation active after an older check settles', async () => {
  const normalEntered = Promise.withResolvers<void>()
  const forcedEntered = Promise.withResolvers<void>()
  const normal = Promise.withResolvers<AgentSessionModelCatalogResult>()
  const forced = Promise.withResolvers<AgentSessionModelCatalogResult>()
  fixture.catalogRead.mockImplementation(async ({ agent, relist }) => {
    if (agent !== 'claude') {
      return listing(agent)
    }
    if (relist) {
      forcedEntered.resolve()
      return forced.promise
    }
    normalEntered.resolve()
    return normal.promise
  })
  const older = inspectLocalCoordinator(request, 'preflight')
  await normalEntered.promise
  const newer = inspectLocalCoordinator({ ...request, relist: true }, 'preflight')
  await forcedEntered.promise
  normal.resolve(listing('claude'))
  await expect(older).resolves.toMatchObject({ preflight: { ready: true } })
  const joined = inspectLocalCoordinator(request, 'preflight')
  forced.resolve({ origin: 'unknown' })
  await expect(newer).resolves.toMatchObject({ preflight: { ready: false } })
  await expect(joined).resolves.toMatchObject({ preflight: { ready: false } })
})

it('preserves admission error ordering and requires the exact Claude id', async () => {
  fixture.catalogRead.mockImplementation(async ({ agent }) => {
    if (agent === 'claude') {
      return {
        origin: 'probe',
        fetchedAt: 1,
        models: [
          { id: 'alias', label: 'Alias', resolvedModel: 'opus', isDefault: false, efforts: [] }
        ]
      }
    }
    return listing(agent)
  })
  await expect(prepareLocalCoordinator('workspace', 'claude')).rejects.toThrow(
    'Confirm the following models in Orca_plus Settings: Baseline and implementation design / claude / opus'
  )
})

it('deduplicates shared models for non-Opus design providers without requiring Claude', async () => {
  fixture.chatSettings.nativeChatProviders.claude = false
  fixture.catalogRead.mockImplementation(async ({ agent }) => {
    if (agent === 'claude') {
      throw new Error('Claude should not be queried for non-Claude design providers.')
    }
    return listing(agent)
  })

  for (const opusProvider of ['antigravity_swarm', 'antigravity_gemini'] as const) {
    const { preflight, prepared } = await inspectLocalCoordinator(
      { ...request, opusProvider },
      'prepare'
    )
    expect(preflight.ready).toBe(true)
    expect(prepared?.opusModel).toBe('gemini-4-neon')
    expect(preflight.checks).toEqual([
      {
        agent: 'antigravity',
        model: 'gemini-4-neon',
        roleIds: ['gemini', 'opus'],
        status: 'ready'
      },
      { agent: 'codex', model: 'gpt-6.2-astra', roleIds: ['astra'], status: 'ready' },
      { agent: 'codex', model: 'gpt-6.2-sol', roleIds: ['sol'], status: 'ready' }
    ])
  }

  const codexResult = await inspectLocalCoordinator(
    { ...request, opusProvider: 'codex' },
    'prepare'
  )
  expect(codexResult.preflight.ready).toBe(true)
  expect(codexResult.prepared?.opusModel).toBe('gpt-6.2-astra')
  expect(codexResult.preflight.checks).toEqual([
    { agent: 'antigravity', model: 'gemini-4-neon', roleIds: ['gemini'], status: 'ready' },
    { agent: 'codex', model: 'gpt-6.2-astra', roleIds: ['astra', 'opus'], status: 'ready' },
    { agent: 'codex', model: 'gpt-6.2-sol', roleIds: ['sol'], status: 'ready' }
  ])
})

it('requires xhigh effort for antigravity_swarm when listed Antigravity models expose efforts', async () => {
  fixture.chatSettings.nativeChatProviders.claude = false
  let efforts = [
    { value: 'low', label: 'Low' },
    { value: 'medium', label: 'Medium' },
    { value: 'high', label: 'High' }
  ]
  fixture.catalogRead.mockImplementation(async ({ agent }) =>
    agent === 'antigravity'
      ? {
          origin: 'probe',
          fetchedAt: 1,
          models: [{ id: 'gemini-4-neon', label: 'Gemini 4 Neon', isDefault: false, efforts }]
        }
      : listing(agent)
  )

  const missing = await inspectLocalCoordinator(
    { ...request, opusProvider: 'antigravity_swarm' },
    'preflight'
  )
  expect(missing.preflight.ready).toBe(false)
  expect(missing.preflight.checks[0]).toEqual({
    agent: 'antigravity',
    model: 'gemini-4-neon',
    roleIds: ['gemini', 'opus'],
    status: 'missing_model'
  })
  await expect(prepareLocalCoordinator('workspace', 'antigravity_swarm')).rejects.toThrow(
    'antigravity / gemini-4-neon (xhigh)'
  )
  await expect(
    inspectLocalCoordinator({ ...request, opusProvider: 'antigravity_gemini' }, 'preflight')
  ).resolves.toMatchObject({ preflight: { ready: true } })

  efforts = [...efforts, { value: 'xhigh', label: 'Extra high' }]
  const ready = await inspectLocalCoordinator(
    { ...request, opusProvider: 'antigravity_swarm', relist: true },
    'prepare'
  )
  expect(ready.preflight.ready).toBe(true)
  expect(ready.prepared?.opusModel).toBe('gemini-4-neon')
})

describe('automatic coordinator terminal rebind', () => {
  const OLD_PANE = 'tab_old:aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa'
  const NEW_PANE = 'tab_new:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'
  const MOVED_PANE = 'tab_moved:bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'

  function makeView(id: string, overrides: Partial<AiInfraRun> = {}): AiInfraRun {
    return {
      id,
      workspaceId: 'workspace',
      goal: 'Ship faster',
      phase: 'research',
      status: 'running',
      updatedAt: '2026-11-30T00:00:00.000Z',
      location: 'local',
      stages: [],
      ...overrides
    }
  }

  function makeAdmission(id: string, runId: string, workspaceId = 'workspace'): WorkflowAdmission {
    return {
      kind: 'creation',
      record: { id, goal: 'Ship faster', runId, workspaceId },
      raw: { id, goal: 'Ship faster', runId, workspaceId }
    }
  }

  function setupLocalRun(initialHandle = 'term_old', initialPane = OLD_PANE) {
    const db = new OrchestrationDb(':memory:')
    fixture.db = db
    const run = db.createRun({
      objective: 'Ship faster',
      coordinatorHandle: initialHandle,
      coordinatorPaneKey: initialPane
    })
    const liveTerminals = new Map<string, { paneKey: string; worktreeId: string }>()
    let spawnCount = 0
    fixture.getTerminalPaneKey.mockImplementation((h) => liveTerminals.get(h)?.paneKey ?? null)
    fixture.getLiveTerminalPaneKey.mockImplementation((h) => liveTerminals.get(h)?.paneKey ?? null)
    fixture.getTerminalHandleForPaneKey.mockImplementation((pane) => {
      for (const [handle, info] of liveTerminals) {
        if (info.paneKey === pane || info.paneKey.endsWith(pane.slice(pane.indexOf(':')))) {
          return handle
        }
      }
      return null
    })
    fixture.showTerminal.mockImplementation(async (handle) => {
      const info = liveTerminals.get(handle)
      if (!info) {
        throw new Error('terminal_handle_stale')
      }
      return { worktreeId: info.worktreeId }
    })
    fixture.createTerminal.mockImplementation(async (selector) => {
      const handle = `term_rebound_${++spawnCount}`
      const paneKey =
        spawnCount === 1
          ? NEW_PANE
          : `tab_${spawnCount}:cccccccc-cccc-4ccc-8ccc-ccccccccccc${spawnCount}`
      liveTerminals.set(handle, { paneKey, worktreeId: selector.replace(/^id:/, '') })
      return { handle }
    })
    return { db, run, liveTerminals }
  }

  it('spawns one background terminal on retired coordinator, rebinds DB, and reuses reminted handles', async () => {
    const { db, run, liveTerminals } = setupLocalRun()
    const workflowId = randomUUID()
    const admission = makeAdmission(workflowId, run.id)
    retireCoordinatorPaneRuns(db, OLD_PANE)

    const readyBefore = makeView(workflowId, {
      status: 'running',
      stages: [
        { id: 's1', role: 'research', model: 'gpt-6.2-astra', status: 'ready', artifacts: [] }
      ]
    })
    const rebound = await ensureWorkflowCoordinatorEnv(
      workflowId,
      admission,
      'collect',
      readyBefore
    )
    expect(rebound).toEqual({
      ORCA_AI_INFRA_COORDINATOR_RUN: run.id,
      ORCA_AI_INFRA_COORDINATOR_TERMINAL: 'term_rebound_1'
    })
    expect(fixture.createTerminal).toHaveBeenCalledTimes(1)
    expect(fixture.createTerminal).toHaveBeenCalledWith('id:workspace', {
      title: 'AI Infra · Coordinator',
      focus: false,
      activate: false,
      surfaceOwner: false
    })
    expect(db.getRun(run.id)).toMatchObject({
      coordinator_handle: 'term_rebound_1',
      coordinator_pane_key: NEW_PANE
    })

    // Reminted handle on an equivalent pane in the same workspace reuses with 0 extra spawns.
    liveTerminals.delete('term_rebound_1')
    liveTerminals.set('term_reminted', { paneKey: MOVED_PANE, worktreeId: 'workspace' })
    const reused = await ensureWorkflowCoordinatorEnv(workflowId, admission, 'collect', readyBefore)
    expect(reused).toEqual({
      ORCA_AI_INFRA_COORDINATOR_RUN: run.id,
      ORCA_AI_INFRA_COORDINATOR_TERMINAL: 'term_reminted'
    })
    expect(fixture.createTerminal).toHaveBeenCalledTimes(1)

    // Wrong-worktree handle triggers a fresh rebind on blocked/recovery_required.
    liveTerminals.set('term_reminted', { paneKey: MOVED_PANE, worktreeId: 'other-workspace' })
    const replaced = await ensureWorkflowCoordinatorEnv(
      workflowId,
      admission,
      'collect',
      makeView(workflowId, { status: 'blocked' })
    )
    expect(replaced).toEqual({
      ORCA_AI_INFRA_COORDINATOR_RUN: run.id,
      ORCA_AI_INFRA_COORDINATOR_TERMINAL: 'term_rebound_2'
    })
    expect(fixture.createTerminal).toHaveBeenCalledTimes(2)
  })

  it('skips spawning when inactive, running without ready stages, or workspace is missing', async () => {
    const { db, run } = setupLocalRun()
    const workflowId = randomUUID()
    const admission = makeAdmission(workflowId, run.id)
    retireCoordinatorPaneRuns(db, OLD_PANE)

    for (const status of [
      'paused',
      'awaiting_decision',
      'completed',
      'archived',
      'stopped'
    ] as const) {
      await expect(
        ensureWorkflowCoordinatorEnv(
          workflowId,
          admission,
          'collect',
          makeView(workflowId, { status })
        )
      ).resolves.toBeUndefined()
    }
    await expect(
      ensureWorkflowCoordinatorEnv(
        workflowId,
        admission,
        'collect',
        makeView(workflowId, {
          status: 'running',
          stages: [
            { id: 's1', role: 'research', model: 'gpt-6.2-astra', status: 'running', artifacts: [] }
          ]
        })
      )
    ).resolves.toBeUndefined()
    expect(fixture.createTerminal).not.toHaveBeenCalled()

    fixture.resolveWorkspace.mockRejectedValueOnce(new Error('workspace_not_found'))
    await expect(
      ensureWorkflowCoordinatorEnv(
        workflowId,
        admission,
        'collect',
        makeView(workflowId, { status: 'recovery_required' })
      )
    ).resolves.toBeUndefined()
    expect(fixture.createTerminal).not.toHaveBeenCalled()
  })

  it('retries collect once after force-rebind on both missing-coordinator error strings', async () => {
    for (const blockedError of [
      'worker-start needs the coordinator bound to the Run, or a worker on an active Dispatch in it.',
      'No terminal matches --from term_old. Nothing was started; no effects were applied.'
    ]) {
      fixture.db?.close()
      fixture.createTerminal.mockReset()
      const { db, run } = setupLocalRun()
      const workflowId = randomUUID()
      const admission = makeAdmission(workflowId, run.id)
      retireCoordinatorPaneRuns(db, OLD_PANE)

      const before = makeView(workflowId, {
        status: 'running',
        stages: [
          { id: 's1', role: 'research', model: 'gpt-6.2-astra', status: 'running', artifacts: [] }
        ]
      })
      const execute = vi
        .fn()
        .mockResolvedValueOnce({ status: 'blocked', error: blockedError })
        .mockResolvedValueOnce({ status: 'running' })

      const result = await runWithWorkflowCoordinator(
        workflowId,
        admission,
        'collect',
        before,
        execute
      )
      expect(result).toEqual({ status: 'running' })
      expect(execute).toHaveBeenCalledTimes(2)
      expect(execute.mock.calls[0]?.[0]).toBeUndefined()
      expect(execute.mock.calls[1]?.[0]).toEqual({
        ORCA_AI_INFRA_COORDINATOR_RUN: run.id,
        ORCA_AI_INFRA_COORDINATOR_TERMINAL: 'term_rebound_1'
      })
      expect(fixture.createTerminal).toHaveBeenCalledTimes(1)
    }
  })

  it('retires newly spawned terminal on bindRun failure and resolves legacy control/run-meta.json', async () => {
    const { db, run } = setupLocalRun()
    const workflowId = randomUUID()
    const controlDir = join(directory, workflowId, 'control')
    await mkdir(controlDir, { recursive: true, mode: 0o700 })
    await writeFile(
      join(controlDir, 'run-meta.json'),
      JSON.stringify({ run: run.id, workspaceId: 'workspace', terminal: 'term_old' }),
      { mode: 0o600 }
    )
    retireCoordinatorPaneRuns(db, OLD_PANE)

    // First attempt fails bindRun -> newly spawned terminal is retired cleanly.
    const bindSpy = vi.spyOn(db, 'bindRun').mockImplementationOnce(() => {
      throw new Error('db_locked')
    })
    const blocked = makeView(workflowId, { status: 'blocked' })
    await expect(
      ensureWorkflowCoordinatorEnv(workflowId, { kind: 'missing' }, 'collect', blocked)
    ).resolves.toBeUndefined()
    expect(fixture.closeTerminal).toHaveBeenCalledWith('term_rebound_1')
    bindSpy.mockRestore()

    // Second attempt succeeds via legacy control/run-meta.json fallback.
    const rebound = await ensureWorkflowCoordinatorEnv(
      workflowId,
      { kind: 'missing' },
      'collect',
      blocked
    )
    expect(rebound).toEqual({
      ORCA_AI_INFRA_COORDINATOR_RUN: run.id,
      ORCA_AI_INFRA_COORDINATOR_TERMINAL: 'term_rebound_2'
    })
  })
})
