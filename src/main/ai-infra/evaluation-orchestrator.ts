import { join, resolve } from 'node:path'
import { AssessmentService } from '../../shared/ai-infra/benchmark-assessment'
import type { AssessmentResult } from '../../shared/ai-infra/benchmark-contracts'
import type { CleanupFacts, LeaseFacts } from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import type { Verdict } from '../../shared/ai-infra/run-verdict'
import type {
  AiInfraNarrativeContradiction,
  AiInfraOfflineAssessmentSummary
} from '../../shared/ai-infra/workflow-structured-gate'
import {
  collectAssessmentAllowedRefs,
  createArtifactReadStore,
  createAssessmentArtifactPort,
  sha256Hex
} from './artifact-read-store'
import {
  latestOfflineAssessmentSummary,
  listOfflineAssessments,
  readContainedRunFile,
  readOfflineAssessment,
  summarizePersistedAssessment,
  writeOfflineAssessment,
  type PersistedOfflineAssessment
} from './evaluation-assessment-store'
import { buildEvidenceInput, commitStageArtifactsToRunStore } from './evaluation-evidence-bridge'
import {
  auditNarrativeAgainstAssessment,
  overallAssessmentVerdict,
  type AgentHandoffNarrative
} from './evaluation-narrative-audit'
import {
  EVALUATION_STORE_NAMESPACE,
  freezeStructuredGateProtocol,
  readFrozenProtocol,
  type EvaluationStageRole,
  type FrozenStructuredGateProtocol
} from './evaluation-protocol-builder'
import { RunStoreDatabase, type CommittedRecord } from './run-store-database'
import type { StageResultsDocument } from './stage-results-parser'
import { captureWorkspaceSnapshot, type WorkspaceSnapshot } from './workspace-snapshot'

export {
  auditNarrativeAgainstAssessment,
  freezeStructuredGateProtocol,
  latestOfflineAssessmentSummary,
  listOfflineAssessments,
  readFrozenProtocol,
  readOfflineAssessment,
  summarizePersistedAssessment,
  type AgentHandoffNarrative,
  type EvaluationStageRole,
  type FrozenStructuredGateProtocol,
  type PersistedOfflineAssessment
}

export type EvaluateStageOfflineOptions = {
  readonly runDir: string
  readonly runId?: string
  readonly stageId: string
  readonly stageRole: EvaluationStageRole
  readonly attemptId: string
  readonly frozenProtocol?: FrozenStructuredGateProtocol
  readonly runStore?: RunStoreDatabase
  readonly committedRecord?: CommittedRecord
  readonly results?: StageResultsDocument | Uint8Array | string
  readonly baselineResults?: StageResultsDocument | Uint8Array | string
  readonly handoff?: AgentHandoffNarrative | null
  readonly verifiedEvidenceIds?: ReadonlySet<string>
  readonly workspaceRoot?: string
  readonly workspaceSnapshot?: WorkspaceSnapshot | null
  readonly candidateId?: string
  readonly cleanup?: CleanupFacts
  readonly resourceLeases?: LeaseFacts
  readonly hostKind?: 'local' | 'remote_ssh'
  readonly clock?: () => string
}

export type EvaluateStageOfflineResult = {
  readonly assessment: AssessmentResult
  readonly verdict: Verdict
  readonly summary: AiInfraOfflineAssessmentSummary
  readonly narrativeContradictions: readonly AiInfraNarrativeContradiction[]
  readonly filePath: string
  readonly sha256: string
  readonly committedRecord: CommittedRecord
}

const toBytes = (input: StageResultsDocument | Uint8Array | string): Uint8Array =>
  input instanceof Uint8Array
    ? input
    : Buffer.from(typeof input === 'string' ? input : JSON.stringify(input), 'utf8')

function tryReadLatestCommitted(
  runStore: RunStoreDatabase,
  attemptId: string
): CommittedRecord | null {
  try {
    return runStore.getLatestRecord(attemptId)
  } catch (error) {
    if (error instanceof PublicError && error.code === 'NoCommittedRecord') {
      return null
    }
    throw error
  }
}

export async function evaluateStageOffline(
  options: EvaluateStageOfflineOptions
): Promise<EvaluateStageOfflineResult> {
  const runDir = resolve(options.runDir)
  const frozen = options.frozenProtocol ?? (await readFrozenProtocol(runDir))
  if (!frozen) {
    throw new PublicError('InvalidRequest', {
      stage: 'assess',
      message: 'Cannot run offline evaluation without a frozen structured-gate protocol.'
    })
  }
  const runStore =
    options.runStore ?? (await RunStoreDatabase.open(frozen.storeRoot, EVALUATION_STORE_NAMESPACE))
  const runId =
    options.runId ??
    (typeof frozen.protocol.taskParameters.runId === 'string'
      ? frozen.protocol.taskParameters.runId
      : 'run')

  let committed = options.committedRecord ?? tryReadLatestCommitted(runStore, options.attemptId)
  if (!committed) {
    const resultsBytes =
      options.results !== undefined
        ? toBytes(options.results)
        : await readContainedRunFile(
            runDir,
            join(runDir, 'control', 'store', 'stages', options.stageId, 'files', 'results.json')
          )
    if (!resultsBytes) {
      throw new PublicError('ArtifactUnavailable', {
        stage: 'assess',
        attemptId: options.attemptId,
        message: `Stage '${options.stageId}' has no committed execution record or results.json.`
      })
    }
    const workspaceSnapshot =
      options.workspaceSnapshot !== undefined
        ? options.workspaceSnapshot
        : options.workspaceRoot
          ? await captureWorkspaceSnapshot(options.workspaceRoot, {
              preferredKind:
                frozen.protocol.candidateContract.kind === 'git-commit'
                  ? 'git-commit'
                  : 'folder-tree'
            })
          : null
    committed = await commitStageArtifactsToRunStore({
      runId,
      stageId: options.stageId,
      stageRole: options.stageRole,
      attemptId: options.attemptId,
      frozen,
      runStore,
      resultsBytes,
      baselineResultsBytes:
        options.baselineResults !== undefined ? toBytes(options.baselineResults) : undefined,
      workspaceSnapshot,
      candidateId: options.candidateId,
      cleanup: options.cleanup,
      resourceLeases: options.resourceLeases,
      hostKind: options.hostKind,
      clock: options.clock
    })
  }

  const evidence = buildEvidenceInput(frozen.prepared, committed)
  const backingPort = createArtifactReadStore({ runRoot: runDir, runStores: [runStore] })
  const allowedRefs = collectAssessmentAllowedRefs(
    frozen.prepared,
    committed.payload,
    committed.recordRef
  )
  const assessmentPort = createAssessmentArtifactPort(allowedRefs, backingPort)
  const outcome = await new AssessmentService({ clock: options.clock }).assess(
    frozen.prepared,
    evidence,
    assessmentPort,
    sha256Hex
  )
  if (!outcome.ok) {
    throw new PublicError(outcome.error.code, {
      stage: outcome.error.stage,
      attemptId: options.attemptId,
      message: outcome.error.message,
      fieldErrors: outcome.error.fieldErrors
    })
  }

  const verdict = overallAssessmentVerdict(outcome.result)
  const narrativeContradictions = auditNarrativeAgainstAssessment(options.handoff, outcome.result, {
    verifiedEvidenceIds: options.verifiedEvidenceIds
  })
  const persisted: PersistedOfflineAssessment = {
    schemaVersion: 1,
    stageId: options.stageId,
    stageRole: options.stageRole,
    attemptId: committed.payload.attemptId,
    verdict,
    assessment: outcome.result,
    narrativeContradictions
  }
  const { filePath, sha256 } = await writeOfflineAssessment(runDir, persisted)
  return {
    assessment: outcome.result,
    verdict,
    summary: summarizePersistedAssessment(persisted),
    narrativeContradictions,
    filePath,
    sha256,
    committedRecord: committed
  }
}
