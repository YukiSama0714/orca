import { mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { randomUUID } from 'node:crypto'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AgentSessionModelCatalogResult } from '../../../shared/agent-session/agent-session-wire'
import type { AiInfraPreflightCheck } from '../../../shared/ai-infra/workflow'
import { freezeStrictPair, inspectStrictPairConfig } from '../strict-pair-config'
import { inspectLocalCoordinator, prepareLocalCoordinator } from '../workflow-coordinator'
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
  } = {
    userData: '',
    profileDirectory: '',
    chatSettings: { nativeChatProviders: { antigravity: true, claude: true, codex: true } },
    resolveWorkspace: vi.fn<() => Promise<string>>(),
    catalogRead: vi.fn<(request: CatalogRequest) => Promise<AgentSessionModelCatalogResult>>(),
    runWorkflowProgram: vi.fn(),
    delayedRead: undefined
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
        getStructuredAgentSessionCreateSupport: async () => ({ supported: true })
      }
    }
  }
}))
vi.mock('../../orca-profiles/profile-storage-paths', () => ({
  getProfileUserDataPath: () => fixture.userData
}))
vi.mock('../../runtime/rpc/methods/orchestration/runs/run-scope', () => ({
  resolveOrchestrationCaller: () => {
    throw new Error('This test starts no coordinator.')
  }
}))
vi.mock('../../runtime/rpc/methods/orchestration/runs/runs', () => ({
  createBoundRun: () => {
    throw new Error('This test starts no coordinator.')
  }
}))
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
})

afterEach(async () => {
  vi.useRealTimers()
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
