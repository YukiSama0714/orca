export const MAX_SAFE_INTEGER = 9007199254740991

export type CanonicalJsonPrimitive = null | boolean | number | string
export type CanonicalJsonObject = { [key: string]: CanonicalJsonValue }
export type CanonicalJsonValue = CanonicalJsonPrimitive | CanonicalJsonValue[] | CanonicalJsonObject

export type CanonicalErrorStage =
  | 'ascii_key'
  | 'integer_range'
  | 'float_token'
  | 'nonfinite_token'
  | 'unsupported_type'
  | 'unicode_scalar'
  | 'no_bom'
  | 'strict_utf8'
  | 'json_syntax'
  | 'duplicate_key'
  | 'canonical_bytes'

export class CanonicalJsonError extends Error {
  readonly stage: CanonicalErrorStage

  constructor(stage: CanonicalErrorStage, message: string) {
    super(`${stage}: ${message}`)
    this.name = 'CanonicalJsonError'
    this.stage = stage
  }
}

export const LONE_SURROGATE_RE =
  /(?:^|[^\ud800-\udbff])[\udc00-\udfff]|[\ud800-\udbff](?![\udc00-\udfff])/
export const MAX_JSON_NESTING_DEPTH = 128

const WS_RE = /[ \t\n\r]*/y
const NUM_RE = /-?(?:0|[1-9]\d*)(?:\.\d+)?(?:[eE][+-]?\d+)?/y
const MAX_SAFE_DIGITS = String(MAX_SAFE_INTEGER)
const UTF8_DECODER = new TextDecoder('utf-8', { fatal: true })

export function assertAsciiKey(key: string): void {
  for (let i = 0; i < key.length; i += 1) {
    if (key.charCodeAt(i) > 0x7f) {
      throw new CanonicalJsonError('ascii_key', `object keys must be ASCII strings: ${key}`)
    }
  }
}

export function decodeStrictUtf8(data: Uint8Array): string {
  if (data.length >= 3 && data[0] === 0xef && data[1] === 0xbb && data[2] === 0xbf) {
    throw new CanonicalJsonError('no_bom', 'fixed bytes must not start with a BOM')
  }
  try {
    return UTF8_DECODER.decode(data)
  } catch {
    throw new CanonicalJsonError('strict_utf8', 'invalid UTF-8')
  }
}

export function validateStrictJsonText(text: string): void {
  if (LONE_SURROGATE_RE.test(text)) {
    throw new CanonicalJsonError('unicode_scalar', 'lone surrogate in JSON text')
  }
  let pos = 0
  const skipWs = (): void => {
    WS_RE.lastIndex = pos
    WS_RE.exec(text)
    pos = WS_RE.lastIndex
  }
  const scanString = (): string => {
    const start = pos
    pos += 1
    while (pos < text.length) {
      if (text[pos] === '\\') {
        pos += 2
        continue
      }
      if (text[pos] === '"') {
        pos += 1
        let decoded: unknown
        try {
          decoded = JSON.parse(text.slice(start, pos))
        } catch {
          throw new CanonicalJsonError('json_syntax', `invalid string at ${start}`)
        }
        if (typeof decoded !== 'string' || LONE_SURROGATE_RE.test(decoded)) {
          throw new CanonicalJsonError('unicode_scalar', 'lone surrogate in string')
        }
        return decoded
      }
      pos += 1
    }
    throw new CanonicalJsonError('json_syntax', 'unterminated string')
  }
  const scanNumber = (): void => {
    NUM_RE.lastIndex = pos
    const match = NUM_RE.exec(text)
    if (!match) {
      throw new CanonicalJsonError('json_syntax', `invalid number at ${pos}`)
    }
    const token = match[0]
    pos = NUM_RE.lastIndex
    if (text[pos] !== undefined && /[0-9.eE]/.test(text[pos])) {
      throw new CanonicalJsonError('json_syntax', `malformed number near ${token}`)
    }
    if (token.includes('.') || token.includes('e') || token.includes('E')) {
      throw new CanonicalJsonError('float_token', `floating-point token ${token}`)
    }
    const unsigned = token.startsWith('-') ? token.slice(1) : token
    if (
      unsigned.length > MAX_SAFE_DIGITS.length ||
      (unsigned.length === MAX_SAFE_DIGITS.length && unsigned > MAX_SAFE_DIGITS)
    ) {
      throw new CanonicalJsonError('integer_range', `integer outside safe range: ${token}`)
    }
  }
  const scanValue = (depth: number): void => {
    skipWs()
    if (depth > MAX_JSON_NESTING_DEPTH || pos >= text.length) {
      throw new CanonicalJsonError('json_syntax', 'invalid JSON structure or unexpected end')
    }
    const ch = text[pos]
    if (ch === '{') {
      pos += 1
      skipWs()
      if (text[pos] === '}') {
        pos += 1
        return
      }
      const seen = new Set<string>()
      while (pos < text.length) {
        skipWs()
        if (text[pos] !== '"') {
          throw new CanonicalJsonError('json_syntax', `expected key at ${pos}`)
        }
        const key = scanString()
        assertAsciiKey(key)
        if (seen.has(key)) {
          throw new CanonicalJsonError('duplicate_key', `duplicate key ${key}`)
        }
        seen.add(key)
        skipWs()
        if (text[pos++] !== ':') {
          throw new CanonicalJsonError('json_syntax', `expected ':' at ${pos - 1}`)
        }
        scanValue(depth + 1)
        skipWs()
        const sep = text[pos++]
        if (sep === '}') {
          return
        }
        if (sep !== ',') {
          throw new CanonicalJsonError('json_syntax', `expected ',' or '}' at ${pos - 1}`)
        }
      }
      throw new CanonicalJsonError('json_syntax', 'unterminated object')
    }
    if (ch === '[') {
      pos += 1
      skipWs()
      if (text[pos] === ']') {
        pos += 1
        return
      }
      while (pos < text.length) {
        scanValue(depth + 1)
        skipWs()
        const sep = text[pos++]
        if (sep === ']') {
          return
        }
        if (sep !== ',') {
          throw new CanonicalJsonError('json_syntax', `expected ',' or ']' at ${pos - 1}`)
        }
      }
      throw new CanonicalJsonError('json_syntax', 'unterminated array')
    }
    if (ch === '"') {
      scanString()
      return
    }
    if (ch === 't' || ch === 'f' || ch === 'n') {
      const lit = ch === 't' ? 'true' : ch === 'f' ? 'false' : 'null'
      if (!text.startsWith(lit, pos)) {
        throw new CanonicalJsonError('json_syntax', `expected ${lit} at ${pos}`)
      }
      pos += lit.length
      return
    }
    if (
      text.startsWith('NaN', pos) ||
      text.startsWith('Infinity', pos) ||
      text.startsWith('-Infinity', pos)
    ) {
      throw new CanonicalJsonError('nonfinite_token', 'non-finite JSON token')
    }
    if (ch === '-' || (ch >= '0' && ch <= '9')) {
      scanNumber()
      return
    }
    throw new CanonicalJsonError('json_syntax', `unexpected character ${ch} at ${pos}`)
  }
  scanValue(0)
  skipWs()
  if (pos !== text.length) {
    throw new CanonicalJsonError('json_syntax', `unexpected trailing token at ${pos}`)
  }
}
