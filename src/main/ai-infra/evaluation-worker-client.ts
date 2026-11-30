import type { AiInfraRun } from '../../shared/ai-infra/workflow'
import type {
  AiInfraOfflineAssessmentSummary,
  AiInfraStructuredGate
} from '../../shared/ai-infra/workflow-structured-gate'
import {
  currentWorkerEntryLayout,
  resolveWorkerThreadEntryPath
} from '../worker-threads/worker-thread-entry-path'
import { WorkerThreadRequestQueue } from '../worker-threads/worker-thread-request-queue'
import { spawnWorkerThread } from '../worker-threads/worker-thread-spawn'
import type {
  WorkerRequestTransport,
  WorkerThreadFactory
} from '../worker-threads/worker-thread-transport'
import type {
  EvaluationWorkerRequest,
  EvaluationWorkerResponse
} from './evaluation-worker-protocol'

const WORKER_ENTRY_FILENAME = 'ai-infra-evaluation-worker-entry.js'
const OPERATION_TIMEOUT_MS = 30_000
const IDLE_TEARDOWN_MS = 60_000

function spawnEvaluationWorker(): WorkerRequestTransport {
  return spawnWorkerThread(
    resolveWorkerThreadEntryPath(currentWorkerEntryLayout(__dirname), WORKER_ENTRY_FILENAME),
    { name: 'orca-ai-infra-evaluation' }
  )
}

export class EvaluationWorkerClient {
  private readonly queue: WorkerThreadRequestQueue<
    EvaluationWorkerRequest,
    EvaluationWorkerResponse
  >

  constructor(
    factory: WorkerThreadFactory = spawnEvaluationWorker,
    private readonly timeoutMs = OPERATION_TIMEOUT_MS
  ) {
    this.queue = new WorkerThreadRequestQueue({
      factory,
      idleTeardownMs: IDLE_TEARDOWN_MS,
      maxConsecutiveDeaths: 2,
      awaitRetirement: true,
      createUnavailableError: (message) => new Error(message),
      describeTimeout: (ms) => `AI Infra evaluation worker timed out after ${ms}ms`,
      describeExit: (code) => `AI Infra evaluation worker exited with code ${code}`,
      describeCrashLoop: (lastError) =>
        `AI Infra evaluation worker crashed repeatedly: ${lastError}`,
      onUnavailable: (error) => console.warn('[AI Infra] evaluation worker unavailable:', error)
    })
  }

  async freeze(params: {
    readonly runDir: string
    readonly runId: string
    readonly structuredGate: AiInfraStructuredGate
    readonly workspaceRoot?: string
    readonly hostKind?: 'local' | 'remote_ssh'
  }): Promise<void> {
    const response = await this.queue.dispatch(
      (id) => ({ id, kind: 'freeze', ...params }),
      this.timeoutMs
    )
    if (!response.ok) {
      throw new Error(response.error)
    }
  }

  async sync(
    runDir: string,
    run: AiInfraRun
  ): Promise<AiInfraOfflineAssessmentSummary | undefined> {
    const response = await this.queue.dispatch(
      (id) => ({ id, kind: 'sync', runDir, run }),
      this.timeoutMs
    )
    if (!response.ok) {
      throw new Error(response.error)
    }
    return response.summary
  }

  dispose(): void {
    this.queue.dispose()
  }
}

let sharedClient: EvaluationWorkerClient | null = null
let customFactory: WorkerThreadFactory | undefined

export function setEvaluationWorkerFactory(factory?: WorkerThreadFactory): void {
  sharedClient?.dispose()
  sharedClient = null
  customFactory = factory
}

export function getEvaluationWorkerClient(): EvaluationWorkerClient {
  sharedClient ??= new EvaluationWorkerClient(customFactory ?? spawnEvaluationWorker)
  return sharedClient
}
