import { z } from 'zod'
import type { ProtocolV1 } from '../../shared/ai-infra/benchmark-contracts'
import type { DecimalString } from '../../shared/ai-infra/canonical-json'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { getCompiledSchema } from '../schema-validation/zod-schema-compilation'
import { numberToCanonicalDecimal, toContractId } from './structured-gate-protocol-spec'

const numericOrString = lazyZodSchema(() => z.union([z.number(), z.string()]))

const rawSampleEntrySchema = lazyZodSchema(() =>
  z.object({
    sampleId: z.string().optional(),
    role: z.enum(['baseline', 'candidate']),
    round: z.number(),
    value: numericOrString,
    unit: z.string().optional()
  })
)

const rawPairEntrySchema = lazyZodSchema(() =>
  z.object({
    baseline: numericOrString,
    candidate: numericOrString,
    unit: z.string().optional()
  })
)

const rawMeasurementRowSchema = lazyZodSchema(() =>
  z.object({
    metric: z.string(),
    cohort: z.string(),
    unit: z.string(),
    statistic: z.string(),
    value: z.number()
  })
)

const stageResultsDocumentSchema = lazyZodSchema(() =>
  z.object({
    samples: z.array(rawSampleEntrySchema).readonly().optional(),
    pairs: z.array(rawPairEntrySchema).readonly().optional(),
    baselineSamples: z.array(numericOrString).readonly().optional(),
    candidateSamples: z.array(numericOrString).readonly().optional(),
    unit: z.string().optional(),
    measurements: z.array(rawMeasurementRowSchema).readonly().optional(),
    metrics: z.record(z.string(), numericOrString).optional(),
    correctness: z.object({ passed: z.boolean(), reason: z.string().optional() }).optional()
  })
)

export type RawSampleEntry = z.infer<typeof rawSampleEntrySchema>
export type RawPairEntry = z.infer<typeof rawPairEntrySchema>
export type RawMeasurementRow = z.infer<typeof rawMeasurementRowSchema>
export type StageResultsDocument = z.infer<typeof stageResultsDocumentSchema>

export type CanonicalSampleItem = {
  readonly sampleId: string
  readonly role: 'baseline' | 'candidate'
  readonly round: number
  readonly value: DecimalString
  readonly unit: string
}

export type ParsedStageEvidence = {
  readonly validFormat: boolean
  readonly formatReasons: string[]
  readonly samples: CanonicalSampleItem[]
  readonly baselineValues: number[]
  readonly candidateValues: number[]
  readonly qualityMetricValue: number | null
  readonly explicitCorrectnessPassed: boolean | null
  readonly explicitCorrectnessReason: string | null
}

function parsePositiveNumber(raw: number | string): number | null {
  const num = typeof raw === 'number' ? raw : Number(raw)
  return Number.isFinite(num) && num > 0 ? num : null
}

function parseFiniteNumber(raw: unknown): number | null {
  if (typeof raw === 'number') {
    return Number.isFinite(raw) ? raw : null
  }
  if (typeof raw === 'string' && raw.trim().length > 0) {
    const num = Number(raw)
    return Number.isFinite(num) ? num : null
  }
  return null
}

function parseRawJson(bytes: Uint8Array): StageResultsDocument | null {
  try {
    const parsed: unknown = JSON.parse(Buffer.from(bytes).toString('utf8'))
    const validated = getCompiledSchema(stageResultsDocumentSchema).safeParse(parsed)
    return validated.success ? validated.data : null
  } catch {
    return null
  }
}

function orderPairedSamples(
  baselineValues: readonly number[],
  candidateValues: readonly number[],
  unit: string,
  order: readonly ('AB' | 'BA')[]
): CanonicalSampleItem[] {
  const count = Math.min(baselineValues.length, candidateValues.length)
  const ordered: CanonicalSampleItem[] = []
  for (let round = 1; round <= count; round += 1) {
    const slot = order[(round - 1) % order.length]
    const base: CanonicalSampleItem = {
      sampleId: `A${round}`,
      role: 'baseline',
      round,
      value: numberToCanonicalDecimal(baselineValues[round - 1]),
      unit
    }
    const cand: CanonicalSampleItem = {
      sampleId: `B${round}`,
      role: 'candidate',
      round,
      value: numberToCanonicalDecimal(candidateValues[round - 1]),
      unit
    }
    if (slot === 'AB') {
      ordered.push(base, cand)
    } else {
      ordered.push(cand, base)
    }
  }
  return ordered
}

function extractMetricValue(doc: StageResultsDocument, metricKey: string): number | null {
  if (doc.metrics && Object.hasOwn(doc.metrics, metricKey)) {
    const direct = parseFiniteNumber(doc.metrics[metricKey])
    if (direct !== null) {
      return direct
    }
  }
  if (!Array.isArray(doc.measurements)) {
    return null
  }
  const match =
    doc.measurements.find((row) => row.metric === metricKey && row.cohort === 'candidate') ??
    doc.measurements.find((row) => row.metric === metricKey)
  return match && Number.isFinite(match.value) ? match.value : null
}

export function parseStageResultsBytes(
  resultsBytes: Uint8Array,
  baselineBytes: Uint8Array | undefined,
  protocol: ProtocolV1
): ParsedStageEvidence {
  const doc = parseRawJson(resultsBytes)
  const baselineDoc = baselineBytes ? parseRawJson(baselineBytes) : null
  if (!doc) {
    return {
      validFormat: false,
      formatReasons: ['invalid_results_json'],
      samples: [],
      baselineValues: [],
      candidateValues: [],
      qualityMetricValue: null,
      explicitCorrectnessPassed: null,
      explicitCorrectnessReason: null
    }
  }
  const params = protocol.taskParameters
  const metricKey = typeof params.metricKey === 'string' ? params.metricKey : 'primary_metric'
  const expectedUnit = typeof params.unit === 'string' ? params.unit : 'ms'
  const qualityKey =
    typeof params.qualityFloorMetricKey === 'string' ? params.qualityFloorMetricKey : null
  const order: readonly ('AB' | 'BA')[] =
    protocol.sampling.mode === 'abba_paired' ? protocol.sampling.order : (['AB', 'BA'] as const)

  const baselineValues: number[] = []
  const candidateValues: number[] = []
  let unit = doc.unit ?? expectedUnit
  const formatReasons: string[] = []

  if (Array.isArray(doc.samples) && doc.samples.length > 0) {
    const byRound = new Map<number, { base?: number; cand?: number }>()
    for (const item of doc.samples) {
      const numeric = parsePositiveNumber(item.value)
      if (numeric === null || !Number.isInteger(item.round) || item.round < 1) {
        formatReasons.push('invalid_sample_value')
        continue
      }
      if (item.unit) {
        unit = item.unit
      }
      const entry = byRound.get(item.round) ?? {}
      if (item.role === 'baseline') {
        entry.base = numeric
      } else {
        entry.cand = numeric
      }
      byRound.set(item.round, entry)
    }
    for (const round of [...byRound.keys()].sort((a, b) => a - b)) {
      const pair = byRound.get(round)
      if (pair?.base !== undefined && pair.cand !== undefined) {
        baselineValues.push(pair.base)
        candidateValues.push(pair.cand)
      }
    }
  } else if (Array.isArray(doc.pairs) && doc.pairs.length > 0) {
    for (const pair of doc.pairs) {
      const base = parsePositiveNumber(pair.baseline)
      const cand = parsePositiveNumber(pair.candidate)
      if (pair.unit) {
        unit = pair.unit
      }
      if (base !== null && cand !== null) {
        baselineValues.push(base)
        candidateValues.push(cand)
      } else {
        formatReasons.push('invalid_pair_value')
      }
    }
  } else if (Array.isArray(doc.baselineSamples) && Array.isArray(doc.candidateSamples)) {
    const count = Math.min(doc.baselineSamples.length, doc.candidateSamples.length)
    for (let i = 0; i < count; i += 1) {
      const base = parsePositiveNumber(doc.baselineSamples[i])
      const cand = parsePositiveNumber(doc.candidateSamples[i])
      if (base !== null && cand !== null) {
        baselineValues.push(base)
        candidateValues.push(cand)
      } else {
        formatReasons.push('invalid_sample_value')
      }
    }
  } else if (Array.isArray(doc.measurements)) {
    const baseRow =
      doc.measurements.find((row) => row.metric === metricKey && row.cohort === 'baseline') ??
      baselineDoc?.measurements?.find((row) => row.metric === metricKey)
    const candRow =
      doc.measurements.find((row) => row.metric === metricKey && row.cohort === 'candidate') ??
      doc.measurements.find((row) => row.metric === metricKey)
    if (baseRow && candRow) {
      const base = parsePositiveNumber(baseRow.value)
      const cand = parsePositiveNumber(candRow.value)
      unit = candRow.unit
      if (base !== null && cand !== null) {
        baselineValues.push(base)
        candidateValues.push(cand)
      }
    }
  }

  if (unit !== expectedUnit) {
    formatReasons.push('unit_mismatch')
  }
  const samples = orderPairedSamples(baselineValues, candidateValues, unit, order)
  const qualityMetricValue = qualityKey ? extractMetricValue(doc, qualityKey) : null
  const explicitCorrectnessPassed =
    typeof doc.correctness?.passed === 'boolean' ? doc.correctness.passed : null
  const explicitCorrectnessReason =
    typeof doc.correctness?.reason === 'string' && doc.correctness.reason.trim().length > 0
      ? toContractId(doc.correctness.reason, 'correctness_failed')
      : null

  return {
    validFormat: formatReasons.length === 0,
    formatReasons,
    samples,
    baselineValues,
    candidateValues,
    qualityMetricValue,
    explicitCorrectnessPassed,
    explicitCorrectnessReason
  }
}
