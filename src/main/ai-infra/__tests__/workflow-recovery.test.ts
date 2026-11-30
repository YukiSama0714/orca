import { randomUUID } from 'node:crypto'
import type * as FsPromises from 'node:fs/promises'
import { mkdir, mkdtemp, readdir, readFile, realpath, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type * as WindowsCredentialFileIo from '../../../shared/secure-storage/windows-credential-file-io'
import { aiInfraDecision, aiInfraRun, type AiInfraRun } from '../../../shared/ai-infra/workflow'
import {
  advanceWorkflow,
  getWorkflow,
  resumeWorkflow,
  resumeWorkflowMonitor
} from '../workflow-service'

const fixture = vi.hoisted(
  (): {
    userData: string
    directory: string
    engine: ReturnType<
      typeof vi.fn<
        (
          script: string,
          args: string[],
          input?: unknown
        ) => Promise<AiInfraRun | { uninitialized: true }>
      >
    >
    rename: ReturnType<typeof vi.fn<typeof FsPromises.rename>>
    actualRename?: typeof FsPromises.rename
  } => ({
    userData: '',
    directory: '',
    engine:
      vi.fn<
        (
          script: string,
          args: string[],
          input?: unknown
        ) => Promise<AiInfraRun | { uninitialized: true }>
      >(),
    rename: vi.fn<typeof FsPromises.rename>()
  })
)

vi.mock('node:fs/promises', async (importOriginal) => {
  const actual = await importOriginal<typeof FsPromises>()
  fixture.actualRename = actual.rename
  fixture.rename.mockImplementation(actual.rename)
  return { ...actual, rename: fixture.rename }
})
vi.mock('../../startup/main-process-state', () => ({
  mainProcessState: {
    get activeOrcaProfile() {
      return { profileDirectory: dirname(fixture.directory) }
    }
  }
}))
vi.mock('../../orca-profiles/profile-storage-paths', () => ({
  getProfileUserDataPath: () => fixture.userData
}))
vi.mock('../../../shared/secure-storage/windows-credential-file-io', async (importOriginal) => {
  const actual = await importOriginal<typeof WindowsCredentialFileIo>()
  return {
    ...actual,
    verifyWindowsDirectoryDacl: async () => true,
    hardenWindowsCredentialPath: async () => true
  }
})
vi.mock('../workflow-process', () => ({
  workflowProfileDirectory: () => fixture.directory,
  runWorkflowProgram: fixture.engine
}))
vi.mock('../workflow-coordinator', () => ({
  runWithWorkflowCoordinator: async (
    _id: string,
    _admission: unknown,
    _action: string,
    _before: unknown,
    execute: (env: undefined) => Promise<unknown>
  ) => execute(undefined)
}))

function makeRun(overrides: Partial<AiInfraRun> = {}): AiInfraRun {
  return {
    id: randomUUID(),
    workspaceId: 'workspace-1',
    goal: 'Reduce p99 latency under long-tail load',
    phase: 'baseline',
    status: 'running',
    updatedAt: '2026-11-28T00:00:00.000Z',
    location: 'local',
    hasVariantComparison: true,
    stages: [
      {
        id: 's005-baseline',
        role: 'baseline',
        model: 'GPT-6.2-Sol',
        status: 'running',
        artifacts: []
      }
    ],
    ...overrides
  }
}

describe('workflow crash recovery and atomic view persistence', () => {
  let run: AiInfraRun
  let root: string
  let viewPath: string

  beforeEach(async () => {
    fixture.userData = await mkdtemp(join(await realpath(tmpdir()), 'orca-workflow-recovery-'))
    fixture.directory = join(fixture.userData, 'profiles', 'local', 'ai-infra')
    fixture.engine.mockReset()
    fixture.rename.mockReset()
    if (fixture.actualRename) {
      fixture.rename.mockImplementation(fixture.actualRename)
    }
    run = makeRun()
    root = join(fixture.directory, run.id)
    await mkdir(root, { recursive: true, mode: 0o700 })
    viewPath = join(root, 'view.json')
  })

  afterEach(async () => {
    vi.useRealTimers()
    vi.restoreAllMocks()
    await rm(fixture.userData, { recursive: true, force: true })
  })

  it('halts active runs into persisted recovery_required on startup and never auto-relaunches', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await writeFile(viewPath, JSON.stringify(run), { mode: 0o600 })
    fixture.engine.mockResolvedValueOnce(run)

    await resumeWorkflowMonitor()

    expect(vi.getTimerCount()).toBe(0)
    await vi.advanceTimersByTimeAsync(60_000)
    expect(fixture.engine).toHaveBeenCalledTimes(1)
    expect(fixture.engine).toHaveBeenCalledWith('engine.py', ['--root', root, 'status'], {
      allowUninitialized: true
    })

    const onDisk = aiInfraRun.parse(JSON.parse(await readFile(viewPath, 'utf8')))
    expect(onDisk).toMatchObject({
      id: run.id,
      status: 'recovery_required',
      recoveryRequired: true,
      hasVariantComparison: true
    })
    expect(onDisk.recoveryReason).toMatch(/restarted/i)

    // Simulate a process restart and confirm recovery state is read from disk, not volatile RAM.
    vi.resetModules()
    const restarted = await import('../workflow-service')
    const fetched = await restarted.getWorkflow(run.id)
    expect(fetched).toMatchObject({
      id: run.id,
      status: 'recovery_required',
      recoveryRequired: true,
      recoveryReason: onDisk.recoveryReason,
      hasVariantComparison: true
    })
    const listed = await restarted.listWorkflows(run.workspaceId)
    expect(listed).toEqual([fetched])
  })

  it('persists advance failures into recovery_required and preserves the reason across restarts', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    await writeFile(viewPath, JSON.stringify({ ...run, canForkBaseline: false }), { mode: 0o600 })
    fixture.engine.mockRejectedValueOnce(new Error('SSH channel closed unexpectedly'))

    await expect(advanceWorkflow(run.id)).rejects.toThrow('SSH channel closed unexpectedly')
    expect(vi.getTimerCount()).toBe(0)

    // Simulate restart where engine status still reflects pre-failure running state.
    vi.resetModules()
    fixture.engine.mockResolvedValueOnce(run)
    const restarted = await import('../workflow-service')
    await restarted.resumeWorkflowMonitor()

    expect(vi.getTimerCount()).toBe(0)
    await expect(restarted.getWorkflow(run.id)).resolves.toMatchObject({
      status: 'recovery_required',
      recoveryRequired: true,
      recoveryReason: 'SSH channel closed unexpectedly'
    })
  })

  it('clears recovery_required on explicit resumeWorkflow and advanceWorkflow calls', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const halted = {
      ...run,
      status: 'recovery_required',
      recoveryRequired: true,
      recoveryReason: 'Interrupted by restart'
    }
    await writeFile(viewPath, JSON.stringify(halted), { mode: 0o600 })
    fixture.engine.mockResolvedValueOnce(run)

    const resumed = await resumeWorkflow(run.id)
    expect(resumed.status).toBe('running')
    expect(resumed.recoveryRequired).toBeUndefined()
    expect(resumed.recoveryReason).toBeUndefined()
    expect(vi.getTimerCount()).toBe(1)

    const persistedAfterResume = aiInfraRun.parse(JSON.parse(await readFile(viewPath, 'utf8')))
    expect(persistedAfterResume.status).toBe('running')
    expect(persistedAfterResume.recoveryRequired).toBeUndefined()
    expect(persistedAfterResume.recoveryReason).toBeUndefined()

    // Explicit advanceWorkflow on a recovery_required run also clears persisted recovery state.
    vi.clearAllTimers()
    await writeFile(viewPath, JSON.stringify(halted), { mode: 0o600 })
    const advancedRun = makeRun({ id: run.id, status: 'awaiting_decision' })
    fixture.engine.mockResolvedValueOnce(advancedRun)

    const advanced = await advanceWorkflow(run.id)
    expect(advanced.status).toBe('awaiting_decision')
    expect(advanced.recoveryRequired).toBeUndefined()
    expect(advanced.recoveryReason).toBeUndefined()
    expect(vi.getTimerCount()).toBe(0)

    const persistedAfterAdvance = aiInfraRun.parse(JSON.parse(await readFile(viewPath, 'utf8')))
    expect(persistedAfterAdvance.status).toBe('awaiting_decision')
    expect(persistedAfterAdvance.recoveryRequired).toBeUndefined()
    expect(persistedAfterAdvance.recoveryReason).toBeUndefined()
  })

  it('recovers an interrupted initialize phase on explicit resume via creation.json', async () => {
    vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
    const creation = {
      id: run.id,
      workspaceId: run.workspaceId,
      goal: run.goal,
      designRoute: 'single'
    }
    await writeFile(join(root, 'creation.json'), JSON.stringify(creation), { mode: 0o600 })
    fixture.engine.mockResolvedValueOnce({ uninitialized: true })

    await resumeWorkflowMonitor()
    expect(vi.getTimerCount()).toBe(0)
    await expect(getWorkflow(run.id)).resolves.toMatchObject({
      phase: 'initialize',
      status: 'recovery_required',
      recoveryRequired: true
    })

    const initialized = makeRun({ id: run.id, phase: 'research', status: 'running' })
    fixture.engine.mockResolvedValueOnce(initialized)
    await expect(resumeWorkflow(run.id)).resolves.toMatchObject({
      phase: 'research',
      status: 'running'
    })
    expect(fixture.engine).toHaveBeenLastCalledWith(
      'engine.py',
      ['--root', root, 'create'],
      creation
    )
    expect(vi.getTimerCount()).toBe(1)
  })

  it('writes view.json via AtomicSnapshotWriter with Windows EPERM rename retry and no temp leftovers', async () => {
    vi.spyOn(process, 'platform', 'get').mockReturnValue('win32')
    const eperm = Object.assign(new Error('EPERM: operation not permitted, rename'), {
      code: 'EPERM'
    })
    fixture.rename.mockRejectedValueOnce(eperm)
    fixture.engine.mockResolvedValueOnce(run)

    await resumeWorkflowMonitor()

    expect(fixture.rename).toHaveBeenCalledTimes(2)
    expect(JSON.parse(await readFile(viewPath, 'utf8'))).toMatchObject({
      id: run.id,
      status: 'recovery_required',
      recoveryRequired: true,
      hasVariantComparison: true
    })
    const leftovers = (await readdir(root)).filter((name) => name.endsWith('.tmp'))
    expect(leftovers).toEqual([])
  })
})

describe('aiInfraDecision structuredGate schema invariants', () => {
  const baseDecision = {
    gate: 'G1',
    token: 'tok-g1',
    decision: 'approve',
    criteria: 'Reduce p99 latency without hurting exact match'
  } as const

  it('remains backwards-compatible with prose-only decisions', () => {
    expect(aiInfraDecision.parse(baseDecision)).toEqual(baseDecision)
  })

  it('defaults minPairs to 6 for paired_ci and accepts valid qualityFloor', () => {
    const parsed = aiInfraDecision.parse({
      ...baseDecision,
      structuredGate: {
        metricKey: ' p99_latency_ms ',
        unit: ' ms ',
        direction: 'minimize',
        minImprovementPct: 10,
        decisionRule: 'paired_ci',
        qualityFloor: {
          metricKey: 'exact_match',
          minValue: 0.98,
          unit: 'ratio'
        }
      }
    })
    expect(parsed.structuredGate).toEqual({
      metricKey: 'p99_latency_ms',
      unit: 'ms',
      direction: 'minimize',
      minImprovementPct: 10,
      decisionRule: 'paired_ci',
      minPairs: 6,
      qualityFloor: {
        metricKey: 'exact_match',
        minValue: 0.98,
        unit: 'ratio'
      }
    })
  })

  it('rejects paired_ci with minPairs below 6 or non-integer values', () => {
    for (const minPairs of [5, 0, -1, 6.5, Number.NaN, Number.POSITIVE_INFINITY]) {
      const result = aiInfraDecision.safeParse({
        ...baseDecision,
        structuredGate: {
          metricKey: 'p99_latency_ms',
          unit: 'ms',
          direction: 'minimize',
          minImprovementPct: 5,
          decisionRule: 'paired_ci',
          minPairs
        }
      })
      expect(result.success).toBe(false)
    }
  })

  it('allows point rule without minPairs and rejects non-positive or non-integer point minPairs', () => {
    const omitted = aiInfraDecision.parse({
      ...baseDecision,
      structuredGate: {
        metricKey: 'tokens_per_sec',
        unit: 'tok/s',
        direction: 'maximize',
        minImprovementPct: 12.5,
        decisionRule: 'point'
      }
    })
    expect(omitted.structuredGate).toEqual({
      metricKey: 'tokens_per_sec',
      unit: 'tok/s',
      direction: 'maximize',
      minImprovementPct: 12.5,
      decisionRule: 'point'
    })

    for (const minPairs of [0, -3, 1.5]) {
      const result = aiInfraDecision.safeParse({
        ...baseDecision,
        structuredGate: {
          metricKey: 'tokens_per_sec',
          unit: 'tok/s',
          direction: 'maximize',
          minImprovementPct: 12.5,
          decisionRule: 'point',
          minPairs
        }
      })
      expect(result.success).toBe(false)
    }
  })

  it('rejects non-positive or non-finite thresholds and invalid qualityFloor or unknown keys', () => {
    for (const minImprovementPct of [
      0,
      -5,
      Number.NaN,
      Number.POSITIVE_INFINITY,
      Number.NEGATIVE_INFINITY
    ]) {
      const result = aiInfraDecision.safeParse({
        ...baseDecision,
        structuredGate: {
          metricKey: 'p99_latency_ms',
          unit: 'ms',
          direction: 'minimize',
          minImprovementPct,
          decisionRule: 'paired_ci'
        }
      })
      expect(result.success).toBe(false)
    }

    for (const qualityFloor of [
      { metricKey: '   ', minValue: 0.9 },
      { metricKey: 'accuracy', minValue: Number.NaN },
      { metricKey: 'accuracy', minValue: Number.POSITIVE_INFINITY },
      { metricKey: 'accuracy', minValue: 0.9, extra: true }
    ]) {
      const result = aiInfraDecision.safeParse({
        ...baseDecision,
        structuredGate: {
          metricKey: 'p99_latency_ms',
          unit: 'ms',
          direction: 'minimize',
          minImprovementPct: 5,
          decisionRule: 'paired_ci',
          qualityFloor
        }
      })
      expect(result.success).toBe(false)
    }

    expect(
      aiInfraDecision.safeParse({
        ...baseDecision,
        structuredGate: {
          metricKey: 'p99_latency_ms',
          unit: 'ms',
          direction: 'minimize',
          minImprovementPct: 5,
          decisionRule: 'paired_ci',
          unexpected: true
        }
      }).success
    ).toBe(false)
  })
})
