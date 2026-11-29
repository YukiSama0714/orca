import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'
import {
  PAIRED_CI_MIN_PAIRS,
  aiInfraNarrativeContradiction,
  aiInfraOfflineAssessmentSummary,
  aiInfraQualityFloor,
  aiInfraStructuredGate,
  type AiInfraNarrativeContradiction,
  type AiInfraOfflineAssessmentSummary,
  type AiInfraQualityFloor,
  type AiInfraStructuredGate
} from './workflow-structured-gate'

export {
  PAIRED_CI_MIN_PAIRS,
  aiInfraNarrativeContradiction,
  aiInfraOfflineAssessmentSummary,
  aiInfraQualityFloor,
  aiInfraStructuredGate,
  type AiInfraNarrativeContradiction,
  type AiInfraOfflineAssessmentSummary,
  type AiInfraQualityFloor,
  type AiInfraStructuredGate
}

export const aiInfraSsh = lazyZodSchema(() =>
  z.strictObject({
    host: z.string().max(512),
    savedId: z.string().max(200).optional(),
    port: z.number().int().min(1).max(65535).optional(),
    workdir: z.string().min(1).max(4096),
    python: z.string().max(4096).optional(),
    sourceRoot: z.string().max(4096).optional()
  })
)

const routes = ['single', 'dual', 'strict'] as const
const templates = ['vllm', 'fcfs'] as const
const opusProviders = ['claude', 'antigravity'] as const

export const aiInfraCreate = lazyZodSchema(() =>
  z.strictObject({
    workspaceId: z.string().min(1).max(8192),
    goal: z.string().trim().min(1).max(24000),
    facts: z.string().max(120000).optional(),
    designRoute: z.enum(routes),
    ssh: aiInfraSsh.optional(),
    opusProvider: z.enum(opusProviders).optional(),
    template: z.enum(templates).optional(),
    skipFacts: z.boolean().optional()
  })
)

export const aiInfraRunDefaults = lazyZodSchema(() =>
  z.strictObject({
    template: z.enum(templates),
    designRoute: z.enum(routes),
    opusProvider: z.enum(opusProviders),
    skipFacts: z.boolean().optional(),
    ssh: aiInfraSsh.optional()
  })
)
export type AiInfraRunDefaults = z.infer<typeof aiInfraRunDefaults>

export const aiInfraRunDraft = lazyZodSchema(() =>
  aiInfraRunDefaults.extend({
    goal: z.string().trim().min(1).max(24000),
    facts: z.string().max(120000).optional()
  })
)
export type AiInfraRunDraft = z.infer<typeof aiInfraRunDraft>

export const aiInfraPreflightRequest = lazyZodSchema(() =>
  z.strictObject({
    workspaceId: z.string().min(1).max(8192),
    opusProvider: z.enum(opusProviders).optional(),
    designRoute: z.enum(routes).optional(),
    relist: z.boolean().optional(),
    scope: z.enum(['all', 'strict']).optional()
  })
)
export type AiInfraPreflightRequest = z.infer<typeof aiInfraPreflightRequest>

export const aiInfraPreflightCheck = lazyZodSchema(() =>
  z.object({
    agent: z.enum(['antigravity', 'claude', 'codex']),
    model: z.string(),
    roleIds: z.array(z.enum(['gemini', 'opus', 'sol', 'astra'])),
    status: z.enum([
      'ready',
      'missing_model',
      'listing_pending',
      'listing_unavailable',
      'chat_surface_disabled',
      'chat_surface_unsupported'
    ]),
    launchReason: z.string().optional()
  })
)
export type AiInfraPreflightCheck = z.infer<typeof aiInfraPreflightCheck>

export const aiInfraPreflightStrictPair = lazyZodSchema(() =>
  z.object({
    status: z.enum(['ready', 'missing', 'invalid', 'unsupported']),
    reasonCode: z
      .enum([
        'missing_file',
        'not_private_file',
        'too_large',
        'invalid_json',
        'invalid_schema',
        'unsupported_platform',
        'validation_failed'
      ])
      .optional()
  })
)
export type AiInfraPreflightStrictPair = z.infer<typeof aiInfraPreflightStrictPair>

export const aiInfraPreflight = lazyZodSchema(() =>
  z.object({
    ready: z.boolean(),
    runtimeErrorCode: z
      .enum(['runtime_unavailable', 'workspace_not_local', 'catalog_unavailable'])
      .optional(),
    checks: z.array(aiInfraPreflightCheck),
    strictPair: aiInfraPreflightStrictPair.optional()
  })
)
export type AiInfraPreflight = z.infer<typeof aiInfraPreflight>

export const aiInfraDecision = lazyZodSchema(() =>
  z.strictObject({
    gate: z.string().min(1).max(100),
    token: z.string().min(1).max(200),
    decision: z.string().min(1).max(100),
    note: z.string().max(24000).optional(),
    criteria: z.string().max(24000).optional(),
    structuredGate: aiInfraStructuredGate.optional(),
    repository: z.string().max(8192).optional(),
    commit: z
      .string()
      .regex(/^[0-9a-f]{7,64}$/i)
      .optional(),
    designRoute: z.enum(routes).optional()
  })
)

export const aiInfraFork = lazyZodSchema(() =>
  z.strictObject({
    sourceRunId: z.uuid(),
    workspaceId: aiInfraCreate.shape.workspaceId,
    goal: aiInfraCreate.shape.goal.optional(),
    designRoute: aiInfraCreate.shape.designRoute,
    opusProvider: aiInfraCreate.shape.opusProvider
  })
)
export type AiInfraFork = z.infer<typeof aiInfraFork>

export const AI_INFRA_MAX_FAMILY_RUNS = 32
export const aiInfraCompareFamilyRequest = lazyZodSchema(() =>
  z.strictObject({
    primaryRunId: z.uuid(),
    runIds: z.array(z.uuid()),
    workspaceId: aiInfraCreate.shape.workspaceId
  })
)
export type AiInfraCompareFamilyRequest = z.infer<typeof aiInfraCompareFamilyRequest>

export const aiInfraFamilyComparison = lazyZodSchema(() =>
  z.strictObject({
    baselineFamilyKey: z.string(),
    variantCount: z.number().int().nonnegative(),
    text: z.string()
  })
)
export type AiInfraFamilyComparison = z.infer<typeof aiInfraFamilyComparison>

export const aiInfraRun = lazyZodSchema(() =>
  z.object({
    id: z.string(),
    workspaceId: z.string(),
    goal: z.string(),
    status: z.string(),
    phase: z.string(),
    designRoute: z.enum(routes).optional(),
    template: z.enum(templates).optional(),
    opusProvider: z.enum(opusProviders).optional(),
    updatedAt: z.string(),
    location: z.string(),
    error: z.string().optional(),
    errorCode: z.enum(['stale_fork_source']).optional(),
    staleForkSourceRunId: z.uuid().optional(),
    recoveryRequired: z.boolean().optional(),
    recoveryReason: z.string().optional(),
    canForkBaseline: z.boolean().optional(),
    hasVariantComparison: z.boolean().optional(),
    baselineFamilyKey: z.string().optional(),
    forkedFrom: z
      .object({ sourceRun: z.string(), rootRunId: z.uuid(), parentRunId: z.uuid() })
      .optional(),
    canDistillLessons: z.boolean().optional(),
    hasExperimentLedger: z.boolean().optional(),
    offlineAssessment: aiInfraOfflineAssessmentSummary.optional(),
    gate: z
      .object({
        id: z.string(),
        token: z.string(),
        choices: z.array(z.string()),
        draft: z.string().optional(),
        questions: z.string().optional(),
        summary: z.string().optional(),
        currentCriteria: z.string().optional(),
        proposedAmendment: z.string().optional(),
        recommendation: z
          .enum(['revise', 'revise_design', 'develop', 'replan_baseline', 'supplement', 'stop'])
          .optional(),
        triageStageId: z.string().optional(),
        analysisStageId: z.string().optional()
      })
      .optional(),
    decisions: z
      .array(
        z.object({
          id: z.string(),
          gate: z.string(),
          decision: z.string(),
          note: z.string(),
          criteria: z.string().optional(),
          structuredGate: aiInfraStructuredGate.optional(),
          commit: z.string().optional(),
          at: z.string().optional(),
          subjects: z.record(z.string(), z.string())
        })
      )
      .optional(),
    stages: z.array(
      z.object({
        id: z.string(),
        role: z.string(),
        model: z.string(),
        resolvedModel: z.string().optional(),
        provider: z.string().optional(),
        status: z.string(),
        imported: z.boolean().optional(),
        session: z.string().optional(),
        dispatchId: z.string().optional(),
        chatVisibility: z.enum(['awaiting_pair', 'isolated']).optional(),
        wait: z
          .object({
            kind: z.enum(['waiting_worker_receipt', 'provider_usage_limit', 'stalled']),
            endedAt: z.number(),
            retryAt: z.number().optional(),
            stalled: z.boolean().optional()
          })
          .optional(),
        artifacts: z.array(z.string())
      })
    )
  })
)

export type AiInfraRun = z.infer<typeof aiInfraRun>
export type AiInfraStage = AiInfraRun['stages'][number]
export type AiInfraCreate = z.infer<typeof aiInfraCreate>
export type AiInfraSsh = z.infer<typeof aiInfraSsh>
export type AiInfraDecision = z.infer<typeof aiInfraDecision>

export function activeWorkflowStages(
  run: Pick<AiInfraRun, 'status' | 'phase' | 'stages'>
): AiInfraStage[] {
  if (run.status === 'completed' || run.status === 'stopped' || run.status === 'archived') {
    return []
  }
  return run.stages.filter(
    (stage) =>
      (stage.status === 'ready' || stage.status === 'running') &&
      (run.phase !== 'meta_review' || stage.role === 'meta_review')
  )
}

export const aiInfraTaskContext = lazyZodSchema(() =>
  z.object({ prompt: z.string(), materials: z.array(z.string()) })
)
export type AiInfraTaskContext = z.infer<typeof aiInfraTaskContext>

export const aiInfraIsolatedChatPage = lazyZodSchema(() =>
  z.object({
    messages: z.array(z.object({ id: z.string().min(1), role: z.string(), text: z.string() })),
    nextCursor: z.string().nullable(),
    clipped: z.boolean().optional()
  })
)
export type AiInfraIsolatedChatPage = z.infer<typeof aiInfraIsolatedChatPage>

export type AiInfraApi = {
  list(workspaceId: string): Promise<AiInfraRun[]>
  get(id: string): Promise<AiInfraRun>
  getDefaults(workspaceId: string): Promise<AiInfraRunDefaults | null>
  getRunDraft(id: string, workspaceId: string): Promise<AiInfraRunDraft>
  preflight(input: AiInfraPreflightRequest): Promise<AiInfraPreflight>
  create(input: AiInfraCreate): Promise<AiInfraRun>
  fork(input: AiInfraFork): Promise<AiInfraRun>
  compareFamily(input: AiInfraCompareFamilyRequest): Promise<AiInfraFamilyComparison>
  advance(id: string): Promise<AiInfraRun>
  pause(id: string): Promise<AiInfraRun>
  resume(id: string): Promise<AiInfraRun>
  decide(id: string, input: AiInfraDecision): Promise<AiInfraRun>
  distillLessons(id: string): Promise<AiInfraRun>
  readArtifact(id: string, stageId: string, name: string): Promise<string>
  readTaskContext(id: string, stageId: string): Promise<AiInfraTaskContext>
  readTaskMaterial(id: string, stageId: string, name: string): Promise<string>
  readIsolatedChat(id: string, stageId: string, cursor?: string): Promise<AiInfraIsolatedChatPage>
  probe(target: AiInfraSsh): Promise<{ hostname: string; python: string }>
}
