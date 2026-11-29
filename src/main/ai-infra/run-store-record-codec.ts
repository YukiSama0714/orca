import type {
  ArtifactReadResult,
  ArtifactRef,
  ExecutionPhase,
  ExecutionRecordPayload,
  RecordRef
} from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import type SyncDatabase from '../sqlite/sync-database'
import type { SqliteRow } from '../sqlite/sqlite-statement'
import {
  computeAttemptHash,
  decodeAndVerifyRecordPayload,
  isExecutionPhase,
  recordLocation,
  RUN_STORE_CONTROLLER_SOURCE,
  RUN_STORE_RECORD_MEDIA_TYPE,
  sha256HexNode
} from './run-store-validation'

export type CommittedRecord = {
  readonly recordRef: RecordRef
  readonly payloadBytes: Uint8Array
  readonly payload: ExecutionRecordPayload
}

export type AttemptSummary = {
  readonly requestId: string
  readonly attemptId: string
  readonly attemptHash: string
  readonly requestDigest: string
  readonly runId: string
  readonly state: ExecutionPhase
  readonly latestRecordVersion: number | null
}

export type AttemptTableRow = AttemptSummary & {
  readonly ownerSession: string
}

export type FlattenedExecutionRecord = ExecutionRecordPayload & {
  readonly recordRef: RecordRef
  readonly observedAt: string
  readonly controllerObservation: {
    readonly status: 'unavailable'
    readonly source: string
    readonly observedAt: string
    readonly facts: Record<string, never>
  }
}

const GENERATION_MEDIA_TYPES: Record<'delivered-context' | 'generation-plan', string> = {
  'delivered-context': 'application/octet-stream',
  'generation-plan': 'application/json'
}

export function verifyArtifactBytes(bytes: Uint8Array, ref: ArtifactRef): ArtifactReadResult {
  if (bytes.byteLength !== ref.sizeBytes || sha256HexNode(bytes) !== ref.sha256) {
    return {
      ok: false,
      code: 'ArtifactIntegrityError',
      message: 'Artifact bytes do not match declared sha256 or sizeBytes.'
    }
  }
  return { ok: true, bytes }
}

export function parseAttemptRow(row: SqliteRow, stage: string): AttemptTableRow {
  const requestId = row.request_id
  const attemptId = row.attempt_id
  const attemptHash = row.attempt_hash
  const requestDigest = row.request_digest
  const runId = row.run_id
  const ownerSession = row.owner_session
  const state = row.state
  const latestRecordVersion = row.latest_record_version
  if (
    typeof requestId !== 'string' ||
    typeof attemptId !== 'string' ||
    typeof attemptHash !== 'string' ||
    typeof requestDigest !== 'string' ||
    typeof runId !== 'string' ||
    typeof ownerSession !== 'string' ||
    !isExecutionPhase(state) ||
    (latestRecordVersion !== null &&
      (typeof latestRecordVersion !== 'number' ||
        !Number.isSafeInteger(latestRecordVersion) ||
        latestRecordVersion < 1))
  ) {
    throw new PublicError('RecordIntegrityError', {
      stage,
      attemptId: typeof attemptId === 'string' ? attemptId : null,
      message: 'Attempt row has malformed column types.'
    })
  }
  if (requestId !== attemptId || attemptHash !== computeAttemptHash(attemptId)) {
    throw new PublicError('RecordIntegrityError', {
      stage,
      attemptId,
      message: 'Attempt row identity invariants are violated.'
    })
  }
  return {
    requestId,
    attemptId,
    attemptHash,
    requestDigest,
    runId,
    ownerSession,
    state,
    latestRecordVersion
  }
}

export function loadRecordFromDb(
  db: SyncDatabase,
  namespace: string,
  attemptId: string,
  recordVersion: number
): CommittedRecord | null {
  const row = db
    .prepare(
      'SELECT payload, sha256, size_bytes FROM records WHERE attempt_id = ? AND record_version = ?'
    )
    .get(attemptId, recordVersion)
  if (!row) {
    return null
  }
  if (
    !(row.payload instanceof Uint8Array) ||
    typeof row.sha256 !== 'string' ||
    typeof row.size_bytes !== 'number'
  ) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'read',
      attemptId,
      message: `Record version ${recordVersion} row has invalid column types.`
    })
  }
  const payloadBytes = new Uint8Array(row.payload)
  const payload = decodeAndVerifyRecordPayload(
    payloadBytes,
    row.sha256,
    row.size_bytes,
    attemptId,
    recordVersion
  )
  const recordRef: RecordRef = {
    attemptId,
    recordVersion,
    artifact: {
      location: recordLocation(namespace, attemptId, recordVersion),
      sha256: row.sha256,
      sizeBytes: payloadBytes.byteLength,
      mediaType: RUN_STORE_RECORD_MEDIA_TYPE
    }
  }
  return { recordRef, payloadBytes, payload }
}

export function loadLatestRecordForAttempt(
  db: SyncDatabase,
  namespace: string,
  attemptRow: AttemptTableRow,
  stage: string
): CommittedRecord | null {
  if (attemptRow.latestRecordVersion === null) {
    if (attemptRow.state !== 'registered') {
      throw new PublicError('RecordIntegrityError', {
        stage,
        attemptId: attemptRow.attemptId,
        message: `Attempt in state '${attemptRow.state}' has no committed record.`
      })
    }
    return null
  }
  const committed = loadRecordFromDb(
    db,
    namespace,
    attemptRow.attemptId,
    attemptRow.latestRecordVersion
  )
  if (!committed) {
    throw new PublicError('RecordIntegrityError', {
      stage,
      attemptId: attemptRow.attemptId,
      message: `Latest record version ${attemptRow.latestRecordVersion} is missing.`
    })
  }
  if (
    committed.payload.phase !== attemptRow.state ||
    committed.payload.requestDigest !== attemptRow.requestDigest ||
    committed.payload.runId !== attemptRow.runId
  ) {
    throw new PublicError('RecordIntegrityError', {
      stage,
      attemptId: attemptRow.attemptId,
      message: 'Latest committed record disagrees with its attempt registration.'
    })
  }
  return committed
}

export function readVerifiedRecordArtifactRow(
  db: SyncDatabase,
  attemptHash: string,
  recordVersion: number,
  ref: ArtifactRef
): ArtifactReadResult {
  const row = db
    .prepare(
      'SELECT a.attempt_id, r.payload, r.sha256, r.size_bytes FROM attempts a JOIN records r ON r.attempt_id = a.attempt_id WHERE a.attempt_hash = ? AND r.record_version = ?'
    )
    .get(attemptHash, recordVersion)
  if (!row) {
    return { ok: false, code: 'ArtifactUnavailable', message: 'Committed record not found.' }
  }
  if (
    typeof row.attempt_id !== 'string' ||
    !(row.payload instanceof Uint8Array) ||
    typeof row.sha256 !== 'string' ||
    typeof row.size_bytes !== 'number'
  ) {
    return { ok: false, code: 'ArtifactIntegrityError', message: 'Record row is malformed.' }
  }
  if (ref.mediaType !== RUN_STORE_RECORD_MEDIA_TYPE) {
    return { ok: false, code: 'ArtifactIntegrityError', message: 'Record mediaType differs.' }
  }
  const bytes = new Uint8Array(row.payload)
  decodeAndVerifyRecordPayload(bytes, row.sha256, row.size_bytes, row.attempt_id, recordVersion)
  return verifyArtifactBytes(bytes, ref)
}

export function readVerifiedGenerationArtifactRow(
  db: SyncDatabase,
  attemptHash: string,
  role: 'delivered-context' | 'generation-plan',
  digest: string,
  ref: ArtifactRef
): ArtifactReadResult {
  const row = db
    .prepare(
      'SELECT data, sha256 FROM generation_inputs WHERE attempt_hash = ? AND role = ? AND sha256 = ?'
    )
    .get(attemptHash, role, digest)
  if (!row) {
    return { ok: false, code: 'ArtifactUnavailable', message: 'Generation input not found.' }
  }
  if (!(row.data instanceof Uint8Array) || row.sha256 !== digest) {
    return { ok: false, code: 'ArtifactIntegrityError', message: 'Generation row malformed.' }
  }
  if (ref.sha256 !== digest || ref.mediaType !== GENERATION_MEDIA_TYPES[role]) {
    return {
      ok: false,
      code: 'ArtifactIntegrityError',
      message: 'Generation input identity differs.'
    }
  }
  return verifyArtifactBytes(new Uint8Array(row.data), ref)
}

export function flattenCommittedRecord(
  committed: CommittedRecord,
  observedAt: string = new Date().toISOString()
): FlattenedExecutionRecord {
  return {
    ...structuredClone(committed.payload),
    recordRef: structuredClone(committed.recordRef),
    observedAt,
    controllerObservation: {
      status: 'unavailable',
      source: RUN_STORE_CONTROLLER_SOURCE,
      observedAt,
      facts: {}
    }
  }
}
