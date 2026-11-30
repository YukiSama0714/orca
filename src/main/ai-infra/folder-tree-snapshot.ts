import { createHash } from 'node:crypto'
import { constants } from 'node:fs'
import { lstat, open, readdir, realpath } from 'node:fs/promises'
import { isAbsolute, join, relative, resolve, sep } from 'node:path'
import { canonicalEncode } from '../../shared/ai-infra/canonical-json'
import { PublicError } from '../../shared/ai-infra/public-error'
import { isDescendantOrEqualExact } from '../filesystem/local-file-io/filesystem-path-containment'
import { LOCAL_READ_OPEN_FLAGS } from '../filesystem/local-file-io/local-regular-file-read'

export type FolderTreeManifestEntry = {
  readonly relativePath: string
  readonly sha256: string
  readonly sizeBytes: number
}

export type FolderTreeWorkspaceSnapshot = {
  readonly workspaceKind: 'folder-tree'
  readonly workspaceRoot: string
  readonly folderTreeSha256: string
  readonly fileCount: number
  readonly totalBytes: number
  readonly entries: readonly FolderTreeManifestEntry[]
  readonly capturedAt: string
}

export type FolderTreeSnapshotOptions = {
  readonly subpaths?: readonly string[]
  readonly excludeNames?: readonly string[]
  readonly maxFiles?: number
  readonly maxFileBytes?: number
}

const HASH_CHUNK_BYTES = 1024 * 1024
const DEFAULT_MAX_FILES = 100_000
export const DEFAULT_MAX_SNAPSHOT_FILE_BYTES = 256 * 1024 * 1024

function errorCode(error: unknown): string | undefined {
  return error instanceof Error && 'code' in error && typeof error.code === 'string'
    ? error.code
    : undefined
}

export function compareCodePoints(left: string, right: string): number {
  return left < right ? -1 : left > right ? 1 : 0
}

function hasParentTraversalSegment(pathValue: string): boolean {
  return pathValue.split(/[\\/]/).includes('..')
}

export async function assertSafeWorkspaceRoot(workspaceRoot: string): Promise<{
  resolvedRoot: string
  canonicalRoot: string
}> {
  if (!workspaceRoot || workspaceRoot.includes('\0') || hasParentTraversalSegment(workspaceRoot)) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Workspace root path is invalid or contains path traversal.'
    })
  }
  const resolvedRoot = resolve(workspaceRoot)
  let stats: Awaited<ReturnType<typeof lstat>>
  try {
    stats = await lstat(resolvedRoot)
  } catch (error) {
    if (errorCode(error) === 'ENOENT') {
      throw new PublicError('ArtifactUnavailable', {
        stage: 'workspace-snapshot',
        message: 'Workspace root directory does not exist.'
      })
    }
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Workspace root directory could not be inspected.'
    })
  }
  if (stats.isSymbolicLink() || !stats.isDirectory()) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Workspace root must be a real directory, not a symbolic link or file.'
    })
  }
  const canonicalRoot = await realpath(resolvedRoot)
  return { resolvedRoot, canonicalRoot }
}

export async function resolveContainedWorkspacePath(
  workspaceRoot: string,
  candidateRelativePath: string
): Promise<{
  readonly resolvedPath: string
  readonly canonicalPath: string
  readonly relativePosix: string
}> {
  const { resolvedRoot, canonicalRoot } = await assertSafeWorkspaceRoot(workspaceRoot)
  if (
    !candidateRelativePath ||
    candidateRelativePath.includes('\0') ||
    isAbsolute(candidateRelativePath) ||
    candidateRelativePath.includes(':') ||
    hasParentTraversalSegment(candidateRelativePath)
  ) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Candidate path escapes or violates workspace containment.'
    })
  }
  const resolvedPath = resolve(resolvedRoot, candidateRelativePath)
  if (!isDescendantOrEqualExact(resolvedPath, resolvedRoot)) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Candidate path escapes workspace root.'
    })
  }
  let stats: Awaited<ReturnType<typeof lstat>>
  try {
    stats = await lstat(resolvedPath)
  } catch (error) {
    if (errorCode(error) === 'ENOENT') {
      throw new PublicError('ArtifactUnavailable', {
        stage: 'workspace-snapshot',
        message: 'Workspace path does not exist.'
      })
    }
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Workspace path could not be inspected.'
    })
  }
  if (stats.isSymbolicLink()) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Symbolic links are rejected in workspace snapshots.'
    })
  }
  const canonicalPath = await realpath(resolvedPath)
  if (!isDescendantOrEqualExact(canonicalPath, canonicalRoot)) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'workspace-snapshot',
      message: 'Canonical path escapes workspace root.'
    })
  }
  const relativePosix = relative(canonicalRoot, canonicalPath).split(sep).join('/')
  return { resolvedPath, canonicalPath, relativePosix }
}

export async function hashContainedRegularFile(
  filePath: string,
  maxFileBytes: number
): Promise<{ sha256: string; sizeBytes: number }> {
  const handle = await open(filePath, LOCAL_READ_OPEN_FLAGS | (constants.O_NOFOLLOW ?? 0))
  try {
    const stats = await handle.stat()
    if (!stats.isFile()) {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'workspace-snapshot',
        message: 'Workspace snapshot encountered a non-regular file.'
      })
    }
    if (stats.size > maxFileBytes) {
      throw new PublicError('InvalidRequest', {
        stage: 'workspace-snapshot',
        message: 'Workspace file exceeds snapshot size limit.'
      })
    }
    const hasher = createHash('sha256')
    const buffer = Buffer.allocUnsafe(HASH_CHUNK_BYTES)
    let total = 0
    for (;;) {
      const { bytesRead } = await handle.read(buffer, 0, buffer.length, total)
      if (bytesRead === 0) {
        break
      }
      total += bytesRead
      if (total > maxFileBytes) {
        throw new PublicError('InvalidRequest', {
          stage: 'workspace-snapshot',
          message: 'Workspace file exceeds snapshot size limit.'
        })
      }
      hasher.update(buffer.subarray(0, bytesRead))
    }
    return { sha256: hasher.digest('hex'), sizeBytes: total }
  } catch (error) {
    if (error instanceof PublicError) {
      throw error
    }
    if (errorCode(error) === 'ELOOP') {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'workspace-snapshot',
        message: 'Symbolic links are rejected in workspace snapshots.'
      })
    }
    throw new PublicError('ArtifactUnavailable', {
      stage: 'workspace-snapshot',
      message: 'Failed to read workspace file for snapshot.'
    })
  } finally {
    await handle.close()
  }
}

export async function captureFolderTreeSnapshot(
  workspaceRoot: string,
  options: FolderTreeSnapshotOptions = {}
): Promise<FolderTreeWorkspaceSnapshot> {
  const { resolvedRoot, canonicalRoot } = await assertSafeWorkspaceRoot(workspaceRoot)
  const excludeNames = new Set(options.excludeNames ?? [])
  const maxFiles = options.maxFiles ?? DEFAULT_MAX_FILES
  const maxFileBytes = options.maxFileBytes ?? DEFAULT_MAX_SNAPSHOT_FILE_BYTES
  const entriesByPath = new Map<string, FolderTreeManifestEntry>()

  const visitEntry = async (entryPath: string): Promise<void> => {
    const resolvedEntry = resolve(entryPath)
    if (!isDescendantOrEqualExact(resolvedEntry, resolvedRoot)) {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'workspace-snapshot',
        message: 'Workspace entry escapes root.'
      })
    }
    const stats = await lstat(resolvedEntry)
    if (stats.isSymbolicLink()) {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'workspace-snapshot',
        message: 'Symbolic links are rejected in folder-tree snapshots.'
      })
    }
    const canonicalEntry = await realpath(resolvedEntry)
    if (!isDescendantOrEqualExact(canonicalEntry, canonicalRoot)) {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'workspace-snapshot',
        message: 'Resolved workspace entry escapes root.'
      })
    }
    if (stats.isDirectory()) {
      const dirents = await readdir(resolvedEntry, { withFileTypes: true })
      dirents.sort((left, right) => compareCodePoints(left.name, right.name))
      for (const dirent of dirents) {
        if (excludeNames.has(dirent.name)) {
          continue
        }
        await visitEntry(join(resolvedEntry, dirent.name))
      }
      return
    }
    if (!stats.isFile()) {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'workspace-snapshot',
        message: 'Non-regular files are rejected in folder-tree snapshots.'
      })
    }
    const relativePosix = relative(canonicalRoot, canonicalEntry).split(sep).join('/')
    if (entriesByPath.has(relativePosix)) {
      return
    }
    if (entriesByPath.size >= maxFiles) {
      throw new PublicError('InvalidRequest', {
        stage: 'workspace-snapshot',
        message: 'Workspace exceeds maximum snapshot file count.'
      })
    }
    const digest = await hashContainedRegularFile(resolvedEntry, maxFileBytes)
    entriesByPath.set(relativePosix, {
      relativePath: relativePosix,
      sha256: digest.sha256,
      sizeBytes: digest.sizeBytes
    })
  }

  if (options.subpaths && options.subpaths.length > 0) {
    for (const subpath of options.subpaths) {
      const contained = await resolveContainedWorkspacePath(resolvedRoot, subpath)
      await visitEntry(contained.resolvedPath)
    }
  } else {
    await visitEntry(resolvedRoot)
  }

  const entries = [...entriesByPath.values()].sort((left, right) =>
    compareCodePoints(left.relativePath, right.relativePath)
  )
  const totalBytes = entries.reduce((sum, entry) => sum + entry.sizeBytes, 0)
  const manifestBytes = canonicalEncode({
    schemaVersion: 1,
    workspaceKind: 'folder-tree',
    entries
  })
  const folderTreeSha256 = createHash('sha256').update(manifestBytes).digest('hex')
  return {
    workspaceKind: 'folder-tree',
    workspaceRoot: canonicalRoot,
    folderTreeSha256,
    fileCount: entries.length,
    totalBytes,
    entries,
    capturedAt: new Date().toISOString()
  }
}
