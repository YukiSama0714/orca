import {
  canonicalEncodeString,
  isPositiveDecimalString,
  parseStrictJsonBytes,
  type CanonicalJsonObject,
  type CanonicalJsonValue
} from './canonical-json'
import {
  isContractId,
  isUtcTimestamp,
  type CheckObservation,
  type ExecutionRecordPayload
} from './execution-contract'
import type {
  ClaimId,
  PreparedEvaluation,
  ProtocolV1,
  RequiredEvidenceRule
} from './benchmark-contracts'
import { evaluatePairedGate } from './benchmark-statistics'

export type ParsedProofOutcome = {
  readonly decision: 'passed' | 'failed' | 'inconclusive'
  readonly confirmed?: boolean
  readonly reasons: string[]
  readonly signature: string
}

const CLEANUP_KEYS = 'attemptId confirmed operation schemaVersion validationScope'.split(' ')
const SAMPLES_KEYS =
  'actualSha256 attemptId candidateId operation samples schemaVersion validationScope'.split(' ')
const STATUS_KEYS =
  'actualSha256 attemptId candidateId checkerRevision claimId operation reasons schemaVersion status validationScope'.split(
    ' '
  )
const SAMPLE_ITEM_KEYS = 'role round sampleId unit value'.split(' ')

const isJsonObject = (value: CanonicalJsonValue | undefined): value is CanonicalJsonObject =>
  typeof value === 'object' && value !== null && !Array.isArray(value)

const isClaimId = (value: unknown): value is ClaimId =>
  value === 'F' || value === 'C' || value === 'M'

function hasExactKeys(obj: CanonicalJsonObject, expectedSorted: readonly string[]): boolean {
  const keys = Object.keys(obj).sort((left, right) => (left < right ? -1 : left > right ? 1 : 0))
  return (
    keys.length === expectedSorted.length && keys.every((key, idx) => key === expectedSorted[idx])
  )
}

export function isCompletedMeasurement(record: ExecutionRecordPayload): boolean {
  return (
    record.phase === 'finished' &&
    record.started &&
    record.processOutcome === 'exited' &&
    record.exitCode === 0 &&
    !record.sideEffectUnknown &&
    record.steps.length > 0 &&
    record.steps.every((step) => step.status === 'exited' && step.exitCode === 0)
  )
}

export function isCleanupConfirmed(record: ExecutionRecordPayload): boolean {
  if (record.cleanup.status !== 'confirmed' || !record.cleanup.processExitConfirmed) {
    return false
  }
  const { applicability, leases } = record.resourceLeases
  if (applicability === 'not_applicable') {
    return leases.length === 0
  }
  return (
    leases.length > 0 &&
    leases.every((lease) => lease.releaseConfirmed && isUtcTimestamp(lease.releaseConfirmedAt))
  )
}

export function isTrustedCheck(
  check: CheckObservation,
  required: RequiredEvidenceRule,
  prepared: PreparedEvaluation,
  record: ExecutionRecordPayload
): boolean {
  if (
    check.checkId !== required.checkId ||
    check.checkerRevision !== required.checkerRevision ||
    check.subject !== required.subject ||
    check.phase !== required.phase ||
    check.artifactSchema.name !== required.artifactSchema.name ||
    check.artifactSchema.revision !== required.artifactSchema.revision ||
    check.operation !== record.operation ||
    check.validationScope !== record.validationScope ||
    check.attemptId !== record.attemptId
  ) {
    return false
  }
  const { producer } = check
  const { targetBinding } = record
  if (
    !required.allowedProducerKinds.includes(producer.kind) ||
    !required.allowedControlDomains.includes(producer.controlDomain) ||
    producer.controlDomain !== targetBinding.controlDomain ||
    !isContractId(producer.captureRoute)
  ) {
    return false
  }
  const isWorker = producer.kind === 'task_worker'
  if (isWorker || required.checkId === 'samples') {
    if (!record.started || record.candidate === null) {
      return false
    }
    const candidateRole = record.candidate.inputRole
    const executedSteps = new Set(
      record.steps.filter((step) => step.status !== 'not_started').map((step) => step.stepId)
    )
    const inputSteps = new Set(
      record.boundInputs
        .filter((item) => item.role === candidateRole && item.attemptId === record.attemptId)
        .flatMap((item) => item.stepIds)
    )
    const { recipe } = prepared
    const bound = targetBinding.runtimeBindingsByStep.some(
      (runtime) =>
        executedSteps.has(runtime.stepId) &&
        inputSteps.has(runtime.stepId) &&
        runtime.runtimeRole === recipe.runtimeRole &&
        runtime.entrypoint === recipe.entrypoint &&
        runtime.entrypointRevision === recipe.entrypointRevision &&
        runtime.codeSha256 === recipe.codeSha256
    )
    if (!bound) {
      return false
    }
    if (isWorker) {
      return (
        producer.identity === recipe.entrypoint && producer.revision === recipe.entrypointRevision
      )
    }
  }
  return isContractId(producer.identity)
}

type ValidatedSample = {
  readonly sampleId: string
  readonly role: 'baseline' | 'candidate'
  readonly round: number
  readonly value: number
}

function parseSampleItems(raw: CanonicalJsonValue): ValidatedSample[] | null {
  if (!Array.isArray(raw) || raw.length === 0) {
    return null
  }
  const parsed: ValidatedSample[] = []
  let sharedUnit: string | null = null
  for (const item of raw) {
    if (!isJsonObject(item) || !hasExactKeys(item, SAMPLE_ITEM_KEYS)) {
      return null
    }
    const { sampleId, role, round, value, unit } = item
    if (
      typeof sampleId !== 'string' ||
      sampleId.length === 0 ||
      (role !== 'baseline' && role !== 'candidate') ||
      typeof round !== 'number' ||
      !Number.isInteger(round) ||
      round < 1 ||
      !isPositiveDecimalString(value) ||
      typeof unit !== 'string' ||
      unit.length === 0 ||
      (sharedUnit !== null && sharedUnit !== unit)
    ) {
      return null
    }
    sharedUnit = unit
    const numeric = Number(value)
    if (!Number.isFinite(numeric) || numeric <= 0) {
      return null
    }
    parsed.push({ sampleId, role, round, value: numeric })
  }
  return parsed
}

function validateSamplesProof(
  value: CanonicalJsonObject,
  protocol: ProtocolV1
): ParsedProofOutcome | null {
  const samples = parseSampleItems(value.samples)
  if (samples === null) {
    return null
  }
  const signature = canonicalEncodeString(value)
  if (protocol.sampling.mode === 'service_reuse') {
    const baseCount = samples.filter((sample) => sample.role === 'baseline').length
    const candCount = samples.filter((sample) => sample.role === 'candidate').length
    return baseCount === protocol.sampling.baselineRepetitions &&
      candCount === protocol.sampling.candidateRepetitions
      ? { decision: 'passed', reasons: [], signature }
      : null
  }
  const { order, repetitions, decisionMode, minImprovementPct, direction } = protocol.sampling
  if (samples.length !== repetitions * 2) {
    return null
  }
  const baseline: number[] = []
  const candidate: number[] = []
  for (let round = 1; round <= repetitions; round += 1) {
    const slot = order[(round - 1) % order.length]
    const first = samples[(round - 1) * 2]
    const second = samples[(round - 1) * 2 + 1]
    const baseSample = slot === 'AB' ? first : second
    const candSample = slot === 'AB' ? second : first
    if (
      baseSample.sampleId !== `A${round}` ||
      baseSample.role !== 'baseline' ||
      baseSample.round !== round ||
      candSample.sampleId !== `B${round}` ||
      candSample.role !== 'candidate' ||
      candSample.round !== round
    ) {
      return null
    }
    baseline.push(baseSample.value)
    candidate.push(candSample.value)
  }
  if (decisionMode !== 'paired_ci') {
    return { decision: 'passed', reasons: [], signature }
  }
  const report = evaluatePairedGate(baseline, candidate, {
    direction: direction ?? 'minimize',
    minImprovementPct: Number(minImprovementPct ?? '0')
  })
  if (report.gateRelation === 'above_gate') {
    return { decision: 'passed', reasons: [], signature }
  }
  if (report.gateRelation === 'below_gate') {
    return { decision: 'failed', reasons: ['paired_ci_below_gate'], signature }
  }
  const reason =
    report.status === 'insufficient_pairs' ? 'insufficient_pairs' : 'paired_ci_within_noise'
  return { decision: 'inconclusive', reasons: [reason], signature }
}

export function parseAndValidateProof(
  bytes: Uint8Array,
  required: RequiredEvidenceRule,
  protocol: ProtocolV1,
  record: ExecutionRecordPayload,
  checkStatus: 'passed' | 'failed',
  actualCandidateSha256: string | null
): ParsedProofOutcome | null {
  let raw: CanonicalJsonValue
  try {
    raw = parseStrictJsonBytes(bytes)
  } catch {
    return null
  }
  if (
    !isJsonObject(raw) ||
    raw.schemaVersion !== 1 ||
    raw.attemptId !== record.attemptId ||
    raw.operation !== record.operation ||
    raw.validationScope !== record.validationScope
  ) {
    return null
  }
  if (required.checkId === 'cleanup') {
    if (!hasExactKeys(raw, CLEANUP_KEYS) || typeof raw.confirmed !== 'boolean') {
      return null
    }
    if (raw.confirmed && checkStatus !== 'passed') {
      return null
    }
    return {
      decision: raw.confirmed ? 'passed' : 'inconclusive',
      confirmed: raw.confirmed,
      reasons: [],
      signature: canonicalEncodeString(raw.confirmed)
    }
  }
  if (
    record.candidate === null ||
    actualCandidateSha256 === null ||
    raw.candidateId !== record.candidate.candidateId ||
    raw.actualSha256 !== actualCandidateSha256
  ) {
    return null
  }
  if (required.checkId === 'samples') {
    return hasExactKeys(raw, SAMPLES_KEYS) && checkStatus === 'passed'
      ? validateSamplesProof(raw, protocol)
      : null
  }
  if (!hasExactKeys(raw, STATUS_KEYS)) {
    return null
  }
  const { claimId, checkerRevision, status, reasons } = raw
  if (
    !isClaimId(claimId) ||
    !required.forClaims.includes(claimId) ||
    checkerRevision !== required.checkerRevision ||
    (status !== 'passed' && status !== 'failed') ||
    status !== checkStatus ||
    !Array.isArray(reasons) ||
    !reasons.every(isContractId)
  ) {
    return null
  }
  return { decision: status, reasons: [...reasons], signature: canonicalEncodeString(status) }
}
