import { randomUUID } from 'node:crypto'
import { mkdir, mkdtemp, readFile, realpath, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { canonicalEncode } from '../../../shared/ai-infra/canonical-json'
import type {
  ArtifactRef,
  AttemptContext,
  ExecutionRecordPayload
} from '../../../shared/ai-infra/execution-contract'
import { aiInfraRun, type AiInfraRun } from '../../../shared/ai-infra/workflow'
import type { AiInfraStructuredGate } from '../../../shared/ai-infra/workflow-structured-gate'
import type * as WindowsCredentialFileIo from '../../../shared/secure-storage/windows-credential-file-io'
import { inProcessWorker } from '../../worker-threads/in-process-worker.test-fixture'
import {
  collectAssessmentAllowedRefs,
  createArtifactReadStore,
  createAssessmentArtifactPort,
  sha256Hex
} from '../artifact-read-store'
import { persistedOfflineAssessmentSchema } from '../evaluation-assessment-store'
import {
  auditNarrativeAgainstAssessment,
  evaluateStageOffline,
  freezeStructuredGateProtocol,
  listOfflineAssessments,
  readFrozenProtocol,
  readOfflineAssessment
} from '../evaluation-orchestrator'
import { EVALUATION_STORE_NAMESPACE } from '../evaluation-protocol-builder'
import { setEvaluationWorkerFactory } from '../evaluation-worker-client'
import { handleEvaluationWorkerRequest } from '../evaluation-worker-entry'
import { createStoreArtifactRef, RunStoreDatabase } from '../run-store-database'
import { advanceWorkflow, decideWorkflow } from '../workflow-service'

const workflowFixture = vi.hoisted(() => ({
  userData: '',
  directory: '',
  engine: vi.fn<(script: string, args: string[], input?: unknown) => Promise<AiInfraRun>>()
}))

vi.mock('../../startup/main-process-state', () => ({
  mainProcessState: {
    get activeOrcaProfile() {
      return { profileDirectory: dirname(workflowFixture.directory) }
    }
  }
}))
vi.mock('../../orca-profiles/profile-storage-paths', () => ({
  getProfileUserDataPath: () => workflowFixture.userData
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
  workflowProfileDirectory: () => workflowFixture.directory,
  runWorkflowProgram: workflowFixture.engine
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

const FIXED_CLOCK = (): string => '2026-11-29T12:00:00Z'

const PAIRED_GATE: AiInfraStructuredGate = {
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
}

function makePairedResults(
  pairs: readonly { baseline: number; candidate: number }[],
  exactMatch = 0.99
) {
  return {
    unit: 'ms',
    pairs,
    metrics: { exact_match: exactMatch },
    correctness: { passed: true }
  }
}

describe('evaluation-orchestrator and artifact-read-store P0 invariants', () => {
  let tempRoot: string
  let runDir: string
  let workspaceDir: string

  beforeEach(async () => {
    tempRoot = await mkdtemp(join(await realpath(tmpdir()), 'orca-eval-orchestrator-'))
    runDir = join(tempRoot, 'run-dir')
    workspaceDir = join(tempRoot, 'plain-folder-workspace')
    await mkdir(runDir, { recursive: true, mode: 0o700 })
    await mkdir(join(workspaceDir, 'src'), { recursive: true, mode: 0o700 })
    await writeFile(join(workspaceDir, 'src', 'kernel.ts'), 'export const fast = true\n', 'utf8')
    await writeFile(join(workspaceDir, 'README.md'), '# Folder workspace without git\n', 'utf8')

    workflowFixture.userData = join(tempRoot, 'orca-user-data')
    workflowFixture.directory = join(workflowFixture.userData, 'profiles', 'local', 'ai-infra')
    await mkdir(workflowFixture.directory, { recursive: true, mode: 0o700 })
    workflowFixture.engine.mockReset()
    setEvaluationWorkerFactory(inProcessWorker(handleEvaluationWorkerRequest).factory)
  })

  afterEach(async () => {
    setEvaluationWorkerFactory()
    vi.restoreAllMocks()
    await rm(tempRoot, { recursive: true, force: true })
  })

  it('runs end-to-end freezeStructuredGateProtocol -> RunStoreDatabase claim/commit -> evaluateStageOffline for paired_ci PASS and within_noise INCONCLUSIVE', async () => {
    const frozen = await freezeStructuredGateProtocol({
      runDir,
      runId: 'run-paired-ci',
      structuredGate: PAIRED_GATE,
      workspaceRoot: workspaceDir,
      createdAt: FIXED_CLOCK()
    })

    expect(frozen.workspaceSnapshot?.workspaceKind).toBe('folder-tree')
    expect(frozen.protocol.candidateContract.kind).toBe('folder-tree')
    expect(frozen.protocol.sampling).toMatchObject({
      mode: 'abba_paired',
      repetitions: 6,
      decisionMode: 'paired_ci',
      minImprovementPct: '10',
      direction: 'minimize'
    })

    const reloaded = await readFrozenProtocol(runDir)
    expect(reloaded?.protocolDigest).toBe(frozen.protocolDigest)
    expect(reloaded?.preparedId).toBe(frozen.preparedId)

    // Strong 20% latency reduction across all 6 pairs -> PASS across F, C, M.
    const passingResults = makePairedResults([
      { baseline: 100, candidate: 80 },
      { baseline: 102, candidate: 81 },
      { baseline: 99, candidate: 79 },
      { baseline: 101, candidate: 80 },
      { baseline: 98, candidate: 78 },
      { baseline: 100, candidate: 81 }
    ])
    const passEval = await evaluateStageOffline({
      runDir,
      runId: 'run-paired-ci',
      stageId: 's010-candidate_verification',
      stageRole: 'candidate_verification',
      attemptId: 'attempt-pass-1',
      results: passingResults,
      workspaceRoot: workspaceDir,
      handoff: {
        verdict: 'passed',
        criterion_results: [{ id: 'G1-01', status: 'met', evidence_id: 'ev-pass' }]
      },
      verifiedEvidenceIds: new Set(['ev-pass']),
      clock: FIXED_CLOCK
    })

    expect(passEval.verdict).toBe('PASS')
    expect(passEval.summary.claims).toEqual({ F: 'PASS', C: 'PASS', M: 'PASS' })
    expect(passEval.summary.eligibility).toBe('eligible')
    expect(passEval.narrativeContradictions).toEqual([])
    expect(passEval.committedRecord.payload.targetBinding.workspaceKind).toBe('folder-tree')
    expect(passEval.committedRecord.payload.targetBinding.folderTreeSha256).toBe(
      frozen.workspaceSnapshot?.workspaceKind === 'folder-tree'
        ? frozen.workspaceSnapshot.folderTreeSha256
        : undefined
    )

    // Direct RunStoreDatabase claim/commit with within_noise samples -> M = INCONCLUSIVE.
    const runStore = await RunStoreDatabase.open(frozen.storeRoot, EVALUATION_STORE_NAMESPACE)
    const attemptId = 'attempt-noise-direct'
    const candidateBytes = canonicalEncode({
      schemaVersion: 1,
      workspaceKind: 'folder-tree',
      folderTreeSha256:
        frozen.workspaceSnapshot?.workspaceKind === 'folder-tree'
          ? frozen.workspaceSnapshot.folderTreeSha256
          : 'a'.repeat(64)
    })
    const candidateRef = createStoreArtifactRef(
      EVALUATION_STORE_NAMESPACE,
      candidateBytes,
      'application/json'
    )
    const formatBytes = canonicalEncode({
      schemaVersion: 1,
      attemptId,
      operation: 'evaluate',
      validationScope: frozen.prepared.validationScope,
      candidateId: 'cand-noise',
      actualSha256: candidateRef.sha256,
      claimId: 'F',
      checkerRevision: '1',
      status: 'passed',
      reasons: []
    })
    const graderBytes = canonicalEncode({
      schemaVersion: 1,
      attemptId,
      operation: 'evaluate',
      validationScope: frozen.prepared.validationScope,
      candidateId: 'cand-noise',
      actualSha256: candidateRef.sha256,
      claimId: 'C',
      checkerRevision: '1',
      status: 'passed',
      reasons: []
    })
    const noisySamplesBytes = canonicalEncode({
      schemaVersion: 1,
      attemptId,
      operation: 'evaluate',
      validationScope: frozen.prepared.validationScope,
      candidateId: 'cand-noise',
      actualSha256: candidateRef.sha256,
      samples: [
        { sampleId: 'A1', role: 'baseline', round: 1, value: '100', unit: 'ms' },
        { sampleId: 'B1', role: 'candidate', round: 1, value: '85', unit: 'ms' },
        { sampleId: 'B2', role: 'candidate', round: 2, value: '86', unit: 'ms' },
        { sampleId: 'A2', role: 'baseline', round: 2, value: '100', unit: 'ms' },
        { sampleId: 'A3', role: 'baseline', round: 3, value: '100', unit: 'ms' },
        { sampleId: 'B3', role: 'candidate', round: 3, value: '87', unit: 'ms' },
        { sampleId: 'B4', role: 'candidate', round: 4, value: '88', unit: 'ms' },
        { sampleId: 'A4', role: 'baseline', round: 4, value: '100', unit: 'ms' },
        { sampleId: 'A5', role: 'baseline', round: 5, value: '100', unit: 'ms' },
        { sampleId: 'B5', role: 'candidate', round: 5, value: '89', unit: 'ms' },
        { sampleId: 'B6', role: 'candidate', round: 6, value: '95', unit: 'ms' },
        { sampleId: 'A6', role: 'baseline', round: 6, value: '100', unit: 'ms' }
      ]
    })
    const cleanupBytes = canonicalEncode({
      schemaVersion: 1,
      attemptId,
      operation: 'evaluate',
      validationScope: frozen.prepared.validationScope,
      confirmed: true
    })
    const formatRef = createStoreArtifactRef(
      EVALUATION_STORE_NAMESPACE,
      formatBytes,
      'application/json'
    )
    const graderRef = createStoreArtifactRef(
      EVALUATION_STORE_NAMESPACE,
      graderBytes,
      'application/json'
    )
    const samplesRef = createStoreArtifactRef(
      EVALUATION_STORE_NAMESPACE,
      noisySamplesBytes,
      'application/json'
    )
    const cleanupRef = createStoreArtifactRef(
      EVALUATION_STORE_NAMESPACE,
      cleanupBytes,
      'application/json'
    )

    const attempt: AttemptContext = {
      requestId: attemptId,
      runId: 'run-paired-ci',
      attemptId,
      owner: 'test-runner',
      retryOf: null,
      retryReason: null,
      generationRecordRef: null
    }
    const requestDigest = `sha256:${sha256Hex(canonicalEncode({ attemptId, test: 'noise' }))}`
    const claimed = await runStore.claim(attempt, requestDigest)
    expect(claimed.kind).toBe('claimed')
    if (claimed.kind !== 'claimed') {
      return
    }
    const recordPayload: ExecutionRecordPayload = {
      schemaVersion: 1,
      requestId: attempt.requestId,
      runId: attempt.runId,
      attemptId: attempt.attemptId,
      requestDigest,
      owner: attempt.owner,
      targetRequest: {
        controlDomain: 'local-host',
        hostKind: 'local',
        workspaceKind: 'folder-tree'
      },
      targetBinding: {
        controlDomain: 'local-host',
        hostKind: 'local',
        workspaceKind: 'folder-tree',
        folderTreeSha256:
          frozen.workspaceSnapshot?.workspaceKind === 'folder-tree'
            ? frozen.workspaceSnapshot.folderTreeSha256
            : 'a'.repeat(64),
        runtimeBindingsByStep: [
          {
            stepId: 'step-direct',
            runtimeRole: frozen.prepared.recipe.runtimeRole,
            entrypoint: frozen.prepared.recipe.entrypoint,
            entrypointRevision: frozen.prepared.recipe.entrypointRevision,
            codeSha256: frozen.prepared.recipe.codeSha256
          }
        ]
      },
      retryOf: null,
      retryReason: null,
      generationRecordRef: null,
      preparedRef: frozen.preparedRef,
      protocolDigest: frozen.protocolDigest,
      operation: 'evaluate',
      validationScope: frozen.prepared.validationScope,
      candidate: {
        candidateId: 'cand-noise',
        kind: 'folder-tree',
        inputRole: 'candidate',
        parentId: null,
        parentDigest: null,
        contextRefs: [candidateRef]
      },
      recordVersion: 1,
      recordedAt: FIXED_CLOCK(),
      boundInputs: [
        {
          role: 'candidate',
          attemptId,
          stepIds: ['step-direct'],
          expectedSha256: null,
          actualSha256: candidateRef.sha256,
          retainedRef: candidateRef,
          capturedAt: FIXED_CLOCK()
        }
      ],
      phase: 'finished',
      started: true,
      sideEffectUnknown: false,
      processOutcome: 'exited',
      exitCode: 0,
      elapsedSeconds: '10',
      steps: [
        {
          stepId: 'step-direct',
          status: 'exited',
          startedAt: FIXED_CLOCK(),
          finishedAt: FIXED_CLOCK(),
          exitCode: 0
        }
      ],
      cancellation: null,
      cleanup: { status: 'confirmed', processExitConfirmed: true, confirmedAt: FIXED_CLOCK() },
      artifacts: [candidateRef, formatRef, graderRef, samplesRef, cleanupRef],
      checks: [
        {
          checkId: 'format',
          checkerRevision: '1',
          subject: 'candidate',
          phase: 'preparing',
          operation: 'evaluate',
          validationScope: frozen.prepared.validationScope,
          attemptId,
          artifactSchema: { name: 'format-proof', revision: '1' },
          producer: {
            kind: 'harness_capture',
            identity: 'test-harness',
            revision: '1',
            controlDomain: 'local-host',
            captureRoute: 'direct'
          },
          status: 'passed',
          evidenceRefs: [formatRef]
        },
        {
          checkId: 'grader',
          checkerRevision: '1',
          subject: 'candidate',
          phase: 'finalizing',
          operation: 'evaluate',
          validationScope: frozen.prepared.validationScope,
          attemptId,
          artifactSchema: { name: 'grader-proof', revision: '1' },
          producer: {
            kind: 'task_worker',
            identity: frozen.prepared.recipe.entrypoint,
            revision: frozen.prepared.recipe.entrypointRevision,
            controlDomain: 'local-host',
            captureRoute: 'direct'
          },
          status: 'passed',
          evidenceRefs: [graderRef]
        },
        {
          checkId: 'samples',
          checkerRevision: '1',
          subject: 'candidate',
          phase: 'running',
          operation: 'evaluate',
          validationScope: frozen.prepared.validationScope,
          attemptId,
          artifactSchema: { name: 'samples-proof', revision: '1' },
          producer: {
            kind: 'harness_capture',
            identity: 'test-harness',
            revision: '1',
            controlDomain: 'local-host',
            captureRoute: 'direct'
          },
          status: 'passed',
          evidenceRefs: [samplesRef]
        },
        {
          checkId: 'cleanup',
          checkerRevision: '1',
          subject: 'candidate',
          phase: 'finalizing',
          operation: 'evaluate',
          validationScope: frozen.prepared.validationScope,
          attemptId,
          artifactSchema: { name: 'cleanup-proof', revision: '1' },
          producer: {
            kind: 'harness_capture',
            identity: 'test-harness',
            revision: '1',
            controlDomain: 'local-host',
            captureRoute: 'direct'
          },
          status: 'passed',
          evidenceRefs: [cleanupRef]
        }
      ],
      budgetAdmission: { admitted: true, policyRefs: [] },
      usage: [],
      resourceLeases: { applicability: 'not_applicable', leases: [] },
      errors: []
    }
    try {
      await claimed.claim.commit(recordPayload, [
        { ref: candidateRef, source: candidateBytes },
        { ref: formatRef, source: formatBytes },
        { ref: graderRef, source: graderBytes },
        { ref: samplesRef, source: noisySamplesBytes },
        { ref: cleanupRef, source: cleanupBytes }
      ])
    } finally {
      await claimed.claim.release()
    }

    const noisyEval = await evaluateStageOffline({
      runDir,
      stageId: 's011-candidate_verification',
      stageRole: 'candidate_verification',
      attemptId,
      runStore,
      clock: FIXED_CLOCK
    })
    expect(noisyEval.summary.claims).toEqual({ F: 'PASS', C: 'PASS', M: 'INCONCLUSIVE' })
    expect(noisyEval.verdict).toBe('INCONCLUSIVE')
    expect(noisyEval.assessment.claims.find((c) => c.claimId === 'M')?.reasons).toContain(
      'paired_ci_within_noise'
    )

    // Verify tamper-checked persisted readback and listing.
    const readBack = await readOfflineAssessment(
      runDir,
      's010-candidate_verification',
      'attempt-pass-1'
    )
    expect(readBack?.verdict).toBe('PASS')
    expect(readBack?.assessment.assessmentId).toBe(passEval.assessment.assessmentId)
    const listed = await listOfflineAssessments(runDir)
    expect(listed).toHaveLength(2)

    // Tampering with persisted assessment file fails readback integrity check.
    const rawPersisted = persistedOfflineAssessmentSchema.parse(
      JSON.parse(await readFile(passEval.filePath, 'utf8'))
    )
    rawPersisted.assessment.eligibility[0].status = 'ineligible'
    await writeFile(passEval.filePath, canonicalEncode(rawPersisted))
    await expect(
      readOfflineAssessment(runDir, 's010-candidate_verification', 'attempt-pass-1')
    ).rejects.toThrow(/IdentityMismatch|RecordIntegrityError/)
  })

  it('blocks fake wins: forged handoff claiming passed/met fails offline and records narrativeContradictions', async () => {
    await freezeStructuredGateProtocol({
      runDir,
      runId: 'run-anti-fake-win',
      structuredGate: PAIRED_GATE,
      workspaceRoot: workspaceDir,
      createdAt: FIXED_CLOCK()
    })

    const forgedHandoff = {
      verdict: 'passed',
      criterion_results: [
        { id: 'G1-01', status: 'met', evidence_id: 'ev-real' },
        { id: 'G1-02', status: 'met', evidence_id: 'forged-missing-ev' }
      ]
    }

    // Case 1: Candidate is actually slower than baseline AND misses qualityFloor -> FAIL.
    const failingMetrics = makePairedResults(
      [
        { baseline: 100, candidate: 112 },
        { baseline: 101, candidate: 115 },
        { baseline: 99, candidate: 110 },
        { baseline: 100, candidate: 114 },
        { baseline: 98, candidate: 109 },
        { baseline: 102, candidate: 118 }
      ],
      0.85
    )
    const failResult = await evaluateStageOffline({
      runDir,
      stageId: 's020-candidate_verification',
      stageRole: 'candidate_verification',
      attemptId: 'attempt-forged-fail',
      results: failingMetrics,
      handoff: forgedHandoff,
      verifiedEvidenceIds: new Set(['ev-real']),
      clock: FIXED_CLOCK
    })
    expect(failResult.summary.claims).toEqual({ F: 'PASS', C: 'FAIL', M: 'FAIL' })
    expect(failResult.verdict).toBe('FAIL')
    expect(failResult.narrativeContradictions.length).toBeGreaterThan(0)
    expect(failResult.narrativeContradictions.map((c) => c.code)).toEqual(
      expect.arrayContaining([
        'verdict_overclaimed',
        'criterion_overclaimed',
        'unverified_evidence_ref'
      ])
    )

    // Case 2: Strong metrics, but cleanup.status === 'unknown' -> INCONCLUSIVE + cleanup contradiction.
    const goodMetrics = makePairedResults([
      { baseline: 100, candidate: 75 },
      { baseline: 101, candidate: 76 },
      { baseline: 99, candidate: 74 },
      { baseline: 100, candidate: 75 },
      { baseline: 98, candidate: 73 },
      { baseline: 102, candidate: 77 }
    ])
    const unknownCleanupResult = await evaluateStageOffline({
      runDir,
      stageId: 's021-candidate_verification',
      stageRole: 'candidate_verification',
      attemptId: 'attempt-unknown-cleanup',
      results: goodMetrics,
      cleanup: { status: 'unknown', processExitConfirmed: false, confirmedAt: null },
      handoff: {
        verdict: 'passed',
        criterion_results: [{ id: 'G1-01', status: 'met', evidence_id: 'ev-real' }]
      },
      verifiedEvidenceIds: new Set(['ev-real']),
      clock: FIXED_CLOCK
    })
    expect(unknownCleanupResult.committedRecord.payload.phase).toBe('recovery_required')
    expect(unknownCleanupResult.summary.claims).toEqual({ F: 'PASS', C: 'PASS', M: 'INCONCLUSIVE' })
    expect(unknownCleanupResult.verdict).toBe('INCONCLUSIVE')
    expect(unknownCleanupResult.narrativeContradictions.map((c) => c.code)).toEqual(
      expect.arrayContaining([
        'verdict_overclaimed',
        'cleanup_unconfirmed',
        'criterion_overclaimed'
      ])
    )

    // Honest agent handoff reporting failure produces zero contradictions.
    const honestContradictions = auditNarrativeAgainstAssessment(
      {
        verdict: 'failed',
        criterion_results: [{ id: 'G1-01', status: 'missed', evidence_id: 'ev-real' }]
      },
      failResult.assessment,
      { verifiedEvidenceIds: new Set(['ev-real']) }
    )
    expect(honestContradictions).toEqual([])
  })

  it('enforces AssessmentArtifacts strict allowlist, traversal/symlink rejection, and integrity verification', async () => {
    const frozen = await freezeStructuredGateProtocol({
      runDir,
      runId: 'run-allowlist',
      structuredGate: {
        metricKey: 'tokens_per_sec',
        unit: 'tok/s',
        direction: 'maximize',
        minImprovementPct: 15,
        decisionRule: 'point'
      },
      createdAt: FIXED_CLOCK()
    })
    const evaluated = await evaluateStageOffline({
      runDir,
      stageId: 's030-baseline',
      stageRole: 'baseline',
      attemptId: 'attempt-point-pass',
      results: {
        unit: 'tok/s',
        pairs: [{ baseline: 100, candidate: 125 }]
      },
      clock: FIXED_CLOCK
    })
    expect(evaluated.verdict).toBe('PASS')

    const pointFail = await evaluateStageOffline({
      runDir,
      stageId: 's031-candidate_verification',
      stageRole: 'candidate_verification',
      attemptId: 'attempt-point-fail',
      results: {
        unit: 'tok/s',
        pairs: [{ baseline: 100, candidate: 105 }]
      },
      handoff: { verdict: 'passed' },
      clock: FIXED_CLOCK
    })
    expect(pointFail.verdict).toBe('FAIL')
    expect(pointFail.summary.claims).toEqual({ F: 'PASS', C: 'PASS', M: 'FAIL' })
    expect(pointFail.narrativeContradictions.map((c) => c.code)).toContain('verdict_overclaimed')

    const runStore = await RunStoreDatabase.open(frozen.storeRoot, EVALUATION_STORE_NAMESPACE)
    const backingPort = createArtifactReadStore({ runRoot: runDir, runStores: [runStore] })
    const allowedRefs = collectAssessmentAllowedRefs(
      frozen.prepared,
      evaluated.committedRecord.payload,
      evaluated.committedRecord.recordRef
    )
    const assessmentPort = createAssessmentArtifactPort(allowedRefs, backingPort)

    // Unlisted existing file on disk is readable on backingPort but MUST fail closed on assessmentPort.
    const secretBytes = Buffer.from('{"secret":true}', 'utf8')
    await mkdir(join(runDir, 'secrets'), { recursive: true, mode: 0o700 })
    await writeFile(join(runDir, 'secrets', 'extra.json'), secretBytes)
    const unlistedRef: ArtifactRef = {
      location: 'secrets/extra.json',
      sha256: sha256Hex(secretBytes),
      sizeBytes: secretBytes.byteLength,
      mediaType: 'application/json'
    }
    expect((await backingPort.open(unlistedRef)).ok).toBe(true)
    expect(await assessmentPort.open(unlistedRef)).toMatchObject({
      ok: false,
      code: 'ArtifactUnavailable'
    })

    // Traversal & absolute paths MUST fail with UnsafeArtifactPath.
    for (const badLocation of ['../escape.json', '/etc/passwd', 'secrets\\extra.json']) {
      const badRef: ArtifactRef = { ...unlistedRef, location: badLocation }
      expect(await assessmentPort.open(badRef)).toMatchObject({
        ok: false,
        code: 'UnsafeArtifactPath'
      })
      expect(await backingPort.open(badRef)).toMatchObject({
        ok: false,
        code: 'UnsafeArtifactPath'
      })
    }

    // Symlink file on disk MUST fail with UnsafeArtifactPath even when explicitly allowlisted.
    const outsideFile = join(tempRoot, 'outside.json')
    const outsideBytes = Buffer.from('{"outside":1}', 'utf8')
    await writeFile(outsideFile, outsideBytes)
    await symlink(outsideFile, join(runDir, 'secrets', 'link.json'))
    const symlinkRef: ArtifactRef = {
      location: 'secrets/link.json',
      sha256: sha256Hex(outsideBytes),
      sizeBytes: outsideBytes.byteLength,
      mediaType: 'application/json'
    }
    const symlinkAllowedPort = createAssessmentArtifactPort([symlinkRef], backingPort)
    expect(await symlinkAllowedPort.open(symlinkRef)).toMatchObject({
      ok: false,
      code: 'UnsafeArtifactPath'
    })

    // Symlink parent directory MUST also fail with UnsafeArtifactPath even when allowlisted.
    const outsideDir = join(tempRoot, 'outside-dir')
    await mkdir(outsideDir, { recursive: true, mode: 0o700 })
    await writeFile(join(outsideDir, 'nested.json'), outsideBytes)
    await symlink(outsideDir, join(runDir, 'linked-dir'))
    const nestedViaSymlinkDir: ArtifactRef = {
      location: 'linked-dir/nested.json',
      sha256: sha256Hex(outsideBytes),
      sizeBytes: outsideBytes.byteLength,
      mediaType: 'application/json'
    }
    const dirLinkAllowedPort = createAssessmentArtifactPort([nestedViaSymlinkDir], backingPort)
    expect(await dirLinkAllowedPort.open(nestedViaSymlinkDir)).toMatchObject({
      ok: false,
      code: 'UnsafeArtifactPath'
    })

    // Integrity mismatch (tampered bytes) MUST fail with ArtifactIntegrityError.
    const tamperedRef: ArtifactRef = {
      ...unlistedRef,
      sha256: 'f'.repeat(64)
    }
    expect(await backingPort.open(tamperedRef)).toMatchObject({
      ok: false,
      code: 'ArtifactIntegrityError'
    })
  })

  it('wires G1 structuredGate freezing and offline grading into workflow-service while preserving legacy prose-only runs', async () => {
    const structuredRunId = randomUUID()
    const structuredRoot = join(workflowFixture.directory, structuredRunId)
    await mkdir(structuredRoot, { recursive: true, mode: 0o700 })
    const g1GateView: AiInfraRun = {
      id: structuredRunId,
      workspaceId: 'ws-local',
      goal: 'Cut p99 latency by >=10%',
      phase: 'G1',
      status: 'awaiting_decision',
      updatedAt: FIXED_CLOCK(),
      location: 'local',
      gate: { id: 'G1', token: 'tok-g1', choices: ['approve', 'stop'] },
      stages: []
    }
    const g1View: AiInfraRun = {
      id: structuredRunId,
      workspaceId: 'ws-local',
      goal: 'Cut p99 latency by >=10%',
      phase: 'plan',
      status: 'running',
      updatedAt: FIXED_CLOCK(),
      location: 'local',
      stages: []
    }
    workflowFixture.engine.mockResolvedValueOnce(g1GateView).mockResolvedValueOnce(g1View)

    await decideWorkflow(structuredRunId, {
      gate: 'G1',
      token: 'tok-g1',
      decision: 'approve',
      criteria: 'Improve p99_latency_ms by at least 10% with exact_match >= 0.98',
      structuredGate: PAIRED_GATE,
      repository: workspaceDir
    })
    const frozen = await readFrozenProtocol(structuredRoot)
    expect(frozen).not.toBeNull()
    expect(frozen?.protocol.candidateContract.kind).toBe('folder-tree')

    // Write sealed candidate_verification stage files where agent handoff lies about raw metrics.
    const stageId = 's010-candidate_verification'
    const stageFiles = join(structuredRoot, 'control', 'store', 'stages', stageId, 'files')
    await mkdir(stageFiles, { recursive: true, mode: 0o700 })
    await writeFile(
      join(stageFiles, 'results.json'),
      JSON.stringify(
        makePairedResults(
          [
            { baseline: 100, candidate: 105 },
            { baseline: 100, candidate: 106 },
            { baseline: 100, candidate: 104 },
            { baseline: 100, candidate: 107 },
            { baseline: 100, candidate: 105 },
            { baseline: 100, candidate: 108 }
          ],
          0.99
        )
      )
    )
    await writeFile(
      join(stageFiles, 'handoff.json'),
      JSON.stringify({
        verdict: 'passed',
        criterion_results: [{ id: 'G1-01', status: 'met', evidence_id: 'ev-01' }]
      })
    )
    await writeFile(join(stageFiles, 'evidence.json'), JSON.stringify({ items: [{ id: 'ev-01' }] }))

    const sealedView: AiInfraRun = {
      ...g1View,
      phase: 'candidate_checks',
      status: 'awaiting_decision',
      stages: [
        {
          id: stageId,
          role: 'candidate_verification',
          model: 'GPT-6.2-Sol',
          status: 'sealed',
          artifacts: ['results.json', 'handoff.json', 'evidence.json']
        }
      ]
    }
    workflowFixture.engine.mockResolvedValueOnce(sealedView)

    const advanced = await advanceWorkflow(structuredRunId)
    expect(advanced.offlineAssessment).toBeDefined()
    expect(advanced.offlineAssessment?.verdict).toBe('FAIL')
    expect(advanced.offlineAssessment?.claims).toEqual({ F: 'PASS', C: 'PASS', M: 'FAIL' })
    expect(advanced.offlineAssessment?.narrativeContradictions.length).toBeGreaterThan(0)
    const savedView = aiInfraRun.parse(
      JSON.parse(await readFile(join(structuredRoot, 'view.json'), 'utf8'))
    )
    expect(savedView.offlineAssessment?.verdict).toBe('FAIL')

    // Legacy prose-only G1 decision remains 100% backwards compatible (no frozen protocol or offlineAssessment).
    const legacyRunId = randomUUID()
    const legacyRoot = join(workflowFixture.directory, legacyRunId)
    await mkdir(legacyRoot, { recursive: true, mode: 0o700 })
    const legacyView: AiInfraRun = {
      id: legacyRunId,
      workspaceId: 'ws-local',
      goal: 'Legacy prose run',
      phase: 'plan',
      status: 'running',
      updatedAt: FIXED_CLOCK(),
      location: 'local',
      stages: []
    }
    workflowFixture.engine.mockResolvedValueOnce(legacyView).mockResolvedValueOnce(legacyView)
    const legacyDecided = await decideWorkflow(legacyRunId, {
      gate: 'G1',
      token: 'tok-legacy',
      decision: 'approve',
      criteria: 'Improve latency subjectively'
    })
    expect(await readFrozenProtocol(legacyRoot)).toBeNull()
    expect(legacyDecided.offlineAssessment).toBeUndefined()
  })
})
