import { afterEach, describe, expect, it, vi } from 'vitest'
import '../../../../../orchestration/db/contract-constants'
import '../../../../../orchestration/db/messages/mailbox-routing-page'
import '../../../../../orchestration/db/dispatch-row-writer'
import '../../../../../orchestration/db/attempt-outcome-projection'
import { retireCoordinatorPaneRuns } from '../../../../../orchestration/db/runs/retired-coordinator-runs'
import { OrchestrationError } from '../../../../../orchestration/orchestration-error'
import { mapRuntimeError } from '../../../../responses/rpc-response'
import {
  coordinatorPaneKey,
  createWorkerReleaseFixture
} from '../release/worker-release.test-fixture'
import { markPreEffectOrchestrationError } from './local-worker-start-preflight'

const META = { runtimeId: 'rt' }

describe('pre-effect worker-start and follow-up send refusal contract', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('marks retired-coordinator worker-start and follow-up send as consumer_fenced with effectsApplied: false', async () => {
    const { db, activeRunId, call, startSettledWorker } = createWorkerReleaseFixture()
    try {
      const settled = await startSettledWorker('succeeded')
      const dispatchesBefore = db.db.prepare('SELECT count(*) AS n FROM dispatch_contexts').get()
      const receiptsBefore = db.db.prepare('SELECT count(*) AS n FROM mutation_receipts').get()

      retireCoordinatorPaneRuns(db, coordinatorPaneKey)

      const startError = await call('orchestration.workerStart', {
        from: 'term_coord',
        run: activeRunId,
        spec: 'next stage',
        agent: 'codex'
      }).catch((error: unknown) => error)
      expect(mapRuntimeError('req-start', META, startError).error).toMatchObject({
        code: 'consumer_fenced',
        data: { effectsApplied: false }
      })

      const followUpError = await call('orchestration.send', {
        from: 'term_coord',
        to: `dispatch:${settled.dispatchId}`,
        subject: 'follow-up stage',
        body: 'continue'
      }).catch((error: unknown) => error)
      expect(mapRuntimeError('req-send', META, followUpError).error).toMatchObject({
        code: 'consumer_fenced',
        data: { effectsApplied: false }
      })

      expect(db.db.prepare('SELECT count(*) AS n FROM dispatch_contexts').get()).toEqual(
        dispatchesBefore
      )
      expect(db.db.prepare('SELECT count(*) AS n FROM mutation_receipts').get()).toEqual(
        receiptsBefore
      )
    } finally {
      db.close()
    }
  })

  it('preserves effectsApplied: false through mapRuntimeError for pre-effect send and preflight refusals', async () => {
    const { db, runtime, activeRunId, call } = createWorkerReleaseFixture()
    try {
      const missingDispatch = await call('orchestration.send', {
        from: 'term_coord',
        to: 'dispatch:disp_missing',
        subject: 'hi'
      }).catch((error: unknown) => error)
      expect(mapRuntimeError('req-1', META, missingDispatch).error).toMatchObject({
        code: 'dispatch_not_found',
        data: { effectsApplied: false }
      })

      const unsupportedTarget = await call('orchestration.send', {
        from: 'term_coord',
        to: 'task:task_1',
        subject: 'hi'
      }).catch((error: unknown) => error)
      expect(mapRuntimeError('req-2', META, unsupportedTarget).error).toMatchObject({
        code: 'invalid_argument',
        data: { effectsApplied: false }
      })

      const badDeps = await call('orchestration.workerStart', {
        from: 'term_coord',
        run: activeRunId,
        spec: 'bad deps',
        deps: 'not-json'
      }).catch((error: unknown) => error)
      expect(mapRuntimeError('req-3', META, badDeps).error).toMatchObject({
        code: 'invalid_argument',
        data: { effectsApplied: false }
      })

      vi.spyOn(runtime, 'showManagedTerminalWorkspace').mockResolvedValue(
        // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: preflight reads only workspace and repo ids.
        { id: 'repo::worktree', repoId: 'repo' } as never
      )
      vi.spyOn(runtime, 'detectProjectLaunchContext').mockResolvedValue({
        agents: ['claude'],
        workspaceKind: 'git-worktree',
        executionContext: { kind: 'ssh' }
      })
      const unavailableAgent = await call('orchestration.workerStart', {
        from: 'term_coord',
        run: activeRunId,
        spec: 'needs codex',
        agent: 'codex'
      }).catch((error: unknown) => error)
      expect(mapRuntimeError('req-4', META, unavailableAgent).error).toMatchObject({
        code: 'worker_agent_unavailable',
        data: { effectsApplied: false, agent: 'codex', reason: 'not_installed' }
      })
    } finally {
      db.close()
    }
  })

  it('never tags uncertain errors or overwrites effectsApplied: true in markPreEffectOrchestrationError', () => {
    const unknown = new OrchestrationError('operation_unknown', 'unknown')
    const mismatch = new OrchestrationError('request_mismatch', 'mismatch')
    const applied = new OrchestrationError('consumer_fenced', 'after effect', {
      effectsApplied: true,
      detail: 'kept'
    })
    const tagged = markPreEffectOrchestrationError(
      new OrchestrationError('worker_not_restartable', 'closed', { reason: 'gone' })
    )

    expect(markPreEffectOrchestrationError(unknown)).toBe(unknown)
    expect(markPreEffectOrchestrationError(mismatch)).toBe(mismatch)
    expect(markPreEffectOrchestrationError(applied)).toBe(applied)
    expect(mapRuntimeError('req-5', META, tagged).error).toMatchObject({
      code: 'worker_not_restartable',
      data: { effectsApplied: false, reason: 'gone' }
    })
  })
})
