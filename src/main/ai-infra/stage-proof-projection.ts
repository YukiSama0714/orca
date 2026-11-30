import type { PreparedEvaluation, ProtocolV1 } from '../../shared/ai-infra/benchmark-contracts'
import { gateSpeedup, overflowSafeMedian } from '../../shared/ai-infra/benchmark-statistics'
import { canonicalEncode } from '../../shared/ai-infra/canonical-json'
import type { ArtifactRef, CheckObservation } from '../../shared/ai-infra/execution-contract'
import type { ParsedStageEvidence } from './stage-results-parser'

export type StageProofContext = {
  readonly protocol: ProtocolV1
  readonly prepared: PreparedEvaluation
  readonly attemptId: string
  readonly candidateId: string
  readonly candidateSha256: string
  readonly controlDomain: string
  readonly parsed: ParsedStageEvidence
  readonly cleanupConfirmed: boolean
  readonly retain: (bytes: Uint8Array, mediaType?: string) => ArtifactRef
}

function makeCheck(
  checkId: string,
  phase: 'preparing' | 'running' | 'finalizing',
  schemaName: string,
  producer: CheckObservation['producer'],
  validationScope: string,
  attemptId: string,
  status: 'passed' | 'failed',
  evidenceRef: ArtifactRef
): CheckObservation {
  return {
    checkId,
    checkerRevision: '1',
    subject: 'candidate',
    phase,
    operation: 'evaluate',
    validationScope,
    attemptId,
    artifactSchema: { name: schemaName, revision: '1' },
    producer,
    status,
    evidenceRefs: [evidenceRef]
  }
}

export function projectStageProofChecks(ctx: StageProofContext): CheckObservation[] {
  const { protocol, prepared, attemptId, candidateId, candidateSha256, controlDomain, parsed } = ctx
  const harnessProducer: CheckObservation['producer'] = {
    kind: 'harness_capture',
    identity: 'orca-evaluation-orchestrator',
    revision: '1',
    controlDomain,
    captureRoute: 'offline-bridge'
  }
  const workerProducer: CheckObservation['producer'] = {
    kind: 'task_worker',
    identity: prepared.recipe.entrypoint,
    revision: prepared.recipe.entrypointRevision,
    controlDomain,
    captureRoute: 'offline-bridge'
  }

  const formatStatus = parsed.validFormat ? 'passed' : 'failed'
  const formatRef = ctx.retain(
    canonicalEncode({
      schemaVersion: 1,
      attemptId,
      operation: 'evaluate',
      validationScope: prepared.validationScope,
      candidateId,
      actualSha256: candidateSha256,
      claimId: 'F',
      checkerRevision: '1',
      status: formatStatus,
      reasons: parsed.formatReasons
    })
  )
  const checks: CheckObservation[] = [
    makeCheck(
      'format',
      'preparing',
      'format-proof',
      harnessProducer,
      prepared.validationScope,
      attemptId,
      formatStatus,
      formatRef
    )
  ]

  const qualityFloorMin =
    typeof protocol.taskParameters.qualityFloorMinValue === 'string'
      ? Number(protocol.taskParameters.qualityFloorMinValue)
      : null
  const graderFailureReasons: string[] = []
  let graderMissingEvidence = false
  if (parsed.explicitCorrectnessPassed === false) {
    graderFailureReasons.push(parsed.explicitCorrectnessReason ?? 'correctness_failed')
  }
  if (qualityFloorMin !== null) {
    if (parsed.qualityMetricValue === null) {
      graderMissingEvidence = true
    } else if (parsed.qualityMetricValue < qualityFloorMin) {
      graderFailureReasons.push('quality_floor_missed')
    }
  }
  if (!graderMissingEvidence) {
    const graderStatus = graderFailureReasons.length === 0 ? 'passed' : 'failed'
    const graderRef = ctx.retain(
      canonicalEncode({
        schemaVersion: 1,
        attemptId,
        operation: 'evaluate',
        validationScope: prepared.validationScope,
        candidateId,
        actualSha256: candidateSha256,
        claimId: 'C',
        checkerRevision: '1',
        status: graderStatus,
        reasons: graderFailureReasons
      })
    )
    checks.push(
      makeCheck(
        'grader',
        'finalizing',
        'grader-proof',
        workerProducer,
        prepared.validationScope,
        attemptId,
        graderStatus,
        graderRef
      )
    )
  }

  if (parsed.samples.length > 0) {
    const samplesRef = ctx.retain(
      canonicalEncode({
        schemaVersion: 1,
        attemptId,
        operation: 'evaluate',
        validationScope: prepared.validationScope,
        candidateId,
        actualSha256: candidateSha256,
        samples: parsed.samples
      })
    )
    checks.push(
      makeCheck(
        'samples',
        'running',
        'samples-proof',
        harnessProducer,
        prepared.validationScope,
        attemptId,
        'passed',
        samplesRef
      )
    )
  }

  if (protocol.taskParameters.gateDecisionRule === 'point') {
    const baseMedian = overflowSafeMedian(parsed.baselineValues)
    const candMedian = overflowSafeMedian(parsed.candidateValues)
    if (baseMedian !== null && candMedian !== null && baseMedian > 0 && candMedian > 0) {
      const direction = protocol.taskParameters.direction === 'maximize' ? 'maximize' : 'minimize'
      const minImprovementPct = Number(protocol.taskParameters.minImprovementPct ?? '0')
      const observed = direction === 'minimize' ? baseMedian / candMedian : candMedian / baseMedian
      const pointStatus =
        observed >= gateSpeedup(minImprovementPct, direction) ? 'passed' : 'failed'
      const pointRef = ctx.retain(
        canonicalEncode({
          schemaVersion: 1,
          attemptId,
          operation: 'evaluate',
          validationScope: prepared.validationScope,
          candidateId,
          actualSha256: candidateSha256,
          claimId: 'M',
          checkerRevision: '1',
          status: pointStatus,
          reasons: pointStatus === 'passed' ? [] : ['point_threshold_missed']
        })
      )
      checks.push(
        makeCheck(
          'point_gate',
          'finalizing',
          'point-gate-proof',
          harnessProducer,
          prepared.validationScope,
          attemptId,
          pointStatus,
          pointRef
        )
      )
    }
  }

  const cleanupRef = ctx.retain(
    canonicalEncode({
      schemaVersion: 1,
      attemptId,
      operation: 'evaluate',
      validationScope: prepared.validationScope,
      confirmed: ctx.cleanupConfirmed
    })
  )
  checks.push(
    makeCheck(
      'cleanup',
      'finalizing',
      'cleanup-proof',
      harnessProducer,
      prepared.validationScope,
      attemptId,
      ctx.cleanupConfirmed ? 'passed' : 'failed',
      cleanupRef
    )
  )
  return checks
}
