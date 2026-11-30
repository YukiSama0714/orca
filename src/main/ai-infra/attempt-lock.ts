import { randomUUID } from 'node:crypto'
import { constants } from 'node:fs'
import { link, lstat, mkdir, open, rename, unlink } from 'node:fs/promises'
import { hostname } from 'node:os'
import { dirname, resolve } from 'node:path'
import {
  fsErrorCode,
  inspectPidSignal,
  parseAttemptLockRecord,
  readDarwinProcessStartTimeMs,
  readLinuxIncarnation,
  readSelfProcessIdentity,
  type AttemptLockRecord
} from './attempt-lock-process-identity'

export type AttemptLockState = 'held' | 'free' | 'unknown'

export type AttemptLock = {
  readonly lockPath: string
  readonly ownerToken: string
  readonly pid: number
  release(): Promise<void>
}

export class AttemptLockContendedError extends Error {
  readonly lockPath: string
  readonly lockState: 'held' | 'unknown'

  constructor(lockPath: string, lockState: 'held' | 'unknown', message: string) {
    super(message)
    this.name = 'AttemptLockContendedError'
    this.lockPath = lockPath
    this.lockState = lockState
  }
}

const PROCESS_INSTANCE_ID = randomUUID()
const MAX_LOCK_FILE_BYTES = 16 * 1024
const START_TIME_TOLERANCE_MS = 2_000
const HARDLINK_FALLBACK_CODES = new Set(['EPERM', 'ENOTSUP', 'ENOSYS', 'EXDEV', 'EACCES'])
const activeTokens = new Set<string>()

async function readRegularLockFile(
  lockPath: string
): Promise<{ kind: 'missing' } | { kind: 'ok'; raw: string } | { kind: 'unreadable' }> {
  try {
    const stats = await lstat(lockPath)
    if (stats.isSymbolicLink() || !stats.isFile() || stats.size > MAX_LOCK_FILE_BYTES) {
      return { kind: 'unreadable' }
    }
  } catch (error) {
    return fsErrorCode(error) === 'ENOENT' ? { kind: 'missing' } : { kind: 'unreadable' }
  }
  let handle: Awaited<ReturnType<typeof open>> | undefined
  try {
    handle = await open(lockPath, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0))
    const stats = await handle.stat()
    if (!stats.isFile() || stats.size > MAX_LOCK_FILE_BYTES) {
      return { kind: 'unreadable' }
    }
    const buffer = await handle.readFile()
    if (buffer.byteLength > MAX_LOCK_FILE_BYTES) {
      return { kind: 'unreadable' }
    }
    return { kind: 'ok', raw: buffer.toString('utf8') }
  } catch (error) {
    return fsErrorCode(error) === 'ENOENT' ? { kind: 'missing' } : { kind: 'unreadable' }
  } finally {
    await handle?.close().catch(() => {})
  }
}

async function inspectLockFile(
  lockPath: string
): Promise<{ state: AttemptLockState; raw?: string }> {
  const file = await readRegularLockFile(lockPath)
  if (file.kind === 'missing') {
    return { state: 'free' }
  }
  if (file.kind === 'unreadable') {
    return { state: 'unknown' }
  }
  const record = parseAttemptLockRecord(file.raw)
  if (!record || record.hostname !== hostname()) {
    return { state: 'unknown', raw: file.raw }
  }
  if (record.processInstanceId === PROCESS_INSTANCE_ID) {
    return { state: activeTokens.has(record.token) ? 'held' : 'free', raw: file.raw }
  }
  const signal = inspectPidSignal(record.pid)
  if (signal === 'dead') {
    return { state: 'free', raw: file.raw }
  }
  if (signal === 'unknown') {
    return { state: 'unknown', raw: file.raw }
  }
  if (process.platform === 'linux' && record.bootId && record.linuxStartTicks) {
    const live = await readLinuxIncarnation(record.pid)
    if (live.status === 'missing') {
      return { state: 'free', raw: file.raw }
    }
    if (
      live.status === 'present' &&
      (live.bootId !== record.bootId || live.linuxStartTicks !== record.linuxStartTicks)
    ) {
      return { state: 'free', raw: file.raw }
    }
  } else if (process.platform === 'darwin' && record.processStartTimeMs !== null) {
    const liveStartMs = await readDarwinProcessStartTimeMs(record.pid)
    if (
      liveStartMs !== null &&
      Math.abs(liveStartMs - record.processStartTimeMs) > START_TIME_TOLERANCE_MS
    ) {
      return { state: 'free', raw: file.raw }
    }
  }
  return { state: 'held', raw: file.raw }
}

async function writeFileExclusive(path: string, contents: string): Promise<void> {
  const handle = await open(path, 'wx', 0o600)
  try {
    await handle.writeFile(contents, 'utf8')
    await handle.sync()
  } finally {
    await handle.close()
  }
}

async function publishLockRecord(
  lockPath: string,
  token: string,
  serialized: string
): Promise<boolean> {
  const stagedPath = `${lockPath}.${token}.staged`
  try {
    await writeFileExclusive(stagedPath, serialized)
    try {
      await link(stagedPath, lockPath)
      return true
    } catch (error) {
      const code = fsErrorCode(error)
      if (code === 'EEXIST') {
        return false
      }
      if (!code || !HARDLINK_FALLBACK_CODES.has(code)) {
        throw error
      }
    }
  } finally {
    await unlink(stagedPath).catch(() => {})
  }
  try {
    await writeFileExclusive(lockPath, serialized)
    return true
  } catch (error) {
    if (fsErrorCode(error) === 'EEXIST') {
      return false
    }
    throw error
  }
}

async function reclaimStaleLock(
  lockPath: string,
  expectedRaw: string,
  token: string
): Promise<boolean> {
  const claimPath = `${lockPath}.stale-${token}`
  try {
    await rename(lockPath, claimPath)
  } catch {
    return false
  }
  const claimed = await readRegularLockFile(claimPath)
  if (claimed.kind !== 'ok' || claimed.raw !== expectedRaw) {
    // Another live writer replaced the file concurrently; restore without overwriting.
    await link(claimPath, lockPath).catch(() => {})
    await unlink(claimPath).catch(() => {})
    return false
  }
  await unlink(claimPath).catch(() => {})
  return true
}

export async function probeAttemptLock(lockPath: string): Promise<AttemptLockState> {
  return (await inspectLockFile(resolve(lockPath))).state
}

export async function acquireAttemptLock(lockPath: string): Promise<AttemptLock> {
  const resolvedPath = resolve(lockPath)
  await mkdir(dirname(resolvedPath), { recursive: true, mode: 0o700 })
  const token = randomUUID()
  const selfIdentity = await readSelfProcessIdentity()
  const record: AttemptLockRecord = {
    schemaVersion: 1,
    pid: process.pid,
    token,
    processInstanceId: PROCESS_INSTANCE_ID,
    hostname: hostname(),
    acquiredAt: new Date().toISOString(),
    ...selfIdentity
  }
  const serialized = JSON.stringify(record)

  let acquired = await publishLockRecord(resolvedPath, token, serialized)
  if (!acquired) {
    const inspected = await inspectLockFile(resolvedPath)
    if (inspected.state !== 'free' || inspected.raw === undefined) {
      throw new AttemptLockContendedError(
        resolvedPath,
        inspected.state === 'held' ? 'held' : 'unknown',
        inspected.state === 'held'
          ? 'Attempt lock is already held by a live owner.'
          : 'Attempt lock state cannot be confirmed.'
      )
    }
    const reclaimed = await reclaimStaleLock(resolvedPath, inspected.raw, token)
    if (reclaimed) {
      acquired = await publishLockRecord(resolvedPath, token, serialized)
    }
    if (!acquired) {
      throw new AttemptLockContendedError(
        resolvedPath,
        'held',
        'Attempt lock was claimed concurrently.'
      )
    }
  }

  activeTokens.add(token)
  let released = false
  return {
    lockPath: resolvedPath,
    ownerToken: token,
    pid: process.pid,
    release: async () => {
      if (released) {
        return
      }
      released = true
      activeTokens.delete(token)
      const current = await readRegularLockFile(resolvedPath)
      if (current.kind !== 'ok') {
        return
      }
      const parsed = parseAttemptLockRecord(current.raw)
      if (parsed?.token !== token) {
        return
      }
      await unlink(resolvedPath).catch(() => {})
    }
  }
}

export async function tryAcquireAttemptLock(lockPath: string): Promise<AttemptLock | null> {
  try {
    return await acquireAttemptLock(lockPath)
  } catch (error) {
    if (error instanceof AttemptLockContendedError) {
      return null
    }
    throw error
  }
}
