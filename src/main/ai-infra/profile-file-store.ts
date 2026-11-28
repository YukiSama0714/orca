import { randomUUID } from 'node:crypto'
import { constants, type BigIntStats } from 'node:fs'
import { lstat, mkdir, open, realpath, rename, rm, writeFile } from 'node:fs/promises'
import { basename, dirname, join, relative, resolve, sep } from 'node:path'
import {
  createWindowsCredentialStage,
  hardenWindowsCredentialPath,
  readPrivateWindowsCredentialFile,
  verifyWindowsDirectoryDacl
} from '../../shared/secure-storage/windows-credential-file-io'
import { isDescendantOrEqualExact } from '../filesystem/local-file-io/filesystem-path-containment'
import {
  FileTooLargeError,
  LOCAL_READ_OPEN_FLAGS,
  readLocalFileBounded
} from '../filesystem/local-file-io/local-regular-file-read'
import { getProfileUserDataPath } from '../orca-profiles/profile-storage-paths'
import { mainProcessState } from '../startup/main-process-state'

export const STRICT_PAIR_MAX_BYTES = 32 * 1024
export const WORKFLOW_DEFAULTS_MAX_BYTES = 128 * 1024
export const CREATION_REQUEST_MAX_BYTES = 1024 * 1024

type StoreOptions = {
  platform?: NodeJS.Platform
  paths?: { userData: string; profileDirectory: string }
  expectedProfile?: string
  verifyDacl?: typeof verifyWindowsDirectoryDacl
  hardenDirectory?: typeof hardenWindowsCredentialPath
  createStage?: typeof createWindowsCredentialStage
  readWindowsFile?: typeof readPrivateWindowsCredentialFile
}
type DirectoryStamp = { path: string; stats: BigIntStats }
type ContainedDirectory = { canonical: string; path: string; stamps: DirectoryStamp[] }
type PrivateRead =
  | { kind: 'ready'; bytes: Buffer }
  | { kind: 'missing' }
  | { kind: 'invalid'; reasonCode: 'not_private_file' | 'too_large' }

function unsafePath(): never {
  throw new Error('The AI Infra file path is outside a trusted private directory.')
}

function errorCode(error: unknown) {
  return error instanceof Error && 'code' in error ? error.code : undefined
}

function plainName(name: string): boolean {
  return Boolean(
    name && basename(name) === name && name !== '.' && name !== '..' && !name.includes(':')
  )
}

function sameIdentity(actual: BigIntStats, expected: BigIntStats): boolean {
  return actual.ino !== 0n && actual.dev === expected.dev && actual.ino === expected.ino
}

async function requireUnchanged(stamps: DirectoryStamp[]) {
  for (const { path, stats } of stamps) {
    const current = await lstat(path, { bigint: true }).catch(() => unsafePath())
    if (!current.isDirectory() || current.isSymbolicLink() || !sameIdentity(current, stats)) {
      unsafePath()
    }
  }
}

async function directoryStamp(path: string): Promise<DirectoryStamp> {
  const stats = await lstat(path, { bigint: true })
  if (!stats.isDirectory() || stats.isSymbolicLink()) {
    unsafePath()
  }
  return { path, stats }
}

async function windowsTrustAnchor(
  userData: string,
  verifyDacl: typeof verifyWindowsDirectoryDacl
): Promise<DirectoryStamp[]> {
  const stamps: DirectoryStamp[] = []
  for (let path = userData; ; path = dirname(path)) {
    stamps.push(await directoryStamp(path))
    if (await verifyDacl(path, true)) {
      return stamps.toReversed()
    }
    if (path === dirname(path) || !(await verifyDacl(path, false))) {
      unsafePath()
    }
  }
}

async function verifyContainedDirectory(
  segments: readonly string[],
  write: boolean,
  options: StoreOptions
): Promise<ContainedDirectory> {
  const profile =
    options.paths?.profileDirectory ?? mainProcessState.activeOrcaProfile?.profileDirectory
  if (!profile || segments.some((segment) => !plainName(segment))) {
    unsafePath()
  }
  const userData = resolve(options.paths?.userData ?? getProfileUserDataPath())
  const profileDirectory = resolve(profile)
  if (profileDirectory === userData || !isDescendantOrEqualExact(profileDirectory, userData)) {
    unsafePath()
  }
  const ancestors = relative(userData, profileDirectory).split(sep)
  if (ancestors.length !== 2 || ancestors[0] !== 'profiles') {
    unsafePath()
  }
  const windows = (options.platform ?? process.platform) === 'win32'
  const uid = process.getuid?.()
  const verifyDacl = options.verifyDacl ?? verifyWindowsDirectoryDacl
  const stamps = windows ? await windowsTrustAnchor(userData, verifyDacl) : []
  let path = userData
  if (!windows) {
    const stamp = await directoryStamp(path)
    if (Number(stamp.stats.uid) !== uid || (stamp.stats.mode & 0o022n) !== 0n) {
      unsafePath()
    }
    stamps.push(stamp)
  }
  const canonicalUserData = await realpath(userData)
  let canonical = canonicalUserData
  for (const [index, segment] of [...ancestors, ...segments].entries()) {
    const owned = index >= ancestors.length
    path = join(path, segment)
    if (owned && write) {
      await requireUnchanged(stamps)
      await mkdir(path, { mode: 0o700 }).catch((error: unknown) => {
        if (errorCode(error) !== 'EEXIST') {
          throw error
        }
      })
    }
    const stamp = await directoryStamp(path)
    canonical = await realpath(path)
    if (!isDescendantOrEqualExact(canonical, canonicalUserData)) {
      unsafePath()
    }
    if (
      index === ancestors.length - 1 &&
      options.expectedProfile &&
      canonical !== options.expectedProfile
    ) {
      unsafePath()
    }
    stamps.push(stamp)
    if (windows) {
      if (owned && write) {
        await requireUnchanged(stamps)
        await (options.hardenDirectory ?? hardenWindowsCredentialPath)(path, true)
      }
      if (!(await verifyDacl(path, owned && write))) {
        unsafePath()
      }
    } else if (
      Number(stamp.stats.uid) !== uid ||
      (stamp.stats.mode & (owned ? 0o077n : 0o022n)) !== 0n
    ) {
      unsafePath()
    }
  }
  await requireUnchanged(stamps)
  return { canonical, path, stamps }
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
  try {
    if ((options.platform ?? process.platform) === 'win32') {
      const verified = await (options.createStage ?? createWindowsCredentialStage)(tmp, bytes, true)
      if (!verified) {
        unsafePath()
      }
    } else {
      await writeFile(tmp, bytes, { mode: 0o600, flag: 'wx' })
    }
    await requireUnchanged(dir.stamps)
    await rename(tmp, target)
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
  await writeFile(filePath(dir, file), bytes, { mode: 0o600, flag: 'wx' })
}
