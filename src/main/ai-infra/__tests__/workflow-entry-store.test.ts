import { createHash, randomUUID } from 'node:crypto'
import type * as FsPromises from 'node:fs/promises'
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { basename, dirname, join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { aiInfraCreate, type AiInfraRun } from '../../../shared/ai-infra/workflow'
import { getWorkflowDefaults, getWorkflowRunDraft } from '../workflow-entry-store'
import type * as StrictPairConfig from '../strict-pair-config'
import { createWorkflow, decideWorkflow } from '../workflow-service'

const fixture = vi.hoisted(() => ({
  userData: '',
  profileDirectory: '',
  runProcess: vi.fn(),
  strictPairSupported: vi.fn(() => true),
  beforeRename: vi.fn<(source: string, target: string) => Promise<void>>()
}))
vi.mock('../strict-pair-config', async (load) => ({
  ...(await load<typeof StrictPairConfig>()),
  isStrictPairPlatformSupported: fixture.strictPairSupported
}))
vi.mock('electron', () => ({
  app: { getPath: () => fixture.userData, getAppPath: () => process.cwd() }
}))
vi.mock('@orca/process-host', () => ({ runProcess: fixture.runProcess }))
vi.mock('../../startup/main-process-state', () => ({
  mainProcessState: {
    get activeOrcaProfile() {
      return { profileDirectory: fixture.profileDirectory }
    }
  }
}))
vi.mock('../../orca-profiles/profile-storage-paths', () => ({
  getProfileUserDataPath: () => fixture.userData
}))
vi.mock('../workflow-coordinator', () => ({
  prepareLocalCoordinator: async () => ({ workspace: fixture.userData, opusModel: 'opus' }),
  bindWorkflowRun: async () => ({ terminal: 'coordinator-handle', runId: 'native-run' }),
  runWithWorkflowCoordinator: async (
    _id: string,
    _admission: unknown,
    _action: string,
    _before: unknown,
    execute: (env: undefined) => Promise<unknown>
  ) => execute(undefined)
}))
vi.mock('node:fs/promises', async (load) => {
  const fs = await load<typeof FsPromises>()
  return {
    ...fs,
    rename: async (source: string, target: string) => {
      await fixture.beforeRename(source, target)
      await fs.rename(source, target)
    }
  }
})

const workspaceId = 'local workspace'
const input = { workspaceId, goal: 'Run the experiment', designRoute: 'single' } as const
const target = {
  destination: 'experiment@host',
  port: 2200,
  workdir: '工'.repeat(4096),
  python: '程'.repeat(4096),
  source_root: '源'.repeat(4096)
}
const normalizedSsh = {
  host: 'experiment@host',
  port: 2200,
  workdir: target.workdir,
  python: target.python,
  sourceRoot: target.source_root
}
const defaultsPath = () =>
  join(
    fixture.profileDirectory,
    'ai-infra',
    'workspace-defaults',
    `${createHash('sha256').update(workspaceId).digest('hex').slice(0, 16)}.json`
  )

function engineRun(id: string, goal: string, phase: string, gate?: AiInfraRun['gate']): AiInfraRun {
  return {
    id,
    workspaceId,
    goal,
    phase,
    gate,
    status: 'blocked',
    updatedAt: '2026-11-28T00:00:00.000Z',
    location: 'local',
    stages: []
  }
}

function receipt(body: unknown) {
  return { code: 0, stdout: JSON.stringify(body) }
}

beforeEach(async () => {
  fixture.userData = await mkdtemp(join(await realpath(tmpdir()), 'orca-entry-store-'))
  fixture.profileDirectory = join(fixture.userData, 'profiles', 'local')
  await mkdir(fixture.profileDirectory, { recursive: true, mode: 0o700 })
  fixture.beforeRename.mockReset()
  fixture.strictPairSupported.mockReturnValue(true)
  fixture.runProcess
    .mockReset()
    .mockImplementation(async ({ args, input: json }: { args: string[]; input: string }) => {
      if (basename(args[2]) === 'ssh_input.py') {
        return receipt(args[3] === 'normalize' ? target : { hostname: 'host', python: '3.12' })
      }
      if (args[5] === 'create') {
        const request = aiInfraCreate.pick({ goal: true }).strip().parse(JSON.parse(json))
        return receipt(engineRun(basename(args[4]), request.goal, 'research'))
      }
      throw new Error('The engine has yet to initialize the run.')
    })
})

afterEach(async () => {
  await rm(fixture.userData, { recursive: true, force: true })
})

describe.skipIf(process.platform === 'win32')('workflow admission and persisted reuse', () => {
  it('round-trips maximum escaped notes, CJK SSH paths and an admitted skipFacts choice', async () => {
    const facts = '\u0001'.repeat(120_000)
    const run = await createWorkflow(
      aiInfraCreate.parse({
        ...input,
        facts,
        skipFacts: true,
        ssh: { ...normalizedSsh, host: 'raw input', port: 23 }
      })
    )
    const dir = join(fixture.profileDirectory, 'ai-infra', run.id)
    const creation: unknown = JSON.parse(await readFile(join(dir, 'creation.json'), 'utf8'))
    expect(creation).toMatchObject({ facts, executionTarget: target, skipFacts: true })
    const defaults = {
      designRoute: 'single',
      opusProvider: 'claude',
      template: 'vllm',
      skipFacts: true,
      ssh: normalizedSsh
    }
    expect(JSON.parse(await readFile(join(dir, 'draft.json'), 'utf8'))).toEqual(defaults)
    await expect(getWorkflowDefaults(workspaceId)).resolves.toEqual(defaults)
    await expect(getWorkflowRunDraft(run.id)).resolves.toEqual({
      ...defaults,
      goal: input.goal,
      facts
    })
  })

  it('recovers a legacy draft from creation and omits absent local SSH or null legacy coordinates', async () => {
    const id = randomUUID()
    const dir = join(fixture.profileDirectory, 'ai-infra', id)
    await mkdir(dir, { recursive: true, mode: 0o700 })
    await mkdir(dirname(defaultsPath()), { mode: 0o700 })
    await writeFile(defaultsPath(), '{"ssh":{}}', { mode: 0o600 })
    await writeFile(join(dir, 'draft.json'), '{broken', { mode: 0o600 })
    const creation = join(dir, 'creation.json')
    await writeFile(creation, JSON.stringify({ goal: ' legacy goal ', facts: null }), {
      mode: 0o600
    })
    const draft = {
      goal: 'legacy goal',
      designRoute: 'single',
      template: 'vllm',
      opusProvider: 'claude'
    }
    await expect(getWorkflowDefaults(workspaceId)).resolves.toBeNull()
    expect(await getWorkflowRunDraft(id)).toStrictEqual({ ...draft, facts: undefined })
    await writeFile(
      creation,
      JSON.stringify({
        goal: 'legacy goal',
        executionTarget: { destination: 'example', port: null, workdir: '/work', source_root: null }
      })
    )
    await expect(getWorkflowRunDraft(id)).resolves.toStrictEqual({
      ...draft,
      facts: undefined,
      ssh: { host: 'example', workdir: '/work' }
    })
    await writeFile(creation, '{}')
    await expect(getWorkflowRunDraft(id)).rejects.toThrow('creation request is invalid')
  })

  it('keeps the later admission when the earlier initial view finishes after it', async () => {
    const entered = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    fixture.beforeRename.mockImplementation(async (_source, destination) => {
      if (basename(destination) === 'view.json' && !enteredSettled) {
        enteredSettled = true
        entered.resolve()
        await release.promise
      }
    })
    let enteredSettled = false
    const earlier = createWorkflow(aiInfraCreate.parse({ ...input, goal: 'Earlier' }))
    await entered.promise
    try {
      await createWorkflow(aiInfraCreate.parse({ ...input, template: 'fcfs', skipFacts: false }))
    } finally {
      release.resolve()
      await earlier
    }
    expect(await getWorkflowDefaults(workspaceId)).toStrictEqual({
      designRoute: 'single',
      template: 'fcfs',
      opusProvider: 'claude'
    })
  })

  it('recovers creation and publishes defaults when the first view and run draft fail', async () => {
    fixture.beforeRename.mockImplementation(async (_source, destination) => {
      if (['draft.json', 'view.json'].includes(basename(destination))) {
        throw new Error('initial view or draft publication failed')
      }
    })
    const run = await createWorkflow(aiInfraCreate.parse({ ...input, skipFacts: false }))
    const root = join(fixture.profileDirectory, 'ai-infra', run.id)
    expect(JSON.parse(await readFile(join(root, 'creation.json'), 'utf8'))).not.toHaveProperty(
      'skipFacts'
    )
    await expect(readFile(join(root, 'draft.json'))).rejects.toMatchObject({ code: 'ENOENT' })
    await expect(getWorkflowDefaults(workspaceId)).resolves.toMatchObject({ template: 'vllm' })
    await expect(getWorkflowRunDraft(run.id)).resolves.toMatchObject({ goal: input.goal })
  })

  it('preserves committed defaults and lets an older admission publish when a newer write fails', async () => {
    await createWorkflow(aiInfraCreate.parse(input))
    const entered = Promise.withResolvers<void>()
    const release = Promise.withResolvers<void>()
    fixture.beforeRename.mockImplementation(async (_source, destination) => {
      if (basename(destination) === 'view.json') {
        entered.resolve()
        await release.promise
      }
    })
    const earlier = createWorkflow(aiInfraCreate.parse({ ...input, designRoute: 'dual' }))
    await entered.promise
    fixture.beforeRename.mockImplementation(async (_source, destination) => {
      if (destination === defaultsPath()) {
        throw new Error('default publication failed')
      }
    })
    try {
      await expect(
        createWorkflow(aiInfraCreate.parse({ ...input, template: 'fcfs' }))
      ).resolves.toMatchObject({ phase: 'research' })
      await expect(getWorkflowDefaults(workspaceId)).resolves.toMatchObject({
        template: 'vllm',
        designRoute: 'single'
      })
    } finally {
      fixture.beforeRename.mockReset()
      release.resolve()
      await earlier
    }
    await expect(getWorkflowDefaults(workspaceId)).resolves.toMatchObject({
      template: 'vllm',
      designRoute: 'dual'
    })
  })
})

it.each(['G1', 'G2'])(
  'forwards the %s strict decision to the isolation gate on non-POSIX',
  async (gate) => {
    const id = randomUUID()
    const dir = join(fixture.profileDirectory, 'ai-infra', id)
    await mkdir(dir, { recursive: true, mode: 0o700 })
    await writeFile(
      join(fixture.profileDirectory, 'ai-infra', 'strict-pair.json'),
      'external config'
    )
    fixture.strictPairSupported.mockReturnValue(false)
    fixture.runProcess.mockImplementationOnce(
      async ({ args, input: payload }: { args: string[]; input: string }) => {
        expect(args.slice(3)).toEqual(['--root', dir, 'decide'])
        expect(JSON.parse(payload)).toEqual({
          gate,
          token: 'token',
          decision: 'approve',
          designRoute: 'strict'
        })
        return receipt(
          engineRun(id, input.goal, 'isolation', {
            id: 'isolation',
            token: 'new',
            choices: ['retry', 'dual', 'single', 'stop']
          })
        )
      }
    )
    await expect(
      decideWorkflow(id, { gate, token: 'token', decision: 'approve', designRoute: 'strict' })
    ).resolves.toMatchObject({
      gate: { id: 'isolation', choices: ['retry', 'dual', 'single', 'stop'] }
    })
    await expect(readFile(join(dir, 'strict-pair.json'))).rejects.toMatchObject({
      code: 'ENOENT'
    })
  }
)
