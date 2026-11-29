import type { RuntimeTerminalClose } from '../../shared/terminal/runtime/runtime-terminal-contracts'
import { resolveOrchestrationCaller } from '../runtime/rpc/methods/orchestration/runs/run-scope'
import { createBoundRun } from '../runtime/rpc/methods/orchestration/runs/runs'
import type { PreparedLocalCoordinator } from './workflow-coordinator-preflight'

export { inspectLocalCoordinator, prepareLocalCoordinator } from './workflow-coordinator-preflight'

type Runtime = PreparedLocalCoordinator['runtime']

export async function retireCoordinatorTerminal(
  runtime: Pick<Runtime, 'closeTerminal'>,
  terminalHandle: string
): Promise<{ retired: boolean; close?: RuntimeTerminalClose; error?: unknown }> {
  try {
    const close = await runtime.closeTerminal(terminalHandle)
    return {
      retired:
        close?.ptyKilled === true &&
        close.ptyStopVerdict !== 'live' &&
        close.ptyStopVerdict !== 'unverifiable',
      close
    }
  } catch (error) {
    return { retired: false, error }
  }
}

export class WorkflowBindError extends Error {
  constructor(
    cause: unknown,
    readonly spawnAttempted: boolean,
    readonly terminal?: string,
    readonly retirement?: Awaited<ReturnType<typeof retireCoordinatorTerminal>>
  ) {
    super(cause instanceof Error ? cause.message : String(cause), { cause })
  }
}

export async function bindWorkflowRun(prepared: PreparedLocalCoordinator, goal: string) {
  const { runtime, selector } = prepared
  let terminal: string | undefined
  let spawnAttempted = false
  try {
    const createTerminal = runtime.createTerminal.bind(runtime)
    spawnAttempted = true
    terminal = (
      await createTerminal(selector, {
        title: 'AI Infra · Coordinator',
        focus: false,
        activate: false,
        surfaceOwner: false
      })
    ).handle
    const caller = resolveOrchestrationCaller(runtime, {
      callerTerminalHandle: terminal,
      callerSession: undefined,
      requireStablePane: true
    })
    const run = createBoundRun(runtime, caller, terminal, goal)
    return { terminal, runId: run.id }
  } catch (error) {
    const retirement = terminal ? await retireCoordinatorTerminal(runtime, terminal) : undefined
    throw new WorkflowBindError(error, spawnAttempted, terminal, retirement)
  }
}
