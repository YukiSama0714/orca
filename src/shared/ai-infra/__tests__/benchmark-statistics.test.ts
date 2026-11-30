import { describe, expect, it } from 'vitest'
import {
  evaluateMultiObjectiveRegressionCaps,
  evaluatePairedGate,
  intervalRank,
  medianOrderStatisticInterval,
  MIN_PAIRS,
  overflowSafeMedian,
  pairedLogRatioFactor,
  reciprocalLogRatioDirection,
  type ServiceObjectiveSpec
} from '../benchmark-statistics'

// Exact one-sided binomial tail <= 0.025 (two-sided >= 95% CI) for n = 6..20.
const EXPECTED_95_CI_TABLE: readonly [number, number, number, number, number][] = [
  [6, 1, 0, 5, 62 / 64],
  [7, 1, 0, 6, 126 / 128],
  [8, 1, 0, 7, 254 / 256],
  [9, 2, 1, 7, 492 / 512],
  [10, 2, 1, 8, 1002 / 1024],
  [11, 2, 1, 9, 2024 / 2048],
  [12, 3, 2, 9, 3938 / 4096],
  [13, 3, 2, 10, 8008 / 8192],
  [14, 3, 2, 11, 16172 / 16384],
  [15, 4, 3, 11, 31616 / 32768],
  [16, 4, 3, 12, 64142 / 65536],
  [17, 5, 4, 12, 124644 / 131072],
  [18, 5, 4, 13, 254048 / 262144],
  [19, 5, 4, 14, 514216 / 524288],
  [20, 6, 5, 14, 1005176 / 1048576]
]

function makeSeededPrng(seed: number): () => number {
  let state = seed >>> 0
  return () => {
    state = (state + 0x6d2b79f5) | 0
    let t = Math.imul(state ^ (state >>> 15), 1 | state)
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296
  }
}

describe('benchmark-statistics', () => {
  it('computes exact distribution-free 95% order-statistic CI indices and bounds for n=6..20', () => {
    expect(MIN_PAIRS).toBe(6)
    for (let n = 1; n < MIN_PAIRS; n += 1) {
      expect(intervalRank(n)).toBeNull()
      expect(medianOrderStatisticInterval(Array.from({ length: n }, (_, i) => i + 1))).toBeNull()
    }
    for (const [n, rank, lowerIndex, upperIndex, achieved] of EXPECTED_95_CI_TABLE) {
      expect(intervalRank(n)).toBe(rank)
      // Reverse input to verify internal sorting before indexing order statistics.
      const reversed = Array.from({ length: n }, (_, idx) => (n - idx) * 10)
      const ci = medianOrderStatisticInterval(reversed)
      expect(ci).not.toBeNull()
      if (ci !== null) {
        expect(ci.rank).toBe(rank)
        expect(ci.lowerIndex).toBe(lowerIndex)
        expect(ci.upperIndex).toBe(upperIndex)
        expect(ci.interval).toEqual([(lowerIndex + 1) * 10, (upperIndex + 1) * 10])
        expect(ci.achievedConfidence).toBeCloseTo(achieved, 12)
        expect(ci.achievedConfidence).toBeGreaterThanOrEqual(0.95)
      }
    }
    // Large n must not overflow IEEE-754 2^n.
    const largeRank = intervalRank(1200)
    expect(largeRank).not.toBeNull()
    expect(largeRank).toBeGreaterThan(500)
  })

  it('classifies above_gate -> PASS, below_gate -> FAIL, and within_noise / insufficient_pairs -> INCONCLUSIVE', () => {
    const clearGain = evaluatePairedGate([100, 102, 98, 105, 101, 99], [80, 81, 79, 84, 80, 79], {
      direction: 'minimize',
      minImprovementPct: 10
    })
    expect(clearGain.status).toBe('available')
    expect(clearGain.gateRelation).toBe('above_gate')
    expect(clearGain.verdict).toBe('PASS')

    const noisy = evaluatePairedGate([100, 100, 100, 100, 100, 100], [95, 96, 97, 98, 99, 102], {
      direction: 'minimize',
      minImprovementPct: 0
    })
    expect(noisy.status).toBe('available')
    expect(noisy.gateRelation).toBe('within_noise')
    expect(noisy.verdict).toBe('INCONCLUSIVE')

    // Exact boundary tie (low === gate) stays within_noise -> INCONCLUSIVE.
    const boundaryTie = evaluatePairedGate(
      [100, 100, 100, 100, 100, 100],
      [100, 90, 90, 90, 90, 90],
      { direction: 'minimize', minImprovementPct: 0 }
    )
    expect(boundaryTie.gateRelation).toBe('within_noise')
    expect(boundaryTie.verdict).toBe('INCONCLUSIVE')

    const regression = evaluatePairedGate(
      [100, 100, 100, 100, 100, 100],
      [115, 112, 118, 120, 111, 114],
      { direction: 'minimize', minImprovementPct: 0 }
    )
    expect(regression.gateRelation).toBe('below_gate')
    expect(regression.verdict).toBe('FAIL')

    const tooFew = evaluatePairedGate([100, 100, 100, 100, 100], [50, 50, 50, 50, 50], {
      direction: 'minimize',
      minImprovementPct: 0
    })
    expect(tooFew.status).toBe('insufficient_pairs')
    expect(tooFew.gateRelation).toBe('within_noise')
    expect(tooFew.verdict).toBe('INCONCLUSIVE')
  })

  it('bounds A/A null false-PASS rate to <= 0.025 exactly and under deterministic simulation', () => {
    // Exact enumeration over all 2^n symmetric sign configurations for n = 6 and n = 10.
    for (const [n, expectedPasses] of [
      [6, 1],
      [10, 11]
    ] as const) {
      let passes = 0
      const total = 1 << n
      for (let mask = 0; mask < total; mask += 1) {
        const baseline = Array.from({ length: n }, () => 100)
        const candidate = Array.from({ length: n }, (_, bit) =>
          (mask & (1 << bit)) !== 0 ? 90 : 110
        )
        const report = evaluatePairedGate(baseline, candidate, {
          direction: 'minimize',
          minImprovementPct: 0
        })
        if (report.verdict === 'PASS') {
          passes += 1
        }
      }
      expect(passes).toBe(expectedPasses)
      expect(passes / total).toBeLessThanOrEqual(0.025)
    }

    // Seeded continuous A/A null simulation at n = 17 (theoretical upper bound 3214/131072 ≈ 0.02452).
    const rand = makeSeededPrng(0x5eed1234)
    const trials = 4000
    let falsePasses = 0
    for (let t = 0; t < trials; t += 1) {
      const baseline: number[] = []
      const candidate: number[] = []
      for (let i = 0; i < 17; i += 1) {
        baseline.push(10 + rand() * 5)
        candidate.push(10 + rand() * 5)
      }
      const report = evaluatePairedGate(baseline, candidate, {
        direction: 'minimize',
        minImprovementPct: 0
      })
      if (report.verdict === 'PASS') {
        falsePasses += 1
      }
    }
    expect(falsePasses / trials).toBeLessThanOrEqual(0.032)
  })

  it('computes overflow-safe median, symmetric reciprocal neutral bands, and multi-objective regression caps', () => {
    expect(overflowSafeMedian([1e308, 1e308])).toBe(1e308)
    expect(overflowSafeMedian([-1e308, 1e308])).toBe(0)
    expect(overflowSafeMedian([])).toBeNull()

    const tol = 0.05
    const fUp = pairedLogRatioFactor(106, 100, 'maximize')
    const fDown = pairedLogRatioFactor(100, 106, 'maximize')
    expect(reciprocalLogRatioDirection(fUp, tol)).toBe(1)
    expect(reciprocalLogRatioDirection(fDown, tol)).toBe(-1)
    expect(reciprocalLogRatioDirection(1.04, tol)).toBe(0)
    expect(reciprocalLogRatioDirection(1 / 1.04, tol)).toBe(0)

    const objectives: ServiceObjectiveSpec[] = [
      {
        id: 'throughput',
        unit: 'tok/s',
        direction: 'maximize',
        thresholdType: 'relative_percent',
        gain: true,
        gainThreshold: 5,
        parentRegressionLimit: 1,
        cumulativeRegressionLimit: 2
      },
      {
        id: 'p99_latency',
        unit: 'ms',
        direction: 'minimize',
        thresholdType: 'relative_percent',
        gain: false,
        gainThreshold: 0,
        parentRegressionLimit: 3,
        cumulativeRegressionLimit: 5
      }
    ]
    const initial = { throughput: 100, p99_latency: 50 }
    const parent = { throughput: 105, p99_latency: 52 }

    const ok = evaluateMultiObjectiveRegressionCaps(
      objectives,
      { throughput: 112, p99_latency: 52.4 },
      parent,
      initial
    )
    expect(ok.passed).toBe(true)

    // Violates cumulative p99 regression limit (>5% worse than initial 50 -> 53 is -6%).
    const cumulativeBreach = evaluateMultiObjectiveRegressionCaps(
      objectives,
      { throughput: 120, p99_latency: 53 },
      parent,
      initial
    )
    expect(cumulativeBreach.passed).toBe(false)
    expect(cumulativeBreach.limitsPassed).toBe(false)

    // Below 5% gainThreshold fails full gate, passes screening when positive gain > 0.
    const smallGainFull = evaluateMultiObjectiveRegressionCaps(
      objectives,
      { throughput: 107, p99_latency: 52 },
      parent,
      initial
    )
    const smallGainScreening = evaluateMultiObjectiveRegressionCaps(
      objectives,
      { throughput: 107, p99_latency: 52 },
      parent,
      initial,
      { screening: true }
    )
    expect(smallGainFull.passed).toBe(false)
    expect(smallGainScreening.passed).toBe(true)
  })
})
