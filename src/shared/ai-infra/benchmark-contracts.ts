import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import {
  isCanonicalJsonObject,
  MAX_SAFE_INTEGER,
  type CanonicalJsonObject,
  type DecimalString
} from './canonical-json'
import {
  artifactRefSchema,
  candidateDescriptorSchema,
  contractIdSchema,
  decimalStringSchema,
  definitionRefSchema,
  nonNegativeDecimalStringSchema,
  preparedRefSchema,
  recordRefSchema,
  sha256DigestSchema,
  sha256HexSchema,
  utcTimestampSchema
} from './execution-contract'
import { verdictSchema, type Verdict } from './run-verdict'

const uniqueStrings = (items: readonly string[]): boolean => new Set(items).size === items.length
const posInt = (): z.ZodNumber => z.number().int().min(1).max(MAX_SAFE_INTEGER)
const uniqueIds = () => z.array(contractIdSchema).min(1).refine(uniqueStrings, 'Duplicate item')

const canonicalJsonObjectSchema = lazyZodSchema(() =>
  z.custom<CanonicalJsonObject>(
    isCanonicalJsonObject,
    'Value must be canonical inferrsi-json-v1 object'
  )
)

export const WORKSPACE_CANDIDATE_KINDS = ['git-commit', 'folder-tree', 'text'] as const
export type WorkspaceCandidateKind = (typeof WORKSPACE_CANDIDATE_KINDS)[number]

export const CLAIM_IDS = ['F', 'C', 'M'] as const
export type ClaimId = (typeof CLAIM_IDS)[number]

export const METRIC_DIRECTIONS = ['minimize', 'maximize'] as const
export type MetricDirection = (typeof METRIC_DIRECTIONS)[number]

export const ELIGIBILITY_STATUSES = ['eligible', 'ineligible', 'unknown'] as const
export type EligibilityStatus = (typeof ELIGIBILITY_STATUSES)[number]

export const RESOURCE_USES = ['prepare', 'execute', 'assess'] as const
export type ResourceUse = (typeof RESOURCE_USES)[number]

export const candidateContractSchema = lazyZodSchema(() =>
  z.strictObject({
    kind: z.enum(WORKSPACE_CANDIDATE_KINDS),
    inputRole: contractIdSchema,
    formatSchema: definitionRefSchema,
    identityRule: definitionRefSchema,
    entrypoint: z.string().min(1).nullable(),
    requiredPaths: z.array(z.string().min(1)),
    allowedContent: canonicalJsonObjectSchema,
    modificationReceiptRequired: z.boolean()
  })
)
export type CandidateContract = z.infer<typeof candidateContractSchema>

export const expectedCandidateSchema = lazyZodSchema(() =>
  z.strictObject({
    candidateId: contractIdSchema,
    sha256: sha256HexSchema,
    formatSchema: definitionRefSchema,
    gitCommit: z
      .string()
      .regex(/^[0-9a-f]{7,64}$/i)
      .optional(),
    folderTreeSha256: sha256HexSchema.optional()
  })
)
export type ExpectedCandidate = z.infer<typeof expectedCandidateSchema>

export const protocolResourceSchema = lazyZodSchema(() =>
  z.strictObject({
    role: contractIdSchema,
    artifact: artifactRefSchema,
    formatSchema: definitionRefSchema,
    requiredFor: z.array(z.enum(RESOURCE_USES)).min(1).refine(uniqueStrings, 'Duplicate use')
  })
)
export type ProtocolResource = z.infer<typeof protocolResourceSchema>

export const workerRecipeSchema = lazyZodSchema(() =>
  z.strictObject({
    recipeRevision: contractIdSchema,
    runtimeRole: contractIdSchema,
    entrypointKind: contractIdSchema,
    entrypoint: contractIdSchema,
    entrypointRevision: contractIdSchema,
    codeSha256: sha256HexSchema,
    args: z.array(z.string().min(1)),
    inputRoles: z.array(contractIdSchema),
    outputs: z.array(
      z.strictObject({
        role: contractIdSchema,
        path: z.string().min(1),
        mediaType: z.string().min(1),
        formatSchema: definitionRefSchema,
        required: z.boolean()
      })
    ),
    requiredCapabilities: z.array(contractIdSchema)
  })
)
export type WorkerRecipe = z.infer<typeof workerRecipeSchema>
export type WorkerOutputSpec = WorkerRecipe['outputs'][number]

export const requiredEvidenceRuleSchema = lazyZodSchema(() =>
  z.strictObject({
    checkId: contractIdSchema,
    checkerRevision: contractIdSchema,
    allowedProducerKinds: uniqueIds(),
    subject: contractIdSchema,
    phase: z.enum(['preparing', 'running', 'finalizing']),
    artifactSchema: definitionRefSchema,
    matchingRuleRevision: contractIdSchema,
    allowedControlDomains: uniqueIds(),
    forClaims: z.array(z.enum(CLAIM_IDS)).min(1).refine(uniqueStrings, 'Duplicate claim')
  })
)
export type RequiredEvidenceRule = z.infer<typeof requiredEvidenceRuleSchema>

export const claimDefinitionSchema = lazyZodSchema(() =>
  z.strictObject({
    claimId: z.enum(CLAIM_IDS),
    validationScope: contractIdSchema,
    decisionRule: definitionRefSchema,
    requiredChecks: uniqueIds(),
    requiresCompletedMeasurement: z.boolean(),
    requiresCleanupConfirmed: z.boolean()
  })
)
export type ClaimDefinition = z.infer<typeof claimDefinitionSchema>

export const metricDefinitionSchema = lazyZodSchema(() =>
  z.strictObject({
    metricId: contractIdSchema,
    workload: contractIdSchema,
    metric: contractIdSchema,
    unit: z.string().min(1),
    scope: contractIdSchema,
    statistic: z.enum(['median', 'mean', 'p50', 'p95', 'p99', 'value']),
    direction: z.enum(METRIC_DIRECTIONS),
    minImprovementPct: nonNegativeDecimalStringSchema.optional(),
    parentRegressionLimit: nonNegativeDecimalStringSchema.optional(),
    cumulativeRegressionLimit: nonNegativeDecimalStringSchema.optional(),
    gain: z.boolean().optional(),
    gainThreshold: nonNegativeDecimalStringSchema.optional(),
    thresholdType: z.enum(['relative_percent', 'absolute']).optional(),
    neutralBandTolerance: nonNegativeDecimalStringSchema.optional()
  })
)
export type MetricDefinition = z.infer<typeof metricDefinitionSchema>

export const samplingProtocolSchema = lazyZodSchema(() =>
  z.discriminatedUnion('mode', [
    z.strictObject({
      mode: z.literal('abba_paired'),
      order: z.array(z.enum(['AB', 'BA'])).min(1),
      repetitions: posInt(),
      decisionMode: z.enum(['paired_ci', 'report_only']).optional(),
      minImprovementPct: nonNegativeDecimalStringSchema.optional(),
      direction: z.enum(METRIC_DIRECTIONS).optional()
    }),
    z.strictObject({
      mode: z.literal('service_reuse'),
      baselineRepetitions: posInt(),
      candidateRepetitions: posInt(),
      screening: z.boolean().optional()
    })
  ])
)
export type SamplingProtocol = z.infer<typeof samplingProtocolSchema>

export const protocolV1Schema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    task: definitionRefSchema,
    grader: definitionRefSchema,
    operation: z.literal('evaluate'),
    validationScope: contractIdSchema,
    candidateContract: candidateContractSchema,
    workerRecipe: workerRecipeSchema,
    inputRequirements: z.strictObject({ candidateRole: contractIdSchema }),
    claimDefinitions: z.array(claimDefinitionSchema).min(1),
    metricDefinitions: z.array(metricDefinitionSchema),
    requiredEvidence: z.array(requiredEvidenceRuleSchema).min(1),
    taskParameters: canonicalJsonObjectSchema,
    baseline: protocolResourceSchema.nullable(),
    reference: protocolResourceSchema.nullable(),
    qualityReference: protocolResourceSchema.nullable(),
    sampling: samplingProtocolSchema,
    feedbackVisibility: z.array(contractIdSchema),
    budgetPolicyRefs: z.array(definitionRefSchema),
    resources: z.array(protocolResourceSchema),
    displayNotes: z.string()
  })
)
export type ProtocolV1 = z.infer<typeof protocolV1Schema>

export const prepareRequestSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    task: definitionRefSchema,
    operation: z.literal('evaluate'),
    validationScope: contractIdSchema,
    inputPins: z.array(protocolResourceSchema),
    taskParameters: canonicalJsonObjectSchema,
    comparisonConditions: canonicalJsonObjectSchema,
    expectedCandidate: expectedCandidateSchema.nullable(),
    budgetPolicyRefs: z.array(definitionRefSchema)
  })
)
export type PrepareRequest = z.infer<typeof prepareRequestSchema>

export const preparedEvaluationSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    preparedId: sha256DigestSchema,
    task: definitionRefSchema,
    grader: definitionRefSchema,
    operation: z.literal('evaluate'),
    validationScope: contractIdSchema,
    protocol: artifactRefSchema,
    protocolDigest: sha256DigestSchema,
    candidateContract: candidateContractSchema,
    expectedCandidate: expectedCandidateSchema.nullable(),
    requiredEvidence: z.array(requiredEvidenceRuleSchema).min(1),
    recipe: workerRecipeSchema,
    resources: z.array(protocolResourceSchema),
    createdAt: utcTimestampSchema.nullable(),
    displayNotes: z.string()
  })
)
export type PreparedEvaluation = z.infer<typeof preparedEvaluationSchema>

export const claimResultSchema = lazyZodSchema(() =>
  z.strictObject({
    claimId: z.enum(CLAIM_IDS),
    validationScope: contractIdSchema,
    verdict: verdictSchema,
    reasons: z.array(contractIdSchema),
    evidence: z.array(artifactRefSchema),
    missingEvidence: z.array(contractIdSchema),
    limitations: z.array(z.string())
  })
)
export type ClaimResult = z.infer<typeof claimResultSchema>

export const eligibilityEntrySchema = lazyZodSchema(() =>
  z.strictObject({
    validationScope: contractIdSchema,
    status: z.enum(ELIGIBILITY_STATUSES),
    reasons: z.array(contractIdSchema)
  })
)
export type EligibilityEntry = z.infer<typeof eligibilityEntrySchema>

const assessmentRefSchema = lazyZodSchema(() =>
  z.strictObject({ assessmentId: sha256DigestSchema, artifact: artifactRefSchema })
)
export type AssessmentRef = z.infer<typeof assessmentRefSchema>

export const assessmentResultSchema = lazyZodSchema(() =>
  z.strictObject({
    schemaVersion: z.literal(1),
    assessmentId: sha256DigestSchema,
    task: definitionRefSchema,
    grader: definitionRefSchema,
    assessor: definitionRefSchema,
    preparedRef: preparedRefSchema,
    recordRef: recordRefSchema,
    protocolDigest: sha256DigestSchema,
    candidate: candidateDescriptorSchema.nullable(),
    attemptId: contractIdSchema,
    claims: z.array(claimResultSchema).min(1),
    metrics: z.array(
      z.strictObject({
        metricId: contractIdSchema,
        workload: contractIdSchema,
        metric: contractIdSchema,
        unit: z.string().min(1),
        scope: contractIdSchema,
        statistic: z.string().min(1),
        direction: z.enum(METRIC_DIRECTIONS),
        value: decimalStringSchema.nullable(),
        rawSamples: z.array(artifactRefSchema)
      })
    ),
    comparison: z.array(
      z.strictObject({ relation: contractIdSchema, against: assessmentRefSchema })
    ),
    eligibility: z.array(eligibilityEntrySchema).min(1),
    evidenceArtifacts: z.array(artifactRefSchema),
    assessedAt: utcTimestampSchema,
    supersedes: assessmentRefSchema.nullable(),
    derivedFrom: z.array(assessmentRefSchema),
    limitations: z.array(z.string())
  })
)
export type AssessmentResult = z.infer<typeof assessmentResultSchema>

export type DomainValidatorInput = {
  readonly bytes: Uint8Array
  readonly mediaType: string
  readonly formatSchema: { readonly name: string; readonly revision: string }
  readonly parameters: CanonicalJsonObject
}

export type DomainValidatorOutcome = {
  readonly verdict: Verdict
  readonly reasons: string[]
  readonly extractedMetrics?: Record<string, DecimalString>
}

export type DomainValidator = {
  readonly name: string
  readonly revision: string
  validate(input: DomainValidatorInput): Promise<DomainValidatorOutcome> | DomainValidatorOutcome
}
