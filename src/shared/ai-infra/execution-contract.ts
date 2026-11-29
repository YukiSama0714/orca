import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import { MAX_SAFE_INTEGER } from './canonical-json'
import {
  artifactRefSchema,
  contractIdSchema,
  decimalStringSchema,
  definitionRefSchema,
  sha256DigestSchema,
  sha256HexSchema,
  utcTimestampSchema
} from './artifact-read-port'
import { publicErrorCodeSchema } from './public-error'

export {
  CONTRACT_ID_PATTERN,
  SHA256_DIGEST_PATTERN,
  SHA256_HEX_PATTERN,
  UTC_TIMESTAMP_PATTERN,
  artifactRefSchema,
  contractIdSchema,
  decimalStringSchema,
  defaultSha256Hex,
  definitionRefSchema,
  isContractId,
  isSha256Digest,
  isSha256Hex,
  isUtcTimestamp,
  isValidArtifactLocation,
  nonNegativeDecimalStringSchema,
  readVerifiedArtifact,
  sha256DigestSchema,
  sha256HexSchema,
  utcTimestampSchema,
  type ArtifactReadPort,
  type ArtifactReadResult,
  type ArtifactRef,
  type DefinitionRef,
  type Sha256HexFn
} from './artifact-read-port'

const safeInt = (): z.ZodNumber => z.number().int().min(-MAX_SAFE_INTEGER).max(MAX_SAFE_INTEGER)
const posInt = (): z.ZodNumber => z.number().int().min(1).max(MAX_SAFE_INTEGER)

export const preparedRefSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    preparedId: sha256DigestSchema,
    artifact: artifactRefSchema
  })
)
export type PreparedRef = z.infer<typeof preparedRefSchema>

export const recordRefSchema = lazyZodSchema(() =>
  z.strictObject({
    attemptId: contractIdSchema,
    recordVersion: posInt(),
    artifact: artifactRefSchema
  })
)
export type RecordRef = z.infer<typeof recordRefSchema>

export const candidateDescriptorSchema = lazyZodSchema(() =>
  z.strictObject({
    candidateId: contractIdSchema,
    kind: contractIdSchema,
    inputRole: contractIdSchema,
    parentId: contractIdSchema.nullable(),
    parentDigest: sha256HexSchema.nullable(),
    contextRefs: z.array(artifactRefSchema)
  })
)
export type CandidateDescriptor = z.infer<typeof candidateDescriptorSchema>

export const attemptContextSchema = lazyZodSchema(() =>
  z.strictObject({
    requestId: contractIdSchema,
    runId: contractIdSchema,
    attemptId: contractIdSchema,
    owner: contractIdSchema,
    retryOf: contractIdSchema.nullable(),
    retryReason: z.string().nullable(),
    generationRecordRef: recordRefSchema.nullable()
  })
)
export type AttemptContext = z.infer<typeof attemptContextSchema>

export const targetRequestSchema = lazyZodSchema(() =>
  z.strictObject({
    controlDomain: contractIdSchema,
    hostKind: z.enum(['local', 'remote_ssh']),
    workspaceKind: z.enum(['git-commit', 'folder-tree']),
    hostRef: z.string().min(1).optional()
  })
)
export type TargetRequest = z.infer<typeof targetRequestSchema>

export const executionSpecSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    attempt: attemptContextSchema,
    preparedRef: preparedRefSchema,
    protocolDigest: sha256DigestSchema,
    operation: contractIdSchema,
    validationScope: contractIdSchema,
    candidate: candidateDescriptorSchema.nullable(),
    targetRequest: targetRequestSchema,
    expectedCodeSha256: sha256HexSchema,
    budgetPolicyRefs: z.array(definitionRefSchema)
  })
)
export type ExecutionSpec = z.infer<typeof executionSpecSchema>

export const boundInputSchema = lazyZodSchema(() =>
  z.strictObject({
    role: contractIdSchema,
    attemptId: contractIdSchema,
    stepIds: z.array(contractIdSchema),
    expectedSha256: sha256HexSchema.nullable(),
    actualSha256: sha256HexSchema,
    retainedRef: artifactRefSchema,
    capturedAt: utcTimestampSchema
  })
)
export type BoundInput = z.infer<typeof boundInputSchema>

export const targetBindingSchema = lazyZodSchema(() =>
  z.strictObject({
    controlDomain: contractIdSchema,
    hostKind: z.enum(['local', 'remote_ssh']),
    workspaceKind: z.enum(['git-commit', 'folder-tree']),
    hostRef: z.string().min(1).optional(),
    workspaceRevision: z.string().min(1).optional(),
    folderTreeSha256: sha256HexSchema.optional(),
    runtimeBindingsByStep: z.array(
      z.strictObject({
        stepId: contractIdSchema,
        runtimeRole: contractIdSchema,
        entrypoint: contractIdSchema,
        entrypointRevision: contractIdSchema,
        codeSha256: sha256HexSchema
      })
    )
  })
)
export type TargetBinding = z.infer<typeof targetBindingSchema>
export type RuntimeStepBinding = TargetBinding['runtimeBindingsByStep'][number]

export const stepRecordSchema = lazyZodSchema(() =>
  z.strictObject({
    stepId: contractIdSchema,
    status: z.enum(['not_started', 'running', 'exited', 'timed_out', 'cancelled']),
    startedAt: utcTimestampSchema.nullable(),
    finishedAt: utcTimestampSchema.nullable(),
    exitCode: safeInt().nullable()
  })
)
export type StepRecord = z.infer<typeof stepRecordSchema>

export const cleanupFactsSchema = lazyZodSchema(() =>
  z.strictObject({
    status: z.enum(['not_needed', 'confirmed', 'failed', 'unknown']),
    processExitConfirmed: z.boolean(),
    confirmedAt: utcTimestampSchema.nullable(),
    details: z.string().optional()
  })
)
export type CleanupFacts = z.infer<typeof cleanupFactsSchema>

export const leaseFactsSchema = lazyZodSchema(() =>
  z.strictObject({
    applicability: z.enum(['applicable', 'not_applicable']),
    leases: z.array(
      z.strictObject({
        leaseId: contractIdSchema,
        kind: contractIdSchema,
        releaseConfirmed: z.boolean(),
        releaseConfirmedAt: utcTimestampSchema.nullable()
      })
    )
  })
)
export type LeaseFacts = z.infer<typeof leaseFactsSchema>
export type ResourceLeaseRecord = LeaseFacts['leases'][number]

export const checkObservationSchema = lazyZodSchema(() =>
  z.strictObject({
    checkId: contractIdSchema,
    checkerRevision: contractIdSchema,
    subject: contractIdSchema,
    phase: z.enum(['preparing', 'running', 'finalizing']),
    operation: contractIdSchema,
    validationScope: contractIdSchema,
    attemptId: contractIdSchema,
    artifactSchema: definitionRefSchema,
    producer: z.strictObject({
      kind: contractIdSchema,
      identity: contractIdSchema,
      revision: contractIdSchema.nullable(),
      controlDomain: contractIdSchema,
      captureRoute: contractIdSchema
    }),
    status: z.enum(['passed', 'failed', 'inconclusive', 'error']),
    evidenceRefs: z.array(artifactRefSchema)
  })
)
export type CheckObservation = z.infer<typeof checkObservationSchema>
export type CheckProducer = CheckObservation['producer']

export const executionRecordPayloadSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    requestId: contractIdSchema,
    runId: contractIdSchema,
    attemptId: contractIdSchema,
    requestDigest: sha256DigestSchema,
    owner: contractIdSchema,
    targetRequest: targetRequestSchema,
    targetBinding: targetBindingSchema,
    retryOf: contractIdSchema.nullable(),
    retryReason: z.string().nullable(),
    generationRecordRef: recordRefSchema.nullable(),
    preparedRef: preparedRefSchema,
    protocolDigest: sha256DigestSchema,
    operation: contractIdSchema,
    validationScope: contractIdSchema,
    candidate: candidateDescriptorSchema.nullable(),
    recordVersion: posInt(),
    recordedAt: utcTimestampSchema,
    boundInputs: z.array(boundInputSchema),
    phase: z.enum([
      'registered',
      'preparing',
      'running',
      'stopping',
      'finalizing',
      'finished',
      'recovery_required'
    ]),
    started: z.boolean(),
    sideEffectUnknown: z.boolean(),
    processOutcome: z.enum(['not_started', 'exited', 'timed_out', 'cancelled', 'execution_error']),
    exitCode: safeInt().nullable(),
    elapsedSeconds: decimalStringSchema.nullable(),
    steps: z.array(stepRecordSchema),
    cancellation: z
      .strictObject({ requested: z.boolean(), reason: z.string().nullable() })
      .nullable(),
    cleanup: cleanupFactsSchema,
    artifacts: z.array(artifactRefSchema),
    checks: z.array(checkObservationSchema),
    budgetAdmission: z
      .strictObject({ admitted: z.boolean(), policyRefs: z.array(definitionRefSchema) })
      .nullable(),
    usage: z.array(
      z.strictObject({
        kind: contractIdSchema,
        unit: z.string().min(1),
        quantity: decimalStringSchema
      })
    ),
    resourceLeases: leaseFactsSchema,
    errors: z.array(
      z.strictObject({ code: publicErrorCodeSchema, stage: z.string().min(1), message: z.string() })
    )
  })
)
export type ExecutionRecordPayload = z.infer<typeof executionRecordPayloadSchema>
export type ExecutionPhase = ExecutionRecordPayload['phase']
export type ProcessOutcome = ExecutionRecordPayload['processOutcome']

export const evidenceInputSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    recordRef: recordRefSchema,
    recordDigest: sha256HexSchema,
    task: definitionRefSchema,
    taskSource: z.literal('prepared_ref'),
    record: executionRecordPayloadSchema,
    artifactChecks: z.array(
      z.strictObject({
        ref: artifactRefSchema,
        status: z.enum(['verified', 'missing', 'corrupted'])
      })
    )
  })
)
export type EvidenceInput = z.infer<typeof evidenceInputSchema>
