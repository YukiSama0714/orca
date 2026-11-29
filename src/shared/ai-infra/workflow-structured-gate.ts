import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'

export const PAIRED_CI_MIN_PAIRS = 6

const structuredGateDirections = ['minimize', 'maximize'] as const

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

export type AiInfraQualityFloor = z.infer<typeof aiInfraQualityFloor>
export type AiInfraStructuredGate = z.infer<typeof aiInfraStructuredGate>
