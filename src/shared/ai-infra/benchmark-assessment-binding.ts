import {
  canonicalEncode,
  canonicalEncodeString,
  projectArtifactRefs,
  type ArtifactRefProjectionSpec
} from './canonical-json'
import {
  defaultSha256Hex,
  evidenceInputSchema,
  readVerifiedArtifact,
  type ArtifactReadPort,
  type ArtifactRef,
  type EvidenceInput,
  type ExecutionRecordPayload,
  type Sha256HexFn
} from './execution-contract'
import {
  assessmentResultSchema,
  preparedEvaluationSchema,
  type AssessmentResult,
  type PreparedEvaluation
} from './benchmark-contracts'
import { preparedId } from './benchmark-preparation'
import { PublicError, type PublicErrorCode } from './public-error'

export const ASSESSMENT_ID_PROJECTION: ArtifactRefProjectionSpec = {
  excludeTopLevelFields: ['assessmentId', 'assessedAt'],
  artifactRefPaths: [
    ['preparedRef', 'artifact'],
    ['recordRef', 'artifact'],
    ['derivedFrom', '*', 'artifact'],
    ['comparison', '*', 'against', 'artifact'],
    ['supersedes', 'artifact'],
    ['evidenceArtifacts', '*'],
    ['claims', '*', 'evidence', '*'],
    ['metrics', '*', 'rawSamples', '*'],
    ['candidate', 'contextRefs', '*']
  ]
}

export function failAssess(code: PublicErrorCode, message: string): never {
  throw new PublicError(code, {
    stage: code === 'IdentityMismatch' ? 'assessment_binding' : 'assess',
    message
  })
}

export function assessmentId(
  result: AssessmentResult,
  sha256Hex: Sha256HexFn = defaultSha256Hex
): string {
  const parsed = assessmentResultSchema.safeParse(result)
  if (!parsed.success) {
    failAssess('InvalidRequest', 'Malformed AssessmentResult for identity projection')
  }
  const projected = projectArtifactRefs(parsed.data, ASSESSMENT_ID_PROJECTION)
  return `sha256:${sha256Hex(canonicalEncode(projected))}`
}

export function validateAssessment(
  result: AssessmentResult,
  sha256Hex: Sha256HexFn = defaultSha256Hex
): void {
  const parsed = assessmentResultSchema.safeParse(result)
  if (!parsed.success) {
    failAssess(
      'InvalidRequest',
      `Invalid AssessmentResult: ${parsed.error.issues[0]?.message ?? ''}`
    )
  }
  canonicalEncode(parsed.data)
  if (parsed.data.recordRef.attemptId !== parsed.data.attemptId) {
    failAssess('IdentityMismatch', 'Assessment recordRef attemptId disagrees with attemptId')
  }
  const claimKeys = parsed.data.claims.map((claim) => `${claim.claimId}:${claim.validationScope}`)
  if (new Set(claimKeys).size !== claimKeys.length) {
    failAssess('InvalidRequest', 'Duplicate claim entries in AssessmentResult')
  }
  if (parsed.data.assessmentId !== assessmentId(parsed.data, sha256Hex)) {
    failAssess('IdentityMismatch', 'Assessment identity does not match its semantic projection')
  }
}

export type RetainedReadResult =
  | { readonly ok: true; readonly bytes: Uint8Array }
  | { readonly ok: false; readonly reason: string }

export class RetainedArtifactReader {
  private readonly cache = new Map<string, RetainedReadResult>()
  readonly verified: ArtifactRef[] = []

  constructor(
    private readonly port: ArtifactReadPort,
    private readonly sha256Hex: Sha256HexFn
  ) {}

  async read(ref: ArtifactRef): Promise<RetainedReadResult> {
    let key: string
    try {
      key = canonicalEncodeString(ref)
    } catch {
      return { ok: false, reason: 'invalid_artifact_ref' }
    }
    const cached = this.cache.get(key)
    if (cached !== undefined) {
      return cached
    }
    const result = await readVerifiedArtifact(this.port, ref, this.sha256Hex)
    if (!result.ok) {
      const failure: RetainedReadResult = { ok: false, reason: result.code }
      this.cache.set(key, failure)
      return failure
    }
    const success: RetainedReadResult = { ok: true, bytes: result.bytes }
    this.cache.set(key, success)
    this.verified.push(structuredClone(ref))
    return success
  }
}

export function verifyEvidenceBinding(
  preparedInput: PreparedEvaluation,
  evidenceInput: EvidenceInput,
  sha256Hex: Sha256HexFn
): { prepared: PreparedEvaluation; evidence: EvidenceInput } {
  const prepParsed = preparedEvaluationSchema.safeParse(preparedInput)
  if (!prepParsed.success) {
    failAssess('InvalidRequest', 'Invalid PreparedEvaluation input')
  }
  const prepared = prepParsed.data
  if (prepared.preparedId !== preparedId(prepared, sha256Hex)) {
    failAssess('IdentityMismatch', 'PreparedEvaluation self-identity mismatch')
  }
  const evParsed = evidenceInputSchema.safeParse(evidenceInput)
  if (!evParsed.success) {
    failAssess(
      'InvalidRequest',
      `Invalid EvidenceInput: ${evParsed.error.issues[0]?.message ?? ''}`
    )
  }
  const evidence = evParsed.data
  const { record, recordRef } = evidence
  const recordBytes = canonicalEncode(record)
  const bindingsMatch =
    canonicalEncodeString(evidence.task) === canonicalEncodeString(prepared.task) &&
    evidence.recordDigest === recordRef.artifact.sha256 &&
    sha256Hex(recordBytes) === recordRef.artifact.sha256 &&
    recordBytes.byteLength === recordRef.artifact.sizeBytes &&
    record.attemptId === recordRef.attemptId &&
    record.recordVersion === recordRef.recordVersion &&
    record.preparedRef.preparedId === prepared.preparedId &&
    record.protocolDigest === prepared.protocolDigest &&
    record.operation === prepared.operation &&
    record.validationScope === prepared.validationScope
  if (!bindingsMatch) {
    failAssess('IdentityMismatch', 'Prepared evaluation and fixed record identities differ')
  }
  if (
    record.candidate !== null &&
    (record.candidate.kind !== prepared.candidateContract.kind ||
      record.candidate.inputRole !== prepared.candidateContract.inputRole)
  ) {
    failAssess('IdentityMismatch', 'Candidate contract differs from frozen preparation')
  }
  if (prepared.expectedCandidate !== null) {
    if (
      record.candidate === null ||
      record.candidate.candidateId !== prepared.expectedCandidate.candidateId
    ) {
      failAssess('IdentityMismatch', 'Declared candidate identity differs from expectation')
    }
    for (const item of record.boundInputs) {
      if (
        item.role === record.candidate.inputRole &&
        item.attemptId === record.attemptId &&
        item.expectedSha256 !== null &&
        item.expectedSha256 !== prepared.expectedCandidate.sha256
      ) {
        failAssess('IdentityMismatch', 'Declared candidate digest differs from expectation')
      }
    }
  }
  return { prepared, evidence }
}

export async function resolveCapturedCandidate(
  prepared: PreparedEvaluation,
  record: ExecutionRecordPayload,
  reader: RetainedArtifactReader
): Promise<string | null> {
  if (record.candidate === null) {
    return null
  }
  const matches = record.boundInputs.filter(
    (item) => item.role === record.candidate?.inputRole && item.attemptId === record.attemptId
  )
  if (matches.length !== 1 || record.candidate.kind !== prepared.candidateContract.kind) {
    return null
  }
  const item = matches[0]
  if (item.actualSha256 !== item.retainedRef.sha256) {
    return null
  }
  const opened = await reader.read(item.retainedRef)
  return opened.ok ? item.actualSha256 : null
}
