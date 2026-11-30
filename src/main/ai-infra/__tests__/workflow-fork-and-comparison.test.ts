import { spawn, spawnSync } from 'node:child_process'
import { randomUUID } from 'node:crypto'
import { once } from 'node:events'
import type * as FsPromises from 'node:fs/promises'
import {
  chmod,
  cp,
  mkdir,
  mkdtemp,
  readFile,
  readdir,
  realpath,
  rename,
  rm,
  writeFile
} from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { basename, dirname, join, resolve } from 'node:path'
import { afterAll, afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AiInfraFork } from '../../../shared/ai-infra/workflow'
import type * as WorkflowCoordinator from '../workflow-coordinator'
import {
  publishContainedDirectoryWithFile,
  writeContainedPrivateFile,
  WORKFLOW_VIEW_MAX_BYTES
} from '../profile-file-store'
import { freezeStrictPair } from '../strict-pair-config'
import { compareFamilyWorkflow } from '../workflow-engine'
import { getWorkflowRunDraft } from '../workflow-entry-store'
import {
  advanceWorkflow,
  decideWorkflow,
  forkWorkflow,
  getWorkflow,
  listWorkflows,
  resumeWorkflowMonitor
} from '../workflow-service'

const fixture = vi.hoisted(() => ({
  userData: '',
  workspace: '',
  profile: '',
  runtime: {
    createTerminal: vi.fn(),
    closeTerminal: vi.fn()
  },
  createRun: vi.fn(),
  beforeRename: vi.fn<(source: string, target: string) => Promise<void>>(),
  beforeEngine: vi.fn<(root: string, action: string) => Promise<void>>()
}))
vi.mock('electron', () => ({ app: {} }))
vi.mock('../../startup/main-process-state', () => ({
  mainProcessState: {
    get activeOrcaProfile() {
      return { profileDirectory: fixture.profile }
    },
    core: { runtime: fixture.runtime }
  }
}))
vi.mock('../../orca-profiles/profile-storage-paths', () => ({
  getProfileUserDataPath: () => fixture.userData
}))
vi.mock('../workflow-coordinator', async (load) => ({
  ...(await load<typeof WorkflowCoordinator>()),
  prepareLocalCoordinator: async () => ({
    runtime: fixture.runtime,
    selector: 'id:folder-x',
    workspace: fixture.workspace,
    opusModel: 'opus'
  })
}))
vi.mock('../../runtime/rpc/methods/orchestration/runs/run-scope', () => ({
  resolveOrchestrationCaller: () => ({})
}))
vi.mock('../../runtime/rpc/methods/orchestration/runs/runs', () => ({
  createBoundRun: fixture.createRun,
  rebindRunToCoordinator: vi.fn()
}))
vi.mock('../workflow-process', () => ({
  workflowProfileDirectory: () => join(fixture.profile, 'ai-infra'),
  runWorkflowProgram: async (script: string, args: string[], input: unknown) => {
    if (script === 'engine.py') {
      await fixture.beforeEngine(args[1], args[2])
    }
    return python([resolve('resources/ai-infra', script), ...args], input)
  }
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

const sourceRunId = 'c6ce7977-2403-4d19-8be5-c46be45de537'
const fcfsRunId = '4e9db032-8571-4376-841f-6d05ad1932e1'
const sshRunId = 'c28df441-94de-4384-b21a-8e20a31846d1'
const input: AiInfraFork = { sourceRunId, workspaceId: 'folder-x', designRoute: 'single' }
const journal = 'fork-creation.json'
const coordinator = 'terminal_fixture'
const stopConfirmed = { handle: coordinator, tabId: 'fixture-tab', ptyKilled: true }
const stillLive = { ptyKilled: false, ptyStopVerdict: 'live' }
const admissionFailure = new Error('The native Run could not be bound.')
const phaseBFailure = new Error('The bound admission could not be published.')
const sqlite = 'workflow.sqlite'
const suffix = '-journal'
const strictFile = 'strict-pair.json'
let baselineFixtures: string

function python(args: string[], input?: unknown): unknown {
  const result = spawnSync('python3', ['-B', ...args], {
    input: input === undefined ? undefined : JSON.stringify(input),
    encoding: 'utf8',
    maxBuffer: 8 * 1024 * 1024,
    timeout: 20_000
  })
  if (result.error) {
    throw result.error
  }
  if (result.status !== 0) {
    const response = result.stdout.trim()
    throw new Error(response || result.stderr.trim())
  }
  return result.stdout.trim() ? JSON.parse(result.stdout) : undefined
}

function engine(root: string, action: string, input: unknown = {}) {
  return python([resolve('resources/ai-infra/engine.py'), '--root', root, action], input)
}

function aiInfra() {
  return join(fixture.profile, 'ai-infra')
}

function runRoot(id: string) {
  return join(aiInfra(), id)
}

async function installSource(id: string) {
  await cp(join(baselineFixtures, id), runRoot(id), { recursive: true })
  await chmod(runRoot(id), 0o700)
}

async function onlyAttempt() {
  const entries = (await readdir(aiInfra())).filter((name) => name !== sourceRunId)
  expect(entries).toHaveLength(1)
  return runRoot(entries[0])
}

async function readJson(path: string): Promise<unknown> {
  return JSON.parse(await readFile(path, 'utf8'))
}

async function amendSource() {
  const source = await getWorkflow(sourceRunId)
  if (!source.gate) {
    throw new Error('Fixture has no G2 gate')
  }
  engine(runRoot(sourceRunId), 'decide', {
    gate: 'G2',
    token: source.gate.token,
    decision: 'amend_criteria',
    note: 'Measure tail latency consistently',
    criteria: 'Measure p99 consistently'
  })
}

describe.skipIf(process.platform === 'win32')('desktop fork admission and recovery', () => {
  beforeAll(async () => {
    baselineFixtures = await mkdtemp(join(await realpath(tmpdir()), 'orca-frozen-baselines-'))
    python([
      '-c',
      `
import functools, json, runpy, shutil, sys
from pathlib import Path
from unittest.mock import patch
namespace = runpy.run_path("tests/tools/ai-infra-workflow.py")
engine, remote_experiment = namespace["engine"], namespace["remote_experiment"]
for source_id, kind in zip(sys.argv[2:], ("local", "fcfs", "ssh")):
    case = namespace["CandidateWorkflow"]()
    case.setUp()
    try:
        project = Path(sys.argv[1]) / (source_id + "-project")
        shutil.move(case.workspace, project)
        case.workspace = project
        case.root = Path(sys.argv[1]) / source_id
        case.initialize = functools.partial(case.initialize, id=source_id)
        if kind == "local":
            case.frozen_source()
        else:
            if kind == "fcfs":
                original = engine.facts_for
                commit = engine.git(case.workspace, "rev-parse", "HEAD").decode().strip()
                def facts(*args, **kwargs):
                    files = original(*args, **kwargs)
                    provenance = json.loads(files["provenance.json"])
                    files["provenance.json"] = engine.encoded({**provenance, "commit": commit})
                    return files
                with patch.object(engine, "facts_for", side_effect=facts):
                    case.initialize(template="fcfs")
            else:
                case.initialize_remote()
            with patch.object(remote_experiment, "fetch_result", side_effect=case.fetch_fixture_with_environment):
                case.approve_topic()
                case.seal("plan")
                case.seal("review")
                if kind == "fcfs":
                    case.measure_fcfs()
                else:
                    case.measure()
    finally:
        case.doCleanups()
`,
      baselineFixtures,
      sourceRunId,
      fcfsRunId,
      sshRunId
    ])
  }, 30_000)

  beforeEach(async () => {
    fixture.userData = await mkdtemp(join(await realpath(tmpdir()), 'orca-fork-profile-'))
    fixture.workspace = join(fixture.userData, 'project')
    fixture.profile = join(fixture.userData, 'profiles', 'local')
    await mkdir(fixture.profile, { recursive: true, mode: 0o755 })
    await mkdir(aiInfra(), { mode: 0o700 })
    await mkdir(fixture.workspace)
    await installSource(sourceRunId)
    fixture.runtime.createTerminal.mockReset().mockResolvedValue({ handle: coordinator })
    fixture.runtime.closeTerminal.mockReset().mockResolvedValue(stopConfirmed)
    fixture.createRun.mockReset().mockImplementation(() => ({ id: `native_${randomUUID()}` }))
    fixture.beforeRename.mockReset()
    fixture.beforeEngine.mockReset()
  })

  afterEach(async () => {
    await rm(fixture.userData, { recursive: true, force: true })
  })

  afterAll(async () => {
    await rm(baselineFixtures, { recursive: true, force: true })
  })

  it('preserves the competing directory and removes only the unpublished stage', async () => {
    const directory = join(aiInfra(), '9ab1ce32-acf7-4b01-8d93-ce3e0ca0eeca')
    fixture.beforeRename.mockImplementation(async (_source, target) => {
      if (basename(target) === journal && basename(dirname(target)).startsWith('.fork-stage-')) {
        await mkdir(directory, { mode: 0o700 })
        await writeFile(join(directory, 'evidence.txt'), 'belongs to another Run')
      }
    })
    await expect(
      publishContainedDirectoryWithFile(
        ['ai-infra', basename(directory)],
        journal,
        Buffer.from('{}'),
        100
      )
    ).rejects.toMatchObject({ code: 'EEXIST' })
    expect(await readFile(join(directory, 'evidence.txt'), 'utf8')).toBe('belongs to another Run')
    expect((await readdir(aiInfra())).sort()).toEqual([basename(directory), sourceRunId].sort())
  })

  it('waits for a live bind before startup recovery, then rejects ambiguous admission records', async () => {
    const entered = Promise.withResolvers<void>()
    const release = Promise.withResolvers<{ handle: string }>()
    fixture.runtime.createTerminal.mockImplementationOnce(() => {
      entered.resolve()
      return release.promise
    })
    const pending = forkWorkflow(input)
    await entered.promise
    const root = await onlyAttempt()
    expect(await readJson(join(root, journal))).toMatchObject({ state: 'pending_bind' })
    const monitoring = resumeWorkflowMonitor()
    release.resolve({ handle: coordinator })
    const run = await pending
    await monitoring
    expect(await getWorkflow(run.id)).toMatchObject({ id: run.id, phase: 'G2' })
    await writeFile(join(root, 'creation.json'), '{}', { mode: 0o600 })
    await expect(getWorkflow(run.id)).rejects.toThrow('ambiguous admission')
    await expect(advanceWorkflow(run.id)).rejects.toThrow('ambiguous admission')
    await expect(
      decideWorkflow(run.id, { gate: 'G2', token: 'token', decision: 'stop' })
    ).rejects.toThrow('ambiguous admission')
    await expect(getWorkflowRunDraft(run.id, input.workspaceId)).rejects.toThrow(
      'ambiguous admission'
    )
    expect((await listWorkflows(input.workspaceId)).map((item) => item.id)).toEqual([sourceRunId])
  })

  it('preserves a pending bind after process loss and excludes it from normal run entry points', async () => {
    fixture.runtime.createTerminal.mockRejectedValueOnce(admissionFailure)
    await expect(forkWorkflow(input)).rejects.toBe(admissionFailure)
    const root = await onlyAttempt()
    const id = basename(root)
    // A hard process stop leaves only the staged journal.
    await rm(join(root, 'fork-bind-diagnostic.json'))
    await resumeWorkflowMonitor()
    expect(await readJson(join(root, journal))).toMatchObject({ id, state: 'pending_bind' })
    expect((await listWorkflows(input.workspaceId)).map((item) => item.id)).toEqual([sourceRunId])
    await expect(getWorkflow(id)).rejects.toThrow('did not finish binding')
    await expect(advanceWorkflow(id)).rejects.toThrow('did not finish binding')
    await expect(getWorkflowRunDraft(id, input.workspaceId)).rejects.toThrow('no available setup')
  })

  it.each(['bind', 'publication', 'immediate stale'] as const)(
    'preserves native identity and the original %s error when terminal retirement is unconfirmed',
    async (failure) => {
      for (const rejectedClose of [false, true]) {
        fixture.runtime.closeTerminal.mockImplementationOnce(async () => {
          if (rejectedClose) {
            throw new Error('Close failed')
          }
          return stillLive
        })
        switch (failure) {
          case 'bind':
            fixture.createRun.mockImplementationOnce(() => {
              throw admissionFailure
            })
            await expect(forkWorkflow(input)).rejects.toBe(admissionFailure)
            break
          case 'publication':
            fixture.beforeRename
              .mockImplementationOnce(async () => {})
              .mockImplementationOnce(async () => {})
              .mockRejectedValueOnce(phaseBFailure)
            await expect(forkWorkflow(input)).rejects.toBe(phaseBFailure)
            break
          case 'immediate stale':
            fixture.beforeEngine.mockImplementation(async (_root, action) => {
              if (action === 'fork') {
                await amendSource()
              }
            })
            await expect(forkWorkflow(input)).rejects.toThrow('Source baseline or criteria changed')
            fixture.beforeEngine.mockReset()
            break
        }
        const root = await onlyAttempt()
        if (failure === 'immediate stale') {
          expect(await readJson(join(root, journal))).toMatchObject({
            state: 'stale_snapshot',
            terminal: coordinator,
            runId: expect.stringMatching(/^native_/)
          })
        } else {
          expect(await readJson(join(root, journal))).toMatchObject({ state: 'pending_bind' })
          expect(await readJson(join(root, 'fork-bind-diagnostic.json'))).toMatchObject({
            terminal: coordinator,
            ...(failure === 'publication' && { runId: expect.stringMatching(/^native_/) }),
            ...(rejectedClose ? { closeError: 'Close failed' } : stillLive)
          })
        }
        await rm(root, { recursive: true })
        await rm(runRoot(sourceRunId), { recursive: true })
        await installSource(sourceRunId)
      }
    }
  )

  it('does not remove a directory that acquired foreign files before confirmed retirement', async () => {
    fixture.createRun.mockImplementationOnce(() => {
      throw admissionFailure
    })
    fixture.runtime.closeTerminal.mockImplementationOnce(async () => {
      const root = await onlyAttempt()
      await mkdir(join(root, 'control'))
      await writeFile(join(root, 'control', 'external.txt'), 'foreign evidence')
      return stopConfirmed
    })
    await expect(forkWorkflow(input)).rejects.toBe(admissionFailure)
    const root = await onlyAttempt()
    expect(await readFile(join(root, 'control', 'external.txt'), 'utf8')).toBe('foreign evidence')
    expect(await readJson(join(root, journal))).toMatchObject({ state: 'pending_bind' })
  })

  it('does not remove a replacement directory that copied the journal', async () => {
    fixture.createRun.mockImplementationOnce(() => {
      throw admissionFailure
    })
    let replacement = ''
    fixture.runtime.closeTerminal.mockImplementationOnce(async () => {
      replacement = await onlyAttempt()
      const displaced = join(fixture.userData, 'displaced')
      await rename(replacement, displaced)
      await mkdir(replacement, { mode: 0o700 })
      await cp(join(displaced, journal), join(replacement, journal))
      return stopConfirmed
    })
    await expect(forkWorkflow(input)).rejects.toBe(admissionFailure)
    expect(await readJson(join(replacement, journal))).toMatchObject({
      id: basename(replacement),
      state: 'pending_bind'
    })
  })

  it('removes an owned uninitialized attempt after confirmed retirement', async () => {
    fixture.beforeEngine.mockImplementation(async (_root, action) => {
      if (action === 'fork') {
        await amendSource()
      }
    })
    await expect(forkWorkflow(input)).rejects.toThrow('Source baseline or criteria changed')
    expect(await readdir(aiInfra())).toEqual([sourceRunId])
  })

  it('journals a delayed stale pin before retirement and overrides the older view after recovery', async () => {
    fixture.beforeEngine.mockImplementation(async (_root, action) => {
      if (action === 'fork') {
        throw new Error('Engine interrupted')
      }
    })
    const interrupted = await forkWorkflow(input)
    expect(interrupted).toMatchObject({
      phase: 'initialize',
      status: 'blocked',
      error: 'Engine interrupted'
    })
    const root = await onlyAttempt()
    const id = basename(root)
    expect(interrupted.id).toBe(id)
    fixture.beforeEngine.mockReset()
    await amendSource()
    fixture.beforeRename.mockImplementation(async (_source, target) => {
      if (target === join(root, 'view.json')) {
        throw new Error('View publication interrupted')
      }
    })
    fixture.runtime.closeTerminal.mockImplementationOnce(async () => {
      expect(await readJson(join(root, journal))).toMatchObject({
        state: 'stale_snapshot',
        terminal: coordinator
      })
      expect(await readJson(join(root, 'view.json'))).toMatchObject({ phase: 'initialize' })
      return stillLive
    })
    const stale = { id, phase: 'stale_snapshot', status: 'blocked', errorCode: 'stale_fork_source' }
    await expect(advanceWorkflow(id)).resolves.toMatchObject(stale)
    vi.resetModules()
    const restarted = await import('../workflow-service')
    await restarted.resumeWorkflowMonitor()
    await expect(restarted.getWorkflow(id)).resolves.toMatchObject(stale)
    await expect(restarted.advanceWorkflow(id)).resolves.toMatchObject(stale)
    expect(
      (await restarted.listWorkflows(input.workspaceId)).find((item) => item.id === id)
    ).toMatchObject(stale)
  })

  it('reads committed state through a live rollback-mode writer without writable recovery', async () => {
    const run = await forkWorkflow(input)
    const root = runRoot(run.id)
    await rm(join(root, 'view.json'))
    const writer = spawn('python3', [
      '-B',
      '-c',
      `
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE workflow SET body='{}' WHERE id=1")
print("ready", flush=True)
sys.stdin.read()
db.rollback()
`,
      join(root, sqlite)
    ])
    const closed = once(writer, 'exit')
    try {
      await once(writer.stdout, 'data', { signal: AbortSignal.timeout(3000) })
      fixture.beforeEngine.mockImplementation(async (_root, action) => {
        if (action === 'recover-status') {
          throw new Error('Unexpected writable recovery with a live writer')
        }
      })
      await expect(getWorkflow(run.id)).resolves.toMatchObject({ phase: 'G2', id: run.id })
    } finally {
      writer.stdin.end()
      await closed
    }
  })

  it('recovers hot rollback without reading a stale or missing view and distinguishes zero-row initialization', async () => {
    const run = await forkWorkflow(input)
    const root = runRoot(run.id)
    const dbpath = join(root, sqlite)
    await rm(join(root, 'view.json'))
    python([
      '-c',
      `
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("CREATE TABLE payload (body BLOB)")
db.executemany("INSERT INTO payload VALUES (zeroblob(4096))", [()] * 100)
db.commit()
db.execute("PRAGMA cache_size=1")
db.execute("PRAGMA cache_spill=1")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE workflow SET body='{}' WHERE id=1")
db.execute("UPDATE payload SET body=randomblob(4096)")
os._exit(0)
`,
      dbpath
    ])
    expect(engine(root, 'status', { allowUninitialized: true })).toEqual({ needsRollback: true })
    await expect(getWorkflow(run.id)).resolves.toMatchObject({ phase: 'G2', id: run.id })
    await expect(readFile(dbpath + suffix)).rejects.toMatchObject({ code: 'ENOENT' })
    await rm(join(root, 'view.json'))
    fixture.beforeEngine.mockRejectedValueOnce(new Error('Temporary status failure'))
    await expect(getWorkflow(run.id)).rejects.toThrow('Temporary status failure')
    await expect(getWorkflow(run.id)).resolves.toMatchObject({ phase: 'G2' })

    fixture.beforeEngine
      .mockImplementationOnce(async () => {})
      .mockImplementationOnce(async (uninitialized) => {
        python([
          '-c',
          `
import sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("CREATE TABLE workflow (id INTEGER PRIMARY KEY CHECK(id=1), body TEXT NOT NULL)")
db.close()
`,
          join(uninitialized, sqlite)
        ])
        throw new Error('Stopped before admitting a row')
      })
    const interrupted = await forkWorkflow(input)
    expect(interrupted).toMatchObject({
      phase: 'initialize',
      status: 'blocked',
      error: 'Stopped before admitting a row'
    })
    const uninitialized = (await listWorkflows(input.workspaceId)).find(
      (item) => item.id === interrupted.id
    )
    expect(uninitialized).toMatchObject({ phase: 'initialize', status: 'blocked' })
    await expect(advanceWorkflow(interrupted.id)).resolves.toMatchObject({ phase: 'G2' })
  })

  it('keeps stale cache invalidation through repeated write failures and oversized engine views', async () => {
    let writes = 0
    fixture.beforeRename.mockImplementation(async (_source, target) => {
      if (basename(target) === 'view.json' && ++writes > 1) {
        throw new Error('View storage unavailable')
      }
    })
    const run = await forkWorkflow(input)
    const root = runRoot(run.id)
    expect(await readJson(join(root, 'view.json'))).toMatchObject({ phase: 'initialize' })
    await expect(getWorkflow(run.id)).resolves.toMatchObject({ phase: 'G2' })
    fixture.beforeRename.mockReset()
    python([
      '-c',
      `
import json, sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    state = json.loads(db.execute("SELECT body FROM workflow").fetchone()[0])
    state["goal"] = "x" * int(sys.argv[2])
    db.execute("UPDATE workflow SET body=?", (json.dumps(state),))
`,
      join(root, sqlite),
      String(WORKFLOW_VIEW_MAX_BYTES)
    ])
    const latest = (await listWorkflows(input.workspaceId)).find((item) => item.id === run.id)
    expect(latest?.goal.length).toBe(WORKFLOW_VIEW_MAX_BYTES)
    expect(await readJson(join(root, 'view.json'))).toMatchObject({ phase: 'initialize' })
    await expect(getWorkflow(run.id)).resolves.toMatchObject({ phase: 'G2' })
  })

  it('scopes committed FCFS and interrupted SSH fork drafts to their workspace', async () => {
    await installSource(fcfsRunId)
    await installSource(sshRunId)
    const fcfs = await forkWorkflow({ ...input, sourceRunId: fcfsRunId })
    await expect(getWorkflowRunDraft(fcfs.id, input.workspaceId)).resolves.toMatchObject({
      template: 'fcfs',
      goal: 'Exercise candidate checks'
    })
    await expect(getWorkflowRunDraft(fcfs.id)).rejects.toThrow('no available setup')
    await expect(getWorkflowRunDraft(fcfs.id, 'foreign')).rejects.toThrow('different workspace')
    fixture.beforeEngine.mockImplementation(async (_root, action) => {
      if (action === 'fork') {
        throw new Error('Engine interrupted')
      }
    })
    const interrupted = await forkWorkflow({ ...input, sourceRunId: sshRunId })
    expect(interrupted).toMatchObject({
      phase: 'initialize',
      status: 'blocked',
      location: 'fixture',
      error: 'Engine interrupted'
    })
    await expect(getWorkflowRunDraft(interrupted.id, input.workspaceId)).resolves.toMatchObject({
      template: 'vllm',
      ssh: { host: 'fixture', workdir: '/fixture' }
    })
  })

  it('reuses validated strict-pair settings and checks the live G2 token before overwriting anything', async () => {
    const run = await forkWorkflow({ ...input, designRoute: 'strict' })
    const target = (name: string, digit: string) => ({
      destination: name,
      workdir: `/work/${name}`,
      profile: `/profiles/${name}`,
      launcher: '/bin/orca',
      workspaceId: 'fixture-workspace',
      runId: name,
      terminal: 'terminal',
      canaryMessageId: name,
      canaryBodySha256: digit.repeat(64)
    })
    const frozen = Buffer.from(
      JSON.stringify({
        version: 1,
        gemini: target('gemini', 'a'),
        opus: target('opus', 'b')
      })
    )
    const root = runRoot(run.id)
    await writeContainedPrivateFile(['ai-infra', run.id], strictFile, frozen, 4096)
    await freezeStrictPair(root, false)
    await writeContainedPrivateFile(['ai-infra'], strictFile, Buffer.from('{}'), 4096)
    await freezeStrictPair(root, false)
    await expect(
      decideWorkflow(run.id, { gate: 'G2', token: 'stale', decision: 'develop' })
    ).rejects.toThrow('decision is stale')
    const stopDecision = { gate: 'G2', token: run.gate!.token, decision: 'stop' } as const
    await expect(decideWorkflow(run.id, stopDecision)).resolves.toMatchObject({ status: 'stopped' })
    await expect(
      decideWorkflow(run.id, { ...stopDecision, designRoute: 'strict' })
    ).rejects.toThrow('already has a different response')
    await expect(freezeStrictPair(root, true)).rejects.toThrow(
      'profile strict-pair.json is invalid'
    )
    expect(await readFile(join(root, strictFile))).toEqual(frozen)
  })

  it('compares contained family members in primary-first order and enforces workspace scope', async () => {
    const first = await forkWorkflow(input)
    const second = await forkWorkflow(input)
    const request = {
      workspaceId: input.workspaceId,
      primaryRunId: second.id,
      runIds: [sourceRunId, first.id, second.id, sourceRunId]
    }
    const comparison = await compareFamilyWorkflow(request)
    expect(comparison.variantCount).toBe(3)
    expect(comparison.text.indexOf(`| ${second.id} |`)).toBeLessThan(
      comparison.text.indexOf(`| ${sourceRunId} |`)
    )
    expect(comparison.text.indexOf(`| ${sourceRunId} |`)).toBeLessThan(
      comparison.text.indexOf(`| ${first.id} |`)
    )
    await expect(
      compareFamilyWorkflow({
        ...request,
        workspaceId: 'foreign',
        primaryRunId: sourceRunId,
        runIds: []
      })
    ).rejects.toThrow('different workspace')
    await expect(
      compareFamilyWorkflow({ ...request, runIds: Array.from({ length: 32 }, () => randomUUID()) })
    ).rejects.toThrow('Too many AI Infra family runs')
  })
})
