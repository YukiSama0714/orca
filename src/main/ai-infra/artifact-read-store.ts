import { createHash } from 'node:crypto'
import { constants, type BigIntStats } from 'node:fs'
import { lstat, open, realpath } from 'node:fs/promises'
import { join, resolve } from 'node:path'
import { canonicalEncodeString } from '../../shared/ai-infra/canonical-json'
import {
  artifactRefSchema,
  isValidArtifactLocation,
  type ArtifactReadPort,
  type ArtifactReadResult,
  type ArtifactRef,
  type ExecutionRecordPayload,
  type RecordRef
} from '../../shared/ai-infra/execution-contract'
import { isDescendantOrEqualExact } from '../filesystem/local-file-io/filesystem-path-containment'
import {
  FileTooLargeError,
  LOCAL_READ_OPEN_FLAGS,
  readLocalFileBounded
} from '../filesystem/local-file-io/local-regular-file-read'
import { getCompiledSchema } from '../schema-validation/zod-schema-compilation'
import {
  errorCode,
  requireUnchanged,
  sameIdentity,
  type StoreOptions
} from './contained-profile-directory'
import { resolveContainedProfileDirectory } from './profile-file-store'
import type { RunStoreReader } from './run-store-reader'

export const DEFAULT_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
const STORE_PREFIX_RE = /^stores\/([^/]+)\//

export type ArtifactReadStoreOptions = {
  readonly runRoot?: string
  readonly profileSegments?: readonly string[]
  readonly profileOptions?: StoreOptions
  readonly runStores?: readonly RunStoreReader[]
  readonly maxBytes?: number
}

export type PreparedArtifactDeclaration = {
  readonly protocol: ArtifactRef
  readonly resources: readonly { readonly artifact: ArtifactRef }[]
}

type ArtifactReadFailure = Extract<ArtifactReadResult, { readonly ok: false }>

const unsafe = (message: string): ArtifactReadFailure => ({
  ok: false,
  code: 'UnsafeArtifactPath',
  message
})
const unavailable = (message: string): ArtifactReadFailure => ({
  ok: false,
  code: 'ArtifactUnavailable',
  message
})
const integrityError = (message: string): ArtifactReadFailure => ({
  ok: false,
  code: 'ArtifactIntegrityError',
  message
})

export function sha256Hex(bytes: Uint8Array): string {
  return createHash('sha256').update(bytes).digest('hex')
}

function normalizeArtifactRefKey(ref: ArtifactRef): string | null {
  if (!getCompiledSchema(artifactRefSchema).safeParse(ref).success) {
    return null
  }
  return canonicalEncodeString({
    location: ref.location,
    sha256: ref.sha256,
    sizeBytes: ref.sizeBytes,
    mediaType: ref.mediaType
  })
}

export function collectAssessmentAllowedRefs(
  prepared: PreparedArtifactDeclaration,
  record: ExecutionRecordPayload,
  recordRef?: RecordRef
): ArtifactRef[] {
  const collected: ArtifactRef[] = [
    prepared.protocol,
    ...prepared.resources.map((resource) => resource.artifact),
    record.preparedRef.artifact,
    ...record.boundInputs.map((input) => input.retainedRef),
    ...record.artifacts,
    ...record.checks.flatMap((check) => check.evidenceRefs)
  ]
  if (record.generationRecordRef !== null) {
    collected.push(record.generationRecordRef.artifact)
  }
  if (record.candidate !== null) {
    collected.push(...record.candidate.contextRefs)
  }
  if (recordRef !== undefined) {
    collected.push(recordRef.artifact)
  }
  const unique = new Map<string, ArtifactRef>()
  for (const ref of collected) {
    const key = normalizeArtifactRefKey(ref)
    if (key !== null && !unique.has(key)) {
      unique.set(key, structuredClone(ref))
    }
  }
  return [...unique.values()]
}

export function createAssessmentArtifactPort(
  allowedRefs: Iterable<ArtifactRef>,
  backingPort: ArtifactReadPort
): ArtifactReadPort {
  const allowedKeys = new Set<string>()
  for (const ref of allowedRefs) {
    const key = normalizeArtifactRefKey(ref)
    if (key !== null) {
      allowedKeys.add(key)
    }
  }
  return {
    async open(ref: ArtifactRef): Promise<ArtifactReadResult> {
      if (!isValidArtifactLocation(ref.location)) {
        return unsafe('Artifact location violates safe relative path rules.')
      }
      const key = normalizeArtifactRefKey(ref)
      if (key === null) {
        return unsafe('Invalid artifact reference metadata.')
      }
      if (!allowedKeys.has(key)) {
        return unavailable(
          `Artifact reference is outside the assessment allowlist: ${ref.location}`
        )
      }
      return backingPort.open({ ...ref })
    }
  }
}

async function inspectContainedTarget(
  resolvedRoot: string,
  canonicalRoot: string,
  logicalLocation: string
): Promise<
  | { readonly ok: true; readonly targetPath: string; readonly leafStats: BigIntStats }
  | Extract<ArtifactReadResult, { readonly ok: false }>
> {
  const segments = logicalLocation.split('/')
  let current = resolvedRoot
  for (let index = 0; index < segments.length; index += 1) {
    current = join(current, segments[index])
    if (!isDescendantOrEqualExact(resolve(current), resolvedRoot)) {
      return unsafe('Artifact path escapes run root.')
    }
    let stats: BigIntStats
    try {
      stats = await lstat(current, { bigint: true })
    } catch (error) {
      return errorCode(error) === 'ENOENT' || errorCode(error) === 'ENOTDIR'
        ? unavailable('Artifact does not exist.')
        : unsafe('Artifact path could not be inspected.')
    }
    if (stats.isSymbolicLink()) {
      return unsafe('Symbolic links are rejected for artifacts.')
    }
    if (index < segments.length - 1) {
      if (!stats.isDirectory()) {
        return unavailable('Artifact parent is not a directory.')
      }
      continue
    }
    if (!stats.isFile()) {
      return unsafe('Artifact must be a regular file.')
    }
    if (!isDescendantOrEqualExact(await realpath(current), canonicalRoot)) {
      return unsafe('Resolved artifact escapes run root.')
    }
    return { ok: true, targetPath: current, leafStats: stats }
  }
  return unsafe('Empty artifact location.')
}

async function readContainedFileArtifact(
  rootPath: string,
  ref: ArtifactRef,
  maxBytes: number,
  verifyDir?: () => Promise<void>
): Promise<ArtifactReadResult> {
  const resolvedRoot = resolve(rootPath)
  let canonicalRoot: string
  try {
    const rootStats = await lstat(resolvedRoot)
    if (rootStats.isSymbolicLink() || !rootStats.isDirectory()) {
      return unsafe('Run root must be a real directory.')
    }
    canonicalRoot = await realpath(resolvedRoot)
  } catch (error) {
    return errorCode(error) === 'ENOENT'
      ? unavailable('Run root does not exist.')
      : unsafe('Run root could not be inspected.')
  }

  const inspected = await inspectContainedTarget(resolvedRoot, canonicalRoot, ref.location)
  if (!inspected.ok) {
    return inspected
  }
  if (ref.sizeBytes > maxBytes) {
    return unavailable('Artifact exceeds maximum read size.')
  }

  let handle: Awaited<ReturnType<typeof open>> | undefined
  try {
    handle = await open(inspected.targetPath, LOCAL_READ_OPEN_FLAGS | (constants.O_NOFOLLOW ?? 0))
    const openStats = await handle.stat({ bigint: true })
    if (!openStats.isFile() || !sameIdentity(openStats, inspected.leafStats)) {
      return unsafe('Artifact file identity changed.')
    }
    if (Number(openStats.size) !== ref.sizeBytes) {
      return integrityError(`Artifact size mismatch for ${ref.location}.`)
    }
    const bytes = new Uint8Array(
      await readLocalFileBounded(handle, maxBytes, Number(openStats.size))
    )
    if (verifyDir) {
      await verifyDir()
    }
    if (bytes.byteLength !== ref.sizeBytes || sha256Hex(bytes) !== ref.sha256) {
      return integrityError(`Artifact SHA-256 mismatch for ${ref.location}.`)
    }
    return { ok: true, bytes }
  } catch (error) {
    if (error instanceof FileTooLargeError) {
      return integrityError('Artifact exceeded declared size.')
    }
    const code = errorCode(error)
    if (code === 'ELOOP') {
      return unsafe('Artifact is a symbolic link.')
    }
    return code === 'ENOENT'
      ? unavailable('Artifact disappeared before reading.')
      : unsafe('Artifact containment verification failed.')
  } finally {
    await handle?.close().catch(() => {})
  }
}

export class ArtifactReadStore implements ArtifactReadPort {
  private readonly runRoot?: string
  private readonly profileSegments?: readonly string[]
  private readonly profileOptions?: StoreOptions
  private readonly storesByNamespace = new Map<string, RunStoreReader>()
  private readonly maxBytes: number

  constructor(options: ArtifactReadStoreOptions = {}) {
    this.runRoot = options.runRoot
    this.profileSegments = options.profileSegments
    this.profileOptions = options.profileOptions
    this.maxBytes = options.maxBytes ?? DEFAULT_MAX_ARTIFACT_BYTES
    for (const store of options.runStores ?? []) {
      this.storesByNamespace.set(store.namespace, store)
    }
  }

  async open(ref: ArtifactRef): Promise<ArtifactReadResult> {
    if (!isValidArtifactLocation(ref.location)) {
      return unsafe('Artifact location violates safe relative path rules.')
    }
    if (!getCompiledSchema(artifactRefSchema).safeParse(ref).success) {
      return unsafe('Invalid artifact reference metadata.')
    }
    const storeMatch = STORE_PREFIX_RE.exec(ref.location)
    if (storeMatch) {
      const store = this.storesByNamespace.get(storeMatch[1])
      return store
        ? store.open(ref)
        : unavailable(`No RunStore registered for namespace '${storeMatch[1]}'.`)
    }
    if (this.profileSegments) {
      try {
        const dir = await resolveContainedProfileDirectory(
          this.profileSegments,
          this.profileOptions
        )
        return await readContainedFileArtifact(dir.path, ref, this.maxBytes, () =>
          requireUnchanged(dir.stamps)
        )
      } catch (error) {
        return errorCode(error) === 'ENOENT'
          ? unavailable('Contained run directory missing.')
          : unsafe('Run directory failed profile containment.')
      }
    }
    if (!this.runRoot) {
      return unavailable('No run root configured for relative artifact locations.')
    }
    return readContainedFileArtifact(this.runRoot, ref, this.maxBytes)
  }
}

export function createArtifactReadStore(options: ArtifactReadStoreOptions = {}): ArtifactReadStore {
  return new ArtifactReadStore(options)
}
