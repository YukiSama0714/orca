import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import { verdictSchema } from './run-verdict'

export const PAIRED_CI_MIN_PAIRS = 6

const structuredGateDirections = ['minimize', 'maximize'] as const
const evaluationStageRoles = ['baseline', 'replication', 'candidate_verification'] as const
const contradictionCodes = [
  'verdict_overclaimed',
  'criterion_overclaimed',
  'unverified_evidence_ref',
  'cleanup_unconfirmed'
] as const

export const aiInfraQualityFloor = lazyZodSchema(() =>
  z.strictObject({
    metricKey: z.string().trim().min(1).max(160),
    minValue: z.number().finite(),
    unit: z.string().trim().min(1).max(64).optional()
  })
)

export const aiInfraStructuredGate = lazyZodSchema(() => {
  const common = {
    metricKey: z.string().trim().min(1).max(160),
    unit: z.string().trim().min(1).max(64),
    direction: z.enum(structuredGateDirections),
    minImprovementPct: z.number().finite().positive(),
    qualityFloor: aiInfraQualityFloor.optional()
  }
  return z.discriminatedUnion('decisionRule', [
    z.strictObject({
      ...common,
      decisionRule: z.literal('paired_ci'),
      minPairs: z.number().int().min(PAIRED_CI_MIN_PAIRS).default(PAIRED_CI_MIN_PAIRS)
    }),
    z.strictObject({
      ...common,
      decisionRule: z.literal('point'),
      minPairs: z.number().int().min(1).optional()
    })
  ])
})

export const aiInfraNarrativeContradiction = lazyZodSchema(() =>
  z.strictObject({
    code: z.enum(contradictionCodes),
    claimId: z.enum(['F', 'C', 'M']).optional(),
    criterionId: z.string().min(1).optional(),
    claimed: z.string(),
    observed: z.string(),
    message: z.string().min(1)
  })
)

export const aiInfraOfflineAssessmentSummary = lazyZodSchema(() =>
  z.strictObject({
    stageId: z.string().min(1),
    stageRole: z.enum(evaluationStageRoles),
    attemptId: z.string().min(1),
    assessmentId: z.string().min(1),
    protocolDigest: z.string().min(1),
    preparedId: z.string().min(1),
    verdict: verdictSchema,
    eligibility: z.enum(['eligible', 'ineligible', 'unknown']),
    claims: z.strictObject({
      F: verdictSchema,
      C: verdictSchema,
      M: verdictSchema
    }),
    narrativeContradictions: z.array(aiInfraNarrativeContradiction),
    assessedAt: z.string().min(1)
  })
)

export type AiInfraQualityFloor = z.infer<typeof aiInfraQualityFloor>
export type AiInfraStructuredGate = z.infer<typeof aiInfraStructuredGate>
export type AiInfraNarrativeContradiction = z.infer<typeof aiInfraNarrativeContradiction>
export type AiInfraOfflineAssessmentSummary = z.infer<typeof aiInfraOfflineAssessmentSummary>
