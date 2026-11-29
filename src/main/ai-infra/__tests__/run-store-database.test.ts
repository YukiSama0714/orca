import { createHash } from 'node:crypto'
import { mkdir, mkdtemp, readFile, rm, symlink, writeFile } from 'node:fs/promises'
import { hostname, tmpdir } from 'node:os'
import { join } from 'node:path'
import { spawnProcess } from '@orca/process-host'
import { afterEach, describe, expect, it } from 'vitest'
import { canonicalEncode } from '../../../shared/ai-infra/canonical-json'
import type {
  AttemptContext,
  ExecutionRecordPayload
} from '../../../shared/ai-infra/execution-contract'
import { PublicError } from '../../../shared/ai-infra/public-error'
import SyncDatabase from '../../sqlite/sync-database'
import { acquireAttemptLock, AttemptLockContendedError, probeAttemptLock } from '../attempt-lock'
import {
  attemptLockPath,
  computeAttemptHash,
  createStoreArtifactRef,
  RUN_STORE_FORMAT,
  RUN_STORE_INDEX_NAME,
  RunStoreDatabase
} from '../run-store-database'
import { RunStoreReader } from '../run-store-reader'
import { openRunStoreConnection } from '../run-store-schema'

const NAMESPACE = 'orca-test-ns'
const REQUEST_DIGEST = `sha256:${'a'.repeat(64)}`
const OTHER_REQUEST_DIGEST = `sha256:${'b'.repeat(64)}`
const PREPARED_DIGEST = `sha256:${'c'.repeat(64)}`
const PROTOCOL_DIGEST = `sha256:${'d'.repeat(64)}`
const ARTIFACT_SHA = 'e'.repeat(64)
const CODE_SHA = 'f'.repeat(64)

const tempDirs: string[] = []

async function createTempRoot(): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), 'orca-run-store-test-'))
  tempDirs.push(dir)
  return dir
}

function makeAttempt(attemptId = 'att-001', runId = 'run-001'): AttemptContext {
  return {
    requestId: attemptId,
    runId,
    attemptId,
    owner: 'owner-main',
    retryOf: null,
    retryReason: null,
    generationRecordRef: null
  }
}

function makePayload(
  attempt: AttemptContext,
  overrides: Partial<ExecutionRecordPayload> = {}
): ExecutionRecordPayload {
  return {
    schemaVersion: 1,
    requestId: attempt.requestId,
    runId: attempt.runId,
    attemptId: attempt.attemptId,
    requestDigest: REQUEST_DIGEST,
    owner: attempt.owner,
    targetRequest: {
      controlDomain: 'local-host',
      hostKind: 'local',
      workspaceKind: 'folder-tree'
    },
    targetBinding: {
      controlDomain: 'local-host',
      hostKind: 'local',
      workspaceKind: 'folder-tree',
      folderTreeSha256: CODE_SHA,
      runtimeBindingsByStep: []
    },
    retryOf: attempt.retryOf,
    retryReason: attempt.retryReason,
    generationRecordRef: attempt.generationRecordRef,
    preparedRef: {
      schemaVersion: 1,
      preparedId: PREPARED_DIGEST,
      artifact: {
        location: `stores/${NAMESPACE}/objects/${ARTIFACT_SHA.slice(0, 2)}/${ARTIFACT_SHA}`,
        sha256: ARTIFACT_SHA,
        sizeBytes: 12,
        mediaType: 'application/json'
      }
    },
    protocolDigest: PROTOCOL_DIGEST,
    operation: 'benchmark-run',
    validationScope: 'candidate',
    candidate: null,
    recordVersion: 1,
    recordedAt: '2026-11-29T12:00:00.000Z',
    boundInputs: [],
    phase: 'running',
    started: true,
    sideEffectUnknown: false,
    processOutcome: 'not_started',
    exitCode: null,
    elapsedSeconds: null,
    steps: [],
    cancellation: null,
    cleanup: {
      status: 'not_needed',
      processExitConfirmed: true,
      confirmedAt: '2026-11-29T12:00:00.000Z'
    },
    artifacts: [],
    checks: [],
    budgetAdmission: null,
    usage: [],
    resourceLeases: {
      applicability: 'not_applicable',
      leases: []
    },
    errors: [],
    ...overrides
  }
}

function expectPublicError(fn: () => unknown, code: string): PublicError {
  try {
    fn()
  } catch (error) {
    expect(error).toBeInstanceOf(PublicError)
    expect((error as PublicError).code).toBe(code)
    return error as PublicError
  }
  throw new Error(`Expected PublicError(${code}) to be thrown`)
}

async function expectAsyncPublicError(
  fn: () => Promise<unknown>,
  code: string
): Promise<PublicError> {
  try {
    await fn()
  } catch (error) {
    expect(error).toBeInstanceOf(PublicError)
    expect((error as PublicError).code).toBe(code)
    return error as PublicError
  }
  throw new Error(`Expected PublicError(${code}) to be thrown`)
}

afterEach(async () => {
  for (const dir of tempDirs.splice(0)) {
    await rm(dir, { recursive: true, force: true })
  }
})

describe('RunStoreDatabase schema, PRAGMAs, and 8 SQLite immutability triggers', () => {
  it('initializes with FULL sync, WAL, foreign_keys, meta format, and fails closed on corruption', async () => {
    const root = await createTempRoot()
    const store = await RunStoreDatabase.open(root, NAMESPACE)
    const indexPath = join(root, RUN_STORE_INDEX_NAME)

    const conn = openRunStoreConnection(indexPath, { readOnly: false })
    try {
      expect(conn.pragma('foreign_keys', { simple: true })).toBe(1)
      expect(conn.pragma('synchronous', { simple: true })).toBe(2)
      expect(conn.pragma('journal_mode', { simple: true })).toBe('wal')
      expect(conn.pragma('busy_timeout', { simple: true })).toBe(5000)
      const meta = Object.fromEntries(
        conn
          .prepare('SELECT key, value FROM meta')
          .all()
          .map((row) => [String(row.key), String(row.value)])
      )
      expect(meta).toEqual({ format: RUN_STORE_FORMAT, namespace: NAMESPACE })
      expect(store.listAttempts()).toEqual([])
    } finally {
      conn.close()
    }

    // Wrong namespace must be rejected without touching the database.
    await expectAsyncPublicError(() => RunStoreDatabase.open(root, 'other-ns'), 'InvalidRequest')

    // Corrupted SQLite file must fail closed with RecordIntegrityError and NEVER delete the file.
    const corruptRoot = await createTempRoot()
    const corruptIndex = join(corruptRoot, RUN_STORE_INDEX_NAME)
    const garbage = Buffer.from('not a valid sqlite database file at all')
    await writeFile(corruptIndex, garbage)
    await expectAsyncPublicError(
      () => RunStoreDatabase.open(corruptRoot, NAMESPACE),
      'RecordIntegrityError'
    )
    expect(await readFile(corruptIndex)).toEqual(garbage)
  })

  it('enforces ALL 8 SQLite immutability triggers and table constraints directly against raw SQL', async () => {
    const root = await createTempRoot()
    const store = await RunStoreDatabase.open(root, NAMESPACE)
    const attempt = makeAttempt('att-triggers')
    const claimed = await store.claim(attempt, REQUEST_DIGEST)
    expect(claimed.kind).toBe('claimed')
    if (claimed.kind !== 'claimed') {
      return
    }
    await claimed.claim.commit(makePayload(attempt, { recordVersion: 1, phase: 'running' }))
    await claimed.claim.commit(
      makePayload(attempt, {
        recordVersion: 2,
        phase: 'finished',
        processOutcome: 'exited',
        exitCode: 0
      })
    )
    await claimed.claim.release()

    const rawDb = new SyncDatabase(join(root, RUN_STORE_INDEX_NAME))
    try {
      rawDb.exec('PRAGMA foreign_keys = ON;')
      const attemptHash = computeAttemptHash(attempt.attemptId)
      const genData = Buffer.from('context-bytes')
      const genSha = createHash('sha256').update(genData).digest('hex')
      rawDb
        .prepare(
          'INSERT INTO generation_inputs (attempt_hash, role, sha256, data, descriptor) VALUES (?, ?, ?, ?, NULL)'
        )
        .run(attemptHash, 'delivered-context', genSha, genData)

      // 1. records_no_update
      expect(() =>
        rawDb
          .prepare('UPDATE records SET sha256 = ? WHERE attempt_id = ? AND record_version = 1')
          .run('0'.repeat(64), attempt.attemptId)
      ).toThrow(/records are append-only/)

      // 2. records_no_delete
      expect(() =>
        rawDb
          .prepare('DELETE FROM records WHERE attempt_id = ? AND record_version = 1')
          .run(attempt.attemptId)
      ).toThrow(/records are append-only/)

      // 3. attempts_no_delete
      expect(() =>
        rawDb.prepare('DELETE FROM attempts WHERE attempt_id = ?').run(attempt.attemptId)
      ).toThrow(/registrations are retained/)

      // 4. attempts_identity_fixed
      expect(() =>
        rawDb
          .prepare('UPDATE attempts SET request_digest = ? WHERE attempt_id = ?')
          .run(OTHER_REQUEST_DIGEST, attempt.attemptId)
      ).toThrow(/registered identity is immutable/)
      expect(() =>
        rawDb
          .prepare('UPDATE attempts SET owner_session = ? WHERE attempt_id = ?')
          .run('hijacked', attempt.attemptId)
      ).toThrow(/registered identity is immutable/)

      // 5. attempts_version_forward (rejects downgrade, same version, and NULL)
      expect(() =>
        rawDb
          .prepare('UPDATE attempts SET latest_record_version = 1 WHERE attempt_id = ?')
          .run(attempt.attemptId)
      ).toThrow(/record versions only move forward/)
      expect(() =>
        rawDb
          .prepare('UPDATE attempts SET latest_record_version = 2 WHERE attempt_id = ?')
          .run(attempt.attemptId)
      ).toThrow(/record versions only move forward/)
      expect(() =>
        rawDb
          .prepare('UPDATE attempts SET latest_record_version = NULL WHERE attempt_id = ?')
          .run(attempt.attemptId)
      ).toThrow(/record versions only move forward/)

      // 6. generation_inputs_no_update
      expect(() =>
        rawDb
          .prepare('UPDATE generation_inputs SET sha256 = ? WHERE attempt_hash = ? AND role = ?')
          .run('1'.repeat(64), attemptHash, 'delivered-context')
      ).toThrow(/generation inputs are immutable/)

      // 7. generation_inputs_no_delete
      expect(() =>
        rawDb
          .prepare('DELETE FROM generation_inputs WHERE attempt_hash = ? AND role = ?')
          .run(attemptHash, 'delivered-context')
      ).toThrow(/generation inputs are append-only/)

      // 8. generation_inputs_no_replace (closes INSERT OR REPLACE)
      expect(() =>
        rawDb
          .prepare(
            'INSERT OR REPLACE INTO generation_inputs (attempt_hash, role, sha256, data, descriptor) VALUES (?, ?, ?, ?, NULL)'
          )
          .run(attemptHash, 'delivered-context', '2'.repeat(64), Buffer.from('replaced'))
      ).toThrow(/generation inputs are append-only/)

      // Table CHECK and FK constraints
      expect(() =>
        rawDb
          .prepare(
            "INSERT INTO attempts (request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state) VALUES ('req-a', 'att-b', ?, ?, 'run-x', 's1', 'registered')"
          )
          .run(computeAttemptHash('att-b'), REQUEST_DIGEST)
      ).toThrow(/CHECK constraint failed/)
      expect(() =>
        rawDb
          .prepare(
            "INSERT INTO attempts (request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state) VALUES ('att-c', 'att-c', ?, ?, 'run-x', 's1', 'invalid_state')"
          )
          .run(computeAttemptHash('att-c'), REQUEST_DIGEST)
      ).toThrow(/CHECK constraint failed/)
      expect(() =>
        rawDb
          .prepare(
            "INSERT INTO attempts (request_id, attempt_id, attempt_hash, request_digest, run_id, owner_session, state, latest_record_version) VALUES ('att-d', 'att-d', ?, ?, 'run-x', 's1', 'running', 99)"
          )
          .run(computeAttemptHash('att-d'), REQUEST_DIGEST)
      ).toThrow(/FOREIGN KEY constraint failed/)
    } finally {
      rawDb.close()
    }
  })
})

describe('RunStoreDatabase D021 re-entry decision table and Claim.commit invariants', () => {
  it('acquires OS lock before inserting attempt row and rejects claim if pre-locked', async () => {
    const root = await createTempRoot()
    const store = await RunStoreDatabase.open(root, NAMESPACE)
    const attempt = makeAttempt('att-prelocked')
    const lockPath = attemptLockPath(root, attempt.attemptId)
    const preLock = await acquireAttemptLock(lockPath)
    try {
      await expectAsyncPublicError(
        () => store.claim(attempt, REQUEST_DIGEST),
        'ExecutionPersistenceError'
      )
      expect(store.listAttempts()).toEqual([])
    } finally {
      await preLock.release()
    }

    const claimed = await store.claim(attempt, REQUEST_DIGEST)
    expect(claimed.kind).toBe('claimed')
    if (claimed.kind === 'claimed') {
      expect(await probeAttemptLock(lockPath)).toBe('held')
      await claimed.claim.release()
      expect(await probeAttemptLock(lockPath)).toBe('free')
    }
  })

  it('enforces all 5 D021 re-entry branches in exact precedence order', async () => {
    const root = await createTempRoot()
    const store = await RunStoreDatabase.open(root, NAMESPACE)

    // Branch 1 (RequestConflict) & Branch 3 (finished returns original CommittedRecord)
    const finishedAttempt = makeAttempt('att-finished')
    const res1 = await store.reenterOrClaim(finishedAttempt, REQUEST_DIGEST)
    expect(res1.kind).toBe('claimed')
    if (res1.kind !== 'claimed') {
      return
    }
    const committedFinal = await res1.claim.commit(
      makePayload(finishedAttempt, {
        recordVersion: 1,
        phase: 'finished',
        processOutcome: 'exited',
        exitCode: 0,
        cleanup: {
          status: 'confirmed',
          processExitConfirmed: true,
          confirmedAt: '2026-11-29T12:00:01.000Z'
        }
      })
    )
    await res1.claim.release()

    // Branch 1: digest mismatch -> RequestConflict even on finished attempt
    await expectAsyncPublicError(
      () => store.reenterOrClaim(finishedAttempt, OTHER_REQUEST_DIGEST),
      'RequestConflict'
    )

    // Branch 3: matching digest on finished -> returns original CommittedRecord immediately
    const reenteredFinished = await store.reenterOrClaim(finishedAttempt, REQUEST_DIGEST)
    expect(reenteredFinished.kind).toBe('finished')
    if (reenteredFinished.kind === 'finished') {
      expect(reenteredFinished.record.recordRef).toEqual(committedFinal.recordRef)
      expect(reenteredFinished.record.payload).toEqual(committedFinal.payload)
    }

    // Branch 4 (recovery_required & sideEffectUnknown === true) MUST trigger BEFORE lock probe
    const unknownSideEffectAttempt = makeAttempt('att-unknown-se')
    const res4a = await store.claim(unknownSideEffectAttempt, REQUEST_DIGEST)
    expect(res4a.kind).toBe('claimed')
    if (res4a.kind !== 'claimed') {
      return
    }
    const v1Unknown = await res4a.claim.commit(
      makePayload(unknownSideEffectAttempt, {
        recordVersion: 1,
        phase: 'running',
        sideEffectUnknown: true
      })
    )
    // Lock is STILL HELD, yet sideEffectUnknown === true must yield RecoveryRequired, NOT AttemptInProgress.
    const err4a = await expectAsyncPublicError(
      () => store.claim(unknownSideEffectAttempt, REQUEST_DIGEST),
      'RecoveryRequired'
    )
    expect(err4a.latestRecordRef).toEqual(v1Unknown.recordRef)
    await res4a.claim.release()

    const recoveryAttempt = makeAttempt('att-recovery-state')
    const res4b = await store.claim(recoveryAttempt, REQUEST_DIGEST)
    expect(res4b.kind).toBe('claimed')
    if (res4b.kind !== 'claimed') {
      return
    }
    const v1Recovery = await res4b.claim.commit(
      makePayload(recoveryAttempt, {
        recordVersion: 1,
        phase: 'recovery_required',
        sideEffectUnknown: false
      })
    )
    const err4b = await expectAsyncPublicError(
      () => store.claim(recoveryAttempt, REQUEST_DIGEST),
      'RecoveryRequired'
    )
    expect(err4b.latestRecordRef).toEqual(v1Recovery.recordRef)
    await res4b.claim.release()

    // Branch 5a (held -> AttemptInProgress) & Branch 5b (free/unknown -> RecoveryRequired, never relaunches)
    const activeAttempt = makeAttempt('att-active')
    const res5 = await store.claim(activeAttempt, REQUEST_DIGEST)
    expect(res5.kind).toBe('claimed')
    if (res5.kind !== 'claimed') {
      return
    }
    const v1Active = await res5.claim.commit(
      makePayload(activeAttempt, { recordVersion: 1, phase: 'running' })
    )
    const errInProgress = await expectAsyncPublicError(
      () => store.claim(activeAttempt, REQUEST_DIGEST),
      'AttemptInProgress'
    )
    expect(errInProgress.latestRecordRef).toEqual(v1Active.recordRef)

    await res5.claim.release()
    const errAfterRelease = await expectAsyncPublicError(
      () => store.claim(activeAttempt, REQUEST_DIGEST),
      'RecoveryRequired'
    )
    expect(errAfterRelease.latestRecordRef).toEqual(v1Active.recordRef)

    // Unknown lock state (corrupted lock file) also maps strictly to RecoveryRequired
    await writeFile(attemptLockPath(root, activeAttempt.attemptId), '{corrupt-lock-json')
    expect(await probeAttemptLock(attemptLockPath(root, activeAttempt.attemptId))).toBe('unknown')
    await expectAsyncPublicError(
      () => store.claim(activeAttempt, REQUEST_DIGEST),
      'RecoveryRequired'
    )

    // Branch 2: corrupted latest record BLOB -> RecordIntegrityError BEFORE returning finished record
    const rawDb = new SyncDatabase(join(root, RUN_STORE_INDEX_NAME))
    try {
      rawDb.exec('DROP TRIGGER records_no_update')
      rawDb
        .prepare('UPDATE records SET payload = ? WHERE attempt_id = ? AND record_version = 1')
        .run(Buffer.from('{"tampered":true}'), finishedAttempt.attemptId)
      rawDb.exec(
        "CREATE TRIGGER records_no_update BEFORE UPDATE ON records BEGIN SELECT RAISE(ABORT, 'records are append-only'); END"
      )
    } finally {
      rawDb.close()
    }
    await expectAsyncPublicError(
      () => store.reenterOrClaim(finishedAttempt, REQUEST_DIGEST),
      'RecordIntegrityError'
    )
  })

  it('rejects finished commits when cleanup is unknown/failed or sideEffectUnknown is true, and guards terminal writes', async () => {
    const root = await createTempRoot()
    const store = await RunStoreDatabase.open(root, NAMESPACE)
    const attempt = makeAttempt('att-cleanup-guard')
    const claimed = await store.claim(attempt, REQUEST_DIGEST)
    expect(claimed.kind).toBe('claimed')
    if (claimed.kind !== 'claimed') {
      return
    }

    await expectAsyncPublicError(
      () =>
        claimed.claim.commit(
          makePayload(attempt, {
            recordVersion: 1,
            phase: 'finished',
            sideEffectUnknown: false,
            cleanup: { status: 'unknown', processExitConfirmed: false, confirmedAt: null }
          })
        ),
      'InvalidRequest'
    )
    await expectAsyncPublicError(
      () =>
        claimed.claim.commit(
          makePayload(attempt, {
            recordVersion: 1,
            phase: 'finished',
            sideEffectUnknown: false,
            cleanup: { status: 'failed', processExitConfirmed: false, confirmedAt: null }
          })
        ),
      'InvalidRequest'
    )
    await expectAsyncPublicError(
      () =>
        claimed.claim.commit(
          makePayload(attempt, {
            recordVersion: 1,
            phase: 'finished',
            sideEffectUnknown: true,
            cleanup: {
              status: 'confirmed',
              processExitConfirmed: true,
              confirmedAt: '2026-11-29T12:00:00.000Z'
            }
          })
        ),
      'InvalidRequest'
    )

    // Mismatched retained blob bytes fail with ExecutionPersistenceError carrying PartialExecutionFacts
    const realBytes = Buffer.from('expected-artifact-content')
    const artifactRef = createStoreArtifactRef(NAMESPACE, realBytes, 'text/plain')
    const badCommitErr = await expectAsyncPublicError(
      () =>
        claimed.claim.commit(
          makePayload(attempt, {
            recordVersion: 1,
            phase: 'running',
            artifacts: [artifactRef]
          }),
          [{ ref: artifactRef, source: Buffer.from('different-bytes') }]
        ),
      'ExecutionPersistenceError'
    )
    expect(badCommitErr.partialRecord).not.toBeNull()
    expect(badCommitErr.partialRecord?.attemptId).toBe(attempt.attemptId)
    expect(badCommitErr.partialRecord?.proposedRecordVersion).toBe(1)

    // Valid commit with matching retained blob succeeds
    await claimed.claim.commit(
      makePayload(attempt, {
        recordVersion: 1,
        phase: 'finished',
        processOutcome: 'exited',
        exitCode: 0,
        artifacts: [artifactRef],
        cleanup: {
          status: 'confirmed',
          processExitConfirmed: true,
          confirmedAt: '2026-11-29T12:00:02.000Z'
        }
      }),
      [{ ref: artifactRef, source: realBytes }]
    )

    // Any further commit on a finished attempt is rejected
    await expectAsyncPublicError(
      () => claimed.claim.commit(makePayload(attempt, { recordVersion: 2, phase: 'finished' })),
      'InvalidRequest'
    )
    await claimed.claim.release()
  })
})

describe('RunStoreReader integrity verification and AttemptLock cross-process ownership', () => {
  it('catches tampered object bytes, symlinks, path traversal, and tampered SQLite record BLOBs', async () => {
    const root = await createTempRoot()
    const store = await RunStoreDatabase.open(root, NAMESPACE)
    const attempt = makeAttempt('att-reader')
    const claimed = await store.claim(attempt, REQUEST_DIGEST)
    expect(claimed.kind).toBe('claimed')
    if (claimed.kind !== 'claimed') {
      return
    }
    const content = Buffer.from('verified-metric-payload')
    const artifactRef = createStoreArtifactRef(NAMESPACE, content, 'text/plain')
    const committed = await claimed.claim.commit(
      makePayload(attempt, {
        recordVersion: 1,
        phase: 'finished',
        processOutcome: 'exited',
        exitCode: 0,
        artifacts: [artifactRef]
      }),
      [{ ref: artifactRef, source: content }]
    )
    await claimed.claim.release()

    const reader = new RunStoreReader(root, NAMESPACE)
    expect(reader.getLatestRecord(attempt.attemptId).payload).toEqual(committed.payload)
    expect(reader.getRecord(attempt.attemptId, 1).recordRef).toEqual(committed.recordRef)
    expect(reader.listAttempts({ state: 'finished' })).toHaveLength(1)

    const validObject = await reader.openObject(artifactRef)
    expect(validObject.ok).toBe(true)
    if (validObject.ok) {
      expect(Buffer.from(validObject.bytes)).toEqual(content)
    }
    const validRecordBlob = await reader.openObject(committed.recordRef.artifact)
    expect(validRecordBlob.ok).toBe(true)
    if (validRecordBlob.ok) {
      expect(validRecordBlob.bytes).toEqual(canonicalEncode(committed.payload))
    }

    // Unsafe path / traversal / wrong namespace
    expect(
      await reader.openObject({ ...artifactRef, location: `stores/${NAMESPACE}/objects/../secret` })
    ).toMatchObject({ ok: false, code: 'UnsafeArtifactPath' })
    expect(
      await reader.openObject({
        ...artifactRef,
        location: `stores/other-ns/objects/${artifactRef.sha256.slice(0, 2)}/${artifactRef.sha256}`
      })
    ).toMatchObject({ ok: false, code: 'UnsafeArtifactPath' })

    // Missing object -> ArtifactUnavailable
    const missingSha = '9'.repeat(64)
    expect(
      await reader.openObject({
        location: `stores/${NAMESPACE}/objects/99/${missingSha}`,
        sha256: missingSha,
        sizeBytes: 4,
        mediaType: 'text/plain'
      })
    ).toMatchObject({ ok: false, code: 'ArtifactUnavailable' })

    // Tampered object bytes on disk -> ArtifactIntegrityError
    const objectDiskPath = join(root, 'objects', artifactRef.sha256.slice(0, 2), artifactRef.sha256)
    await writeFile(objectDiskPath, Buffer.from('TAMPERED-metric-payload'))
    expect(await reader.openObject(artifactRef)).toMatchObject({
      ok: false,
      code: 'ArtifactIntegrityError'
    })

    // Symlink at object path -> UnsafeArtifactPath
    const outsideFile = join(root, 'outside.txt')
    await writeFile(outsideFile, content)
    await rm(objectDiskPath)
    await symlink(outsideFile, objectDiskPath)
    expect(await reader.openObject(artifactRef)).toMatchObject({
      ok: false,
      code: 'UnsafeArtifactPath'
    })

    // Tampered SQLite record BLOB -> RecordIntegrityError on getRecord/getLatestRecord & ArtifactIntegrityError on openObject
    const rawDb = new SyncDatabase(join(root, RUN_STORE_INDEX_NAME))
    try {
      rawDb.exec('DROP TRIGGER records_no_update')
      rawDb
        .prepare('UPDATE records SET payload = ? WHERE attempt_id = ? AND record_version = 1')
        .run(Buffer.from('{"corrupted":1}'), attempt.attemptId)
      rawDb.exec(
        "CREATE TRIGGER records_no_update BEFORE UPDATE ON records BEGIN SELECT RAISE(ABORT, 'records are append-only'); END"
      )
    } finally {
      rawDb.close()
    }
    expectPublicError(() => reader.getLatestRecord(attempt.attemptId), 'RecordIntegrityError')
    expectPublicError(() => reader.getRecord(attempt.attemptId, 1), 'RecordIntegrityError')
    expect(await reader.openObject(committed.recordRef.artifact)).toMatchObject({
      ok: false,
      code: 'ArtifactIntegrityError'
    })
  })

  it('detects live child PID lock as held without deleting it, and dead PID lock as free', async () => {
    const root = await createTempRoot()
    const locksDir = join(root, 'locks')
    await mkdir(locksDir, { recursive: true })
    const lockPath = join(locksDir, 'child-owner.lock')

    const child = spawnProcess({
      program: process.execPath,
      args: ['-e', 'setTimeout(() => {}, 30000)'],
      stdio: 'pipe'
    })
    const exited = new Promise<void>((resolveExit) => {
      child.once('close', () => resolveExit())
    })
    try {
      expect(child.pid).toBeDefined()
      await writeFile(
        lockPath,
        JSON.stringify({
          schemaVersion: 1,
          pid: child.pid,
          token: 'child-token-1',
          processInstanceId: 'other-process-instance',
          hostname: hostname(),
          acquiredAt: new Date().toISOString(),
          processStartTimeMs: null
        })
      )
      expect(await probeAttemptLock(lockPath)).toBe('held')
      await expect(acquireAttemptLock(lockPath)).rejects.toBeInstanceOf(AttemptLockContendedError)
      // Active lock file must never be deleted on failed acquire
      expect(await probeAttemptLock(lockPath)).toBe('held')
    } finally {
      child.kill('SIGKILL')
      await exited
    }

    // Once owner PID exits, probe reports free and a new acquire safely reclaims
    expect(await probeAttemptLock(lockPath)).toBe('free')
    const freshLock = await acquireAttemptLock(lockPath)
    try {
      expect(await probeAttemptLock(lockPath)).toBe('held')
    } finally {
      await freshLock.release()
    }
    expect(await probeAttemptLock(lockPath)).toBe('free')
  })
})
