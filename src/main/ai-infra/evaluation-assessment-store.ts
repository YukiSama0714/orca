import { randomUUID } from 'node:crypto'
import { constants, type Dirent } from 'node:fs'
import { lstat, mkdir, open, readdir, realpath, rm } from 'node:fs/promises'
import { dirname, join, resolve } from 'node:path'
import { z } from 'zod'
import { validateAssessment } from '../../shared/ai-infra/benchmark-assessment'
import { assessmentResultSchema } from '../../shared/ai-infra/benchmark-contracts'
import { canonicalDecode, canonicalEncode } from '../../shared/ai-infra/canonical-json'
import { PublicError } from '../../shared/ai-infra/public-error'
import { verdictSchema } from '../../shared/ai-infra/run-verdict'
import {
  aiInfraNarrativeContradiction,
  type AiInfraOfflineAssessmentSummary
} from '../../shared/ai-infra/workflow-structured-gate'
import { renameFileWithWindowsRetryAsync } from '../../shared/file-write/windows-retry-file-operations'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { isDescendantOrEqualExact } from '../filesystem/local-file-io/filesystem-path-containment'
import {
  LOCAL_READ_OPEN_FLAGS,
  readLocalFileBounded
} from '../filesystem/local-file-io/local-regular-file-read'
import { getCompiledSchema } from '../schema-validation/zod-schema-compilation'
import { sha256Hex } from './artifact-read-store'
import { errorCode } from './contained-profile-directory'

export const ASSESSMENTS_DIR_NAME = 'assessments'
const MAX_CONTAINED_FILE_BYTES = 16 * 1024 * 1024
const SAFE_SEGMENT_RE = /^[A-Za-z0-9._-]+$/

export const persistedOfflineAssessmentSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    stageId: z.string().min(1),
    stageRole: z.enum(['baseline', 'replication', 'candidate_verification']),
    attemptId: z.string().min(1),
    verdict: verdictSchema,
    assessment: assessmentResultSchema,
    narrativeContradictions: z.array(aiInfraNarrativeContradiction)
  })
)

export type PersistedOfflineAssessment = z.infer<typeof persistedOfflineAssessmentSchema>

function sanitizeFileSegment(raw: string): string {
  if (raw !== '.' && raw !== '..' && SAFE_SEGMENT_RE.test(raw) && raw.length <= 96) {
    return raw
  }
  const safe =
    raw
      .replace(/[^A-Za-z0-9._-]+/g, '_')
      .replace(/^\.+/, '')
      .slice(0, 64) || 'item'
  const suffix = sha256Hex(Buffer.from(raw, 'utf8')).slice(0, 12)
  return `${safe}-${suffix}`
}

export function assessmentFileName(stage: string, attemptId: string): string {
  return `${sanitizeFileSegment(stage)}-${sanitizeFileSegment(attemptId)}.json`
}

async function fsyncDirectoryBestEffort(directoryPath: string): Promise<void> {
  if (process.platform === 'win32') {
    return
  }
  const handle = await open(directoryPath, constants.O_RDONLY).catch(() => undefined)
  if (handle) {
    await handle.sync().catch(() => {})
    await handle.close().catch(() => {})
  }
}

export async function readContainedRunFile(
  rootDir: string,
  filePath: string,
  maxBytes = MAX_CONTAINED_FILE_BYTES
): Promise<Uint8Array | null> {
  const resolvedRoot = resolve(rootDir)
  const resolvedFile = resolve(filePath)
  if (!isDescendantOrEqualExact(resolvedFile, resolvedRoot)) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'assessment-store',
      message: 'File path escapes run directory.'
    })
  }
  let stats: Awaited<ReturnType<typeof lstat>>
  try {
    stats = await lstat(resolvedFile)
  } catch (error) {
    if (errorCode(error) === 'ENOENT' || errorCode(error) === 'ENOTDIR') {
      return null
    }
    throw error
  }
  if (stats.isSymbolicLink() || !stats.isFile()) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'assessment-store',
      message: 'File target must be a regular non-symlink file.'
    })
  }
  const [canonicalRoot, canonicalFile] = await Promise.all([
    realpath(resolvedRoot),
    realpath(resolvedFile)
  ])
  if (!isDescendantOrEqualExact(canonicalFile, canonicalRoot)) {
    throw new PublicError('UnsafeArtifactPath', {
      stage: 'assessment-store',
      message: 'Canonical file path escapes run directory.'
    })
  }
  const handle = await open(resolvedFile, LOCAL_READ_OPEN_FLAGS | (constants.O_NOFOLLOW ?? 0))
  try {
    const openStats = await handle.stat()
    if (!openStats.isFile()) {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'assessment-store',
        message: 'Target is not a regular file.'
      })
    }
    return new Uint8Array(await readLocalFileBounded(handle, maxBytes, openStats.size))
  } finally {
    await handle.close()
  }
}

export async function writeAtomicVerifiedBytes(
  filePath: string,
  bytes: Uint8Array,
  rootDir: string,
  options: { readonly immutable?: boolean } = {}
): Promise<{ readonly sha256: string; readonly sizeBytes: number }> {
  const expectedSha256 = sha256Hex(bytes)
  const dir = dirname(filePath)
  await mkdir(dir, { recursive: true, mode: 0o700 })

  if (options.immutable) {
    const existing = await readContainedRunFile(rootDir, filePath)
    if (existing !== null) {
      if (existing.byteLength === bytes.byteLength && sha256Hex(existing) === expectedSha256) {
        return { sha256: expectedSha256, sizeBytes: bytes.byteLength }
      }
      throw new PublicError('RevisionConflict', {
        stage: 'assessment-store',
        message: 'Refusing to overwrite an existing immutable artifact with different content.'
      })
    }
  }

  const tempPath = `${filePath}.${randomUUID()}.tmp`
  let renamed = false
  try {
    const handle = await open(tempPath, 'wx', 0o600)
    try {
      await handle.writeFile(bytes)
      await handle.sync()
    } finally {
      await handle.close()
    }
    await renameFileWithWindowsRetryAsync(tempPath, filePath)
    renamed = true
    await fsyncDirectoryBestEffort(dir)
  } finally {
    if (!renamed) {
      await rm(tempPath, { force: true }).catch(() => {})
    }
  }

  const verified = await readContainedRunFile(rootDir, filePath)
  if (
    verified === null ||
    verified.byteLength !== bytes.byteLength ||
    sha256Hex(verified) !== expectedSha256
  ) {
    throw new PublicError('ExecutionPersistenceError', {
      stage: 'assessment-store',
      message: 'Written artifact failed post-publish SHA-256 verification.'
    })
  }
  return { sha256: expectedSha256, sizeBytes: bytes.byteLength }
}

function parsePersistedAssessment(bytes: Uint8Array): PersistedOfflineAssessment {
  const decoded = canonicalDecode(bytes)
  const parsed = getCompiledSchema(persistedOfflineAssessmentSchema).safeParse(decoded)
  if (!parsed.success) {
    throw new PublicError('RecordIntegrityError', {
      stage: 'assessment-store',
      message: `Persisted offline assessment failed schema validation: ${parsed.error.issues[0]?.message ?? ''}`
    })
  }
  validateAssessment(parsed.data.assessment, sha256Hex)
  return parsed.data
}

export async function writeOfflineAssessment(
  runDir: string,
  record: PersistedOfflineAssessment
): Promise<{ readonly filePath: string; readonly sha256: string }> {
  const validated = getCompiledSchema(persistedOfflineAssessmentSchema).parse(record)
  validateAssessment(validated.assessment, sha256Hex)
  const bytes = canonicalEncode(validated)
  const filePath = join(
    resolve(runDir),
    ASSESSMENTS_DIR_NAME,
    assessmentFileName(validated.stageId, validated.attemptId)
  )
  const { sha256 } = await writeAtomicVerifiedBytes(filePath, bytes, runDir, { immutable: true })
  return { filePath, sha256 }
}

export async function readOfflineAssessment(
  runDir: string,
  stage: string,
  attemptId: string
): Promise<PersistedOfflineAssessment | null> {
  const filePath = join(resolve(runDir), ASSESSMENTS_DIR_NAME, assessmentFileName(stage, attemptId))
  const bytes = await readContainedRunFile(runDir, filePath)
  return bytes === null ? null : parsePersistedAssessment(bytes)
}

export async function listOfflineAssessments(
  runDir: string
): Promise<PersistedOfflineAssessment[]> {
  const assessmentsDir = join(resolve(runDir), ASSESSMENTS_DIR_NAME)
  let entries: Dirent[]
  try {
    const dirStats = await lstat(assessmentsDir)
    if (dirStats.isSymbolicLink() || !dirStats.isDirectory()) {
      throw new PublicError('UnsafeArtifactPath', {
        stage: 'assessment-store',
        message: 'Assessments directory must be a real directory.'
      })
    }
    entries = await readdir(assessmentsDir, { withFileTypes: true })
  } catch (error) {
    if (errorCode(error) === 'ENOENT') {
      return []
    }
    throw error
  }

  const results: PersistedOfflineAssessment[] = []
  for (const entry of entries) {
    if (!entry.name.endsWith('.json') || entry.name.endsWith('.tmp')) {
      continue
    }
    const bytes = await readContainedRunFile(runDir, join(assessmentsDir, entry.name))
    if (bytes !== null) {
      results.push(parsePersistedAssessment(bytes))
    }
  }
  return results.sort((left, right) => {
    const timeOrder = right.assessment.assessedAt.localeCompare(left.assessment.assessedAt)
    if (timeOrder !== 0) {
      return timeOrder
    }
    return (
      left.stageId.localeCompare(right.stageId) || left.attemptId.localeCompare(right.attemptId)
    )
  })
}

export function summarizePersistedAssessment(
  record: PersistedOfflineAssessment
): AiInfraOfflineAssessmentSummary {
  const verdictFor = (claimId: 'F' | 'C' | 'M') =>
    record.assessment.claims.find((claim) => claim.claimId === claimId)?.verdict ?? 'INCONCLUSIVE'
  return {
    stageId: record.stageId,
    stageRole: record.stageRole,
    attemptId: record.attemptId,
    assessmentId: record.assessment.assessmentId,
    protocolDigest: record.assessment.protocolDigest,
    preparedId: record.assessment.preparedRef.preparedId,
    verdict: record.verdict,
    eligibility: record.assessment.eligibility[0]?.status ?? 'unknown',
    claims: {
      F: verdictFor('F'),
      C: verdictFor('C'),
      M: verdictFor('M')
    },
    narrativeContradictions: [...record.narrativeContradictions],
    assessedAt: record.assessment.assessedAt
  }
}

export async function latestOfflineAssessmentSummary(
  runDir: string
): Promise<AiInfraOfflineAssessmentSummary | undefined> {
  const records = await listOfflineAssessments(runDir)
  return records.length > 0 ? summarizePersistedAssessment(records[0]) : undefined
}
