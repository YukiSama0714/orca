import { randomUUID } from 'node:crypto'
import { mkdir, mkdtemp, readFile, realpath, rm, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { AiInfraRun } from '../../../shared/ai-infra/workflow'
import {
  advanceWorkflow,
  pauseWorkflow,
  resumeWorkflow,
  resumeWorkflowMonitor
} from '../workflow-service'

const fixture = vi.hoisted(() => ({
  directory: '',
  userData: '',
  engine: vi.fn<(script: string, args: string[]) => Promise<AiInfraRun>>()
}))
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

let run: AiInfraRun
let view: string

beforeEach(async () => {
  fixture.userData = await mkdtemp(join(await realpath(tmpdir()), 'orca-workflow-pause-'))
  fixture.directory = join(fixture.userData, 'profiles', 'local', 'ai-infra')
  fixture.engine.mockReset()
  run = {
    id: randomUUID(),
    workspaceId: 'workspace',
    goal: 'Run the experiment',
    phase: 'research',
    status: 'running',
    updatedAt: '2026-11-28T00:00:00.000Z',
    location: 'local',
    stages: []
  }
  const root = join(fixture.directory, run.id)
  await mkdir(root, { recursive: true, mode: 0o700 })
  view = join(root, 'view.json')
  vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout'] })
})

afterEach(async () => {
  vi.useRealTimers()
  await rm(fixture.userData, { recursive: true, force: true })
})

it('cancels both the pending poll and the poll scheduled by an in-flight advance', async () => {
  const collecting = Promise.withResolvers<void>()
  const finishCollect = Promise.withResolvers<void>()
  const pausing = Promise.withResolvers<void>()
  const finishPause = Promise.withResolvers<void>()
  await writeFile(view, JSON.stringify({ ...run, status: 'paused' }), { mode: 0o600 })
  fixture.engine.mockImplementation(async (_script, [, , action]) => {
    if (action === 'resume') {
      return run
    }
    if (action === 'collect') {
      collecting.resolve()
      await finishCollect.promise
    }
    if (action === 'pause') {
      pausing.resolve()
      await finishPause.promise
      return { ...run, status: 'paused' }
    }
    return run
  })
  await resumeWorkflow(run.id)
  expect(vi.getTimerCount()).toBe(1)
  const advancing = advanceWorkflow(run.id)
  await collecting.promise
  const pause = pauseWorkflow(run.id)
  try {
    expect(vi.getTimerCount()).toBe(0)
    finishCollect.resolve()
    await advancing
    await pausing.promise
    expect(vi.getTimerCount()).toBe(0)
    finishPause.resolve()
    await expect(pause).resolves.toMatchObject({ status: 'paused' })
    await vi.advanceTimersByTimeAsync(30_000)
    expect(vi.getTimerCount()).toBe(0)
    expect(JSON.parse(await readFile(view, 'utf8'))).toMatchObject({ status: 'paused' })
  } finally {
    finishCollect.resolve()
    finishPause.resolve()
    await Promise.allSettled([advancing, pause])
  }
})

it('publishes the resumed view before collecting on the next timer tick', async () => {
  const collecting = Promise.withResolvers<void>()
  await writeFile(view, JSON.stringify({ ...run, status: 'paused' }), { mode: 0o600 })
  fixture.engine.mockImplementation(async (_script, [, , action]) => {
    if (action === 'resume') {
      return run
    }
    if (action === 'collect') {
      collecting.resolve()
      return { ...run, status: 'awaiting_decision' }
    }
    throw new Error(`Unexpected engine action: ${action}`)
  })

  await expect(resumeWorkflow(run.id)).resolves.toMatchObject({ status: 'running' })
  expect(JSON.parse(await readFile(view, 'utf8'))).toMatchObject({ status: 'running' })
  expect(vi.getTimerCount()).toBe(1)
  await vi.advanceTimersByTimeAsync(0)
  expect(vi.getTimerCount()).toBe(0)
  await collecting.promise
  await expect(advanceWorkflow(run.id)).resolves.toMatchObject({ status: 'awaiting_decision' })
})

it('recovers a persisted pause on startup even when the cached view says running', async () => {
  await writeFile(view, JSON.stringify(run), { mode: 0o600 })
  fixture.engine.mockResolvedValueOnce({ ...run, status: 'paused' })

  await resumeWorkflowMonitor()
  expect(JSON.parse(await readFile(view, 'utf8'))).toMatchObject({ status: 'paused' })
  expect(vi.getTimerCount()).toBe(0)
})
