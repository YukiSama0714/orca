import { randomUUID } from 'node:crypto'
import { mkdir } from 'node:fs/promises'
import { join } from 'node:path'
import {
  isSha256Digest,
  type AttemptContext,
  type ExecutionPhase
} from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import { hardenSqliteDatabaseFiles } from '../sqlite/harden-database-files'
import { tryAcquireAttemptLock, type AttemptLock } from './attempt-lock'
import { RunStoreClaim } from './run-store-claim'
import { ObjectStorageFaultError } from './run-store-objects'
import { RunStoreReader, type RunStoreReaderOptions } from './run-store-reader'
import { parseAttemptRow, type CommittedRecord } from './run-store-record-codec'
import {
  applyRunStoreReentryDecision,
  checkGenerationRequestBinding,
  withStoreWriteQueue,
  withWritableStoreTransaction
} from './run-store-reentry'
import {
  indexPathForRoot,
  openRunStoreConnection,
  RUN_STORE_CORE_DDL,
  RUN_STORE_GENERATION_DDL,
  verifyRunStoreSchemaAndMeta
} from './run-store-schema'
import {
  attemptLockPath,
  computeAttemptHash,
  describeSafeStorageError,
  isSqliteCorruptionError,
  RUN_STORE_DEFAULT_BUSY_TIMEOUT_MS,
  RUN_STORE_FORMAT,
  sha256HexNode,
  validateAttemptIdOrThrow,
  validateClaimInputs,
  validateStoreConfiguration
} from './run-store-validation'

export { RunStoreClaim } from './run-store-claim'
export type {
  AttemptSummary,
  CommittedRecord,
  FlattenedExecutionRecord
} from './run-store-record-codec'
export {
  attemptLockPath,
  computeAttemptHash,
  createStoreArtifactRef,
  objectLocation,
  recordLocation,
  RUN_STORE_FORMAT,
  RUN_STORE_INDEX_NAME,
  type RetainedBlob,
  type RetainedBlobSource
} from './run-store-validation'

export type ClaimResult =
  | { readonly kind: 'claimed'; readonly claim: RunStoreClaim }
  | { readonly kind: 'finished'; readonly record: CommittedRecord }

const SELECT_ATTEMPT_SQL =
  'SELECT request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state, latest_record_version FROM attempts WHERE request_id = ?'

export class RunStoreDatabase extends RunStoreReader {
  private constructor(storeRoot: string, namespace: string, options: RunStoreReaderOptions = {}) {
    super(storeRoot, namespace, options)
  }

  static async open(
    storeRoot: string,
    namespace: string,
    options: RunStoreReaderOptions = {}
  ): Promise<RunStoreDatabase> {
    const validatedRoot = validateStoreConfiguration(storeRoot, namespace)
    const indexPath = indexPathForRoot(validatedRoot)
    const busyTimeoutMs = options.busyTimeoutMs ?? RUN_STORE_DEFAULT_BUSY_TIMEOUT_MS
    try {
      for (const dir of [
        validatedRoot,
        join(validatedRoot, 'objects'),
        join(validatedRoot, 'tmp'),
        join(validatedRoot, 'locks')
      ]) {
        await mkdir(dir, { recursive: true, mode: 0o700 })
      }
    } catch (error) {
      throw new PublicError('ExecutionPersistenceError', {
        stage: 'open',
        started: false,
        message: `Cannot initialize RunStore directories: ${describeSafeStorageError(error)}`
      })
    }
    await withWritableStoreTransaction(
      {
        indexPath,
        busyTimeoutMs,
        stage: 'open',
        attemptId: null,
        startedOnFailure: false,
        failurePrefix: 'Cannot initialize RunStore'
      },
      async (db) => {
        const exists = db
          .prepare("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'meta'")
          .get()
        if (!exists) {
          for (const statement of RUN_STORE_CORE_DDL) {
            db.exec(statement)
          }
          const insertMeta = db.prepare('INSERT INTO meta (key, value) VALUES (?, ?)')
          insertMeta.run('format', RUN_STORE_FORMAT)
          insertMeta.run('namespace', namespace)
          for (const statement of RUN_STORE_GENERATION_DDL) {
            db.exec(statement)
          }
        }
        verifyRunStoreSchemaAndMeta(db, namespace)
      }
    )
    // Harden sidecars (-wal/-shm) created by the initial WAL schema commit.
    hardenSqliteDatabaseFiles(indexPath)
    return new RunStoreDatabase(validatedRoot, namespace, options)
  }

  claim(attempt: AttemptContext, requestDigest: string): Promise<ClaimResult> {
    return this.reenterOrClaim(attempt, requestDigest)
  }

  async reenterOrClaim(attempt: AttemptContext, requestDigest: string): Promise<ClaimResult> {
    const errors = validateClaimInputs(attempt, requestDigest)
    if (errors.length > 0) {
      throw new PublicError('InvalidRequest', {
        stage: 'claim',
        message: 'Illegal claim request.',
        fieldErrors: errors
      })
    }
    const attemptId = attempt.attemptId
    const lockPath = attemptLockPath(this.storeRoot, attemptId)
    const session = randomUUID()
    let acquiredLock: AttemptLock | null = null

    return withWritableStoreTransaction<ClaimResult>(
      {
        indexPath: this.indexPath,
        busyTimeoutMs: this.busyTimeoutMs,
        stage: 'claim',
        attemptId,
        startedOnFailure: false,
        failurePrefix: 'Attempt registration failed',
        onRollback: async () => {
          if (acquiredLock) {
            await acquiredLock.release().catch(() => {})
          }
        }
      },
      async (db) => {
        const existing = db.prepare(SELECT_ATTEMPT_SQL).get(attemptId)
        if (existing) {
          const record = await applyRunStoreReentryDecision(
            db,
            this.namespace,
            parseAttemptRow(existing, 'claim'),
            requestDigest,
            lockPath
          )
          return { kind: 'finished', record }
        }
        checkGenerationRequestBinding(db, attemptId, requestDigest)
        // Acquire the OS owner lock before registering so no concurrent reader sees an unlocked active row.
        acquiredLock = await tryAcquireAttemptLock(lockPath)
        if (!acquiredLock) {
          throw new ObjectStorageFaultError(
            'Owner lock is held or unverifiable without registration.'
          )
        }
        db.prepare(
          "INSERT INTO attempts (request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state) VALUES (?, ?, ?, ?, ?, ?, 'registered')"
        ).run(
          attemptId,
          attemptId,
          computeAttemptHash(attemptId),
          requestDigest,
          attempt.runId,
          session
        )
        return {
          kind: 'claimed',
          claim: new RunStoreClaim(
            this,
            structuredClone(attempt),
            requestDigest,
            session,
            acquiredLock
          )
        }
      }
    )
  }

  async reenterIfRegistered(
    attemptId: string,
    requestDigest: string
  ): Promise<CommittedRecord | null> {
    validateAttemptIdOrThrow(attemptId, 'claim')
    if (!isSha256Digest(requestDigest)) {
      throw new PublicError('InvalidRequest', {
        stage: 'claim',
        attemptId,
        message: 'requestDigest must be a sha256:<64-hex> digest.',
        fieldErrors: ['requestDigest: must be a sha256:<64-hex> digest']
      })
    }
    const lockPath = attemptLockPath(this.storeRoot, attemptId)
    return withWritableStoreTransaction(
      {
        indexPath: this.indexPath,
        busyTimeoutMs: this.busyTimeoutMs,
        stage: 'claim',
        attemptId,
        startedOnFailure: null,
        failurePrefix: 'Re-entry lookup failed'
      },
      async (db) => {
        const existing = db.prepare(SELECT_ATTEMPT_SQL).get(attemptId)
        if (!existing) {
          return null
        }
        return applyRunStoreReentryDecision(
          db,
          this.namespace,
          parseAttemptRow(existing, 'claim'),
          requestDigest,
          lockPath
        )
      }
    )
  }

  async appendRecordVersion(
    attemptId: string,
    ownerSession: string,
    recordVersion: number,
    phase: ExecutionPhase,
    payloadBytes: Uint8Array
  ): Promise<void> {
    await withStoreWriteQueue(this.indexPath, async () => {
      const db = openRunStoreConnection(this.indexPath, {
        readOnly: false,
        busyTimeoutMs: this.busyTimeoutMs
      })
      try {
        db.exec('BEGIN IMMEDIATE')
        try {
          const row = db
            .prepare(
              'SELECT owner_session, latest_record_version FROM attempts WHERE attempt_id = ?'
            )
            .get(attemptId)
          if (
            !row ||
            row.owner_session !== ownerSession ||
            (typeof row.latest_record_version === 'number' ? row.latest_record_version : 0) !==
              recordVersion - 1
          ) {
            throw new ObjectStorageFaultError('Attempt registration no longer matches this owner.')
          }
          db.prepare(
            'INSERT INTO records (attempt_id, record_version, payload, sha256, size_bytes) VALUES (?, ?, ?, ?, ?)'
          ).run(
            attemptId,
            recordVersion,
            payloadBytes,
            sha256HexNode(payloadBytes),
            payloadBytes.byteLength
          )
          db.prepare(
            'UPDATE attempts SET latest_record_version = ?, state = ? WHERE attempt_id = ?'
          ).run(recordVersion, phase, attemptId)
          db.exec('COMMIT')
        } catch (error) {
          if (db.isTransaction) {
            db.exec('ROLLBACK')
          }
          if (isSqliteCorruptionError(error)) {
            throw new PublicError('RecordIntegrityError', {
              stage: 'commit',
              attemptId,
              message: `RunStore SQLite index is corrupted: ${describeSafeStorageError(error)}`
            })
          }
          throw error
        }
      } finally {
        db.close()
      }
    })
  }
}
