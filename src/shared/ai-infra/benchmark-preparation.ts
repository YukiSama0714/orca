import {
  canonicalDecode,
  canonicalEncode,
  canonicalEncodeString,
  CanonicalJsonError,
  projectArtifactRefs,
  stripArtifactLocation,
  type ArtifactRefProjectionSpec
} from './canonical-json'
import {
  defaultSha256Hex,
  isContractId,
  readVerifiedArtifact,
  type ArtifactReadPort,
  type Sha256HexFn
} from './execution-contract'
import {
  preparedEvaluationSchema,
  prepareRequestSchema,
  protocolV1Schema,
  type PreparedEvaluation,
  type PrepareRequest,
  type ProtocolResource,
  type ProtocolV1
} from './benchmark-contracts'
import { PublicError, type PublicErrorCode, type PublicErrorShape } from './public-error'

export const PROTOCOL_DIGEST_PROJECTION: ArtifactRefProjectionSpec = {
  excludeTopLevelFields: ['displayNotes'],
  artifactRefPaths: [
    ['resources', '*', 'artifact'],
    ['baseline', 'artifact'],
    ['reference', 'artifact'],
    ['qualityReference', 'artifact']
  ]
}

export const PREPARED_ID_PROJECTION: ArtifactRefProjectionSpec = {
  excludeTopLevelFields: ['preparedId', 'createdAt', 'displayNotes'],
  artifactRefPaths: [['protocol'], ['resources', '*', 'artifact']]
}

export type PrepareEvaluationOptions = {
  readonly protocol: ProtocolV1
  readonly request?: PrepareRequest
  readonly workerRole: string
  readonly artifactPort: ArtifactReadPort
  readonly sha256Hex?: Sha256HexFn
  readonly createdAt?: string | null
  readonly protocolLocation?: string
}

export type PrepareEvaluationResult =
  | {
      readonly ok: true
      readonly prepared: PreparedEvaluation
      readonly protocolBytes: Uint8Array
    }
  | { readonly ok: false; readonly error: PublicErrorShape }

function failPrepare(code: PublicErrorCode, message: string): never {
  throw new PublicError(code, { stage: 'prepare', message })
}
const eqCanonical = (left: unknown, right: unknown): boolean =>
  canonicalEncodeString(left) === canonicalEncodeString(right)
const compareAscii = (left: string, right: string): number =>
  left < right ? -1 : left > right ? 1 : 0
const projectResource = (resource: ProtocolResource): object => ({
  ...resource,
  artifact: stripArtifactLocation(resource.artifact)
})

function assertSchemaVersion1(value: unknown, label: string): void {
  if (
    typeof value === 'object' &&
    value !== null &&
    'schemaVersion' in value &&
    value.schemaVersion !== 1
  ) {
    failPrepare('UnsupportedSchema', `Unsupported ${label} schemaVersion`)
  }
}

function assertExpectedCandidateFormat(
  expected: PreparedEvaluation['expectedCandidate'],
  contract: ProtocolV1['candidateContract']
): void {
  if (expected !== null && !eqCanonical(expected.formatSchema, contract.formatSchema)) {
    failPrepare('InvalidRequest', 'Expected candidate format differs from frozen contract')
  }
}

export function collectResourceClosure(protocol: ProtocolV1): ProtocolResource[] {
  const extras = [protocol.baseline, protocol.reference, protocol.qualityReference].filter(
    (item): item is ProtocolResource => item !== null
  )
  const resources = [...protocol.resources, ...extras]
  if (new Set(resources.map((item) => item.role)).size !== resources.length) {
    failPrepare('InvalidRequest', 'Resource roles must be unique across closure')
  }
  return resources.sort((left, right) => compareAscii(left.role, right.role))
}

function assertValidProtocol(protocol: unknown): ProtocolV1 {
  assertSchemaVersion1(protocol, 'protocol')
  const parsed = protocolV1Schema.safeParse(protocol)
  if (!parsed.success) {
    failPrepare('InvalidRequest', `Invalid ProtocolV1: ${parsed.error.issues[0]?.message ?? ''}`)
  }
  canonicalEncode(parsed.data)
  collectResourceClosure(parsed.data)
  const claimKeys = new Set<string>()
  for (const claim of parsed.data.claimDefinitions) {
    const key = `${claim.claimId}:${claim.validationScope}`
    if (claimKeys.has(key)) {
      failPrepare('InvalidRequest', `Duplicate claim definition: ${key}`)
    }
    claimKeys.add(key)
    for (const checkId of claim.requiredChecks) {
      const covered = parsed.data.requiredEvidence.some(
        (rule) => rule.checkId === checkId && rule.forClaims.includes(claim.claimId)
      )
      if (!covered) {
        failPrepare(
          'InvalidRequest',
          `Claim ${claim.claimId} references missing evidence rule: ${checkId}`
        )
      }
    }
  }
  return parsed.data
}

function assertValidPreparedSelf(prepared: unknown, sha256Hex: Sha256HexFn): PreparedEvaluation {
  assertSchemaVersion1(prepared, 'prepared')
  const parsed = preparedEvaluationSchema.safeParse(prepared)
  if (!parsed.success) {
    failPrepare(
      'InvalidRequest',
      `Invalid PreparedEvaluation: ${parsed.error.issues[0]?.message ?? ''}`
    )
  }
  canonicalEncode(parsed.data)
  const roles = parsed.data.resources.map((item) => item.role)
  const sorted = [...new Set(roles)].sort(compareAscii)
  if (roles.length !== sorted.length || roles.some((role, idx) => role !== sorted[idx])) {
    failPrepare('InvalidRequest', 'Prepared resource closure must be sorted by unique role')
  }
  assertExpectedCandidateFormat(parsed.data.expectedCandidate, parsed.data.candidateContract)
  if (parsed.data.preparedId !== preparedId(parsed.data, sha256Hex)) {
    failPrepare('IdentityMismatch', 'Prepared identity does not match its content')
  }
  return parsed.data
}

export function protocolDigest(
  protocol: ProtocolV1,
  sha256Hex: Sha256HexFn = defaultSha256Hex
): string {
  const valid = assertValidProtocol(protocol)
  return `sha256:${sha256Hex(canonicalEncode(projectArtifactRefs(valid, PROTOCOL_DIGEST_PROJECTION)))}`
}

export function preparedId(
  prepared: PreparedEvaluation,
  sha256Hex: Sha256HexFn = defaultSha256Hex
): string {
  const parsed = preparedEvaluationSchema.safeParse(prepared)
  if (!parsed.success) {
    failPrepare('InvalidRequest', 'Malformed PreparedEvaluation for identity projection')
  }
  return `sha256:${sha256Hex(canonicalEncode(projectArtifactRefs(parsed.data, PREPARED_ID_PROJECTION)))}`
}

export function validatePrepared(
  prepared: PreparedEvaluation,
  protocolBytes: Uint8Array,
  sha256Hex: Sha256HexFn = defaultSha256Hex
): void {
  const validPrepared = assertValidPreparedSelf(prepared, sha256Hex)
  let rawProtocol: unknown
  try {
    rawProtocol = canonicalDecode(protocolBytes)
  } catch {
    failPrepare('InvalidRequest', 'Protocol bytes are not canonical inferrsi-json-v1')
  }
  const protocol = assertValidProtocol(rawProtocol)
  const ref = validPrepared.protocol
  const matches =
    ref.sha256 === sha256Hex(protocolBytes) &&
    ref.sizeBytes === protocolBytes.byteLength &&
    ref.mediaType === 'application/json' &&
    validPrepared.protocolDigest === protocolDigest(protocol, sha256Hex) &&
    eqCanonical(validPrepared.task, protocol.task) &&
    eqCanonical(validPrepared.grader, protocol.grader) &&
    validPrepared.operation === protocol.operation &&
    validPrepared.validationScope === protocol.validationScope &&
    eqCanonical(validPrepared.candidateContract, protocol.candidateContract) &&
    eqCanonical(validPrepared.requiredEvidence, protocol.requiredEvidence) &&
    eqCanonical(validPrepared.recipe, protocol.workerRecipe) &&
    eqCanonical(
      validPrepared.resources.map(projectResource),
      collectResourceClosure(protocol).map(projectResource)
    )
  if (!matches) {
    failPrepare('IdentityMismatch', 'Prepared evaluation disagrees with its frozen protocol')
  }
}

function mergeRequestIntoProtocol(protocol: ProtocolV1, request: PrepareRequest): ProtocolV1 {
  const parsed = prepareRequestSchema.safeParse(request)
  if (!parsed.success) {
    failPrepare('InvalidRequest', 'Malformed prepare request')
  }
  const req = parsed.data
  canonicalEncode(req)
  if (!eqCanonical(req.task, protocol.task)) {
    failPrepare('UnsupportedRuleVersion', 'Prepare request task differs from frozen protocol')
  }
  if (req.operation !== protocol.operation || req.validationScope !== protocol.validationScope) {
    failPrepare('UnsupportedOperation', 'Prepare request operation or scope is unsupported')
  }
  assertExpectedCandidateFormat(req.expectedCandidate, protocol.candidateContract)
  const direct = new Map(protocol.resources.map((item) => [item.role, structuredClone(item)]))
  const allRoles = new Map(collectResourceClosure(protocol).map((item) => [item.role, item]))
  const seenPins = new Set<string>()
  for (const pin of req.inputPins) {
    if (seenPins.has(pin.role)) {
      failPrepare('InvalidRequest', `Duplicate input pin role: ${pin.role}`)
    }
    seenPins.add(pin.role)
    if (allRoles.has(pin.role)) {
      const directMatch = direct.get(pin.role)
      if (
        directMatch === undefined ||
        !eqCanonical(projectResource(pin), projectResource(directMatch))
      ) {
        failPrepare('IdentityMismatch', `Input pin conflicts with frozen resource: ${pin.role}`)
      }
    }
    direct.set(pin.role, structuredClone(pin))
  }
  return {
    ...structuredClone(protocol),
    taskParameters: structuredClone(req.taskParameters),
    budgetPolicyRefs: structuredClone(req.budgetPolicyRefs),
    resources: [...direct.values()].sort((left, right) => compareAscii(left.role, right.role))
  }
}

export async function prepareEvaluation(
  options: PrepareEvaluationOptions
): Promise<PrepareEvaluationResult> {
  const sha256Hex = options.sha256Hex ?? defaultSha256Hex
  try {
    if (!isContractId(options.workerRole)) {
      failPrepare('InvalidRequest', 'Invalid workerRole identifier')
    }
    const base = assertValidProtocol(options.protocol)
    const merged = options.request
      ? assertValidProtocol(mergeRequestIntoProtocol(base, options.request))
      : base
    const closure = collectResourceClosure(merged)
    const worker = closure.find((item) => item.role === options.workerRole)
    if (worker === undefined || worker.artifact.sha256 !== merged.workerRecipe.codeSha256) {
      failPrepare('IdentityMismatch', 'Worker recipe codeSha256 must match retained worker bytes')
    }
    for (const resource of closure) {
      const read = await readVerifiedArtifact(options.artifactPort, resource.artifact, sha256Hex)
      if (!read.ok) {
        failPrepare(read.code, read.message)
      }
    }
    const protocolBytes = canonicalEncode(merged)
    const draft: PreparedEvaluation = {
      schemaVersion: 1,
      preparedId: `sha256:${'0'.repeat(64)}`,
      task: structuredClone(merged.task),
      grader: structuredClone(merged.grader),
      operation: merged.operation,
      validationScope: merged.validationScope,
      protocol: {
        location: options.protocolLocation ?? 'benchmark/protocol.json',
        sha256: sha256Hex(protocolBytes),
        sizeBytes: protocolBytes.byteLength,
        mediaType: 'application/json'
      },
      protocolDigest: protocolDigest(merged, sha256Hex),
      candidateContract: structuredClone(merged.candidateContract),
      expectedCandidate: options.request?.expectedCandidate
        ? structuredClone(options.request.expectedCandidate)
        : null,
      requiredEvidence: structuredClone(merged.requiredEvidence),
      recipe: structuredClone(merged.workerRecipe),
      resources: structuredClone(closure),
      createdAt: options.createdAt ?? null,
      displayNotes: ''
    }
    const prepared: PreparedEvaluation = { ...draft, preparedId: preparedId(draft, sha256Hex) }
    validatePrepared(prepared, protocolBytes, sha256Hex)
    return { ok: true, prepared, protocolBytes }
  } catch (error) {
    if (error instanceof PublicError || error instanceof CanonicalJsonError) {
      const pub =
        error instanceof PublicError
          ? error
          : new PublicError('InvalidRequest', { stage: 'prepare', message: error.message })
      return { ok: false, error: pub.toJSON() }
    }
    throw error
  }
}
