import type { BigIntStats } from 'node:fs'
import { lstat, mkdir, realpath } from 'node:fs/promises'
import { basename, dirname, join, relative, resolve, sep } from 'node:path'
import {
  type createWindowsCredentialStage,
  hardenWindowsCredentialPath,
  type readPrivateWindowsCredentialFile,
  verifyWindowsDirectoryDacl
} from '../../shared/secure-storage/windows-credential-file-io'
import { isDescendantOrEqualExact } from '../filesystem/local-file-io/filesystem-path-containment'
import { getProfileUserDataPath } from '../orca-profiles/profile-storage-paths'
import { mainProcessState } from '../startup/main-process-state'

export type StoreOptions = {
  platform?: NodeJS.Platform
  paths?: { userData: string; profileDirectory: string }
  expectedProfile?: string
  verifyDacl?: typeof verifyWindowsDirectoryDacl
  hardenDirectory?: typeof hardenWindowsCredentialPath
  createStage?: typeof createWindowsCredentialStage
  readWindowsFile?: typeof readPrivateWindowsCredentialFile
}
export type DirectoryStamp = { path: string; stats: BigIntStats }
export type ContainedDirectory = DirectoryStamp & {
  canonical: string
  profileCanonical: string
  stamps: DirectoryStamp[]
}

export function unsafePath(): never {
  throw new Error('The AI Infra file path is outside a trusted private directory.')
}

export function errorCode(error: unknown) {
  return error instanceof Error && 'code' in error ? error.code : undefined
}

export function plainName(name: string): boolean {
  return Boolean(
    name && basename(name) === name && name !== '.' && name !== '..' && !name.includes(':')
  )
}

export function sameIdentity(actual: BigIntStats, expected: BigIntStats): boolean {
  return actual.ino !== 0n && actual.dev === expected.dev && actual.ino === expected.ino
}

export async function requireUnchanged(stamps: DirectoryStamp[]) {
  for (const { path, stats } of stamps) {
    const current = await lstat(path, { bigint: true }).catch(() => unsafePath())
    if (!current.isDirectory() || current.isSymbolicLink() || !sameIdentity(current, stats)) {
      unsafePath()
    }
  }
}

export async function directoryStamp(path: string): Promise<DirectoryStamp> {
  const stats = await lstat(path, { bigint: true })
  if (!stats.isDirectory() || stats.isSymbolicLink()) {
    unsafePath()
  }
  return { path, stats }
}

export async function windowsTrustAnchor(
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

export async function verifyContainedDirectory(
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
  let profileCanonical = canonical
  let stamp = await directoryStamp(path)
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
    stamp = await directoryStamp(path)
    canonical = await realpath(path)
    if (!isDescendantOrEqualExact(canonical, canonicalUserData)) {
      unsafePath()
    }
    if (index === ancestors.length - 1) {
      profileCanonical = canonical
      if (options.expectedProfile && canonical !== options.expectedProfile) {
        unsafePath()
      }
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
  return { canonical, path, profileCanonical, stamps, stats: stamp.stats }
}

export function resolveContainedProfileDirectory(
  segments: readonly string[],
  options: StoreOptions = {}
) {
  return verifyContainedDirectory(segments, false, options)
}
