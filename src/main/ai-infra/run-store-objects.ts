import { createHash, randomUUID } from 'node:crypto'
import { constants } from 'node:fs'
import { lstat, mkdir, open, realpath, unlink } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import type { ArtifactReadResult, ArtifactRef } from '../../shared/ai-infra/artifact-read-port'
import { renameFileWithWindowsRetryAsync } from '../../shared/file-write/windows-retry-file-operations'
import { isDescendantOrEqualExact } from '../filesystem/local-file-io/filesystem-path-containment'
import { LOCAL_READ_OPEN_FLAGS } from '../filesystem/local-file-io/local-regular-file-read'
import type { RetainedBlobSource } from './run-store-validation'

const IO_CHUNK_BYTES = 1024 * 1024

export class ObjectStorageFaultError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'ObjectStorageFaultError'
  }
}

export class ObjectIntegrityFaultError extends Error {
  constructor(message: string) {
    super(message)
    this.name = 'ObjectIntegrityFaultError'
  }
}

function errorCode(error: unknown): string | undefined {
  return error instanceof Error && 'code' in error && typeof error.code === 'string'
    ? error.code
    : undefined
}

async function fsyncPosixDirectory(directoryPath: string): Promise<void> {
  if (process.platform === 'win32') {
    return
  }
  const handle = await open(directoryPath, constants.O_RDONLY)
  try {
    await handle.sync()
  } finally {
    await handle.close()
  }
}

async function inspectEntryKind(
  targetPath: string
): Promise<'missing' | 'regular' | 'directory' | 'other'> {
  try {
    const stats = await lstat(targetPath)
    if (stats.isSymbolicLink()) {
      return 'other'
    }
    if (stats.isFile()) {
      return 'regular'
    }
    if (stats.isDirectory()) {
      return 'directory'
    }
    return 'other'
  } catch (error) {
    if (errorCode(error) === 'ENOENT') {
      return 'missing'
    }
    throw error
  }
}

async function stageSourceToTempFile(
  tmpDir: string,
  source: RetainedBlobSource
): Promise<{ tempPath: string; sha256: string; sizeBytes: number }> {
  const tempPath = join(tmpDir, `${randomUUID()}.tmp`)
  const hasher = createHash('sha256')
  let sizeBytes = 0
  let outHandle: Awaited<ReturnType<typeof open>> | undefined
  try {
    outHandle = await open(tempPath, 'wx', 0o600)
    if (source instanceof Uint8Array) {
      await outHandle.writeFile(source)
      hasher.update(source)
      sizeBytes = source.byteLength
    } else {
      const sourceKind = await inspectEntryKind(source.filePath)
      if (sourceKind !== 'regular') {
        throw new ObjectStorageFaultError('Retained artifact source must be a regular file.')
      }
      const inHandle = await open(
        source.filePath,
        LOCAL_READ_OPEN_FLAGS | (constants.O_NOFOLLOW ?? 0)
      )
      try {
        const inStats = await inHandle.stat()
        if (!inStats.isFile()) {
          throw new ObjectStorageFaultError('Retained artifact source must be a regular file.')
        }
        const buffer = Buffer.allocUnsafe(IO_CHUNK_BYTES)
        let offset = 0
        for (;;) {
          const { bytesRead } = await inHandle.read(buffer, 0, buffer.length, offset)
          if (bytesRead === 0) {
            break
          }
          const slice = buffer.subarray(0, bytesRead)
          await outHandle.write(slice, 0, bytesRead, offset)
          hasher.update(slice)
          offset += bytesRead
          sizeBytes += bytesRead
        }
      } finally {
        await inHandle.close()
      }
    }
    await outHandle.sync()
    await outHandle.close()
    outHandle = undefined
    return { tempPath, sha256: hasher.digest('hex'), sizeBytes }
  } catch (error) {
    await outHandle?.close().catch(() => {})
    await unlink(tempPath).catch(() => {})
    throw error
  }
}

async function hashRegularFile(filePath: string): Promise<{ sha256: string; sizeBytes: number }> {
  const kind = await inspectEntryKind(filePath)
  if (kind !== 'regular') {
    throw new ObjectIntegrityFaultError('Published store object is not a regular file.')
  }
  const handle = await open(filePath, LOCAL_READ_OPEN_FLAGS | (constants.O_NOFOLLOW ?? 0))
  try {
    const stats = await handle.stat()
    if (!stats.isFile()) {
      throw new ObjectIntegrityFaultError('Published store object is not a regular file.')
    }
    const hasher = createHash('sha256')
    const buffer = Buffer.allocUnsafe(IO_CHUNK_BYTES)
    let offset = 0
    for (;;) {
      const { bytesRead } = await handle.read(buffer, 0, buffer.length, offset)
      if (bytesRead === 0) {
        break
      }
      hasher.update(buffer.subarray(0, bytesRead))
      offset += bytesRead
    }
    return { sha256: hasher.digest('hex'), sizeBytes: offset }
  } finally {
    await handle.close()
  }
}

export async function verifyExistingStoreObject(
  storeRoot: string,
  ref: ArtifactRef
): Promise<boolean> {
  const objectPath = join(storeRoot, 'objects', ref.sha256.slice(0, 2), ref.sha256)
  const kind = await inspectEntryKind(objectPath)
  if (kind !== 'regular') {
    return false
  }
  try {
    const verified = await hashRegularFile(objectPath)
    return verified.sha256 === ref.sha256 && verified.sizeBytes === ref.sizeBytes
  } catch {
    return false
  }
}

export async function publishStoreObject(
  storeRoot: string,
  ref: ArtifactRef,
  source: RetainedBlobSource
): Promise<void> {
  const tmpDir = join(storeRoot, 'tmp')
  const objectsDir = join(storeRoot, 'objects')
  const prefixDir = join(objectsDir, ref.sha256.slice(0, 2))
  const finalPath = join(prefixDir, ref.sha256)

  const staged = await stageSourceToTempFile(tmpDir, source)
  if (staged.sha256 !== ref.sha256 || staged.sizeBytes !== ref.sizeBytes) {
    await unlink(staged.tempPath).catch(() => {})
    throw new ObjectIntegrityFaultError('Artifact bytes differ from declared ArtifactRef.')
  }

  try {
    const prefixKind = await inspectEntryKind(prefixDir)
    if (prefixKind === 'missing') {
      await mkdir(prefixDir, { mode: 0o700 }).catch((error: unknown) => {
        if (errorCode(error) !== 'EEXIST') {
          throw error
        }
      })
      if ((await inspectEntryKind(prefixDir)) !== 'directory') {
        throw new ObjectStorageFaultError('Object prefix path is not a regular directory.')
      }
    } else if (prefixKind !== 'directory') {
      throw new ObjectStorageFaultError('Object prefix path is not a regular directory.')
    }

    const existingKind = await inspectEntryKind(finalPath)
    if (existingKind === 'regular') {
      await unlink(staged.tempPath).catch(() => {})
      await fsyncPosixDirectory(prefixDir)
      await fsyncPosixDirectory(objectsDir)
    } else if (existingKind !== 'missing') {
      throw new ObjectStorageFaultError('Object destination is not a regular file.')
    } else {
      try {
        await renameFileWithWindowsRetryAsync(staged.tempPath, finalPath)
      } catch (error) {
        await unlink(staged.tempPath).catch(() => {})
        const afterRace = await inspectEntryKind(finalPath)
        if (afterRace === 'missing') {
          throw error
        }
        if (afterRace !== 'regular') {
          throw new ObjectStorageFaultError('Object destination is not a regular file.')
        }
      }
      await fsyncPosixDirectory(prefixDir)
      await fsyncPosixDirectory(objectsDir)
    }
  } catch (error) {
    await unlink(staged.tempPath).catch(() => {})
    throw error
  }

  const verified = await hashRegularFile(finalPath)
  if (verified.sha256 !== ref.sha256 || verified.sizeBytes !== ref.sizeBytes) {
    throw new ObjectIntegrityFaultError(
      'Published object failed post-publish SHA-256 verification.'
    )
  }
}

export async function readStoreObjectBytes(
  storeRoot: string,
  sha256: string
): Promise<ArtifactReadResult> {
  const objectsDir = resolve(storeRoot, 'objects')
  const prefixDir = resolve(objectsDir, sha256.slice(0, 2))
  const objectPath = resolve(prefixDir, sha256)
  if (!isDescendantOrEqualExact(objectPath, objectsDir)) {
    return { ok: false, code: 'UnsafeArtifactPath', message: 'Object path escapes store root.' }
  }

  try {
    const canonicalObjects = await realpath(objectsDir)
    const prefixStats = await lstat(prefixDir)
    if (prefixStats.isSymbolicLink() || !prefixStats.isDirectory()) {
      return { ok: false, code: 'UnsafeArtifactPath', message: 'Store object prefix is unsafe.' }
    }
    const targetStats = await lstat(objectPath)
    if (targetStats.isSymbolicLink() || !targetStats.isFile()) {
      return {
        ok: false,
        code: 'UnsafeArtifactPath',
        message: 'Store objects must be regular files.'
      }
    }
    const canonicalTarget = await realpath(objectPath)
    if (!isDescendantOrEqualExact(canonicalTarget, canonicalObjects)) {
      return {
        ok: false,
        code: 'UnsafeArtifactPath',
        message: 'Resolved object path escapes store.'
      }
    }
  } catch (error) {
    if (errorCode(error) === 'ENOENT') {
      return { ok: false, code: 'ArtifactUnavailable', message: 'Store object does not exist.' }
    }
    return { ok: false, code: 'ArtifactUnavailable', message: 'Store object is inaccessible.' }
  }

  let handle: Awaited<ReturnType<typeof open>> | undefined
  try {
    handle = await open(objectPath, LOCAL_READ_OPEN_FLAGS | (constants.O_NOFOLLOW ?? 0))
    const stats = await handle.stat()
    if (!stats.isFile()) {
      return {
        ok: false,
        code: 'UnsafeArtifactPath',
        message: 'Store objects must be regular files.'
      }
    }
    const bytes = new Uint8Array(await handle.readFile())
    return { ok: true, bytes }
  } catch (error) {
    const code = errorCode(error)
    if (code === 'ELOOP') {
      return { ok: false, code: 'UnsafeArtifactPath', message: 'Store object is a symbolic link.' }
    }
    return { ok: false, code: 'ArtifactUnavailable', message: 'Store object could not be read.' }
  } finally {
    await handle?.close().catch(() => {})
  }
}
