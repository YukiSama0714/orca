import type {
  MetricDefinition,
  ProtocolResource,
  ProtocolV1,
  RequiredEvidenceRule,
  SamplingProtocol
} from '../../shared/ai-infra/benchmark-contracts'
import {
  isDecimalString,
  type CanonicalJsonObject,
  type DecimalString
} from '../../shared/ai-infra/canonical-json'
import { CONTRACT_ID_PATTERN, type ArtifactRef } from '../../shared/ai-infra/execution-contract'
import { PublicError } from '../../shared/ai-infra/public-error'
import {
  PAIRED_CI_MIN_PAIRS,
  type AiInfraStructuredGate
} from '../../shared/ai-infra/workflow-structured-gate'
import type { WorkspaceSnapshot } from './workspace-snapshot'

export const EVALUATION_VALIDATION_SCOPE = 'g1-structured-gate'
export const EVALUATION_WORKER_ROLE = 'worker-code'
export const EVALUATION_ENTRYPOINT = 'orca-stage-evaluator'
export const EVALUATION_ENTRYPOINT_REVISION = '1'
export const EVALUATION_RUNTIME_ROLE = 'orca-offline-bridge'

const defRef = (name: string, revision = '1') => ({ name, revision })

export function toContractId(raw: string, fallback: string): string {
  const trimmed = raw.trim()
  if (CONTRACT_ID_PATTERN.test(trimmed)) {
    return trimmed
  }
  const sanitized = trimmed
    .replace(/[^A-Za-z0-9._:/@+-]+/g, '_')
    .replace(/^[^A-Za-z0-9]+/, '')
    .slice(0, 256)
  return CONTRACT_ID_PATTERN.test(sanitized) ? sanitized : fallback
}

export function numberToCanonicalDecimal(value: number): DecimalString {
  if (!Number.isFinite(value)) {
    throw new PublicError('InvalidRequest', {
      stage: 'prepare',
      message: `Cannot encode non-finite number as DecimalString: ${value}`
    })
  }
  if (value === 0) {
    return '0'
  }
  const sign = value < 0 ? '-' : ''
  const raw = Math.abs(value).toString()
  let expanded = raw
  if (raw.includes('e') || raw.includes('E')) {
    const [coeff, expText] = raw.toLowerCase().split('e')
    const exp = Number.parseInt(expText, 10)
    const [intPart, fracPart = ''] = coeff.split('.')
    const digits = intPart + fracPart
    const decimalPos = intPart.length + exp
    expanded =
      decimalPos <= 0
        ? `0.${'0'.repeat(-decimalPos)}${digits}`
        : decimalPos >= digits.length
          ? `${digits}${'0'.repeat(decimalPos - digits.length)}`
          : `${digits.slice(0, decimalPos)}.${digits.slice(decimalPos)}`
  }
  const normalized = expanded.includes('.')
    ? expanded.replace(/0+$/, '').replace(/\.$/, '')
    : expanded
  const result = normalized === '0' ? '0' : `${sign}${normalized}`
  const isValid: boolean = isDecimalString(result)
  if (!isValid) {
    throw new PublicError('InvalidRequest', {
      stage: 'prepare',
      message: `Formatted decimal '${result}' failed canonical DecimalString validation.`
    })
  }
  return result
}

function buildSamplingProtocol(gate: AiInfraStructuredGate): SamplingProtocol {
  return {
    mode: 'abba_paired',
    order: ['AB', 'BA'],
    repetitions:
      gate.decisionRule === 'paired_ci'
        ? Math.max(PAIRED_CI_MIN_PAIRS, gate.minPairs)
        : (gate.minPairs ?? 1),
    decisionMode: gate.decisionRule === 'paired_ci' ? 'paired_ci' : 'report_only',
    minImprovementPct: numberToCanonicalDecimal(gate.minImprovementPct),
    direction: gate.direction
  }
}

function buildMetricDefinitions(gate: AiInfraStructuredGate): MetricDefinition[] {
  const primaryId = toContractId(gate.metricKey, 'primary_metric')
  const improvement = numberToCanonicalDecimal(gate.minImprovementPct)
  const metrics: MetricDefinition[] = [
    {
      metricId: primaryId,
      workload: 'default',
      metric: primaryId,
      unit: gate.unit,
      scope: 'run',
      statistic: 'median',
      direction: gate.direction,
      minImprovementPct: improvement,
      gain: true,
      gainThreshold: improvement,
      thresholdType: 'relative_percent'
    }
  ]
  if (gate.qualityFloor) {
    const floorId = toContractId(gate.qualityFloor.metricKey, 'quality_floor')
    metrics.push({
      metricId: floorId,
      workload: 'default',
      metric: floorId,
      unit: gate.qualityFloor.unit ?? 'ratio',
      scope: 'run',
      statistic: 'value',
      direction: 'maximize',
      ...(gate.qualityFloor.minValue >= 0
        ? {
            gainThreshold: numberToCanonicalDecimal(gate.qualityFloor.minValue),
            thresholdType: 'absolute' as const
          }
        : {})
    })
  }
  return metrics
}

function buildRequiredEvidence(
  gate: AiInfraStructuredGate,
  controlDomain: string
): RequiredEvidenceRule[] {
  const rule = (
    checkId: string,
    allowedProducerKinds: string[],
    phase: 'preparing' | 'running' | 'finalizing',
    schemaName: string,
    forClaims: ('F' | 'C' | 'M')[]
  ): RequiredEvidenceRule => ({
    checkId,
    checkerRevision: '1',
    allowedProducerKinds,
    subject: 'candidate',
    phase,
    artifactSchema: defRef(schemaName),
    matchingRuleRevision: '1',
    allowedControlDomains: [controlDomain],
    forClaims
  })
  return [
    rule('format', ['harness_capture'], 'preparing', 'format-proof', ['F']),
    rule('grader', ['task_worker', 'harness_capture'], 'finalizing', 'grader-proof', ['C']),
    rule('samples', ['harness_capture', 'task_worker'], 'running', 'samples-proof', ['M']),
    rule('cleanup', ['harness_capture'], 'finalizing', 'cleanup-proof', ['M']),
    ...(gate.decisionRule === 'point'
      ? [rule('point_gate', ['harness_capture'], 'finalizing', 'point-gate-proof', ['M'])]
      : [])
  ]
}

function buildTaskParameters(
  runId: string,
  gate: AiInfraStructuredGate,
  candidateKind: 'git-commit' | 'folder-tree',
  workspaceSnapshot: WorkspaceSnapshot | null
): CanonicalJsonObject {
  const floor = gate.qualityFloor
  return {
    runId,
    gateDecisionRule: gate.decisionRule,
    metricKey: gate.metricKey,
    metricId: toContractId(gate.metricKey, 'primary_metric'),
    unit: gate.unit,
    direction: gate.direction,
    minImprovementPct: numberToCanonicalDecimal(gate.minImprovementPct),
    minPairs: gate.decisionRule === 'paired_ci' ? gate.minPairs : (gate.minPairs ?? 1),
    workspaceKind: candidateKind,
    ...(floor
      ? {
          qualityFloorMetricKey: floor.metricKey,
          qualityFloorMinValue: numberToCanonicalDecimal(floor.minValue),
          ...(floor.unit ? { qualityFloorUnit: floor.unit } : {})
        }
      : {}),
    ...(workspaceSnapshot?.workspaceKind === 'git-commit'
      ? { baselineHeadCommit: workspaceSnapshot.headCommit }
      : workspaceSnapshot?.workspaceKind === 'folder-tree'
        ? { baselineFolderTreeSha256: workspaceSnapshot.folderTreeSha256 }
        : {})
  }
}

const claimDef = (
  claimId: 'F' | 'C' | 'M',
  ruleName: string,
  requiredChecks: string[],
  requiresMeasurement: boolean
) => ({
  claimId,
  validationScope: EVALUATION_VALIDATION_SCOPE,
  decisionRule: defRef(ruleName),
  requiredChecks,
  requiresCompletedMeasurement: requiresMeasurement,
  requiresCleanupConfirmed: requiresMeasurement
})

export function buildProtocolFromStructuredGate(params: {
  readonly runId: string
  readonly gate: AiInfraStructuredGate
  readonly candidateKind: 'git-commit' | 'folder-tree'
  readonly controlDomain: string
  readonly workerRef: ArtifactRef
  readonly baselineResource: ProtocolResource | null
  readonly workspaceSnapshot: WorkspaceSnapshot | null
}): ProtocolV1 {
  const {
    runId,
    gate,
    candidateKind,
    controlDomain,
    workerRef,
    baselineResource,
    workspaceSnapshot
  } = params
  const mChecks =
    gate.decisionRule === 'point' ? ['samples', 'point_gate', 'cleanup'] : ['samples', 'cleanup']
  return {
    schemaVersion: 1,
    task: defRef('orca-ai-infra-eval'),
    grader: defRef('orca-offline-grader'),
    operation: 'evaluate',
    validationScope: EVALUATION_VALIDATION_SCOPE,
    candidateContract: {
      kind: candidateKind,
      inputRole: 'candidate',
      formatSchema: defRef('orca-workspace-snapshot'),
      identityRule: defRef(
        candidateKind === 'git-commit' ? 'git-commit-sha' : 'folder-tree-sha256'
      ),
      entrypoint: null,
      requiredPaths: [],
      allowedContent: {},
      modificationReceiptRequired: false
    },
    workerRecipe: {
      recipeRevision: '1',
      runtimeRole: EVALUATION_RUNTIME_ROLE,
      entrypointKind: 'evaluator',
      entrypoint: EVALUATION_ENTRYPOINT,
      entrypointRevision: EVALUATION_ENTRYPOINT_REVISION,
      codeSha256: workerRef.sha256,
      args: ['--offline-bridge'],
      inputRoles: ['candidate'],
      outputs: [
        {
          role: 'grader',
          path: 'outputs/grader.json',
          mediaType: 'application/json',
          formatSchema: defRef('grader-proof'),
          required: true
        }
      ],
      requiredCapabilities: ['offline-assessment']
    },
    inputRequirements: { candidateRole: 'candidate' },
    claimDefinitions: [
      claimDef('F', 'orca-format-v1', ['format'], false),
      claimDef('C', 'orca-correctness-v1', ['grader'], false),
      claimDef('M', 'orca-measurement-v1', mChecks, true)
    ],
    metricDefinitions: buildMetricDefinitions(gate),
    requiredEvidence: buildRequiredEvidence(gate, controlDomain),
    taskParameters: buildTaskParameters(runId, gate, candidateKind, workspaceSnapshot),
    baseline: baselineResource,
    reference: null,
    qualityReference: null,
    sampling: buildSamplingProtocol(gate),
    feedbackVisibility: ['format', 'grader', 'samples', 'cleanup'],
    budgetPolicyRefs: [],
    resources: [
      {
        role: EVALUATION_WORKER_ROLE,
        artifact: workerRef,
        formatSchema: defRef('worker-code'),
        requiredFor: ['prepare', 'execute']
      }
    ],
    displayNotes: ''
  }
}
