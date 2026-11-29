import { z } from 'zod'
import { sha256 } from '../hashing/sha256'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import { isDecimalString, isNonNegativeDecimalString, MAX_SAFE_INTEGER } from './canonical-json'
import { isArtifactReadErrorCode, type ArtifactReadErrorCode } from './public-error'

export const CONTRACT_ID_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,255}$/
export const SHA256_HEX_PATTERN = /^[a-f0-9]{64}$/
export const SHA256_DIGEST_PATTERN = /^sha256:[a-f0-9]{64}$/
export const UTC_TIMESTAMP_PATTERN =
  /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,9})?Z$/

export type Sha256HexFn = (bytes: Uint8Array) => string

export function defaultSha256Hex(bytes: Uint8Array): string {
  return Array.from(sha256(bytes), (byte) => byte.toString(16).padStart(2, '0')).join('')
}

export function isContractId(value: unknown): value is string {
  return typeof value === 'string' && CONTRACT_ID_PATTERN.test(value)
}

export function isSha256Hex(value: unknown): value is string {
  return typeof value === 'string' && SHA256_HEX_PATTERN.test(value)
}

export function isSha256Digest(value: unknown): value is string {
  return typeof value === 'string' && SHA256_DIGEST_PATTERN.test(value)
}

export function isValidArtifactLocation(location: unknown): location is string {
  if (
    typeof location !== 'string' ||
    location.length === 0 ||
    location.includes('\\') ||
    location.includes(':') ||
    location.startsWith('/')
  ) {
    return false
  }
  for (let i = 0; i < location.length; i += 1) {
    const code = location.charCodeAt(i)
    if (code < 0x20 || code === 0x7f) {
      return false
    }
  }
  return location.split('/').every((part) => part !== '' && part !== '.' && part !== '..')
}

export function isUtcTimestamp(value: unknown): value is string {
  const match = typeof value === 'string' ? UTC_TIMESTAMP_PATTERN.exec(value) : null
  if (!match) {
    return false
  }
  const [year, month, day, hour, minute, second] = match.slice(1).map(Number)
  const date = new Date(Date.UTC(year, month - 1, day, hour, minute, second))
  return (
    date.getUTCFullYear() === year &&
    date.getUTCMonth() === month - 1 &&
    date.getUTCDate() === day &&
    date.getUTCHours() === hour &&
    date.getUTCMinutes() === minute &&
    date.getUTCSeconds() === second
  )
}

export const contractIdSchema = lazyZodSchema(() => z.string().regex(CONTRACT_ID_PATTERN))
export const sha256HexSchema = lazyZodSchema(() => z.string().regex(SHA256_HEX_PATTERN))
export const sha256DigestSchema = lazyZodSchema(() => z.string().regex(SHA256_DIGEST_PATTERN))
export const utcTimestampSchema = lazyZodSchema(() =>
  z.string().refine(isUtcTimestamp, 'Invalid UTC timestamp')
)
export const decimalStringSchema = lazyZodSchema(() =>
  z.string().refine(isDecimalString, 'Invalid canonical DecimalString')
)
export const nonNegativeDecimalStringSchema = lazyZodSchema(() =>
  z
    .string()
    .refine(
      (value) => isNonNegativeDecimalString(value) && Number.isFinite(Number(value)),
      'Invalid finite nonnegative DecimalString'
    )
)

export const artifactRefSchema = lazyZodSchema(() =>
  z.strictObject({
    location: z.string().refine(isValidArtifactLocation, 'Invalid logical artifact location'),
    sha256: sha256HexSchema,
    sizeBytes: z.number().int().min(0).max(MAX_SAFE_INTEGER),
    mediaType: z.string().min(1)
  })
)
export type ArtifactRef = z.infer<typeof artifactRefSchema>

export const definitionRefSchema = lazyZodSchema(() =>
  z.strictObject({ name: contractIdSchema, revision: contractIdSchema })
)
export type DefinitionRef = z.infer<typeof definitionRefSchema>

export type ArtifactReadResult =
  | { readonly ok: true; readonly bytes: Uint8Array }
  | { readonly ok: false; readonly code: ArtifactReadErrorCode; readonly message: string }

export type ArtifactReadPort = {
  open(ref: ArtifactRef): Promise<ArtifactReadResult>
}

export async function readVerifiedArtifact(
  port: ArtifactReadPort,
  ref: ArtifactRef,
  sha256Hex: Sha256HexFn = defaultSha256Hex
): Promise<ArtifactReadResult> {
  if (!artifactRefSchema.safeParse(ref).success) {
    return { ok: false, code: 'UnsafeArtifactPath', message: 'Invalid artifact reference metadata' }
  }
  let opened: ArtifactReadResult
  try {
    opened = await port.open({ ...ref })
  } catch (error) {
    if (
      error &&
      typeof error === 'object' &&
      'code' in error &&
      isArtifactReadErrorCode(error.code)
    ) {
      return {
        ok: false,
        code: error.code,
        message: error instanceof Error ? error.message : String(error)
      }
    }
    throw error
  }
  if (!opened.ok) {
    return opened
  }
  if (opened.bytes.byteLength !== ref.sizeBytes || sha256Hex(opened.bytes) !== ref.sha256) {
    return {
      ok: false,
      code: 'ArtifactIntegrityError',
      message: `Artifact bytes mismatch for ${ref.location}`
    }
  }
  return opened
}
