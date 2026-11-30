import {
  artifactRefSchema,
  isContractId,
  type ArtifactReadPort,
  type ArtifactReadResult,
  type ArtifactRef,
  type ExecutionPhase
} from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import { getCompiledSchema } from '../schema-validation/zod-schema-compilation'
import type SyncDatabase from '../sqlite/sync-database'
import { readStoreObjectBytes } from './run-store-objects'
import {
  flattenCommittedRecord,
  loadLatestRecordForAttempt,
  loadRecordFromDb,
  parseAttemptRow,
  readVerifiedGenerationArtifactRow,
  readVerifiedRecordArtifactRow,
  verifyArtifactBytes,
  type AttemptSummary,
  type CommittedRecord,
  type FlattenedExecutionRecord
} from './run-store-record-codec'
import {
  indexPathForRoot,
  openRunStoreConnection,
  verifyRunStoreSchemaAndMeta
} from './run-store-schema'
import {
  describeSafeStorageError,
  isExecutionPhase,
  isSqliteCorruptionError,
  RUN_STORE_DEFAULT_BUSY_TIMEOUT_MS,
  validateAttemptIdOrThrow,
  validateStoreConfiguration
} from './run-store-validation'

const RECORD_SUBPATH_RE = /^attempts\/([0-9a-f]{64})\/records\/([1-9][0-9]{0,15})\.json$/
const OBJECT_SUBPATH_RE = /^objects\/([0-9a-f]{2})\/([0-9a-f]{64})$/
const GENERATION_SUBPATH_RE =
  /^generation\/([0-9a-f]{64})\/(delivered-context|generation-plan)\/([0-9a-f]{64})$/

export type RunStoreReaderOptions = {
  readonly busyTimeoutMs?: number
}

export type ListAttemptsFilter = {
  readonly runId?: string
  readonly state?: ExecutionPhase
}

export class RunStoreReader implements ArtifactReadPort {
  readonly storeRoot: string
  readonly namespace: string
  readonly indexPath: string
  protected readonly busyTimeoutMs: number

  constructor(storeRoot: string, namespace: string, options: RunStoreReaderOptions = {}) {
    this.storeRoot = validateStoreConfiguration(storeRoot, namespace)
    this.namespace = namespace
    this.indexPath = indexPathForRoot(this.storeRoot)
    this.busyTimeoutMs = options.busyTimeoutMs ?? RUN_STORE_DEFAULT_BUSY_TIMEOUT_MS
    this.withReadOnlyDb('open', null, (db) => {
      verifyRunStoreSchemaAndMeta(db, this.namespace)
    })
  }

  protected withReadOnlyDb<T>(
    stage: string,
    attemptId: string | null,
    work: (db: SyncDatabase) => T
  ): T {
    let db: SyncDatabase | undefined
    try {
      db = openRunStoreConnection(this.indexPath, {
        readOnly: true,
        busyTimeoutMs: this.busyTimeoutMs
      })
      return work(db)
    } catch (error) {
      if (error instanceof PublicError) {
        throw error
      }
      if (isSqliteCorruptionError(error)) {
        throw new PublicError('RecordIntegrityError', {
          stage,
          attemptId,
          message: `RunStore SQLite index is corrupted: ${describeSafeStorageError(error)}`
        })
      }
      throw new PublicError('ExecutionPersistenceError', {
        stage,
        attemptId,
        message: `Cannot read RunStore index: ${describeSafeStorageError(error)}`
      })
    } finally {
      db?.close()
    }
  }

  getLatestRecord(attemptId: string): CommittedRecord {
    validateAttemptIdOrThrow(attemptId, 'read')
    return this.withReadOnlyDb('read', attemptId, (db) => {
      const rawRow = db
        .prepare(
          'SELECT request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state, latest_record_version FROM attempts WHERE attempt_id = ?'
        )
        .get(attemptId)
      if (!rawRow) {
        throw new PublicError('NoCommittedRecord', {
          stage: 'read',
          attemptId,
          message: 'The attempt has no committed record.'
        })
      }
      const attemptRow = parseAttemptRow(rawRow, 'read')
      const committed = loadLatestRecordForAttempt(db, this.namespace, attemptRow, 'read')
      if (!committed) {
        throw new PublicError('NoCommittedRecord', {
          stage: 'read',
          attemptId,
          message: 'The attempt has no committed record.'
        })
      }
      return committed
    })
  }

  getRecord(attemptId: string, recordVersion: number): CommittedRecord {
    validateAttemptIdOrThrow(attemptId, 'read')
    if (!Number.isSafeInteger(recordVersion) || recordVersion < 1) {
      throw new PublicError('InvalidRequest', {
        stage: 'read',
        attemptId,
        message: 'recordVersion must be a positive safe integer.',
        fieldErrors: ['recordVersion: must be a positive safe integer']
      })
    }
    return this.withReadOnlyDb('read', attemptId, (db) => {
      const rawAttempt = db
        .prepare(
          'SELECT request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state, latest_record_version FROM attempts WHERE attempt_id = ?'
        )
        .get(attemptId)
      const committed = loadRecordFromDb(db, this.namespace, attemptId, recordVersion)
      if (!committed) {
        throw new PublicError('RecordNotFound', {
          stage: 'read',
          attemptId,
          message: `Record version ${recordVersion} does not exist.`
        })
      }
      if (rawAttempt) {
        const attemptRow = parseAttemptRow(rawAttempt, 'read')
        if (
          committed.payload.requestDigest !== attemptRow.requestDigest ||
          committed.payload.runId !== attemptRow.runId
        ) {
          throw new PublicError('RecordIntegrityError', {
            stage: 'read',
            attemptId,
            message: `Record version ${recordVersion} disagrees with its attempt registration.`
          })
        }
      }
      return committed
    })
  }

  read(attemptId: string, recordVersion?: number): FlattenedExecutionRecord {
    const committed =
      recordVersion === undefined
        ? this.getLatestRecord(attemptId)
        : this.getRecord(attemptId, recordVersion)
    return flattenCommittedRecord(committed)
  }

  listAttempts(filter: ListAttemptsFilter = {}): AttemptSummary[] {
    if (filter.runId !== undefined && !isContractId(filter.runId)) {
      throw new PublicError('InvalidRequest', {
        stage: 'list',
        message: 'Invalid runId filter.',
        fieldErrors: ['runId: must be a valid contract ID']
      })
    }
    if (filter.state !== undefined && !isExecutionPhase(filter.state)) {
      throw new PublicError('InvalidRequest', {
        stage: 'list',
        message: 'Invalid state filter.',
        fieldErrors: ['state: must be a valid execution phase']
      })
    }
    return this.withReadOnlyDb('list', null, (db) => {
      const clauses: string[] = []
      const params: string[] = []
      if (filter.runId !== undefined) {
        clauses.push('run_id = ?')
        params.push(filter.runId)
      }
      if (filter.state !== undefined) {
        clauses.push('state = ?')
        params.push(filter.state)
      }
      const where = clauses.length > 0 ? `WHERE ${clauses.join(' AND ')}` : ''
      const rows = db
        .prepare(
          `SELECT request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state, latest_record_version FROM attempts ${where} ORDER BY attempt_id ASC`
        )
        .all(...params)
      return rows.map((row) => {
        const parsed = parseAttemptRow(row, 'list')
        if (parsed.latestRecordVersion === null && parsed.state !== 'registered') {
          throw new PublicError('RecordIntegrityError', {
            stage: 'list',
            attemptId: parsed.attemptId,
            message: `Attempt in state '${parsed.state}' has no committed record.`
          })
        }
        return {
          requestId: parsed.requestId,
          attemptId: parsed.attemptId,
          attemptHash: parsed.attemptHash,
          requestDigest: parsed.requestDigest,
          runId: parsed.runId,
          state: parsed.state,
          latestRecordVersion: parsed.latestRecordVersion
        }
      })
    })
  }

  open(ref: ArtifactRef): Promise<ArtifactReadResult> {
    return this.openObject(ref)
  }

  async openObject(ref: ArtifactRef): Promise<ArtifactReadResult> {
    if (!getCompiledSchema(artifactRefSchema).safeParse(ref).success) {
      return { ok: false, code: 'UnsafeArtifactPath', message: 'Invalid ArtifactRef metadata.' }
    }
    const prefix = `stores/${this.namespace}/`
    if (!ref.location.startsWith(prefix)) {
      return {
        ok: false,
        code: 'UnsafeArtifactPath',
        message: 'Artifact location does not belong to this RunStore namespace.'
      }
    }
    const subpath = ref.location.slice(prefix.length)
    const objectMatch = OBJECT_SUBPATH_RE.exec(subpath)
    if (objectMatch && objectMatch[2].slice(0, 2) === objectMatch[1]) {
      const result = await readStoreObjectBytes(this.storeRoot, objectMatch[2])
      return result.ok ? verifyArtifactBytes(result.bytes, ref) : result
    }

    const recordMatch = RECORD_SUBPATH_RE.exec(subpath)
    if (recordMatch) {
      const version = Number(recordMatch[2])
      if (!Number.isSafeInteger(version) || version < 1) {
        return { ok: false, code: 'UnsafeArtifactPath', message: 'Invalid record version path.' }
      }
      try {
        return this.withReadOnlyDb('open', null, (db) =>
          readVerifiedRecordArtifactRow(db, recordMatch[1], version, ref)
        )
      } catch (error) {
        if (error instanceof PublicError && error.code === 'RecordIntegrityError') {
          return { ok: false, code: 'ArtifactIntegrityError', message: error.detailMessage }
        }
        return { ok: false, code: 'ArtifactUnavailable', message: 'Record bytes are unavailable.' }
      }
    }

    const generationMatch = GENERATION_SUBPATH_RE.exec(subpath)
    if (generationMatch) {
      const role =
        generationMatch[2] === 'delivered-context' ? 'delivered-context' : 'generation-plan'
      try {
        return this.withReadOnlyDb('open', null, (db) =>
          readVerifiedGenerationArtifactRow(db, generationMatch[1], role, generationMatch[3], ref)
        )
      } catch {
        return {
          ok: false,
          code: 'ArtifactUnavailable',
          message: 'Generation input is unavailable.'
        }
      }
    }

    return {
      ok: false,
      code: 'UnsafeArtifactPath',
      message: 'Artifact location is not a recognized RunStore path.'
    }
  }
}
