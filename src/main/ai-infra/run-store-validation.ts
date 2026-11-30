import { createHash } from 'node:crypto'
import { isAbsolute, join } from 'node:path'
import {
  canonicalDecode,
  canonicalEncode,
  CanonicalJsonError
} from '../../shared/ai-infra/canonical-json'
import {
  artifactRefSchema,
  attemptContextSchema,
  executionRecordPayloadSchema,
  isContractId,
  isSha256Digest,
  isSha256Hex,
  type ArtifactRef,
  type AttemptContext,
  type ExecutionPhase,
  type ExecutionRecordPayload
} from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import { getCompiledSchema } from '../schema-validation/zod-schema-compilation'

export const RUN_STORE_FORMAT = 'orca-ai-infra-run-store@1'
export const RUN_STORE_INDEX_NAME = 'index.sqlite3'
export const RUN_STORE_RECORD_MEDIA_TYPE = 'application/json'
export const RUN_STORE_CONTROLLER_SOURCE = 'orca-ai-infra-run-store'
export const RUN_STORE_DEFAULT_BUSY_TIMEOUT_MS = 5_000

export const EXECUTION_PHASES = [
  'registered',
  'preparing',
  'running',
  'stopping',
  'finalizing',
  'finished',
  'recovery_required'
] as const

const EXECUTION_PHASE_SET = new Set<string>(EXECUTION_PHASES)
const NAMESPACE_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/
const SQLITE_CORRUPTION_PATTERN =
  /SQLITE_CORRUPT|SQLITE_NOTADB|database disk image is malformed|file is not a database|malformed database schema|corrupt/i

export type RetainedBlobSource = Uint8Array | { readonly filePath: string }

export type RetainedBlob = {
  readonly ref: ArtifactRef
  readonly source: RetainedBlobSource
}

export function sha256HexNode(bytes: Uint8Array): string {
  return createHash('sha256').update(bytes).digest('hex')
}

export function computeAttemptHash(attemptId: string): string {
  return createHash('sha256').update(attemptId, 'utf8').digest('hex')
}

export function recordLocation(
  namespace: string,
  attemptId: string,
  recordVersion: number
): string {
  return `stores/${namespace}/attempts/${computeAttemptHash(attemptId)}/records/${recordVersion}.json`
}

export function objectLocation(namespace: string, sha256: string): string {
  return `stores/${namespace}/objects/${sha256.slice(0, 2)}/${sha256}`
}

export function generationLocation(
  namespace: string,
  attemptHash: string,
  role: 'delivered-context' | 'generation-plan',
  sha256: string
): string {
  return `stores/${namespace}/generation/${attemptHash}/${role}/${sha256}`
}

export function createStoreArtifactRef(
  namespace: string,
  data: Uint8Array,
  mediaType: string
): ArtifactRef {
  const sha256 = sha256HexNode(data)
  return {
    location: objectLocation(namespace, sha256),
    sha256,
    sizeBytes: data.byteLength,
    mediaType
  }
}

export function attemptLockPath(storeRoot: string, attemptId: string): string {
  return join(storeRoot, 'locks', `${computeAttemptHash(attemptId)}.lock`)
}

export function isExecutionPhase(value: unknown): value is ExecutionPhase {
  return typeof value === 'string' && EXECUTION_PHASE_SET.has(value)
}

export function isSqliteCorruptionError(error: unknown): boolean {
  if (!(error instanceof Error)) {
    return false
  }
  const code = 'errcode' in error ? String(error.errcode) : ''
  const errstr = 'errstr' in error ? String(error.errstr) : ''
  return (
    code === '11' || code === '26' || SQLITE_CORRUPTION_PATTERN.test(`${error.message} ${errstr}`)
  )
}

export function describeSafeStorageError(error: unknown): string {
  if (error instanceof Error) {
    const code = 'code' in error && typeof error.code === 'string' ? error.code : undefined
    const errstr = 'errstr' in error && typeof error.errstr === 'string' ? error.errstr : undefined
    if (errstr) {
      return `${error.name}: ${errstr}`
    }
    if (code) {
      return `${error.name}: ${code}`
    }
    return `${error.name}: ${error.message}`
  }
  return String(error)
}

export function validateStoreConfiguration(storeRoot: string, namespace: string): string {
  const fieldErrors: string[] = []
  if (typeof namespace !== 'string' || !NAMESPACE_PATTERN.test(namespace)) {
    fieldErrors.push('namespace: must match /^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$/')
  }
  if (typeof storeRoot !== 'string' || storeRoot.length === 0 || !isAbsolute(storeRoot)) {
    fieldErrors.push('storeRoot: must be an explicit absolute local path')
  }
  if (fieldErrors.length > 0) {
    throw new PublicError('InvalidRequest', {
      stage: 'open',
      message: 'Illegal RunStore configuration.',
      fieldErrors
    })
  }
  return storeRoot
}

export function validateAttemptContext(attempt: AttemptContext): string[] {
  const parsed = getCompiledSchema(attemptContextSchema).safeParse(attempt)
  if (!parsed.success) {
    return parsed.error.issues.map(
      (issue) => `${issue.path.join('.') || 'attempt'}: ${issue.message}`
    )
  }
  const errors: string[] = []
  if (attempt.requestId !== attempt.attemptId) {
    errors.push('requestId: must equal attemptId')
  }
  if ((attempt.retryOf === null) !== (attempt.retryReason === null)) {
    errors.push('retryOf: retryOf and retryReason must both be null or both set')
  }
  return errors
}

export function validateClaimInputs(attempt: AttemptContext, requestDigest: string): string[] {
  const errors = validateAttemptContext(attempt)
  if (!isSha256Digest(requestDigest)) {
    errors.push('requestDigest: must be a sha256:<64-hex> digest')
  }
  return errors
}

export function validateStoreObjectRef(ref: ArtifactRef, namespace: string): string[] {
  const parsed = getCompiledSchema(artifactRefSchema).safeParse(ref)
  if (!parsed.success) {
    return parsed.error.issues.map((issue) => `artifact.${issue.path.join('.')}: ${issue.message}`)
  }
  const errors: string[] = []
  if (!isSha256Hex(ref.sha256)) {
    errors.push('artifact.sha256: invalid sha256 hex')
  } else if (ref.location !== objectLocation(namespace, ref.sha256)) {
    errors.push('artifact.location: does not match this RunStore object address')
  }
  return errors
}

function canonicalEqual(left: unknown, right: unknown): boolean {
  return Buffer.compare(canonicalEncode(left), canonicalEncode(right)) === 0
}

export function validateCommitPayload(
  payload: ExecutionRecordPayload,
  attempt: AttemptContext,
  requestDigest: string,
  expectedVersion: number,
  namespace: string,
  retainedBlobs: readonly RetainedBlob[]
): string[] {
  const parsed = getCompiledSchema(executionRecordPayloadSchema).safeParse(payload)
  if (!parsed.success) {
    return parsed.error.issues.map(
      (issue) => `${issue.path.join('.') || 'payload'}: ${issue.message}`
    )
  }
  const errors: string[] = []
  if (payload.requestId !== attempt.requestId) {
    errors.push('requestId: does not match claimed attempt')
  }
  if (payload.attemptId !== attempt.attemptId) {
    errors.push('attemptId: does not match claimed attempt')
  }
  if (payload.runId !== attempt.runId) {
    errors.push('runId: does not match claimed attempt')
  }
  if (payload.owner !== attempt.owner) {
    errors.push('owner: does not match claimed attempt')
  }
  if (payload.requestDigest !== requestDigest) {
    errors.push('requestDigest: does not match claimed attempt')
  }
  if (payload.retryOf !== attempt.retryOf || payload.retryReason !== attempt.retryReason) {
    errors.push('retryOf: does not match claimed attempt')
  }
  if (!canonicalEqual(payload.generationRecordRef, attempt.generationRecordRef)) {
    errors.push('generationRecordRef: does not match claimed attempt')
  }
  if (payload.recordVersion !== expectedVersion) {
    errors.push(`recordVersion: expected ${expectedVersion}`)
  }
  if (payload.phase === 'finished') {
    if (payload.sideEffectUnknown) {
      errors.push('phase: finished requires sideEffectUnknown=false')
    }
    if (payload.cleanup.status !== 'not_needed' && payload.cleanup.status !== 'confirmed') {
      errors.push('phase: finished requires cleanup.status in (not_needed, confirmed)')
    }
  }
  for (const blob of retainedBlobs) {
    errors.push(...validateStoreObjectRef(blob.ref, namespace))
  }
  for (const ref of payload.artifacts) {
    errors.push(...validateStoreObjectRef(ref, namespace))
  }
  return errors
}

export function decodeAndVerifyRecordPayload(
  bytes: Uint8Array,
  expectedSha256: string,
  expectedSizeBytes: number,
  attemptId: string,
  recordVersion: number
): ExecutionRecordPayload {
  const actualSha256 = sha256HexNode(bytes)
  if (actualSha256 !== expectedSha256 || bytes.byteLength !== expectedSizeBytes) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'read',
      attemptId,
      message: `Record version ${recordVersion} bytes do not match index sha256 or sizeBytes.`
    })
  }
  let decoded: unknown
  try {
    decoded = canonicalDecode(bytes)
  } catch (error) {
    const detail = error instanceof CanonicalJsonError ? error.stage : 'decode'
    throw new PublicError('RecordIntegrityError', {
      stage: 'read',
      attemptId,
      message: `Record version ${recordVersion} is not canonical JSON (${detail}).`
    })
  }
  const parsed = getCompiledSchema(executionRecordPayloadSchema).safeParse(decoded)
  if (!parsed.success) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'read',
      attemptId,
      message: `Record version ${recordVersion} failed ExecutionRecordPayload schema validation.`
    })
  }
  if (parsed.data.attemptId !== attemptId || parsed.data.recordVersion !== recordVersion) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'read',
      attemptId,
      message: `Record version ${recordVersion} payload identity disagrees with its index row.`
    })
  }
  return parsed.data
}

export function validateAttemptIdOrThrow(attemptId: string, stage: string): void {
  if (!isContractId(attemptId)) {
    throw new PublicError('InvalidRequest', {
      stage,
      message: 'Invalid attemptId.',
      fieldErrors: ['attemptId: must be a valid contract ID']
    })
  }
}
