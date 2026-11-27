import { readAgentJournalTurn } from '../../../../../../../shared/agent-session/lifecycle/records/agent-session-turn-record'
import { IS_ORCA_PLUS } from '../../../../../../../shared/app-lifecycle/identity/desktop-flavor'
import { getStructuredAgentSessionHost } from '../../../../../../native-chat/agent-session-wire/host/structured-agent-session-registry'
import { structuredPointerCallerKey } from '../../../../../orchestration/mailbox/structured-pointer/structured-mailbox-pointer-host'
import { sessionIdFromStructuredWorkerIncarnation } from '../../../../../orchestration/terminal-authority/structured-sessions/structured-worker-incarnation'
import type { DispatchContextRow } from '../../../../../orchestration/db/orchestration-records'

export async function projectDispatchTurnReceipt(dispatch: DispatchContextRow, exact: boolean) {
  if (!IS_ORCA_PLUS || !exact || dispatch.completed_at) {
    return {}
  }
  const turnReceipt = await readDispatchTurnReceipt(dispatch).catch(() => undefined)
  return turnReceipt ? { turnReceipt } : {}
}

/** Bind the ended turn to this coordinator's native send, even when a chat has multiple assignments. */
async function readDispatchTurnReceipt(dispatch: DispatchContextRow) {
  const session = sessionIdFromStructuredWorkerIncarnation(dispatch.process_incarnation)
  const host = getStructuredAgentSessionHost()
  if (!session || !host) {
    return undefined
  }
  const journal = await host.journalReads(session)
  const turn = await journal.newestTurn()
  if (turn?.state !== 'completed' || !turn.completedAt || !turn.userItemId) {
    return undefined
  }
  const send = await journal.acceptedSendOfRow(turn.userItemId)
  const operation = send?.queuedMessageId ?? send?.clientMessageId
  const row =
    operation && host.deps.store.getOperationRow(structuredPointerCallerKey(dispatch.id), operation)
  if (!row || row.outcome.status !== 'succeeded' || row.outcome.sessionId !== session) {
    return undefined
  }
  const limit = await journal.usageLimitCut()
  const cut = limit && readAgentJournalTurn((await journal.itemDetail(limit.turnItemId))?.body)
  const limited = cut?.turnId === turn.turnId
  const latest = await journal.newestTurn()
  if (latest?.turnId !== turn.turnId || (await journal.pendingSubmissions()).length > 0) {
    return undefined
  }
  return {
    session,
    task: dispatch.task_id,
    dispatch: dispatch.id,
    endedAt: turn.completedAt,
    kind: limited ? 'provider_usage_limit' : 'waiting_worker_receipt',
    ...(limited && limit?.resetsAt ? { retryAt: limit.resetsAt } : {})
  }
}
