import { afterEach, describe, expect, it, vi } from 'vitest'
import { LOCAL_EXECUTION_HOST_ID } from '../../../../../../shared/execution-host/execution-host'
import { narrowStructuredLaunchSeedOptions } from '../../../../../../shared/native-chat/input/session-options/native-chat-session-option-defaults'
import { acpStructuredAgentDefinition } from '../../../../../acp/session/acp-structured-agent-definitions'
import { ANTIGRAVITY_LAUNCH_SPEC } from '../../../../../antigravity/antigravity-acp-launch-spec'
import type { AgentSessionAttachParams } from '../../../../../native-chat/agent-session-wire/acquisition/structured-agent-session-attach'
import {
  createQueuedMessageTestRig,
  type QueuedMessageTestRig
} from '../../../../../native-chat/agent-session-wire/host/testing/structured-agent-session-queued-message-rig.test-fixture'
import { eventually } from '../../../../../native-chat/agent-session-wire/host/testing/structured-agent-session-queued-message-rig-provider.test-fixture'
import {
  HOST_TEST_NOW,
  HOST_TEST_SESSION as SESSION
} from '../../../../../native-chat/agent-session-wire/host/testing/structured-agent-session-host-test-data.test-fixture'
import { setStructuredAgentSessionHost } from '../../../../../native-chat/agent-session-wire/host/structured-agent-session-registry'
import { StructuredAgentRegistry } from '../../../../../native-chat/agent-session-wire/providers/structured-agent-registry'
import { claudeAndCodexDeclared } from '../../../../../native-chat/agent-session-wire/providers/testing/structured-agent-session-adapter-router.test-fixture'
import {
  closeStructuredAgentSessionChild,
  STARTING_AGENT_STOPPING_REASON
} from '../../../../agent-session/lifecycle/structured-agent-session-close'
import type { OrcaRuntimeService } from '../../../../orca-runtime'
import { observeStructuredSession } from '../../../../orchestration/terminal-authority/structured-sessions/structured-worker-authority'
import {
  resolveWorkerLaunchPreferences,
  structuredWorkerLaunchReceipt
} from '../worker/start/launch/worker-launch-preferences'
import {
  createStructuredWorkerSession,
  releaseStructuredWorkerSession,
  sendStructuredWorkerPreamble
} from './orchestration-structured-worker-session'
import type * as AwakeClock from '../../../../../power/awake-clock'

// The startup ceiling reads this clock; pinning it keeps a loaded runner from passing the ceiling before the send budget ends.
let pinnedNow: number | null = null
vi.mock('../../../../../power/awake-clock', async (importOriginal) => {
  const actual = await importOriginal<typeof AwakeClock>()
  return { ...actual, awakeNow: () => pinnedNow ?? actual.awakeNow() }
})

let rig: QueuedMessageTestRig | null = null
const createdSessions: string[] = []

afterEach(async () => {
  vi.restoreAllMocks()
  pinnedNow = null
  for (const sessionId of createdSessions.splice(0)) {
    releaseStructuredWorkerSession(sessionId)
  }
  setStructuredAgentSessionHost(null)
  await rig?.dispose()
  rig = null
})

function sendBrief(current: QueuedMessageTestRig) {
  return sendStructuredWorkerPreamble({
    host: current.host,
    sessionId: SESSION,
    dispatchId: 'ctx_slow',
    preamble: 'the brief',
    from: { kind: 'agent', senders: [], orchestration: null },
    budgetMs: 50
  })
}

/** A worker whose agent process is still being acquired: a restarted host holds its next start. */
async function workerWithHeldStart(ceilingMs?: number): Promise<{
  current: QueuedMessageTestRig
  release: () => void
}> {
  const current = await createQueuedMessageTestRig({
    restartable: true,
    ...(ceilingMs ? { hostDeps: { startupLimits: { ceilingMs } } } : {})
  })
  rig = current
  await current.crashRestartHostFromDisk()
  setStructuredAgentSessionHost(current.host)
  // The rig's first host already started an agent; count only the held start's acquire from here.
  current.starts.mockClear()
  return { current, release: current.holdNextStart() }
}

function briefSends(current: QueuedMessageTestRig): number {
  return current.dispatch.mock.calls.filter(([input]) =>
    JSON.stringify(input).includes('the brief')
  ).length
}

describe('a structured worker whose agent is slow to start', () => {
  it('reads as starting past the budget, then delivers its brief once when the agent attaches', async () => {
    const { current, release } = await workerWithHeldStart()
    expect(await sendBrief(current)).toBe('starting')
    expect(briefSends(current)).toBe(0)
    release()
    await eventually(() => expect(briefSends(current)).toBe(1))
    await current.host.flushAllStreamedEvents()
    expect(briefSends(current)).toBe(1)
  })

  it('returns from a stop at once while the acquire never settles, without claiming stopped', async () => {
    const { current, release } = await workerWithHeldStart()
    expect(await sendBrief(current)).toBe('starting')
    // Held for the whole stop: the acquire never settles while the stop runs.
    // A close before the acquire begins cancels the start before any spawn; this case needs it held.
    await eventually(() => expect(current.starts).toHaveBeenCalled())
    const closed = await closeStructuredAgentSessionChild(SESSION)
    expect(closed).toMatchObject({
      stopped: false,
      closeAttempted: true,
      reason: STARTING_AGENT_STOPPING_REASON
    })
    let ended: boolean | undefined
    void closed.whenStartEnds?.then((stopped) => (ended = stopped))
    await Promise.resolve()
    expect(ended).toBeUndefined()
    expect(observeStructuredSession(SESSION).status).not.toBe('exited')
    // Teardown drains the host's start work, so let the held acquire go.
    release()
    await closed.whenStartEnds
  })

  it('closes the child a cancelled acquire brings up late, then settles stopped', async () => {
    const { current, release } = await workerWithHeldStart()
    expect(await sendBrief(current)).toBe('starting')
    // A close before the acquire begins cancels the start before any spawn; this case needs it held.
    await eventually(() => expect(current.starts).toHaveBeenCalled())
    const closed = await closeStructuredAgentSessionChild(SESSION)
    expect(closed.stopped).toBe(false)
    // The acquire ignored the abort and returns a live child after the close.
    release()
    expect(await closed.whenStartEnds).toBe(true)
    expect(current.releaseAcquisition).toHaveBeenCalledTimes(1)
    expect(observeStructuredSession(SESSION).status).toBe('exited')
    expect(briefSends(current)).toBe(0)
  })

  it('stops reading as starting once the ceiling fails a start whose acquire never returns', async () => {
    pinnedNow = 0
    const { current, release } = await workerWithHeldStart(300)
    expect(await sendBrief(current)).toBe('starting')
    // Pass the ceiling only once the acquire is held, so it fails a start that is acquiring.
    await eventually(() => expect(current.starts).toHaveBeenCalled())
    pinnedNow = 300
    // The ceiling rejects the held brief; the worker must not keep claiming its agent is starting.
    await eventually(async () => {
      const page = await current.host.history({ sessionId: SESSION, direction: 'tail' })
      expect(page.ok && page.page.submissions?.[0]?.dispatchState).toBe('rejected')
    })
    expect(current.host.reads.agentStarting(SESSION)).toBe(false)
    expect(observeStructuredSession(SESSION).reason).not.toMatch(/still starting/)
    release()
  })

  it('keeps an attached agent that has not taken its brief as pending', async () => {
    const current = await createQueuedMessageTestRig()
    rig = current
    setStructuredAgentSessionHost(current.host)
    expect(await sendBrief(current)).toBe('pending')
  })
})

describe('structured worker model and effort isolation', () => {
  it('accepts antigravity xhigh/max and stops saved chat effort from leaking onto explicit --model workers', async () => {
    const xhigh = resolveWorkerLaunchPreferences({
      agent: 'antigravity',
      model: 'gemini-4-neon',
      effort: 'xhigh'
    })
    expect(xhigh.preferences).toEqual({ model: 'gemini-4-neon', effort: 'xhigh' })
    expect(
      resolveWorkerLaunchPreferences({
        agent: 'antigravity',
        model: 'gemini-4-neon',
        effort: 'max'
      }).preferences
    ).toEqual({ model: 'gemini-4-neon', effort: 'max' })

    vi.spyOn(Date, 'now').mockReturnValue(HOST_TEST_NOW)
    const codex = claudeAndCodexDeclared().registration('codex')!
    const current = await createQueuedMessageTestRig({
      hostDeps: {
        agents: new StructuredAgentRegistry([
          codex,
          {
            definition: acpStructuredAgentDefinition(ANTIGRAVITY_LAUNCH_SPEC),
            adapter: codex.adapter
          }
        ])
      }
    })
    rig = current
    setStructuredAgentSessionHost(current.host)

    const savedChatSelection = { model: 'gemini-4-neon', effort: 'low', permissionMode: 'auto' }
    // oxlint-disable-next-line typescript/consistent-type-assertions -- SAFETY: createStructuredWorkerSession uses only these runtime methods.
    const runtime = {
      ensureStructuredAgentSessionHost: async () => {},
      publishStructuredAgentSessionTab: async () => {},
      resolveStructuredAgentSessionCreateIntent: async (input: {
        envelope: AgentSessionAttachParams['envelope']
        agent: AgentSessionAttachParams['agent']
      }): Promise<AgentSessionAttachParams> => ({
        envelope: input.envelope,
        location: {
          executionHostId: LOCAL_EXECUTION_HOST_ID,
          wslDistro: null,
          workspaceId: 'wt-1',
          workspaceKind: 'git-worktree'
        },
        provider: input.agent,
        agent: input.agent,
        accountHome: { variable: 'GEMINI_HOME', path: '/private-fixture/.gemini' },
        options: savedChatSelection,
        runtimeKind: 'native'
      })
    } as unknown as OrcaRuntimeService

    const withXhigh = await createStructuredWorkerSession({
      runtime,
      worktreeId: 'wt-1',
      agent: 'antigravity',
      dispatchId: 'ctx_xhigh',
      options: narrowStructuredLaunchSeedOptions(xhigh.preferences)
    })
    createdSessions.push(withXhigh.identity.sessionId)
    expect(withXhigh.options).toEqual({ model: 'gemini-4-neon', effort: 'xhigh' })
    expect(
      current.host.deps.store.requireWritableRecord(withXhigh.identity.sessionId).permissionMode
    ).toBe('auto')
    expect(structuredWorkerLaunchReceipt(xhigh.receipt, withXhigh.options).effective).toEqual({
      agent: 'antigravity',
      model: 'gemini-4-neon',
      effort: 'xhigh'
    })

    const explicitModelOnly = await createStructuredWorkerSession({
      runtime,
      worktreeId: 'wt-1',
      agent: 'antigravity',
      dispatchId: 'ctx_model_only',
      options: { model: 'gemini-4-neon' }
    })
    createdSessions.push(explicitModelOnly.identity.sessionId)
    expect(explicitModelOnly.options).toEqual({ model: 'gemini-4-neon' })
    expect(
      current.host.deps.store.requireWritableRecord(explicitModelOnly.identity.sessionId)
        .permissionMode
    ).toBe('auto')

    const inherited = await createStructuredWorkerSession({
      runtime,
      worktreeId: 'wt-1',
      agent: 'antigravity',
      dispatchId: 'ctx_default'
    })
    createdSessions.push(inherited.identity.sessionId)
    expect(inherited.options).toEqual({ model: 'gemini-4-neon', effort: 'low' })
  })
})
