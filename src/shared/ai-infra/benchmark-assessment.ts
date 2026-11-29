import {
  canonicalDecode,
  canonicalEncode,
  canonicalEncodeString,
  CanonicalJsonError
} from './canonical-json'
import {
  defaultSha256Hex,
  type ArtifactReadPort,
  type ArtifactRef,
  type DefinitionRef,
  type EvidenceInput,
  type ExecutionRecordPayload,
  type Sha256HexFn
} from './execution-contract'
import {
  protocolV1Schema,
  type AssessmentResult,
  type ClaimDefinition,
  type ClaimResult,
  type EligibilityStatus,
  type PreparedEvaluation,
  type ProtocolV1,
  type RequiredEvidenceRule
} from './benchmark-contracts'
import {
  assessmentId,
  failAssess,
  resolveCapturedCandidate,
  RetainedArtifactReader,
  validateAssessment,
  verifyEvidenceBinding
} from './benchmark-assessment-binding'
import { collectResourceClosure, validatePrepared } from './benchmark-preparation'
import {
  isCleanupConfirmed,
  isCompletedMeasurement,
  isTrustedCheck,
  parseAndValidateProof,
  type ParsedProofOutcome
} from './benchmark-proof-validation'
import {
  isArtifactReadErrorCode,
  PublicError,
  type PublicErrorCode,
  type PublicErrorShape
} from './public-error'
import type { Verdict } from './run-verdict'

export {
  ASSESSMENT_ID_PROJECTION,
  assessmentId,
  validateAssessment
} from './benchmark-assessment-binding'
export {
  isCleanupConfirmed,
  isCompletedMeasurement,
  isTrustedCheck
} from './benchmark-proof-validation'

export type AssessmentClock = () => string

export type AssessmentServiceOptions = {
  readonly clock?: AssessmentClock
  readonly assessor?: DefinitionRef
}

export type AssessOutcome =
  | { readonly ok: true; readonly result: AssessmentResult }
  | { readonly ok: false; readonly error: PublicErrorShape }

async function collectCheckObservations(
  required: RequiredEvidenceRule,
  protocol: ProtocolV1,
  prepared: PreparedEvaluation,
  record: ExecutionRecordPayload,
  actualCandidateSha256: string | null,
  reader: RetainedArtifactReader
): Promise<{
  proofs: ParsedProofOutcome[]
  refs: ArtifactRef[]
  problems: string[]
  conflicted: boolean
}> {
  const proofs: ParsedProofOutcome[] = []
  const refs: ArtifactRef[] = []
  const problems: string[] = []
  for (const check of record.checks) {
    if (check.checkId !== required.checkId) {
      continue
    }
    if (
      !isTrustedCheck(check, required, prepared, record) ||
      (check.status !== 'passed' && check.status !== 'failed') ||
      check.evidenceRefs.length === 0
    ) {
      problems.push('untrusted_or_incomplete_check')
      continue
    }
    for (const ref of check.evidenceRefs) {
      const opened = await reader.read(ref)
      if (!opened.ok) {
        problems.push(opened.reason)
        continue
      }
      const proof = parseAndValidateProof(
        opened.bytes,
        required,
        protocol,
        record,
        check.status,
        actualCandidateSha256
      )
      if (proof === null) {
        problems.push('invalid_evidence')
        continue
      }
      proofs.push(proof)
      refs.push(ref)
    }
  }
  const signatures = new Set(proofs.map((proof) => proof.signature))
  return { proofs, refs, problems, conflicted: signatures.size > 1 }
}

function uniqueArtifactRefs(refs: readonly ArtifactRef[]): ArtifactRef[] {
  const seen = new Map<string, ArtifactRef>()
  for (const ref of refs) {
    const key = canonicalEncodeString(ref)
    if (!seen.has(key)) {
      seen.set(key, structuredClone(ref))
    }
  }
  return [...seen.values()]
}

async function gradeClaim(
  definition: ClaimDefinition,
  protocol: ProtocolV1,
  prepared: PreparedEvaluation,
  record: ExecutionRecordPayload,
  actualCandidateSha256: string | null,
  reader: RetainedArtifactReader
): Promise<ClaimResult> {
  const missing: string[] = []
  const reasons: string[] = []
  const refs: ArtifactRef[] = []
  const decisions: ('passed' | 'failed' | 'inconclusive')[] = []
  let conflict = false
  for (const required of protocol.requiredEvidence) {
    if (!required.forClaims.includes(definition.claimId)) {
      continue
    }
    const obs = await collectCheckObservations(
      required,
      protocol,
      prepared,
      record,
      actualCandidateSha256,
      reader
    )
    refs.push(...obs.refs)
    conflict = conflict || obs.conflicted
    if (obs.proofs.length === 0 || obs.problems.length > 0) {
      missing.push(required.checkId)
      reasons.push(...obs.problems)
    } else if (required.checkId === 'cleanup' && !obs.proofs.every((proof) => proof.confirmed)) {
      missing.push('cleanup')
    } else {
      for (const proof of obs.proofs) {
        decisions.push(proof.decision)
        reasons.push(...proof.reasons)
      }
    }
  }
  if (definition.requiresCompletedMeasurement && !isCompletedMeasurement(record)) {
    missing.push('completed_measurement')
  }
  if (definition.requiresCleanupConfirmed && !isCleanupConfirmed(record)) {
    missing.push('cleanup_confirmation')
  }
  if (conflict) {
    reasons.push('conflicting_evidence')
  }
  if (missing.length > 0) {
    reasons.push('required_evidence_missing')
  }
  // Exact precedence: INCONCLUSIVE (conflict, missing, or inconclusive proof) > FAIL > PASS.
  const verdict: Verdict =
    conflict || missing.length > 0 || decisions.includes('inconclusive')
      ? 'INCONCLUSIVE'
      : decisions.includes('failed')
        ? 'FAIL'
        : 'PASS'
  return {
    claimId: definition.claimId,
    validationScope: definition.validationScope,
    verdict,
    reasons: [...new Set(reasons)],
    evidence: uniqueArtifactRefs(refs),
    missingEvidence: [...new Set(missing)],
    limitations: []
  }
}

export class AssessmentService {
  private readonly clock: AssessmentClock
  private readonly assessor: DefinitionRef

  constructor(options?: AssessmentServiceOptions) {
    this.clock = options?.clock ?? (() => new Date().toISOString())
    this.assessor = options?.assessor ?? { name: 'orca-benchmark-assessor', revision: '1' }
  }

  async assess(
    preparedInput: PreparedEvaluation,
    evidenceInput: EvidenceInput,
    artifactPort: ArtifactReadPort,
    sha256Hex: Sha256HexFn = defaultSha256Hex
  ): Promise<AssessOutcome> {
    try {
      canonicalDecode(canonicalEncode(preparedInput))
      canonicalDecode(canonicalEncode(evidenceInput))
      const { prepared, evidence } = verifyEvidenceBinding(preparedInput, evidenceInput, sha256Hex)
      const reader = new RetainedArtifactReader(artifactPort, sha256Hex)
      const protocolRead = await reader.read(prepared.protocol)
      if (!protocolRead.ok) {
        const code: PublicErrorCode = isArtifactReadErrorCode(protocolRead.reason)
          ? protocolRead.reason
          : 'InvalidRequest'
        failAssess(code, 'Frozen protocol unavailable or corrupted')
      }
      validatePrepared(prepared, protocolRead.bytes, sha256Hex)
      const protocol = protocolV1Schema.parse(canonicalDecode(protocolRead.bytes))
      collectResourceClosure(protocol)
      const actualSha = await resolveCapturedCandidate(prepared, evidence.record, reader)
      const claims: ClaimResult[] = []
      for (const definition of protocol.claimDefinitions) {
        claims.push(
          await gradeClaim(definition, protocol, prepared, evidence.record, actualSha, reader)
        )
      }
      const conflict = claims.some((claim) => claim.reasons.includes('conflicting_evidence'))
      const hasFail = claims.some((claim) => claim.verdict === 'FAIL')
      const allPass = claims.length > 0 && claims.every((claim) => claim.verdict === 'PASS')
      const status: EligibilityStatus =
        conflict || hasFail ? 'ineligible' : allPass ? 'eligible' : 'unknown'
      const eligibilityReasons = conflict
        ? ['conflicting_evidence']
        : status === 'ineligible'
          ? ['claim_failed']
          : status === 'eligible'
            ? []
            : ['incomplete_evidence']
      const draft: AssessmentResult = {
        schemaVersion: 1,
        assessmentId: `sha256:${'0'.repeat(64)}`,
        task: structuredClone(prepared.task),
        grader: structuredClone(prepared.grader),
        assessor: structuredClone(this.assessor),
        preparedRef: structuredClone(evidence.record.preparedRef),
        recordRef: structuredClone(evidence.recordRef),
        protocolDigest: evidence.record.protocolDigest,
        candidate: structuredClone(evidence.record.candidate),
        attemptId: evidence.record.attemptId,
        claims,
        metrics: [],
        comparison: [],
        eligibility: [
          { validationScope: prepared.validationScope, status, reasons: eligibilityReasons }
        ],
        evidenceArtifacts: reader.verified,
        assessedAt: this.clock(),
        supersedes: null,
        derivedFrom: [],
        limitations: []
      }
      const result: AssessmentResult = { ...draft, assessmentId: assessmentId(draft, sha256Hex) }
      validateAssessment(result, sha256Hex)
      return { ok: true, result }
    } catch (error) {
      if (error instanceof PublicError) {
        return { ok: false, error: error.toJSON() }
      }
      if (error instanceof CanonicalJsonError) {
        return {
          ok: false,
          error: new PublicError('InvalidRequest', {
            stage: 'assess',
            message: error.message
          }).toJSON()
        }
      }
      throw error
    }
  }
}
