import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import {
  canonicalEncode,
  type CanonicalJsonObject,
  type CanonicalJsonValue
} from './canonical-json'

export const PUBLIC_ERROR_CODES = [
  'InvalidRequest',
  'InvalidExecutionSpec',
  'UnsupportedOperation',
  'UnsupportedSchema',
  'UnsupportedRuleVersion',
  'IdentityMismatch',
  'RevisionConflict',
  'RequestConflict',
  'AttemptInProgress',
  'RecoveryRequired',
  'ExecutionPersistenceError',
  'ArchivePersistenceError',
  'NoCommittedRecord',
  'RecordNotFound',
  'RecordIntegrityError',
  'ArtifactUnavailable',
  'ArtifactIntegrityError',
  'UnsafeArtifactPath',
  'AssessorError'
] as const

export type PublicErrorCode = (typeof PUBLIC_ERROR_CODES)[number]

export const ARTIFACT_READ_ERROR_CODES = [
  'UnsafeArtifactPath',
  'ArtifactUnavailable',
  'ArtifactIntegrityError'
] as const

export type ArtifactReadErrorCode = (typeof ARTIFACT_READ_ERROR_CODES)[number]

const PUBLIC_ERROR_CODE_SET = new Set<string>(PUBLIC_ERROR_CODES)
const ARTIFACT_READ_ERROR_CODE_SET = new Set<string>(ARTIFACT_READ_ERROR_CODES)

export const publicErrorCodeSchema = lazyZodSchema(() => z.enum(PUBLIC_ERROR_CODES))

export function isPublicErrorCode(value: unknown): value is PublicErrorCode {
  return typeof value === 'string' && PUBLIC_ERROR_CODE_SET.has(value)
}

export function isArtifactReadErrorCode(value: unknown): value is ArtifactReadErrorCode {
  return typeof value === 'string' && ARTIFACT_READ_ERROR_CODE_SET.has(value)
}

export type PublicErrorArtifactRef = {
  location: string
  sha256: string
  sizeBytes: number
  mediaType: string
}

export type PublicErrorRecordRef = {
  attemptId: string
  recordVersion: number
  artifact: PublicErrorArtifactRef
}

export type PartialExecutionFacts = {
  requestId: string
  runId: string
  attemptId: string
  requestDigest: string | null
  proposedRecordVersion: number | null
  phase: string | null
  started: boolean | null
  sideEffectUnknown: boolean
  steps: CanonicalJsonValue[]
  checks: CanonicalJsonValue[]
  artifacts: CanonicalJsonValue[]
  budgetAdmission: CanonicalJsonObject | null
  usage: CanonicalJsonValue[]
  resourceLeases: CanonicalJsonObject | null
  errors: CanonicalJsonValue[]
}

export type PublicErrorShape = {
  code: PublicErrorCode
  stage: string
  attemptId: string | null
  started: boolean | null
  latestRecordRef: PublicErrorRecordRef | null
  partialRecord: PartialExecutionFacts | null
  retainedRefs: PublicErrorArtifactRef[]
  fieldErrors: string[]
  message: string
}

export type PublicErrorOptions = {
  stage: string
  message: string
  attemptId?: string | null
  started?: boolean | null
  latestRecordRef?: PublicErrorRecordRef | null
  partialRecord?: PartialExecutionFacts | null
  retainedRefs?: readonly PublicErrorArtifactRef[]
  fieldErrors?: readonly string[]
}

function cloneCanonical<T>(value: T): T {
  canonicalEncode(value)
  return structuredClone(value)
}

export function partialExecutionFactsFromPayload(payload: {
  requestId: string
  runId: string
  attemptId: string
  requestDigest: string | null
  recordVersion: number | null
  phase: string | null
  started: boolean | null
  sideEffectUnknown: boolean
  steps: CanonicalJsonValue[]
  checks: CanonicalJsonValue[]
  artifacts: CanonicalJsonValue[]
  budgetAdmission: CanonicalJsonObject | null
  usage: CanonicalJsonValue[]
  resourceLeases: CanonicalJsonObject | null
  errors: CanonicalJsonValue[]
}): PartialExecutionFacts {
  return cloneCanonical({
    requestId: payload.requestId,
    runId: payload.runId,
    attemptId: payload.attemptId,
    requestDigest: payload.requestDigest,
    proposedRecordVersion: payload.recordVersion,
    phase: payload.phase,
    started: payload.started,
    sideEffectUnknown: payload.sideEffectUnknown,
    steps: payload.steps,
    checks: payload.checks,
    artifacts: payload.artifacts,
    budgetAdmission: payload.budgetAdmission,
    usage: payload.usage,
    resourceLeases: payload.resourceLeases,
    errors: payload.errors
  })
}

export class PublicError extends Error {
  readonly code: PublicErrorCode
  readonly stage: string
  readonly attemptId: string | null
  readonly started: boolean | null
  readonly latestRecordRef: PublicErrorRecordRef | null
  readonly partialRecord: PartialExecutionFacts | null
  readonly retainedRefs: PublicErrorArtifactRef[]
  readonly fieldErrors: string[]
  readonly detailMessage: string

  constructor(code: PublicErrorCode, options: PublicErrorOptions) {
    if (!isPublicErrorCode(code)) {
      throw new Error(`Unknown PublicError code: ${String(code)}`)
    }
    super(`${code}: ${options.message}`)
    this.name = 'PublicError'
    this.code = code
    this.stage = options.stage
    this.detailMessage = options.message
    this.attemptId = options.attemptId ?? null
    this.started = options.started ?? null
    this.latestRecordRef = options.latestRecordRef ? structuredClone(options.latestRecordRef) : null
    this.partialRecord = options.partialRecord ? structuredClone(options.partialRecord) : null
    this.retainedRefs = options.retainedRefs ? structuredClone([...options.retainedRefs]) : []
    this.fieldErrors = options.fieldErrors ? [...options.fieldErrors] : []
  }

  toJSON(): PublicErrorShape {
    return {
      code: this.code,
      stage: this.stage,
      attemptId: this.attemptId,
      started: this.started,
      latestRecordRef: this.latestRecordRef ? structuredClone(this.latestRecordRef) : null,
      partialRecord: this.partialRecord ? structuredClone(this.partialRecord) : null,
      retainedRefs: structuredClone(this.retainedRefs),
      fieldErrors: [...this.fieldErrors],
      message: this.detailMessage
    }
  }
}

export function isPublicError(value: unknown): value is PublicError {
  return value instanceof PublicError
}

export const publicErrorShapeSchema = lazyZodSchema(() => {
  const artifactRef = z.strictObject({
    location: z.string().min(1),
    sha256: z.string().regex(/^[a-f0-9]{64}$/),
    sizeBytes: z.number().int().min(0),
    mediaType: z.string().min(1)
  })
  const recordRef = z.strictObject({
    attemptId: z.string().min(1),
    recordVersion: z.number().int().min(1),
    artifact: artifactRef
  })
  return z.strictObject({
    code: publicErrorCodeSchema,
    stage: z.string().min(1),
    attemptId: z.string().nullable(),
    started: z.boolean().nullable(),
    latestRecordRef: recordRef.nullable(),
    partialRecord: z.record(z.string(), z.unknown()).nullable(),
    retainedRefs: z.array(artifactRef),
    fieldErrors: z.array(z.string()),
    message: z.string()
  })
})
