import { canonicalEncode } from '../../shared/ai-infra/canonical-json'
import type {
  AttemptContext,
  ExecutionPhase,
  ExecutionRecordPayload,
  RecordRef
} from '../../shared/ai-infra/execution-contract'
import { partialExecutionFactsFromPayload, PublicError } from '../../shared/ai-infra/public-error'
import type { AttemptLock } from './attempt-lock'
import {
  ObjectIntegrityFaultError,
  ObjectStorageFaultError,
  publishStoreObject,
  verifyExistingStoreObject
} from './run-store-objects'
import type { CommittedRecord } from './run-store-record-codec'
import {
  describeSafeStorageError,
  validateCommitPayload,
  type RetainedBlob
} from './run-store-validation'

export type RunStoreCommitHost = {
  readonly storeRoot: string
  readonly namespace: string
  getRecord(attemptId: string, recordVersion: number): CommittedRecord
  appendRecordVersion(
    attemptId: string,
    ownerSession: string,
    recordVersion: number,
    phase: ExecutionPhase,
    payloadBytes: Uint8Array
  ): Promise<void>
}

export class RunStoreClaim {
  readonly attempt: AttemptContext
  readonly requestDigest: string
  private readonly store: RunStoreCommitHost
  private readonly ownerSession: string
  private lock: AttemptLock | null
  private version = 0
  private phase: ExecutionPhase = 'registered'
  private latestRef: RecordRef | null = null

  constructor(
    store: RunStoreCommitHost,
    attempt: AttemptContext,
    requestDigest: string,
    ownerSession: string,
    lock: AttemptLock
  ) {
    this.store = store
    this.attempt = attempt
    this.requestDigest = requestDigest
    this.ownerSession = ownerSession
    this.lock = lock
  }

  get attemptId(): string {
    return this.attempt.attemptId
  }

  get nextRecordVersion(): number {
    return this.version + 1
  }

  get latestRecordRef(): RecordRef | null {
    return this.latestRef ? structuredClone(this.latestRef) : null
  }

  async release(): Promise<void> {
    const active = this.lock
    if (!active) {
      return
    }
    this.lock = null
    await active.release()
  }

  async commit(
    payload: ExecutionRecordPayload,
    retainedBlobs: readonly RetainedBlob[] = []
  ): Promise<CommittedRecord> {
    if (!this.lock) {
      throw new PublicError('InvalidRequest', {
        stage: 'commit',
        attemptId: this.attemptId,
        message: 'The claim was released; only a live owner may commit.'
      })
    }
    if (this.phase === 'finished') {
      throw new PublicError('InvalidRequest', {
        stage: 'commit',
        attemptId: this.attemptId,
        message: 'A finished attempt is terminal and cannot accept further commits.'
      })
    }
    const nextVersion = this.version + 1
    const fieldErrors = validateCommitPayload(
      payload,
      this.attempt,
      this.requestDigest,
      nextVersion,
      this.store.namespace,
      retainedBlobs
    )
    if (fieldErrors.length > 0) {
      throw new PublicError('InvalidRequest', {
        stage: 'commit',
        attemptId: this.attemptId,
        message: 'Illegal execution record commit.',
        fieldErrors
      })
    }
    const retainedKeys = new Set(
      retainedBlobs.map((blob) => `${blob.ref.location}|${blob.ref.sha256}|${blob.ref.sizeBytes}`)
    )
    for (const ref of payload.artifacts) {
      const key = `${ref.location}|${ref.sha256}|${ref.sizeBytes}`
      if (!retainedKeys.has(key) && !(await verifyExistingStoreObject(this.store.storeRoot, ref))) {
        throw new PublicError('InvalidRequest', {
          stage: 'commit',
          attemptId: this.attemptId,
          message: 'Payload references an artifact that was not retained in this store.',
          fieldErrors: [`artifacts: unretained ArtifactRef ${ref.location}`]
        })
      }
    }

    const payloadBytes = canonicalEncode(payload)
    try {
      for (const blob of retainedBlobs) {
        await publishStoreObject(this.store.storeRoot, blob.ref, blob.source)
      }
      await this.store.appendRecordVersion(
        this.attemptId,
        this.ownerSession,
        nextVersion,
        payload.phase,
        payloadBytes
      )
    } catch (error) {
      if (
        error instanceof PublicError &&
        error.code !== 'ExecutionPersistenceError' &&
        error.code !== 'RecordIntegrityError'
      ) {
        throw error
      }
      const message =
        error instanceof ObjectStorageFaultError || error instanceof ObjectIntegrityFaultError
          ? error.message
          : describeSafeStorageError(error)
      throw this.createPersistenceError(payload, `Record commit failed: ${message}`, this.latestRef)
    }

    this.version = nextVersion
    this.phase = payload.phase
    try {
      const committed = this.store.getRecord(this.attemptId, nextVersion)
      this.latestRef = committed.recordRef
      return committed
    } catch (error) {
      const detail = error instanceof PublicError ? error.code : describeSafeStorageError(error)
      throw this.createPersistenceError(
        payload,
        `Record committed but failed verification readback: ${detail}`,
        null
      )
    }
  }

  private createPersistenceError(
    payload: ExecutionRecordPayload,
    message: string,
    latestRecordRef: RecordRef | null
  ): PublicError {
    return new PublicError('ExecutionPersistenceError', {
      stage: 'commit',
      attemptId: this.attemptId,
      started: payload.started,
      latestRecordRef,
      partialRecord: partialExecutionFactsFromPayload(payload),
      retainedRefs: this.latestRef ? [this.latestRef.artifact] : [],
      message
    })
  }
}
