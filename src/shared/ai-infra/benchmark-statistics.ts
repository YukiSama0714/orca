import type { MetricDirection } from './benchmark-contracts'
import type { Verdict } from './run-verdict'

export {
  evaluateMultiObjectiveRegressionCaps,
  serviceMetricChange,
  type MultiObjectiveRegressionResult,
  type ServiceObjectiveEvaluation,
  type ServiceObjectiveSpec
} from './benchmark-regression-caps'

export const STATISTICAL_METHOD = 'paired_median_speedup_sign_test_interval'
export const DEFAULT_CONFIDENCE = 0.95

export type PairedGateRelation = 'above_gate' | 'below_gate' | 'within_noise'
export type NeutralBandDirection = 1 | 0 | -1

export type OrderStatisticInterval = {
  readonly interval: [number, number]
  readonly lowerIndex: number
  readonly upperIndex: number
  readonly rank: number
  readonly achievedConfidence: number
}

export type PairedGateOptions = {
  readonly direction: MetricDirection
  readonly minImprovementPct: number
  readonly confidence?: number
}

export type PairedGateReport = {
  readonly method: typeof STATISTICAL_METHOD
  readonly status: 'available' | 'insufficient_pairs'
  readonly confidence: number
  readonly pairs: number
  readonly pairSpeedups: number[]
  readonly medianSpeedup: number | null
  readonly geomeanSpeedup: number | null
  readonly gateSpeedup: number | null
  readonly baselineRelativeMad: number | null
  readonly candidateRelativeMad: number | null
  readonly interval: [number, number] | null
  readonly lowerIndex: number | null
  readonly upperIndex: number | null
  readonly rank: number | null
  readonly achievedConfidence: number | null
  readonly gateRelation: PairedGateRelation
  readonly verdict: Verdict
}

// Convert confidence in (0, 1) to exact one-sided alpha = (1 - confidence) / 2 rational.
function oneSidedAlphaRational(confidence: number): [bigint, bigint] {
  const fixed = confidence.toString()
  if (/^0\.\d+$/.test(fixed)) {
    const decimals = fixed.slice(2)
    const den = 10n ** BigInt(decimals.length)
    return [den - BigInt(decimals), den * 2n]
  }
  const scale = 1_000_000_000_000n
  return [BigInt(Math.round(((1 - confidence) / 2) * Number(scale))), scale]
}

export function intervalRank(pairs: number, confidence = DEFAULT_CONFIDENCE): number | null {
  if (
    !Number.isInteger(pairs) ||
    pairs < 1 ||
    !Number.isFinite(confidence) ||
    confidence <= 0 ||
    confidence >= 1
  ) {
    return null
  }
  const [alphaNum, alphaDen] = oneSidedAlphaRational(confidence)
  const limit = alphaNum * (1n << BigInt(pairs))
  let comb = 1n
  let tail = 0n
  let rank: number | null = null
  for (let k = 0; k < pairs; k += 1) {
    if (k > 0) {
      comb = (comb * BigInt(pairs - k + 1)) / BigInt(k)
    }
    tail += comb
    if (tail * alphaDen > limit) {
      break
    }
    rank = k + 1
  }
  return rank
}

export function minPairs(confidence = DEFAULT_CONFIDENCE): number {
  if (!Number.isFinite(confidence) || confidence <= 0 || confidence >= 1) {
    throw new RangeError('Confidence must be strictly between 0 and 1')
  }
  let pairs = 1
  while (intervalRank(pairs, confidence) === null) {
    pairs += 1
  }
  return pairs
}

export const MIN_PAIRS = minPairs(DEFAULT_CONFIDENCE)

export function overflowSafeMedian(values: readonly number[]): number | null {
  if (values.length === 0) {
    return null
  }
  for (const value of values) {
    if (!Number.isFinite(value)) {
      throw new RangeError('Median requires finite numeric values')
    }
  }
  const ordered = [...values].sort((left, right) => left - right)
  const middle = Math.floor(ordered.length / 2)
  if (ordered.length % 2 === 1) {
    return ordered[middle]
  }
  const low = ordered[middle - 1]
  const high = ordered[middle]
  return (low >= 0 && high >= 0) || (low <= 0 && high <= 0)
    ? low + (high - low) / 2
    : (low + high) / 2
}

export function relativeMad(values: readonly number[]): number | null {
  const center = overflowSafeMedian(values)
  if (center === null || center === 0) {
    return null
  }
  const mad = overflowSafeMedian(values.map((value) => Math.abs(value - center)))
  return mad === null ? null : mad / Math.abs(center)
}

export function medianOrderStatisticInterval(
  values: readonly number[],
  confidence = DEFAULT_CONFIDENCE
): OrderStatisticInterval | null {
  const pairs = values.length
  const rank = intervalRank(pairs, confidence)
  if (rank === null) {
    return null
  }
  for (const value of values) {
    if (!Number.isFinite(value)) {
      throw new RangeError('Order-statistic interval requires finite numeric values')
    }
  }
  const ordered = [...values].sort((left, right) => left - right)
  const lowerIndex = rank - 1
  const upperIndex = pairs - rank
  const twoPowN = 1n << BigInt(pairs)
  let comb = 1n
  let tail = 0n
  for (let k = 0; k < rank; k += 1) {
    if (k > 0) {
      comb = (comb * BigInt(pairs - k + 1)) / BigInt(k)
    }
    tail += comb
  }
  const precision = 1_000_000_000_000_000n
  const achievedConfidence =
    Number(precision - (2n * tail * precision) / twoPowN) / Number(precision)
  return {
    interval: [ordered[lowerIndex], ordered[upperIndex]],
    lowerIndex,
    upperIndex,
    rank,
    achievedConfidence
  }
}

export function gateSpeedup(minImprovementPct: number, direction: MetricDirection): number {
  if (!Number.isFinite(minImprovementPct) || minImprovementPct < 0) {
    throw new RangeError('minImprovementPct must be finite and nonnegative')
  }
  const fraction = minImprovementPct / 100
  if (direction === 'maximize') {
    return 1 + fraction
  }
  return fraction >= 1 ? Number.POSITIVE_INFINITY : 1 / (1 - fraction)
}

export function pairedSpeedups(
  baseline: readonly number[],
  candidate: readonly number[],
  direction: MetricDirection
): number[] {
  if (baseline.length !== candidate.length) {
    throw new RangeError('Paired statistics require equal baseline and candidate sample counts')
  }
  const speedups: number[] = []
  for (let i = 0; i < baseline.length; i += 1) {
    const base = baseline[i]
    const cand = candidate[i]
    if (!Number.isFinite(base) || !Number.isFinite(cand) || base <= 0 || cand <= 0) {
      throw new RangeError('Paired statistics require finite positive samples')
    }
    const ratio = direction === 'minimize' ? base / cand : cand / base
    if (!Number.isFinite(ratio) || ratio <= 0) {
      throw new RangeError('Paired speedup ratio overflowed or underflowed')
    }
    speedups.push(ratio)
  }
  return speedups
}

export function evaluatePairedGate(
  baseline: readonly number[],
  candidate: readonly number[],
  options: PairedGateOptions
): PairedGateReport {
  const confidence = options.confidence ?? DEFAULT_CONFIDENCE
  const speedups = pairedSpeedups(baseline, candidate, options.direction)
  const gate = gateSpeedup(options.minImprovementPct, options.direction)
  const geomean =
    speedups.length > 0
      ? Math.exp(speedups.reduce((acc, value) => acc + Math.log(value), 0) / speedups.length)
      : null
  const exact = medianOrderStatisticInterval(speedups, confidence)
  const baseReport: Omit<
    PairedGateReport,
    | 'status'
    | 'interval'
    | 'lowerIndex'
    | 'upperIndex'
    | 'rank'
    | 'achievedConfidence'
    | 'gateRelation'
    | 'verdict'
  > = {
    method: STATISTICAL_METHOD,
    confidence,
    pairs: speedups.length,
    pairSpeedups: speedups,
    medianSpeedup: overflowSafeMedian(speedups),
    geomeanSpeedup: geomean !== null && Number.isFinite(geomean) ? geomean : null,
    gateSpeedup: Number.isFinite(gate) ? gate : null,
    baselineRelativeMad: relativeMad(baseline),
    candidateRelativeMad: relativeMad(candidate)
  }
  if (exact === null) {
    return {
      ...baseReport,
      status: 'insufficient_pairs',
      interval: null,
      lowerIndex: null,
      upperIndex: null,
      rank: null,
      achievedConfidence: null,
      gateRelation: 'within_noise',
      verdict: 'INCONCLUSIVE'
    }
  }
  const [low, high] = exact.interval
  const gateRelation: PairedGateRelation =
    !Number.isFinite(gate) || high < gate
      ? 'below_gate'
      : low > gate
        ? 'above_gate'
        : 'within_noise'
  const verdict: Verdict =
    gateRelation === 'above_gate' ? 'PASS' : gateRelation === 'below_gate' ? 'FAIL' : 'INCONCLUSIVE'
  return {
    ...baseReport,
    status: 'available',
    interval: exact.interval,
    lowerIndex: exact.lowerIndex,
    upperIndex: exact.upperIndex,
    rank: exact.rank,
    achievedConfidence: exact.achievedConfidence,
    gateRelation,
    verdict
  }
}

export function pairedLogRatioFactor(on: number, off: number, direction: MetricDirection): number {
  if (!Number.isFinite(on) || !Number.isFinite(off) || on <= 0 || off <= 0) {
    throw new RangeError('Log-ratio factor requires finite positive values')
  }
  const factor = Math.exp(
    direction === 'maximize' ? Math.log(on) - Math.log(off) : Math.log(off) - Math.log(on)
  )
  if (!Number.isFinite(factor) || factor <= 0) {
    throw new RangeError('Log-ratio factor overflowed or underflowed')
  }
  return factor
}

// Reciprocal bounds keep swapping on/off symmetric around the neutral tolerance band.
export function reciprocalLogRatioDirection(
  factor: number,
  tolerance: number
): NeutralBandDirection {
  if (!Number.isFinite(factor) || factor <= 0) {
    throw new RangeError('Ratio factor must be finite and positive')
  }
  if (!Number.isFinite(tolerance) || tolerance < 0) {
    throw new RangeError('Tolerance must be finite and nonnegative')
  }
  const logFactor = Math.log(factor)
  const band = Math.log1p(tolerance)
  return logFactor > band ? 1 : logFactor < -band ? -1 : 0
}
