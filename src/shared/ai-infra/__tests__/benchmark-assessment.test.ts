import { describe, expect, it } from 'vitest'
import { AssessmentService, assessmentId } from '../benchmark-assessment'
import type {
  AssessmentResult,
  PreparedEvaluation,
  ProtocolV1,
  SamplingProtocol
} from '../benchmark-contracts'
import { prepareEvaluation, validatePrepared } from '../benchmark-preparation'
import { canonicalEncode } from '../canonical-json'
import {
  defaultSha256Hex,
  executionRecordPayloadSchema,
  type ArtifactReadPort,
  type ArtifactRef,
  type CheckObservation,
  type EvidenceInput,
  type ExecutionRecordPayload
} from '../execution-contract'

const UTF8 = new TextEncoder()
const TS = '2026-11-29T12:00:00Z'

class MemoryArtifactStore implements ArtifactReadPort {
  private readonly blobs = new Map<string, Uint8Array>()

  put(location: string, bytes: Uint8Array, mediaType = 'application/json'): ArtifactRef {
    this.blobs.set(location, bytes)
    return {
      location,
      sha256: defaultSha256Hex(bytes),
      sizeBytes: bytes.byteLength,
      mediaType
    }
  }

  putJson(location: string, value: unknown): ArtifactRef {
    return this.put(location, canonicalEncode(value), 'application/json')
  }

  corrupt(location: string, bytes: Uint8Array): void {
    this.blobs.set(location, bytes)
  }

  delete(location: string): void {
    this.blobs.delete(location)
  }

  async open(ref: ArtifactRef) {
    const bytes = this.blobs.get(ref.location)
    if (bytes === undefined) {
      return {
        ok: false as const,
        code: 'ArtifactUnavailable' as const,
        message: `Missing artifact ${ref.location}`
      }
    }
    return { ok: true as const, bytes }
  }
}

type FixtureBundle = {
  store: MemoryArtifactStore
  protocol: ProtocolV1
  prepared: PreparedEvaluation
  protocolBytes: Uint8Array
  evidence: EvidenceInput
  candidateRef: ArtifactRef
  candidateSha: string
  formatRef: ArtifactRef
  graderRef: ArtifactRef
  samplesRef: ArtifactRef
  cleanupRef: ArtifactRef
}

async function buildPassingFixture(options?: {
  workspaceKind?: 'git-commit' | 'folder-tree'
  sampling?: SamplingProtocol
  samples?: {
    sampleId: string
    role: 'baseline' | 'candidate'
    round: number
    value: string
    unit: string
  }[]
}): Promise<FixtureBundle> {
  const store = new MemoryArtifactStore()
  const workspaceKind = options?.workspaceKind ?? 'folder-tree'
  const workerBytes = UTF8.encode('def evaluate(cand): return 0\n')
  const workerRef = store.put('workers/eval_worker.py', workerBytes, 'text/x-python')
  const candidateBytes = UTF8.encode('candidate tree manifest v1\n')
  const candidateRef = store.put('inputs/candidate.manifest', candidateBytes, 'text/plain')
  const candidateSha = candidateRef.sha256

  const sampling: SamplingProtocol = options?.sampling ?? {
    mode: 'abba_paired',
    order: ['AB', 'BA'],
    repetitions: 2
  }
  const protocol: ProtocolV1 = {
    schemaVersion: 1,
    task: { name: 'orca-bench', revision: '1' },
    grader: { name: 'orca-rules', revision: '1' },
    operation: 'evaluate',
    validationScope: 'p0',
    candidateContract: {
      kind: workspaceKind,
      inputRole: 'candidate',
      formatSchema: { name: 'workspace-snap', revision: '1' },
      identityRule: {
        name: workspaceKind === 'git-commit' ? 'git-commit-sha' : 'folder-tree-sha256',
        revision: '1'
      },
      entrypoint: 'eval_worker.py',
      requiredPaths: ['eval_worker.py'],
      allowedContent: {},
      modificationReceiptRequired: false
    },
    workerRecipe: {
      recipeRevision: '1',
      runtimeRole: 'local-runner',
      entrypointKind: 'script',
      entrypoint: 'eval_worker',
      entrypointRevision: '1',
      codeSha256: workerRef.sha256,
      args: ['{input:candidate}', '{output:grader}'],
      inputRoles: ['candidate'],
      outputs: [
        {
          role: 'grader',
          path: 'outputs/grader.json',
          mediaType: 'application/json',
          formatSchema: { name: 'grader-proof', revision: '1' },
          required: true
        }
      ],
      requiredCapabilities: ['local-process-tree']
    },
    inputRequirements: { candidateRole: 'candidate' },
    claimDefinitions: [
      {
        claimId: 'F',
        validationScope: 'p0',
        decisionRule: { name: 'p0-F', revision: '1' },
        requiredChecks: ['format'],
        requiresCompletedMeasurement: false,
        requiresCleanupConfirmed: false
      },
      {
        claimId: 'C',
        validationScope: 'p0',
        decisionRule: { name: 'p0-C', revision: '1' },
        requiredChecks: ['grader'],
        requiresCompletedMeasurement: false,
        requiresCleanupConfirmed: false
      },
      {
        claimId: 'M',
        validationScope: 'p0',
        decisionRule: { name: 'p0-M', revision: '1' },
        requiredChecks: ['samples', 'cleanup'],
        requiresCompletedMeasurement: true,
        requiresCleanupConfirmed: true
      }
    ],
    metricDefinitions: [],
    requiredEvidence: [
      {
        checkId: 'format',
        checkerRevision: '1',
        allowedProducerKinds: ['harness_capture'],
        subject: 'candidate',
        phase: 'preparing',
        artifactSchema: { name: 'format-proof', revision: '1' },
        matchingRuleRevision: '1',
        allowedControlDomains: ['local-host'],
        forClaims: ['F']
      },
      {
        checkId: 'grader',
        checkerRevision: '1',
        allowedProducerKinds: ['task_worker'],
        subject: 'candidate',
        phase: 'finalizing',
        artifactSchema: { name: 'grader-proof', revision: '1' },
        matchingRuleRevision: '1',
        allowedControlDomains: ['local-host'],
        forClaims: ['C']
      },
      {
        checkId: 'samples',
        checkerRevision: '1',
        allowedProducerKinds: ['harness_capture', 'task_worker'],
        subject: 'candidate',
        phase: 'running',
        artifactSchema: { name: 'samples-proof', revision: '1' },
        matchingRuleRevision: '1',
        allowedControlDomains: ['local-host'],
        forClaims: ['M']
      },
      {
        checkId: 'cleanup',
        checkerRevision: '1',
        allowedProducerKinds: ['harness_capture'],
        subject: 'candidate',
        phase: 'finalizing',
        artifactSchema: { name: 'cleanup-proof', revision: '1' },
        matchingRuleRevision: '1',
        allowedControlDomains: ['local-host'],
        forClaims: ['M']
      }
    ],
    taskParameters: { seed: 42 },
    baseline: null,
    reference: null,
    qualityReference: null,
    sampling,
    feedbackVisibility: ['format'],
    budgetPolicyRefs: [],
    resources: [
      {
        role: 'worker-code',
        artifact: workerRef,
        formatSchema: { name: 'worker-code', revision: '1' },
        requiredFor: ['prepare', 'execute']
      }
    ],
    displayNotes: ''
  }

  const prep = await prepareEvaluation({
    protocol,
    workerRole: 'worker-code',
    artifactPort: store
  })
  expect(prep.ok).toBe(true)
  if (!prep.ok) {
    throw new Error(prep.error.message)
  }
  const { prepared, protocolBytes } = prep
  store.put(prepared.protocol.location, protocolBytes, 'application/json')
  const preparedRefArtifact = store.putJson('benchmark/prepared.json', prepared)

  const formatRef = store.putJson('proofs/format.json', {
    schemaVersion: 1,
    attemptId: 'attempt-1',
    operation: 'evaluate',
    validationScope: 'p0',
    candidateId: 'cand-1',
    actualSha256: candidateSha,
    claimId: 'F',
    checkerRevision: '1',
    status: 'passed',
    reasons: []
  })
  const graderRef = store.putJson('proofs/grader.json', {
    schemaVersion: 1,
    attemptId: 'attempt-1',
    operation: 'evaluate',
    validationScope: 'p0',
    candidateId: 'cand-1',
    actualSha256: candidateSha,
    claimId: 'C',
    checkerRevision: '1',
    status: 'passed',
    reasons: []
  })
  const defaultSamples = [
    { sampleId: 'A1', role: 'baseline' as const, round: 1, value: '100', unit: 'ms' },
    { sampleId: 'B1', role: 'candidate' as const, round: 1, value: '80', unit: 'ms' },
    { sampleId: 'B2', role: 'candidate' as const, round: 2, value: '79', unit: 'ms' },
    { sampleId: 'A2', role: 'baseline' as const, round: 2, value: '101', unit: 'ms' }
  ]
  const samplesRef = store.putJson('proofs/samples.json', {
    schemaVersion: 1,
    attemptId: 'attempt-1',
    operation: 'evaluate',
    validationScope: 'p0',
    candidateId: 'cand-1',
    actualSha256: candidateSha,
    samples: options?.samples ?? defaultSamples
  })
  const cleanupRef = store.putJson('proofs/cleanup.json', {
    schemaVersion: 1,
    attemptId: 'attempt-1',
    operation: 'evaluate',
    validationScope: 'p0',
    confirmed: true
  })

  const checks: CheckObservation[] = [
    {
      checkId: 'format',
      checkerRevision: '1',
      subject: 'candidate',
      phase: 'preparing',
      operation: 'evaluate',
      validationScope: 'p0',
      attemptId: 'attempt-1',
      artifactSchema: { name: 'format-proof', revision: '1' },
      producer: {
        kind: 'harness_capture',
        identity: 'orca-harness',
        revision: '1',
        controlDomain: 'local-host',
        captureRoute: 'pre-capture'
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
      validationScope: 'p0',
      attemptId: 'attempt-1',
      artifactSchema: { name: 'grader-proof', revision: '1' },
      producer: {
        kind: 'task_worker',
        identity: 'eval_worker',
        revision: '1',
        controlDomain: 'local-host',
        captureRoute: 'worker-output'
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
      validationScope: 'p0',
      attemptId: 'attempt-1',
      artifactSchema: { name: 'samples-proof', revision: '1' },
      producer: {
        kind: 'harness_capture',
        identity: 'orca-harness',
        revision: '1',
        controlDomain: 'local-host',
        captureRoute: 'harness-timer'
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
      validationScope: 'p0',
      attemptId: 'attempt-1',
      artifactSchema: { name: 'cleanup-proof', revision: '1' },
      producer: {
        kind: 'harness_capture',
        identity: 'orca-harness',
        revision: '1',
        controlDomain: 'local-host',
        captureRoute: 'process-barrier'
      },
      status: 'passed',
      evidenceRefs: [cleanupRef]
    }
  ]

  const record: ExecutionRecordPayload = {
    schemaVersion: 1,
    requestId: 'req-1',
    runId: 'run-1',
    attemptId: 'attempt-1',
    requestDigest: `sha256:${'1'.repeat(64)}`,
    owner: 'orca-main',
    targetRequest: { controlDomain: 'local-host', hostKind: 'local', workspaceKind },
    targetBinding: {
      controlDomain: 'local-host',
      hostKind: 'local',
      workspaceKind,
      ...(workspaceKind === 'folder-tree'
        ? { folderTreeSha256: candidateSha }
        : { workspaceRevision: 'abcdef1234567' }),
      runtimeBindingsByStep: [
        {
          stepId: 'step-eval',
          runtimeRole: 'local-runner',
          entrypoint: 'eval_worker',
          entrypointRevision: '1',
          codeSha256: workerRef.sha256
        }
      ]
    },
    retryOf: null,
    retryReason: null,
    generationRecordRef: null,
    preparedRef: {
      schemaVersion: 1,
      preparedId: prepared.preparedId,
      artifact: preparedRefArtifact
    },
    protocolDigest: prepared.protocolDigest,
    operation: 'evaluate',
    validationScope: 'p0',
    candidate: {
      candidateId: 'cand-1',
      kind: workspaceKind,
      inputRole: 'candidate',
      parentId: null,
      parentDigest: null,
      contextRefs: [candidateRef]
    },
    recordVersion: 1,
    recordedAt: TS,
    boundInputs: [
      {
        role: 'candidate',
        attemptId: 'attempt-1',
        stepIds: ['step-eval'],
        expectedSha256: candidateSha,
        actualSha256: candidateSha,
        retainedRef: candidateRef,
        capturedAt: TS
      }
    ],
    phase: 'finished',
    started: true,
    sideEffectUnknown: false,
    processOutcome: 'exited',
    exitCode: 0,
    elapsedSeconds: '12.5',
    steps: [{ stepId: 'step-eval', status: 'exited', startedAt: TS, finishedAt: TS, exitCode: 0 }],
    cancellation: null,
    cleanup: { status: 'confirmed', processExitConfirmed: true, confirmedAt: TS },
    artifacts: [formatRef, graderRef, samplesRef, cleanupRef],
    checks,
    budgetAdmission: { admitted: true, policyRefs: [] },
    usage: [],
    resourceLeases: {
      applicability: 'applicable',
      leases: [{ leaseId: 'gpu-0', kind: 'device', releaseConfirmed: true, releaseConfirmedAt: TS }]
    },
    errors: []
  }

  const evidence = rebindEvidence(store, prepared, record)
  return {
    store,
    protocol,
    prepared,
    protocolBytes,
    evidence,
    candidateRef,
    candidateSha,
    formatRef,
    graderRef,
    samplesRef,
    cleanupRef
  }
}

function rebindEvidence(
  store: MemoryArtifactStore,
  prepared: PreparedEvaluation,
  record: ExecutionRecordPayload,
  recordLocation = 'records/attempt-1.v1.json'
): EvidenceInput {
  const recordRefArtifact = store.putJson(recordLocation, record)
  return {
    schemaVersion: 1,
    recordRef: {
      attemptId: record.attemptId,
      recordVersion: record.recordVersion,
      artifact: recordRefArtifact
    },
    recordDigest: recordRefArtifact.sha256,
    task: prepared.task,
    taskSource: 'prepared_ref',
    record,
    artifactChecks: []
  }
}

function claimVerdict(result: AssessmentResult, claimId: 'F' | 'C' | 'M'): string | undefined {
  return result.claims.find((claim) => claim.claimId === claimId)?.verdict
}

describe('benchmark-preparation and benchmark-assessment', () => {
  it('verifies resource closure bytes and workerRecipe.codeSha256 during prepareEvaluation', async () => {
    const fixture = await buildPassingFixture({ workspaceKind: 'git-commit' })
    expect(() => validatePrepared(fixture.prepared, fixture.protocolBytes)).not.toThrow()

    const badCodeProtocol = structuredClone(fixture.protocol)
    badCodeProtocol.workerRecipe.codeSha256 = 'f'.repeat(64)
    const codeMismatch = await prepareEvaluation({
      protocol: badCodeProtocol,
      workerRole: 'worker-code',
      artifactPort: fixture.store
    })
    expect(codeMismatch.ok).toBe(false)
    if (!codeMismatch.ok) {
      expect(codeMismatch.error.code).toBe('IdentityMismatch')
    }

    fixture.store.corrupt('workers/eval_worker.py', UTF8.encode('tampered bytes'))
    const corrupted = await prepareEvaluation({
      protocol: fixture.protocol,
      workerRole: 'worker-code',
      artifactPort: fixture.store
    })
    expect(corrupted.ok).toBe(false)
    if (!corrupted.ok) {
      expect(corrupted.error.code).toBe('ArtifactIntegrityError')
    }
  })

  it('grades independent F/C/M claims and enforces INCONCLUSIVE > FAIL > PASS on conflicting proofs', async () => {
    const service = new AssessmentService({ clock: () => TS })
    const fixture = await buildPassingFixture()

    const passOutcome = await service.assess(fixture.prepared, fixture.evidence, fixture.store)
    expect(passOutcome.ok).toBe(true)
    if (!passOutcome.ok) {
      return
    }
    expect(claimVerdict(passOutcome.result, 'F')).toBe('PASS')
    expect(claimVerdict(passOutcome.result, 'C')).toBe('PASS')
    expect(claimVerdict(passOutcome.result, 'M')).toBe('PASS')
    expect(passOutcome.result.eligibility[0].status).toBe('eligible')

    // Independent claims: fail grader (C = FAIL) and drop samples (M = INCONCLUSIVE) while F stays PASS.
    const failedGraderRef = fixture.store.putJson('proofs/grader-fail.json', {
      schemaVersion: 1,
      attemptId: 'attempt-1',
      operation: 'evaluate',
      validationScope: 'p0',
      candidateId: 'cand-1',
      actualSha256: fixture.candidateSha,
      claimId: 'C',
      checkerRevision: '1',
      status: 'failed',
      reasons: ['output_mismatch']
    })
    const independentRecord = structuredClone(fixture.evidence.record)
    independentRecord.checks = independentRecord.checks
      .filter((check) => check.checkId !== 'samples')
      .map((check) =>
        check.checkId === 'grader'
          ? { ...check, status: 'failed' as const, evidenceRefs: [failedGraderRef] }
          : check
      )
    const independentEvidence = rebindEvidence(fixture.store, fixture.prepared, independentRecord)
    const indOutcome = await service.assess(fixture.prepared, independentEvidence, fixture.store)
    expect(indOutcome.ok).toBe(true)
    if (!indOutcome.ok) {
      return
    }
    expect(claimVerdict(indOutcome.result, 'F')).toBe('PASS')
    expect(claimVerdict(indOutcome.result, 'C')).toBe('FAIL')
    expect(claimVerdict(indOutcome.result, 'M')).toBe('INCONCLUSIVE')
    expect(indOutcome.result.eligibility[0].status).toBe('ineligible')

    // Conflicting proofs for C (one passed + one failed) -> INCONCLUSIVE (precedence INCONCLUSIVE > FAIL > PASS).
    const conflictRecord = structuredClone(fixture.evidence.record)
    const graderCheck = conflictRecord.checks.find((check) => check.checkId === 'grader')
    if (graderCheck) {
      conflictRecord.checks.push({
        ...structuredClone(graderCheck),
        status: 'failed',
        evidenceRefs: [failedGraderRef]
      })
    }
    const conflictEvidence = rebindEvidence(fixture.store, fixture.prepared, conflictRecord)
    const conflictOutcome = await service.assess(fixture.prepared, conflictEvidence, fixture.store)
    expect(conflictOutcome.ok).toBe(true)
    if (!conflictOutcome.ok) {
      return
    }
    expect(claimVerdict(conflictOutcome.result, 'F')).toBe('PASS')
    expect(claimVerdict(conflictOutcome.result, 'C')).toBe('INCONCLUSIVE')
    expect(claimVerdict(conflictOutcome.result, 'M')).toBe('PASS')
    expect(conflictOutcome.result.claims.find((c) => c.claimId === 'C')?.reasons).toContain(
      'conflicting_evidence'
    )
    expect(conflictOutcome.result.eligibility[0].status).toBe('ineligible')
    expect(conflictOutcome.result.eligibility[0].reasons).toContain('conflicting_evidence')
  })

  it('prevents M from passing when cleanup is unconfirmed or a resource lease is unreleased', async () => {
    const service = new AssessmentService({ clock: () => TS })
    const fixture = await buildPassingFixture()

    const noCleanupRecord = structuredClone(fixture.evidence.record)
    noCleanupRecord.cleanup = { status: 'unknown', processExitConfirmed: false, confirmedAt: null }
    const noCleanupOutcome = await service.assess(
      fixture.prepared,
      rebindEvidence(fixture.store, fixture.prepared, noCleanupRecord),
      fixture.store
    )
    expect(noCleanupOutcome.ok).toBe(true)
    if (noCleanupOutcome.ok) {
      expect(claimVerdict(noCleanupOutcome.result, 'F')).toBe('PASS')
      expect(claimVerdict(noCleanupOutcome.result, 'C')).toBe('PASS')
      expect(claimVerdict(noCleanupOutcome.result, 'M')).toBe('INCONCLUSIVE')
      expect(
        noCleanupOutcome.result.claims.find((c) => c.claimId === 'M')?.missingEvidence
      ).toContain('cleanup_confirmation')
    }

    const unreleasedLeaseRecord = structuredClone(fixture.evidence.record)
    unreleasedLeaseRecord.resourceLeases.leases[0].releaseConfirmed = false
    const unreleasedOutcome = await service.assess(
      fixture.prepared,
      rebindEvidence(fixture.store, fixture.prepared, unreleasedLeaseRecord),
      fixture.store
    )
    expect(unreleasedOutcome.ok).toBe(true)
    if (unreleasedOutcome.ok) {
      expect(claimVerdict(unreleasedOutcome.result, 'M')).toBe('INCONCLUSIVE')
      expect(unreleasedOutcome.result.eligibility[0].status).toBe('unknown')
    }
  })

  it('rejects producer controlDomain and runtimeBindingsByStep mismatches', async () => {
    const service = new AssessmentService({ clock: () => TS })
    const fixture = await buildPassingFixture()

    // Producer controlDomain != targetBinding.controlDomain rejects grader proof.
    const badDomainRecord = structuredClone(fixture.evidence.record)
    badDomainRecord.checks = badDomainRecord.checks.map((check) =>
      check.checkId === 'grader'
        ? { ...check, producer: { ...check.producer, controlDomain: 'untrusted-host' } }
        : check
    )
    const badDomainOutcome = await service.assess(
      fixture.prepared,
      rebindEvidence(fixture.store, fixture.prepared, badDomainRecord),
      fixture.store
    )
    expect(badDomainOutcome.ok).toBe(true)
    if (badDomainOutcome.ok) {
      expect(claimVerdict(badDomainOutcome.result, 'C')).toBe('INCONCLUSIVE')
      expect(badDomainOutcome.result.claims.find((c) => c.claimId === 'C')?.reasons).toContain(
        'untrusted_or_incomplete_check'
      )
    }

    // runtimeBindingsByStep codeSha256 mismatch rejects task_worker (C) and samples (M) while F passes.
    const badRuntimeRecord = structuredClone(fixture.evidence.record)
    badRuntimeRecord.targetBinding.runtimeBindingsByStep[0].codeSha256 = 'e'.repeat(64)
    const badRuntimeOutcome = await service.assess(
      fixture.prepared,
      rebindEvidence(fixture.store, fixture.prepared, badRuntimeRecord),
      fixture.store
    )
    expect(badRuntimeOutcome.ok).toBe(true)
    if (badRuntimeOutcome.ok) {
      expect(claimVerdict(badRuntimeOutcome.result, 'F')).toBe('PASS')
      expect(claimVerdict(badRuntimeOutcome.result, 'C')).toBe('INCONCLUSIVE')
      expect(claimVerdict(badRuntimeOutcome.result, 'M')).toBe('INCONCLUSIVE')
    }
  })

  it('enforces paired_ci within_noise -> INCONCLUSIVE on M and keeps assessmentId invariant to ArtifactRef relocation', async () => {
    const noisySamples = [
      { sampleId: 'A1', role: 'baseline' as const, round: 1, value: '100', unit: 'ms' },
      { sampleId: 'B1', role: 'candidate' as const, round: 1, value: '95', unit: 'ms' },
      { sampleId: 'B2', role: 'candidate' as const, round: 2, value: '96', unit: 'ms' },
      { sampleId: 'A2', role: 'baseline' as const, round: 2, value: '100', unit: 'ms' },
      { sampleId: 'A3', role: 'baseline' as const, round: 3, value: '100', unit: 'ms' },
      { sampleId: 'B3', role: 'candidate' as const, round: 3, value: '97', unit: 'ms' },
      { sampleId: 'B4', role: 'candidate' as const, round: 4, value: '98', unit: 'ms' },
      { sampleId: 'A4', role: 'baseline' as const, round: 4, value: '100', unit: 'ms' },
      { sampleId: 'A5', role: 'baseline' as const, round: 5, value: '100', unit: 'ms' },
      { sampleId: 'B5', role: 'candidate' as const, round: 5, value: '99', unit: 'ms' },
      { sampleId: 'B6', role: 'candidate' as const, round: 6, value: '102', unit: 'ms' },
      { sampleId: 'A6', role: 'baseline' as const, round: 6, value: '100', unit: 'ms' }
    ]
    const noisyFixture = await buildPassingFixture({
      sampling: {
        mode: 'abba_paired',
        order: ['AB', 'BA'],
        repetitions: 6,
        decisionMode: 'paired_ci',
        minImprovementPct: '0',
        direction: 'minimize'
      },
      samples: noisySamples
    })
    const service1 = new AssessmentService({ clock: () => '2026-11-29T12:00:00Z' })
    const outcome1 = await service1.assess(
      noisyFixture.prepared,
      noisyFixture.evidence,
      noisyFixture.store
    )
    expect(outcome1.ok).toBe(true)
    if (!outcome1.ok) {
      return
    }
    expect(claimVerdict(outcome1.result, 'M')).toBe('INCONCLUSIVE')
    expect(outcome1.result.claims.find((c) => c.claimId === 'M')?.reasons).toContain(
      'paired_ci_within_noise'
    )

    // Relocate every ArtifactRef.location + change assessedAt -> assessmentId() must stay identical.
    const relocated = structuredClone(outcome1.result)
    relocated.assessedAt = '2026-12-01T00:00:00Z'
    relocated.preparedRef.artifact.location = 'mirror/a/prepared.json'
    relocated.recordRef.artifact.location = 'mirror/b/record.json'
    if (relocated.candidate) {
      relocated.candidate.contextRefs[0].location = 'mirror/c/candidate.manifest'
    }
    relocated.evidenceArtifacts = relocated.evidenceArtifacts.map((ref, idx) => ({
      ...ref,
      location: `mirror/evidence/${idx}.bin`
    }))
    relocated.claims = relocated.claims.map((claim, cIdx) => ({
      ...claim,
      evidence: claim.evidence.map((ref, rIdx) => ({
        ...ref,
        location: `mirror/claim/${cIdx}/${rIdx}.json`
      }))
    }))
    expect(assessmentId(relocated)).toBe(outcome1.result.assessmentId)
  })

  it('rejects negative minImprovementPct and enforces canonical RunStore phase, cleanup, and processOutcome enums', async () => {
    const fixture = await buildPassingFixture()
    const negGateProtocol = structuredClone(fixture.protocol)
    negGateProtocol.sampling = {
      mode: 'abba_paired',
      order: ['AB', 'BA'],
      repetitions: 6,
      decisionMode: 'paired_ci',
      minImprovementPct: '-5',
      direction: 'minimize'
    }
    const negPrep = await prepareEvaluation({
      protocol: negGateProtocol,
      workerRole: 'worker-code',
      artifactPort: fixture.store
    })
    expect(negPrep.ok).toBe(false)
    if (!negPrep.ok) {
      expect(negPrep.error.code).toBe('InvalidRequest')
    }

    const baseRecord = fixture.evidence.record
    expect(
      executionRecordPayloadSchema.safeParse({
        ...baseRecord,
        phase: 'registered',
        processOutcome: 'execution_error',
        cleanup: { ...baseRecord.cleanup, status: 'not_needed' }
      }).success
    ).toBe(true)
    expect(
      executionRecordPayloadSchema.safeParse({ ...baseRecord, phase: 'stopping' }).success
    ).toBe(true)
    for (const bad of [
      { ...baseRecord, phase: 'pending' },
      { ...baseRecord, phase: 'failed' },
      { ...baseRecord, phase: 'cancelled' },
      { ...baseRecord, processOutcome: 'running' },
      { ...baseRecord, processOutcome: 'error' },
      { ...baseRecord, cleanup: { ...baseRecord.cleanup, status: 'not_required' } }
    ]) {
      expect(executionRecordPayloadSchema.safeParse(bad).success).toBe(false)
    }
  })
})
