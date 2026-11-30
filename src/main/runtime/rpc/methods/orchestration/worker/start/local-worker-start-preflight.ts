import type { OrcaRuntimeService } from '../../../../../orca-runtime'
import type { OrchestrationDb } from '../../../../../orchestration/db/orchestration-db'
import { OrchestrationError } from '../../../../../orchestration/orchestration-error'
import type { OrchestrationEntryCaller } from '../../../../../orchestration/addressing/orchestration-caller-identity'
import type { OrchestrationPartyIdentity as OrchestrationCallerIdentity } from '../../../../../../../shared/orchestration/mailbox/orchestration-party-identity'
import { resolveDispatchAssigneeParty } from '../../../../../orchestration/addressing/orchestration-party'
import type { AgentLaunchModeReceipt as WorkerStartModeReceipt } from '../../../../../../../shared/agent-launch/contracts/agent-launch-intent'
import { resolveDispatchCallerWorktreeId } from '../../orchestration-caller-workspace'
import { chatAssigneeOf, chatWorkerMode } from '../../chat-assignee-admission'
import type { WorkerFollowUp } from '../follow-up/worker-follow-up-placement'
import { preflightWorkerAgentOnHost } from './launch/worker-agent-host-preflight'
import { resolveLocalWorkerStartLaunch } from './launch/worker-opencode-model-preflight'
import {
  assertExplicitWorkerUsable,
  explicitWorkerWorkspace
} from './placement/explicit-worker-terminal-validation'
import { resolveExistingWorkerWorkspace } from './placement/folder-worktree-placement'
import type { placeWorkerAgent } from './placement/worker-start-agent-placement'
import { resolveWorkerWorktreeCreationTarget } from './placement/worker-worktree-creation'
import { lineageModeForResolvedAgent } from './worker-chat-lineage'
import type { WorkerStartInput } from './worker-start-input'
import {
  refuseUnmatchedWorkerSelector,
  workerStartTargetLabel
} from './worker-start-selector-refusal'

const UNCERTAIN_ORCHESTRATION_ERROR_CODES: ReadonlySet<string> = new Set([
  'operation_unknown',
  'request_mismatch'
])

/** Marks pre-effect OrchestrationErrors so callers know no durable state changed. */
export function markPreEffectOrchestrationError(error: unknown): unknown {
  if (
    !(error instanceof OrchestrationError) ||
    UNCERTAIN_ORCHESTRATION_ERROR_CODES.has(error.code)
  ) {
    return error
  }
  const { data } = error
  if (data === undefined) {
    return new OrchestrationError(error.code, error.message, { effectsApplied: false })
  }
  if (typeof data !== 'object' || data === null || Array.isArray(data)) {
    return error
  }
  if ('effectsApplied' in data && data.effectsApplied !== undefined) {
    return error
  }
  return new OrchestrationError(error.code, error.message, { ...data, effectsApplied: false })
}

export async function preflightLocalWorkerStart(args: {
  params: WorkerStartInput
  runtime: OrcaRuntimeService
  db: OrchestrationDb
  coordinator: OrchestrationCallerIdentity | null
  callerSession?: OrchestrationEntryCaller
  mode: WorkerStartModeReceipt
  chatLineage?: boolean
  followUp?: WorkerFollowUp
}) {
  const { runtime, db, coordinator, callerSession, followUp } = args
  try {
    // `--terminal` names a party: a chat by its `/clear` root address, as its Dispatch does.
    const terminal = args.params.terminal && resolveDispatchAssigneeParty(args.params.terminal, db)
    const params = terminal ? { ...args.params, terminal: terminal.address } : args.params
    const chat = terminal ? chatAssigneeOf(terminal) : null
    const requestedWorktree =
      params.worktree ?? (await explicitWorkerWorkspace(runtime, db, terminal))
    const createsWorktree =
      requestedWorktree === 'new-child' || requestedWorktree === 'new-top-level'
    const creationTargetFor = (callerWorktreeId: string) =>
      resolveWorkerWorktreeCreationTarget({
        runtime,
        requestedWorktree,
        repo: params.repo,
        callerWorktreeId,
        crossStoreParent: params.crossStoreParent
      })
    const coordinatorWorktreeId = await refuseUnmatchedWorkerSelector(
      { flag: '--from', value: params.from },
      () => resolveDispatchCallerWorktreeId(runtime, params.from, callerSession)
    )
    const existingWorktree =
      requestedWorktree === 'current' ? `id:${coordinatorWorktreeId}` : requestedWorktree
    const targetLabel = workerStartTargetLabel({
      ...args.params,
      createsWorktree,
      requestedWorktree
    })
    const {
      agent,
      launch,
      warning: retryLaunchWarning
    } = await resolveLocalWorkerStartLaunch({
      params,
      createsWorktree,
      existingWorktree,
      targetLabel,
      runtime,
      resolveTarget: async () =>
        createsWorktree
          ? { repo: (await creationTargetFor(coordinatorWorktreeId)).repoSelector }
          : { worktree: existingWorktree }
    })

    const creationTarget = createsWorktree
      ? await creationTargetFor(coordinatorWorktreeId)
      : undefined
    const resolvedWorktree: Awaited<ReturnType<typeof placeWorkerAgent>>['worktree'] | undefined =
      await refuseUnmatchedWorkerSelector(targetLabel, () =>
        resolveExistingWorkerWorkspace(runtime, creationTarget, existingWorktree)
      )
    if (terminal) {
      await assertExplicitWorkerUsable({
        runtime,
        db,
        terminal,
        from: params.from,
        coordinator,
        resolvedWorktreeId: resolvedWorktree?.id
      })
    }
    const decided = lineageModeForResolvedAgent(runtime, args.mode, { ...args, params, agent })
    const host = { runtime, agent, resolvedWorktree, creationTarget, terminal: params.terminal }
    const mode = chatWorkerMode(await preflightWorkerAgentOnHost({ ...host, mode: decided }), chat)

    if (followUp?.retainedChat) {
      await runtime.ensureStructuredAgentSessionHost()
    }
    return {
      terminal,
      params,
      chat,
      requestedWorktree,
      createsWorktree,
      agent,
      launch,
      retryLaunchWarning,
      creationTarget,
      resolvedWorktree,
      mode
    }
  } catch (error) {
    throw markPreEffectOrchestrationError(error)
  }
}
