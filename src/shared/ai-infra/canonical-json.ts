import {
  assertAsciiKey,
  CanonicalJsonError,
  decodeStrictUtf8,
  LONE_SURROGATE_RE,
  MAX_JSON_NESTING_DEPTH,
  validateStrictJsonText,
  type CanonicalJsonObject,
  type CanonicalJsonValue
} from './strict-json-scanner'

export {
  CanonicalJsonError,
  MAX_SAFE_INTEGER,
  type CanonicalErrorStage,
  type CanonicalJsonObject,
  type CanonicalJsonPrimitive,
  type CanonicalJsonValue
} from './strict-json-scanner'

export type DecimalString = string

// '*' traverses every element of an array segment; any other string names an object key.
export type ProjectionPathSegment = string

export type ArtifactRefProjectionSpec = {
  readonly excludeTopLevelFields?: readonly string[]
  readonly artifactRefPaths: readonly (readonly ProjectionPathSegment[])[]
}

const DECIMAL_PATTERN = /^(?:0|-?[1-9]\d*|-?(?:0|[1-9]\d*)\.\d*[1-9])$/
const UTF8_ENCODER = new TextEncoder()

const SHORT_ESCAPES: Record<number, string> = {
  0x22: '\\"',
  0x5c: '\\\\',
  0x08: '\\b',
  0x09: '\\t',
  0x0a: '\\n',
  0x0c: '\\f',
  0x0d: '\\r'
}

export function isDecimalString(value: unknown): value is DecimalString {
  return typeof value === 'string' && DECIMAL_PATTERN.test(value)
}

export function isNonNegativeDecimalString(value: unknown): value is DecimalString {
  return isDecimalString(value) && !value.startsWith('-')
}

export function isPositiveDecimalString(value: unknown): value is DecimalString {
  return isDecimalString(value) && value !== '0' && !value.startsWith('-')
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) {
    return false
  }
  const proto: unknown = Object.getPrototypeOf(value)
  return proto === Object.prototype || proto === null
}

function escapeCanonicalString(value: string): string {
  if (LONE_SURROGATE_RE.test(value)) {
    throw new CanonicalJsonError('unicode_scalar', 'lone surrogates are not Unicode scalars')
  }
  let out = '"'
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i)
    const short = SHORT_ESCAPES[code]
    out += short ?? (code < 0x20 ? `\\u${code.toString(16).padStart(4, '0')}` : value[i])
  }
  return `${out}"`
}

function encodeParts(value: unknown, out: string[], active: WeakSet<object>, depth: number): void {
  if (depth > MAX_JSON_NESTING_DEPTH) {
    throw new CanonicalJsonError('unsupported_type', 'maximum nesting depth exceeded')
  }
  if (value === null || typeof value === 'boolean') {
    out.push(String(value))
    return
  }
  if (typeof value === 'number') {
    if (!Number.isFinite(value)) {
      throw new CanonicalJsonError('nonfinite_token', 'non-finite numbers are rejected')
    }
    if (!Number.isInteger(value) || Object.is(value, -0)) {
      throw new CanonicalJsonError('float_token', 'non-integer numbers require DecimalString')
    }
    if (!Number.isSafeInteger(value)) {
      throw new CanonicalJsonError('integer_range', `integer outside safe range: ${value}`)
    }
    out.push(String(value))
    return
  }
  if (typeof value === 'string') {
    out.push(escapeCanonicalString(value))
    return
  }
  if (Array.isArray(value)) {
    if (active.has(value)) {
      throw new CanonicalJsonError('unsupported_type', 'cyclic array cannot be encoded')
    }
    active.add(value)
    out.push('[')
    for (let i = 0; i < value.length; i += 1) {
      if (i > 0) {
        out.push(',')
      }
      encodeParts(value[i], out, active, depth + 1)
    }
    out.push(']')
    active.delete(value)
    return
  }
  if (isPlainObject(value)) {
    if (active.has(value)) {
      throw new CanonicalJsonError('unsupported_type', 'cyclic object cannot be encoded')
    }
    const keys = Object.keys(value)
    keys.forEach(assertAsciiKey)
    keys.sort((left, right) => (left < right ? -1 : left > right ? 1 : 0))
    active.add(value)
    out.push('{')
    for (let i = 0; i < keys.length; i += 1) {
      if (i > 0) {
        out.push(',')
      }
      out.push(escapeCanonicalString(keys[i]), ':')
      encodeParts(value[keys[i]], out, active, depth + 1)
    }
    out.push('}')
    active.delete(value)
    return
  }
  throw new CanonicalJsonError('unsupported_type', `unsupported value type ${typeof value}`)
}

export function isCanonicalJsonObject(value: unknown): value is CanonicalJsonObject {
  if (!isPlainObject(value)) {
    return false
  }
  try {
    canonicalEncode(value)
    return true
  } catch {
    return false
  }
}

export function canonicalEncodeString(value: unknown): string {
  const out: string[] = []
  encodeParts(value, out, new WeakSet(), 0)
  return out.join('')
}

export function canonicalEncode(value: unknown): Uint8Array {
  return UTF8_ENCODER.encode(canonicalEncodeString(value))
}

export function parseStrictJsonText(text: string): CanonicalJsonValue {
  if (text.startsWith('\ufeff')) {
    throw new CanonicalJsonError('no_bom', 'fixed text must not start with a BOM')
  }
  validateStrictJsonText(text)
  const parsed: CanonicalJsonValue = JSON.parse(text, (_key, val: unknown) =>
    Object.is(val, -0) ? 0 : val
  )
  return parsed
}

export function parseStrictJsonBytes(data: Uint8Array): CanonicalJsonValue {
  return parseStrictJsonText(decodeStrictUtf8(data))
}

export function canonicalDecode(data: Uint8Array): CanonicalJsonValue {
  const value = parseStrictJsonText(decodeStrictUtf8(data))
  const reencoded = canonicalEncode(value)
  if (reencoded.length !== data.length || reencoded.some((byte, idx) => byte !== data[idx])) {
    throw new CanonicalJsonError('canonical_bytes', 'bytes differ from their canonical re-encoding')
  }
  return value
}

export function canonicalDecodeText(text: string): CanonicalJsonValue {
  const value = parseStrictJsonText(text)
  if (canonicalEncodeString(value) !== text) {
    throw new CanonicalJsonError('canonical_bytes', 'text differs from its canonical re-encoding')
  }
  return value
}

export function stripArtifactLocation<T extends { location: string }>(ref: T): Omit<T, 'location'> {
  const { location: _removed, ...rest } = ref
  return rest
}

function stripLocationAtPath(
  target: CanonicalJsonValue,
  path: readonly ProjectionPathSegment[],
  index: number
): void {
  if (target === null || typeof target !== 'object') {
    return
  }
  if (index === path.length) {
    if (!Array.isArray(target) && Object.hasOwn(target, 'location')) {
      delete target.location
    }
    return
  }
  const segment = path[index]
  if (segment === '*') {
    if (Array.isArray(target)) {
      target.forEach((item) => stripLocationAtPath(item, path, index + 1))
    }
    return
  }
  if (!Array.isArray(target) && Object.hasOwn(target, segment)) {
    stripLocationAtPath(target[segment], path, index + 1)
  }
}

export function projectArtifactRefs(
  value: unknown,
  spec: ArtifactRefProjectionSpec
): CanonicalJsonValue {
  // Round-trip breaks object aliasing so repeated references project independently.
  const cloned = canonicalDecode(canonicalEncode(value))
  if (cloned !== null && typeof cloned === 'object' && !Array.isArray(cloned)) {
    for (const field of spec.excludeTopLevelFields ?? []) {
      delete cloned[field]
    }
  }
  spec.artifactRefPaths.forEach((path) => stripLocationAtPath(cloned, path, 0))
  return cloned
}
