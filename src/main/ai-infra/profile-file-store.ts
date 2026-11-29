import { randomUUID } from 'node:crypto'
import { constants, type BigIntStats } from 'node:fs'
import { link, lstat, mkdir, open, realpath, rename, rm } from 'node:fs/promises'
import { join } from 'node:path'
import {
  createWindowsCredentialStage,
  readPrivateWindowsCredentialFile
} from '../../shared/secure-storage/windows-credential-file-io'
import { isDescendantOrEqualExact } from '../filesystem/local-file-io/filesystem-path-containment'
import {
  FileTooLargeError,
  LOCAL_READ_OPEN_FLAGS,
  readLocalFileBounded
} from '../filesystem/local-file-io/local-regular-file-read'
import {
  directoryStamp,
  errorCode,
  plainName,
  requireUnchanged,
  sameIdentity,
  unsafePath,
  verifyContainedDirectory,
  type ContainedDirectory,
  type StoreOptions
} from './contained-profile-directory'

export { resolveContainedProfileDirectory } from './contained-profile-directory'

export const STRICT_PAIR_MAX_BYTES = 32 * 1024
export const WORKFLOW_DEFAULTS_MAX_BYTES = 128 * 1024
export const CREATION_REQUEST_MAX_BYTES = 1024 * 1024
export const WORKFLOW_VIEW_MAX_BYTES = 4 * 1024 * 1024

const profilePublishTails = new Map<string, Promise<unknown>>()
type PrivateRead =
  | { kind: 'ready'; bytes: Buffer }
  | { kind: 'missing' }
  | { kind: 'invalid'; reasonCode: 'not_private_file' | 'too_large' }

async function withProfilePublishLock<T>(key: string, publish: () => Promise<T>): Promise<T> {
  const tail = profilePublishTails.get(key) ?? Promise.resolve()
  const operation = tail.then(publish, publish)
  profilePublishTails.set(key, operation)
  try {
    return await operation
  } finally {
    if (profilePublishTails.get(key) === operation) {
      profilePublishTails.delete(key)
    }
  }
}

function filePath(dir: ContainedDirectory, file: string): string {
  if (!plainName(file)) {
    unsafePath()
  }
  return join(dir.path, file)
}

async function requireContainedFile(
  dir: ContainedDirectory,
  candidate: string,
  expected?: BigIntStats
): Promise<BigIntStats> {
  const stats = await lstat(candidate, { bigint: true })
  if (
    !stats.isFile() ||
    stats.isSymbolicLink() ||
    (expected && !sameIdentity(stats, expected)) ||
    !isDescendantOrEqualExact(await realpath(candidate), dir.canonical)
  ) {
    unsafePath()
  }
  await requireUnchanged(dir.stamps)
  return stats
}

export async function readContainedPrivateFile(
  segments: readonly string[],
  file: string,
  maxBytes: number,
  options: StoreOptions = {}
): Promise<PrivateRead> {
  try {
    const dir = await verifyContainedDirectory(segments, false, options)
    const candidate = filePath(dir, file)
    const entry = await requireContainedFile(dir, candidate)
    if ((options.platform ?? process.platform) === 'win32') {
      if (entry.size > maxBytes) {
        return { kind: 'invalid', reasonCode: 'too_large' }
      }
      const bytes = await (options.readWindowsFile ?? readPrivateWindowsCredentialFile)(
        candidate,
        maxBytes
      )
      await requireUnchanged(dir.stamps)
      return bytes ? { kind: 'ready', bytes } : { kind: 'missing' }
    }
    const handle = await open(candidate, LOCAL_READ_OPEN_FLAGS | (constants.O_NOFOLLOW ?? 0))
    try {
      const stats = await handle.stat({ bigint: true })
      if (
        !stats.isFile() ||
        Number(stats.uid) !== process.getuid?.() ||
        (stats.mode & 0o077n) !== 0n
      ) {
        unsafePath()
      }
      if (stats.size > maxBytes) {
        return { kind: 'invalid', reasonCode: 'too_large' }
      }
      await requireContainedFile(dir, candidate, stats)
      return {
        kind: 'ready',
        bytes: await readLocalFileBounded(handle, maxBytes, Number(stats.size))
      }
    } finally {
      await handle.close()
    }
  } catch (error) {
    if (errorCode(error) === 'ENOENT') {
      return { kind: 'missing' }
    }
    return {
      kind: 'invalid',
      reasonCode: error instanceof FileTooLargeError ? 'too_large' : 'not_private_file'
    }
  }
}

export async function writeContainedPrivateFile(
  segments: readonly string[],
  file: string,
  bytes: Buffer,
  maxBytes: number,
  options: StoreOptions = {}
): Promise<void> {
  if (bytes.length > maxBytes) {
    throw new FileTooLargeError('AI Infra file exceeds its size limit.')
  }
  const dir = await verifyContainedDirectory(segments, true, options)
  const target = filePath(dir, file)
  const tmp = `${target}.${randomUUID()}.tmp`
  const windows = (options.platform ?? process.platform) === 'win32'
  try {
    if (windows) {
      const verified = await (options.createStage ?? createWindowsCredentialStage)(tmp, bytes, true)
      if (!verified) {
        unsafePath()
      }
    } else {
      await stagePosixFile(tmp, bytes)
    }
    await requireUnchanged(dir.stamps)
    await rename(tmp, target)
    if (!windows) {
      await fsyncDirectory(dir.path)
    }
  } finally {
    await rm(tmp, { force: true }).catch(() => {})
  }
}

export async function createContainedPrivatePosixFile(
  segments: readonly string[],
  file: string,
  bytes: Buffer,
  options: StoreOptions
): Promise<void> {
  const dir = await verifyContainedDirectory(segments, false, options)
  const target = filePath(dir, file)
  const tmp = `${target}.${randomUUID()}.tmp`
  try {
    await stagePosixFile(tmp, bytes)
    await requireUnchanged(dir.stamps)
    await link(tmp, target)
    await fsyncDirectory(dir.path)
  } finally {
    await rm(tmp, { force: true }).catch(() => {})
  }
}

async function stagePosixFile(path: string, bytes: Buffer) {
  const handle = await open(path, 'wx', 0o600)
  try {
    await handle.writeFile(bytes)
    await handle.sync()
  } finally {
    await handle.close()
  }
}

async function fsyncDirectory(path: string) {
  const handle = await open(path, 'r').catch(() => undefined)
  if (handle) {
    await handle.sync().catch(() => {})
    await handle.close().catch(() => {})
  }
}

export async function publishContainedDirectoryWithFile(
  segments: readonly string[],
  file: string,
  bytes: Buffer,
  maxBytes: number,
  options: StoreOptions = {}
) {
  const name = segments.at(-1)
  if (!name || !plainName(name) || !plainName(file)) {
    unsafePath()
  }
  const parentSegments = segments.slice(0, -1)
  const parent = await verifyContainedDirectory(parentSegments, true, options)
  const writeOptions = { ...options, expectedProfile: parent.profileCanonical }
  return withProfilePublishLock(parent.canonical, async () => {
    await requireUnchanged(parent.stamps)
    const target = join(parent.path, name)
    const stageName = `.fork-stage-${randomUUID()}`
    const stagePath = join(parent.path, stageName)
    const stageSegments = [...parentSegments, stageName]
    await mkdir(stagePath, { mode: 0o700 })
    const stage = await directoryStamp(stagePath)
    let published = false
    try {
      await writeContainedPrivateFile(stageSegments, file, bytes, maxBytes, writeOptions)
      try {
        await lstat(target)
        throw Object.assign(new Error('The AI Infra Run already exists.'), { code: 'EEXIST' })
      } catch (error) {
        if (errorCode(error) !== 'ENOENT') {
          throw error
        }
      }
      await requireUnchanged([...parent.stamps, stage])
      await rename(stagePath, target)
      published = true
      if ((options.platform ?? process.platform) !== 'win32') {
        await fsyncDirectory(parent.path)
      }
      return {
        canonical: join(parent.canonical, name),
        path: target,
        profileCanonical: parent.profileCanonical,
        stats: stage.stats
      }
    } finally {
      if (!published) {
        await requireUnchanged([...parent.stamps, stage])
          .then(() => rm(stagePath, { recursive: true, force: true }))
          .catch(() => {})
      }
    }
  })
}
