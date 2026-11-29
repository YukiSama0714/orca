import type { AssessmentResult, ClaimId } from '../../shared/ai-infra/benchmark-contracts'
import { combineVerdicts, type Verdict } from '../../shared/ai-infra/run-verdict'
import type { AiInfraNarrativeContradiction } from '../../shared/ai-infra/workflow-structured-gate'

export type AgentHandoffCriterionResult = {
  readonly id?: string
  readonly criterion_id?: string
  readonly status?: string
  readonly evidence_id?: string
  readonly observation?: string
}

export type AgentHandoffNarrative = {
  readonly verdict?: string
  readonly status?: string
  readonly criterion_results?:
    | readonly AgentHandoffCriterionResult[]
    | Record<string, AgentHandoffCriterionResult>
  readonly evidence_ids?: readonly string[]
}

export type NarrativeAuditOptions = {
  readonly verifiedEvidenceIds?: ReadonlySet<string>
}

const POSITIVE_CLAIMS = new Set(['passed', 'pass', 'met', 'succeeded', 'success'])

function isPositiveClaim(value: string | undefined): value is string {
  return typeof value === 'string' && POSITIVE_CLAIMS.has(value.trim().toLowerCase())
}

function normalizeCriteria(
  raw: AgentHandoffNarrative['criterion_results']
): { readonly id: string; readonly entry: AgentHandoffCriterionResult }[] {
  if (!raw) {
    return []
  }
  if (Array.isArray(raw)) {
    return raw.map((entry, index) => ({
      id: entry.id ?? entry.criterion_id ?? `criterion-${index + 1}`,
      entry
    }))
  }
  return Object.entries(raw).map(([key, entry]) => ({
    id: entry.id ?? entry.criterion_id ?? key,
    entry
  }))
}

function buildVerifiedEvidenceSet(
  assessment: AssessmentResult,
  extra?: ReadonlySet<string>
): Set<string> {
  const known = new Set<string>(extra ?? [])
  for (const ref of assessment.evidenceArtifacts) {
    known.add(ref.location)
    known.add(ref.sha256)
    const leaf = ref.location.split('/').at(-1)
    if (leaf) {
      known.add(leaf)
    }
  }
  return known
}

function claimVerdict(assessment: AssessmentResult, claimId: ClaimId): Verdict {
  return assessment.claims.find((claim) => claim.claimId === claimId)?.verdict ?? 'INCONCLUSIVE'
}

function describeNonPassingClaim(assessment: AssessmentResult, claimId: ClaimId): string {
  const claim = assessment.claims.find((entry) => entry.claimId === claimId)
  if (!claim) {
    return 'claim_missing'
  }
  const details = [...claim.reasons, ...claim.missingEvidence]
  return details.length > 0 ? details.join(', ') : claim.verdict.toLowerCase()
}

export function overallAssessmentVerdict(assessment: AssessmentResult): Verdict {
  return combineVerdicts(assessment.claims.map((claim) => claim.verdict))
}

export function auditNarrativeAgainstAssessment(
  handoff: AgentHandoffNarrative | null | undefined,
  assessment: AssessmentResult,
  options: NarrativeAuditOptions = {}
): AiInfraNarrativeContradiction[] {
  if (!handoff) {
    return []
  }
  const contradictions: AiInfraNarrativeContradiction[] = []
  const overall = overallAssessmentVerdict(assessment)
  const nonPassing = assessment.claims.filter((claim) => claim.verdict !== 'PASS')
  const rawVerdict = handoff.verdict ?? handoff.status
  const claimsOverallPass = isPositiveClaim(rawVerdict)
  const criteria = normalizeCriteria(handoff.criterion_results)
  const claimsAnyCriterionMet = criteria.some(({ entry }) => isPositiveClaim(entry.status))

  if (claimsOverallPass && overall !== 'PASS') {
    if (nonPassing.length === 0) {
      contradictions.push({
        code: 'verdict_overclaimed',
        claimed: rawVerdict,
        observed: overall,
        message: `Agent handoff claimed '${rawVerdict}' while offline assessment graded ${overall}.`
      })
    } else {
      for (const claim of nonPassing) {
        contradictions.push({
          code: 'verdict_overclaimed',
          claimId: claim.claimId,
          claimed: rawVerdict,
          observed: claim.verdict,
          message: `Agent handoff claimed '${rawVerdict}' while offline claim ${claim.claimId} graded ${claim.verdict} (${describeNonPassingClaim(assessment, claim.claimId)}).`
        })
      }
    }
  }

  const cleanupUnconfirmed = assessment.claims.some(
    (claim) =>
      claim.missingEvidence.includes('cleanup_confirmation') ||
      claim.missingEvidence.includes('cleanup')
  )
  if ((claimsOverallPass || claimsAnyCriterionMet) && cleanupUnconfirmed) {
    contradictions.push({
      code: 'cleanup_unconfirmed',
      claimId: 'M',
      claimed: claimsOverallPass ? rawVerdict : 'met',
      observed: claimVerdict(assessment, 'M'),
      message:
        'Agent handoff claimed success while execution cleanup confirmation is unconfirmed or missing.'
    })
  }

  const verifiedEvidence = buildVerifiedEvidenceSet(assessment, options.verifiedEvidenceIds)
  const shouldCheckEvidenceIds =
    options.verifiedEvidenceIds !== undefined || assessment.evidenceArtifacts.length === 0

  for (const { id, entry } of criteria) {
    if (isPositiveClaim(entry.status) && overall !== 'PASS') {
      contradictions.push({
        code: 'criterion_overclaimed',
        criterionId: id,
        claimed: entry.status,
        observed: overall,
        message: `Agent handoff marked criterion '${id}' as '${entry.status}' while offline assessment graded ${overall}.`
      })
    }
    const evidenceId = entry.evidence_id?.trim()
    if (isPositiveClaim(entry.status) && !evidenceId) {
      contradictions.push({
        code: 'unverified_evidence_ref',
        criterionId: id,
        claimed: '<missing>',
        observed: 'unverified',
        message: `Agent handoff marked criterion '${id}' as '${entry.status}' without citing an evidence reference.`
      })
    } else if (evidenceId && shouldCheckEvidenceIds && !verifiedEvidence.has(evidenceId)) {
      contradictions.push({
        code: 'unverified_evidence_ref',
        criterionId: id,
        claimed: evidenceId,
        observed: 'unverified',
        message: `Agent handoff criterion '${id}' cites unverified evidence '${evidenceId}'.`
      })
    }
  }

  for (const cited of handoff.evidence_ids ?? []) {
    const trimmed = cited.trim()
    if (!trimmed || (shouldCheckEvidenceIds && !verifiedEvidence.has(trimmed))) {
      contradictions.push({
        code: 'unverified_evidence_ref',
        claimed: trimmed || '<missing>',
        observed: 'unverified',
        message: `Agent handoff cites unverified evidence '${trimmed || '<missing>'}'.`
      })
    }
  }

  return contradictions
}
