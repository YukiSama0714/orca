import type { PreparedEvaluation } from '../../shared/ai-infra/benchmark-contracts'
import { canonicalEncode } from '../../shared/ai-infra/canonical-json'
import type {
  ArtifactRef,
  AttemptContext,
  CleanupFacts,
  EvidenceInput,
  ExecutionRecordPayload,
  LeaseFacts
} from '../../shared/ai-infra/execution-contract'
import { sha256Hex } from './artifact-read-store'
import {
  EVALUATION_STORE_NAMESPACE,
  type EvaluationStageRole,
  type FrozenStructuredGateProtocol
} from './evaluation-protocol-builder'
import {
  createStoreArtifactRef,
  type CommittedRecord,
  type RetainedBlob,
  type RunStoreDatabase
} from './run-store-database'
import { projectStageProofChecks } from './stage-proof-projection'
import { parseStageResultsBytes } from './stage-results-parser'
import { toContractId } from './structured-gate-protocol-spec'
import type { WorkspaceSnapshot } from './workspace-snapshot'

export type BridgeStageExecutionOptions = {
  readonly runId: string
  readonly stageId: string
  readonly stageRole: EvaluationStageRole
  readonly attemptId: string
  readonly frozen: FrozenStructuredGateProtocol
  readonly runStore: RunStoreDatabase
  readonly resultsBytes: Uint8Array
  readonly baselineResultsBytes?: Uint8Array
  readonly workspaceSnapshot?: WorkspaceSnapshot | null
  readonly candidateId?: string
  readonly cleanup?: CleanupFacts
  readonly resourceLeases?: LeaseFacts
  readonly hostKind?: 'local' | 'remote_ssh'
  readonly clock?: () => string
}

const STEP_ID = 'stage-offline-eval'

function serializeCandidateManifest(
  snapshot: WorkspaceSnapshot | null | undefined,
  workspaceKind: 'git-commit' | 'folder-tree',
  stageId: string,
  resultsSha256: string
): Uint8Array {
  if (snapshot?.workspaceKind === 'git-commit') {
    return canonicalEncode({
      schemaVersion: 1,
      workspaceKind: 'git-commit',
      headCommit: snapshot.headCommit,
      workspaceRevision: snapshot.workspaceRevision
    })
  }
  if (snapshot?.workspaceKind === 'folder-tree') {
    return canonicalEncode({
      schemaVersion: 1,
      workspaceKind: 'folder-tree',
      folderTreeSha256: snapshot.folderTreeSha256,
      fileCount: snapshot.fileCount,
      totalBytes: snapshot.totalBytes
    })
  }
  return canonicalEncode({ schemaVersion: 1, workspaceKind, stageId, resultsSha256 })
}

export function buildEvidenceInput(
  prepared: PreparedEvaluation,
  committed: CommittedRecord
): EvidenceInput {
  return {
    schemaVersion: 1,
    recordRef: structuredClone(committed.recordRef),
    recordDigest: committed.recordRef.artifact.sha256,
    task: structuredClone(prepared.task),
    taskSource: 'prepared_ref',
    record: structuredClone(committed.payload),
    artifactChecks: committed.payload.artifacts.map((ref) => ({
      ref: structuredClone(ref),
      status: 'verified' as const
    }))
  }
}

export async function commitStageArtifactsToRunStore(
  options: BridgeStageExecutionOptions
): Promise<CommittedRecord> {
  const now = (options.clock ?? (() => new Date().toISOString()))()
  const { frozen } = options
  const { protocol, prepared } = frozen
  const candidateId = toContractId(
    options.candidateId ?? `candidate-${options.stageId}`,
    'candidate'
  )
  const attemptId = toContractId(options.attemptId, 'attempt')
  const runId = toContractId(options.runId, 'run')
  const controlDomain = prepared.requiredEvidence[0]?.allowedControlDomains[0] ?? 'local-host'
  const hostKind = options.hostKind ?? (controlDomain === 'remote-ssh' ? 'remote_ssh' : 'local')
  const workspaceKind =
    prepared.candidateContract.kind === 'git-commit' ? 'git-commit' : 'folder-tree'

  const retainedBlobs: RetainedBlob[] = []
  const retain = (bytes: Uint8Array, mediaType = 'application/json'): ArtifactRef => {
    const ref = createStoreArtifactRef(EVALUATION_STORE_NAMESPACE, bytes, mediaType)
    retainedBlobs.push({ ref, source: bytes })
    return ref
  }

  const rawResultsRef = retain(options.resultsBytes)
  const candidateRef = retain(
    serializeCandidateManifest(
      options.workspaceSnapshot,
      workspaceKind,
      options.stageId,
      rawResultsRef.sha256
    )
  )
  const parsed = parseStageResultsBytes(
    options.resultsBytes,
    options.baselineResultsBytes,
    protocol
  )

  const cleanup: CleanupFacts = options.cleanup ?? {
    status: 'confirmed',
    processExitConfirmed: true,
    confirmedAt: now
  }
  const resourceLeases: LeaseFacts = options.resourceLeases ?? {
    applicability: 'not_applicable',
    leases: []
  }
  const cleanupConfirmed = cleanup.status === 'confirmed' && cleanup.processExitConfirmed
  const checks = projectStageProofChecks({
    protocol,
    prepared,
    attemptId,
    candidateId,
    candidateSha256: candidateRef.sha256,
    controlDomain,
    parsed,
    cleanupConfirmed,
    retain
  })

  const sideEffectUnknown = cleanup.status === 'unknown'
  const canFinish =
    !sideEffectUnknown && (cleanup.status === 'confirmed' || cleanup.status === 'not_needed')
  const requestDigest = `sha256:${sha256Hex(
    canonicalEncode({
      attemptId,
      runId,
      stageId: options.stageId,
      stageRole: options.stageRole,
      protocolDigest: frozen.protocolDigest,
      resultsSha256: rawResultsRef.sha256
    })
  )}`
  const attempt: AttemptContext = {
    requestId: attemptId,
    runId,
    attemptId,
    owner: 'orca-evaluation-orchestrator',
    retryOf: null,
    retryReason: null,
    generationRecordRef: null
  }
  const claimed = await options.runStore.claim(attempt, requestDigest)
  if (claimed.kind === 'finished') {
    return claimed.record
  }
  const payload: ExecutionRecordPayload = {
    schemaVersion: 1,
    requestId: attempt.requestId,
    runId: attempt.runId,
    attemptId: attempt.attemptId,
    requestDigest,
    owner: attempt.owner,
    targetRequest: { controlDomain, hostKind, workspaceKind },
    targetBinding: {
      controlDomain,
      hostKind,
      workspaceKind,
      ...(options.workspaceSnapshot?.workspaceKind === 'git-commit'
        ? { workspaceRevision: options.workspaceSnapshot.workspaceRevision }
        : options.workspaceSnapshot?.workspaceKind === 'folder-tree'
          ? { folderTreeSha256: options.workspaceSnapshot.folderTreeSha256 }
          : {}),
      runtimeBindingsByStep: [
        {
          stepId: STEP_ID,
          runtimeRole: prepared.recipe.runtimeRole,
          entrypoint: prepared.recipe.entrypoint,
          entrypointRevision: prepared.recipe.entrypointRevision,
          codeSha256: prepared.recipe.codeSha256
        }
      ]
    },
    retryOf: null,
    retryReason: null,
    generationRecordRef: null,
    preparedRef: structuredClone(frozen.preparedRef),
    protocolDigest: frozen.protocolDigest,
    operation: 'evaluate',
    validationScope: prepared.validationScope,
    candidate: {
      candidateId,
      kind: workspaceKind,
      inputRole: prepared.candidateContract.inputRole,
      parentId: null,
      parentDigest: null,
      contextRefs: [candidateRef, rawResultsRef]
    },
    recordVersion: claimed.claim.nextRecordVersion,
    recordedAt: now,
    boundInputs: [
      {
        role: prepared.candidateContract.inputRole,
        attemptId,
        stepIds: [STEP_ID],
        expectedSha256: prepared.expectedCandidate?.sha256 ?? null,
        actualSha256: candidateRef.sha256,
        retainedRef: candidateRef,
        capturedAt: now
      }
    ],
    phase: canFinish ? 'finished' : 'recovery_required',
    started: true,
    sideEffectUnknown,
    processOutcome: 'exited',
    exitCode: 0,
    elapsedSeconds: '0',
    steps: [{ stepId: STEP_ID, status: 'exited', startedAt: now, finishedAt: now, exitCode: 0 }],
    cancellation: null,
    cleanup,
    artifacts: retainedBlobs.map((blob) => blob.ref),
    checks,
    budgetAdmission: { admitted: true, policyRefs: [] },
    usage: [],
    resourceLeases,
    errors: []
  }
  try {
    return await claimed.claim.commit(payload, retainedBlobs)
  } finally {
    await claimed.claim.release()
  }
}
