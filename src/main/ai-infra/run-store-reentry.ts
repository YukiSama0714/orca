import { resolve } from 'node:path'
import { canonicalDecode } from '../../shared/ai-infra/canonical-json'
import { isSha256Digest } from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import type SyncDatabase from '../sqlite/sync-database'
import { probeAttemptLock } from './attempt-lock'
import {
  loadLatestRecordForAttempt,
  type AttemptTableRow,
  type CommittedRecord
} from './run-store-record-codec'
import { openRunStoreConnection } from './run-store-schema'
import {
  computeAttemptHash,
  describeSafeStorageError,
  isSqliteCorruptionError
} from './run-store-validation'

// Serialize async write transactions per SQLite index within one process to avoid busy_timeout self-deadlock.
const storeWriteTails = new Map<string, Promise<unknown>>()

export async function withStoreWriteQueue<T>(
  indexPath: string,
  work: () => Promise<T>
): Promise<T> {
  const key = resolve(indexPath)
  const tail = storeWriteTails.get(key) ?? Promise.resolve()
  const next = tail.then(work, work)
  storeWriteTails.set(key, next)
  try {
    return await next
  } finally {
    if (storeWriteTails.get(key) === next) {
      storeWriteTails.delete(key)
    }
  }
}

export async function runImmediateTransaction<T>(
  db: SyncDatabase,
  work: () => Promise<T>
): Promise<T> {
  db.exec('BEGIN IMMEDIATE')
  try {
    const result = await work()
    db.exec('COMMIT')
    return result
  } catch (error) {
    if (db.isTransaction) {
      try {
        db.exec('ROLLBACK')
      } catch {
        // Keep the originating error if SQLite already rolled back.
      }
    }
    throw error
  }
}

export async function withWritableStoreTransaction<T>(
  options: {
    readonly indexPath: string
    readonly busyTimeoutMs: number
    readonly stage: string
    readonly attemptId: string | null
    readonly startedOnFailure: boolean | null
    readonly failurePrefix: string
    readonly onRollback?: () => Promise<void>
  },
  work: (db: SyncDatabase) => Promise<T>
): Promise<T> {
  return withStoreWriteQueue(options.indexPath, async () => {
    let db: SyncDatabase | undefined
    try {
      const opened = openRunStoreConnection(options.indexPath, {
        readOnly: false,
        busyTimeoutMs: options.busyTimeoutMs
      })
      db = opened
      return await runImmediateTransaction(opened, () => work(opened))
    } catch (error) {
      await options.onRollback?.()
      if (error instanceof PublicError) {
        throw error
      }
      if (isSqliteCorruptionError(error)) {
        throw new PublicError('RecordIntegrityError', {
          stage: options.stage,
          attemptId: options.attemptId,
          message: `RunStore SQLite index is corrupted: ${describeSafeStorageError(error)}`
        })
      }
      throw new PublicError('ExecutionPersistenceError', {
        stage: options.stage,
        attemptId: options.attemptId,
        started: options.startedOnFailure,
        message: `${options.failurePrefix}: ${describeSafeStorageError(error)}`
      })
    } finally {
      db?.close()
    }
  })
}

export async function applyRunStoreReentryDecision(
  db: SyncDatabase,
  namespace: string,
  row: AttemptTableRow,
  requestDigest: string,
  lockPath: string
): Promise<CommittedRecord> {
  // D021 step 1: request_digest mismatch -> RequestConflict.
  if (row.requestDigest !== requestDigest) {
    throw new PublicError('RequestConflict', {
      stage: 'claim',
      attemptId: row.attemptId,
      message: 'The attempt is registered with a different request digest.'
    })
  }
  // D021 step 2: verify latest record BLOB integrity, canonical JSON, schema, and parity.
  const latest = loadLatestRecordForAttempt(db, namespace, row, 'claim')
  // D021 step 3: finished -> return original CommittedRecord immediately.
  if (row.state === 'finished') {
    if (!latest) {
      throw new PublicError('RecordIntegrityError', {
        stage: 'claim',
        attemptId: row.attemptId,
        message: 'Finished attempt has no committed record.'
      })
    }
    return latest
  }
  const latestRecordRef = latest ? latest.recordRef : null
  const started = latest ? latest.payload.started : null
  // D021 step 4: recovery_required or sideEffectUnknown === true BEFORE probing lock.
  if (row.state === 'recovery_required' || latest?.payload.sideEffectUnknown === true) {
    throw new PublicError('RecoveryRequired', {
      stage: 'claim',
      attemptId: row.attemptId,
      started,
      latestRecordRef,
      message: 'The attempt requires recovery and is never rerun.'
    })
  }
  // D021 step 5: probe OS lock; held -> AttemptInProgress, free/unknown -> RecoveryRequired.
  const lockState = await probeAttemptLock(lockPath)
  if (lockState === 'held') {
    throw new PublicError('AttemptInProgress', {
      stage: 'claim',
      attemptId: row.attemptId,
      started,
      latestRecordRef,
      message: 'The registered owner still holds the attempt.'
    })
  }
  throw new PublicError('RecoveryRequired', {
    stage: 'claim',
    attemptId: row.attemptId,
    started,
    latestRecordRef,
    message: 'The attempt is unfinished and its owner is gone.'
  })
}

export function checkGenerationRequestBinding(
  db: SyncDatabase,
  attemptId: string,
  requestDigest: string
): void {
  const rows = db
    .prepare('SELECT role, descriptor FROM generation_inputs WHERE attempt_hash = ?')
    .all(computeAttemptHash(attemptId))
  if (rows.length === 0) {
    return
  }
  const planRow = rows.find((row) => row.role === 'generation-plan')
  if (!planRow) {
    throw new PublicError('RequestConflict', {
      stage: 'claim',
      attemptId,
      message: 'The generation plan has not been committed.'
    })
  }
  if (!(planRow.descriptor instanceof Uint8Array)) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'claim',
      attemptId,
      message: 'The sealed generation plan has no valid descriptor.'
    })
  }
  let expectedDigest: unknown
  try {
    const decoded = canonicalDecode(new Uint8Array(planRow.descriptor))
    expectedDigest =
      decoded !== null && typeof decoded === 'object' && !Array.isArray(decoded)
        ? decoded.requestDigest
        : undefined
  } catch {
    throw new PublicError('RecordIntegrityError', {
      stage: 'claim',
      attemptId,
      message: 'The sealed generation plan descriptor is not canonical JSON.'
    })
  }
  if (!isSha256Digest(expectedDigest)) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'claim',
      attemptId,
      message: 'The sealed generation plan has no valid execution digest.'
    })
  }
  if (expectedDigest !== requestDigest) {
    throw new PublicError('RequestConflict', {
      stage: 'claim',
      attemptId,
      message: 'The sealed generation plan has a different request digest.'
    })
  }
}
