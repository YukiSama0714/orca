import { describe, expect, it } from 'vitest'
import {
  canonicalDecode,
  canonicalDecodeText,
  canonicalEncode,
  canonicalEncodeString,
  CanonicalJsonError,
  isDecimalString,
  isPositiveDecimalString,
  MAX_SAFE_INTEGER,
  parseStrictJsonText,
  projectArtifactRefs
} from '../canonical-json'
import { protocolDigest, PROTOCOL_DIGEST_PROJECTION } from '../benchmark-preparation'
import type { ProtocolV1 } from '../benchmark-contracts'
import { defaultSha256Hex } from '../execution-contract'
import { PUBLIC_ERROR_CODES, PublicError } from '../public-error'
import { combineVerdicts, parseVerdict } from '../run-verdict'

const UTF8 = new TextEncoder()
const SHA_A = 'a'.repeat(64)
const SHA_B = 'b'.repeat(64)

function expectCanonicalStage(fn: () => unknown, expectedStage: string): void {
  let caught: unknown
  try {
    fn()
  } catch (error) {
    caught = error
  }
  expect(caught).toBeInstanceOf(CanonicalJsonError)
  if (caught instanceof CanonicalJsonError) {
    expect(caught.stage).toBe(expectedStage)
  }
}

function makeProtocol(taskParamsRefLocation: string, resourceLocation: string): ProtocolV1 {
  return {
    schemaVersion: 1,
    task: { name: 'vllm-opt', revision: '1' },
    grader: { name: 'vllm-rules', revision: '1' },
    operation: 'evaluate',
    validationScope: 'p0',
    candidateContract: {
      kind: 'folder-tree',
      inputRole: 'candidate',
      formatSchema: { name: 'folder-snapshot', revision: '1' },
      identityRule: { name: 'folder-tree-sha256', revision: '1' },
      entrypoint: 'run.py',
      requiredPaths: ['run.py'],
      allowedContent: {},
      modificationReceiptRequired: false
    },
    workerRecipe: {
      recipeRevision: '1',
      runtimeRole: 'local-runner',
      entrypointKind: 'script',
      entrypoint: 'eval_worker',
      entrypointRevision: '1',
      codeSha256: SHA_A,
      args: ['--candidate'],
      inputRoles: ['candidate'],
      outputs: [
        {
          role: 'grader',
          path: 'outputs/grader.json',
          mediaType: 'application/json',
          formatSchema: { name: 'grader-out', revision: '1' },
          required: true
        }
      ],
      requiredCapabilities: ['local-process-tree']
    },
    inputRequirements: { candidateRole: 'candidate' },
    claimDefinitions: [
      {
        claimId: 'F',
        validationScope: 'p0',
        decisionRule: { name: 'p0-F', revision: '1' },
        requiredChecks: ['format'],
        requiresCompletedMeasurement: false,
        requiresCleanupConfirmed: false
      }
    ],
    metricDefinitions: [],
    requiredEvidence: [
      {
        checkId: 'format',
        checkerRevision: '1',
        allowedProducerKinds: ['harness_capture'],
        subject: 'candidate',
        phase: 'preparing',
        artifactSchema: { name: 'format-proof', revision: '1' },
        matchingRuleRevision: '1',
        allowedControlDomains: ['local-host'],
        forClaims: ['F']
      }
    ],
    taskParameters: {
      threshold: '0.05',
      nestedRef: {
        location: taskParamsRefLocation,
        sha256: SHA_B,
        sizeBytes: 12,
        mediaType: 'application/json'
      }
    },
    baseline: {
      role: 'baseline-data',
      artifact: {
        location: 'baseline/v1.json',
        sha256: SHA_B,
        sizeBytes: 12,
        mediaType: 'application/json'
      },
      formatSchema: { name: 'baseline-v1', revision: '1' },
      requiredFor: ['execute']
    },
    reference: null,
    qualityReference: null,
    sampling: { mode: 'abba_paired', order: ['AB', 'BA'], repetitions: 6 },
    feedbackVisibility: ['format'],
    budgetPolicyRefs: [],
    resources: [
      {
        role: 'worker-code',
        artifact: {
          location: resourceLocation,
          sha256: SHA_A,
          sizeBytes: 10,
          mediaType: 'text/plain'
        },
        formatSchema: { name: 'worker-script', revision: '1' },
        requiredFor: ['prepare', 'execute']
      }
    ],
    displayNotes: 'initial display note'
  }
}

describe('canonical-json (inferrsi-json-v1)', () => {
  it('round-trips deterministically with ASCII key order, escapes, safe int bounds, and UTF-8 scalars', () => {
    const input = {
      z: true,
      a: [null, false, 0, -MAX_SAFE_INTEGER, MAX_SAFE_INTEGER],
      B: 'line1\n\t"quote"\\\u0000\u001f😀中文'
    }
    const encoded = canonicalEncode(input)
    const encodedText = canonicalEncodeString(input)
    expect(encodedText).toBe(
      `{"B":"line1\\n\\t\\"quote\\"\\\\\\u0000\\u001f😀中文","a":[null,false,0,-9007199254740991,9007199254740991],"z":true}`
    )
    expect(canonicalDecode(encoded)).toEqual(input)
    expect(canonicalDecodeText(encodedText)).toEqual(input)
  })

  it('rejects floats, non-finite values, duplicate keys, unsafe ints, lone surrogates, BOM, and non-canonical bytes', () => {
    expectCanonicalStage(() => canonicalEncode(1.5), 'float_token')
    expectCanonicalStage(() => canonicalEncode(-0), 'float_token')
    expectCanonicalStage(() => canonicalEncode(Number.NaN), 'nonfinite_token')
    expectCanonicalStage(() => canonicalEncode(Number.POSITIVE_INFINITY), 'nonfinite_token')
    expectCanonicalStage(() => canonicalEncode(Number.NEGATIVE_INFINITY), 'nonfinite_token')
    expectCanonicalStage(() => canonicalEncode(MAX_SAFE_INTEGER + 1), 'integer_range')
    expectCanonicalStage(() => canonicalEncode(-(MAX_SAFE_INTEGER + 1)), 'integer_range')
    expectCanonicalStage(() => canonicalEncode('\ud800'), 'unicode_scalar')
    expectCanonicalStage(() => canonicalEncode('\udc00'), 'unicode_scalar')
    expectCanonicalStage(() => canonicalEncode({ café: 1 }), 'ascii_key')

    expectCanonicalStage(() => canonicalDecodeText('1.0'), 'float_token')
    expectCanonicalStage(() => canonicalDecodeText('1e2'), 'float_token')
    expectCanonicalStage(() => canonicalDecodeText('NaN'), 'nonfinite_token')
    expectCanonicalStage(() => canonicalDecodeText('Infinity'), 'nonfinite_token')
    expectCanonicalStage(() => canonicalDecodeText('-Infinity'), 'nonfinite_token')
    expectCanonicalStage(() => canonicalDecodeText('{"a":1,"a":2}'), 'duplicate_key')
    expectCanonicalStage(() => canonicalDecodeText('{"a":1,"\\u0061":2}'), 'duplicate_key')
    expectCanonicalStage(
      () => canonicalDecodeText('{"__proto__":1,"__proto__":2}'),
      'duplicate_key'
    )
    expectCanonicalStage(() => canonicalDecodeText('9007199254740992'), 'integer_range')
    expectCanonicalStage(() => canonicalDecodeText('-9007199254740992'), 'integer_range')
    expectCanonicalStage(() => canonicalDecodeText('999999999999999999999999'), 'integer_range')
    expectCanonicalStage(() => canonicalDecodeText('"\\ud800"'), 'unicode_scalar')
    expectCanonicalStage(() => canonicalDecodeText('"\\udc00"'), 'unicode_scalar')
    expectCanonicalStage(() => canonicalDecodeText('"\\ud800a"'), 'unicode_scalar')
    expectCanonicalStage(() => canonicalDecodeText('{"b":1,"a":2}'), 'canonical_bytes')
    expectCanonicalStage(() => canonicalDecodeText('{ "a": 1 }'), 'canonical_bytes')
    expectCanonicalStage(() => canonicalDecodeText('-0'), 'canonical_bytes')
    expectCanonicalStage(
      () => canonicalDecode(new Uint8Array([0xef, 0xbb, 0xbf, 0x7b, 0x7d])),
      'no_bom'
    )
    expectCanonicalStage(() => canonicalDecode(new Uint8Array([0xff, 0xfe])), 'strict_utf8')

    // Whitespace-tolerant strict JSON still rejects duplicates and floats while accepting indentation.
    expect(parseStrictJsonText('{\n  "b": 1,\n  "a": 2\n}')).toEqual({ b: 1, a: 2 })
    expectCanonicalStage(() => parseStrictJsonText('{\n "a": 1,\n "a": 2\n}'), 'duplicate_key')
    expectCanonicalStage(() => parseStrictJsonText('{\n "x": 1.0\n}'), 'float_token')
  })

  it('validates canonical DecimalString forms strictly', () => {
    for (const valid of ['0', '-1', '42', '0.5', '-0.25', '100.001']) {
      expect(isDecimalString(valid)).toBe(true)
    }
    for (const invalid of ['-0', '-0.0', '1.0', '1.50', '01', '+1', '1e3', '.5', '5.', 'NaN', '']) {
      expect(isDecimalString(invalid)).toBe(false)
    }
    expect(isPositiveDecimalString('0')).toBe(false)
    expect(isPositiveDecimalString('-0.1')).toBe(false)
    expect(isPositiveDecimalString('0.0001')).toBe(true)
  })

  it('projects ArtifactRef.location on declared fields only and preserves ref-shaped taskParameters', () => {
    const p1 = makeProtocol('params/ref-a.json', 'workers/eval.py')
    const p2 = makeProtocol('params/ref-a.json', 'relocated/deep/eval.py')
    p2.displayNotes = 'changed display notes'
    if (p2.baseline) {
      p2.baseline.artifact.location = 'moved/baseline.json'
    }
    expect(protocolDigest(p1)).toBe(protocolDigest(p2))

    const p3 = makeProtocol('params/ref-b.json', 'workers/eval.py')
    expect(protocolDigest(p3)).not.toBe(protocolDigest(p1))

    // Aliased object shared between declared ArtifactRef and freeform taskParameters must decouple.
    const sharedRef = {
      location: 'shared/ref.json',
      sha256: SHA_A,
      sizeBytes: 10,
      mediaType: 'text/plain'
    }
    const aliased = makeProtocol('ignored', 'ignored')
    aliased.resources[0].artifact = sharedRef
    aliased.taskParameters = { aliasedRef: sharedRef }
    const projected = projectArtifactRefs(aliased, PROTOCOL_DIGEST_PROJECTION)
    expect(projected).toMatchObject({
      resources: [{ artifact: { sha256: SHA_A, sizeBytes: 10, mediaType: 'text/plain' } }],
      taskParameters: {
        aliasedRef: {
          location: 'shared/ref.json',
          sha256: SHA_A,
          sizeBytes: 10,
          mediaType: 'text/plain'
        }
      }
    })
    const serialized = canonicalEncodeString(projected)
    expect(serialized).toContain('"location":"shared/ref.json"')
    expect(sharedRef.location).toBe('shared/ref.json')
  })

  it('verifies pure-TS sha256 vectors, verdict precedence, and closed 19 PublicError codes', () => {
    expect(defaultSha256Hex(UTF8.encode(''))).toBe(
      'e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855'
    )
    expect(defaultSha256Hex(UTF8.encode('abc'))).toBe(
      'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'
    )
    expect(parseVerdict('pass')).toBe('PASS')
    expect(parseVerdict('Fail')).toBe('FAIL')
    expect(parseVerdict('INCONCLUSIVE')).toBe('INCONCLUSIVE')
    expect(() => parseVerdict('MAYBE')).toThrow()
    expect(combineVerdicts(['PASS', 'FAIL', 'INCONCLUSIVE'])).toBe('INCONCLUSIVE')
    expect(combineVerdicts(['PASS', 'FAIL'])).toBe('FAIL')
    expect(combineVerdicts(['PASS', 'PASS'])).toBe('PASS')
    expect(combineVerdicts([])).toBe('INCONCLUSIVE')

    expect(PUBLIC_ERROR_CODES).toHaveLength(19)
    const err = new PublicError('RecoveryRequired', {
      stage: 'execute',
      message: 'Unconfirmed cleanup',
      attemptId: 'attempt-1',
      started: true
    })
    expect(err.toJSON()).toEqual({
      code: 'RecoveryRequired',
      stage: 'execute',
      attemptId: 'attempt-1',
      started: true,
      latestRecordRef: null,
      partialRecord: null,
      retainedRefs: [],
      fieldErrors: [],
      message: 'Unconfirmed cleanup'
    })
  })
})
