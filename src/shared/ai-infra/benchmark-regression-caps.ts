import type { MetricDirection } from './benchmark-contracts'

export type ServiceObjectiveSpec = {
  readonly id: string
  readonly unit: string
  readonly direction: MetricDirection
  readonly thresholdType: 'relative_percent' | 'absolute'
  readonly gain: boolean
  readonly gainThreshold: number
  readonly parentRegressionLimit: number
  readonly cumulativeRegressionLimit: number
}

export type ServiceObjectiveEvaluation = {
  readonly id: string
  readonly unit: string
  readonly value: number
  readonly parentChange: number
  readonly initialChange: number
  readonly limitsPassed: boolean
  readonly gainPassed: boolean
}

export type MultiObjectiveRegressionResult = {
  readonly passed: boolean
  readonly limitsPassed: boolean
  readonly gainPassed: boolean
  readonly reason: 'performance_gate_satisfied' | 'performance_gate_not_met'
  readonly metrics: Record<string, ServiceObjectiveEvaluation>
}

export function serviceMetricChange(
  objective: Pick<ServiceObjectiveSpec, 'id' | 'direction' | 'thresholdType'>,
  candidateValue: number,
  referenceValue: number
): number {
  if (!Number.isFinite(candidateValue) || !Number.isFinite(referenceValue)) {
    throw new RangeError(`Non-finite metric value for ${objective.id}`)
  }
  const sign = objective.direction === 'maximize' ? 1 : -1
  let delta = sign * (candidateValue - referenceValue)
  if (objective.thresholdType === 'relative_percent') {
    if (referenceValue === 0) {
      if (candidateValue !== 0) {
        throw new RangeError(`Undefined relative change from zero for ${objective.id}`)
      }
      return 0
    }
    delta = (100 * delta) / Math.abs(referenceValue)
  }
  if (!Number.isFinite(delta)) {
    throw new RangeError(`Non-finite derived change for ${objective.id}`)
  }
  return delta
}

export function evaluateMultiObjectiveRegressionCaps(
  objectives: readonly ServiceObjectiveSpec[],
  measured: Readonly<Record<string, number>>,
  parent: Readonly<Record<string, number>>,
  initial: Readonly<Record<string, number>>,
  options?: { readonly screening?: boolean }
): MultiObjectiveRegressionResult {
  const screening = options?.screening ?? false
  const metrics: Record<string, ServiceObjectiveEvaluation> = {}
  let allLimitsPassed = true
  let anyActualGain = false
  let anyThresholdGain = false
  for (const obj of objectives) {
    const value = measured[obj.id]
    const parentVal = parent[obj.id]
    const initialVal = initial[obj.id]
    if (value === undefined || parentVal === undefined || initialVal === undefined) {
      throw new RangeError(`Missing objective measurement for ${obj.id}`)
    }
    const parentChange = serviceMetricChange(obj, value, parentVal)
    const initialChange = serviceMetricChange(obj, value, initialVal)
    const limitsPassed =
      parentChange >= -obj.parentRegressionLimit && initialChange >= -obj.cumulativeRegressionLimit
    const improved = obj.gain && parentChange > 0
    const gainPassed = improved && parentChange >= obj.gainThreshold
    metrics[obj.id] = {
      id: obj.id,
      unit: obj.unit,
      value,
      parentChange,
      initialChange,
      limitsPassed,
      gainPassed
    }
    allLimitsPassed = allLimitsPassed && limitsPassed
    anyActualGain = anyActualGain || improved
    anyThresholdGain = anyThresholdGain || gainPassed
  }
  const gainSatisfied = screening ? anyActualGain : anyThresholdGain
  const passed = allLimitsPassed && gainSatisfied
  return {
    passed,
    limitsPassed: allLimitsPassed,
    gainPassed: gainSatisfied,
    reason: passed ? 'performance_gate_satisfied' : 'performance_gate_not_met',
    metrics
  }
}
