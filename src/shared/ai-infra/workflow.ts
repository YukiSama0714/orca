import { z } from 'zod'
import { lazyZodSchema } from '../schema/lazy-zod-schema'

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

export const aiInfraCreate = lazyZodSchema(() =>
  z.strictObject({
    workspaceId: z.string().min(1).max(8192),
    goal: z.string().trim().min(1).max(24000),
    facts: z.string().max(120000).optional(),
    designRoute: z.enum(routes),
    ssh: aiInfraSsh.optional(),
    opusProvider: z.enum(['claude', 'antigravity']).optional(),
    template: z.enum(['vllm', 'fcfs']).optional()
  })
)

export const aiInfraDecision = lazyZodSchema(() =>
  z.strictObject({
    gate: z.string().min(1).max(100),
    token: z.string().min(1).max(200),
    decision: z.string().min(1).max(100),
    note: z.string().max(24000).optional(),
    criteria: z.string().max(24000).optional(),
    repository: z.string().max(8192).optional(),
    commit: z
      .string()
      .regex(/^[0-9a-f]{7,64}$/i)
      .optional(),
    designRoute: z.enum(routes).optional()
  })
)

export const aiInfraRun = lazyZodSchema(() =>
  z.object({
    id: z.string(),
    workspaceId: z.string(),
    goal: z.string(),
    status: z.string(),
    phase: z.string(),
    designRoute: z.enum(routes).optional(),
    updatedAt: z.string(),
    location: z.string(),
    error: z.string().optional(),
    canDistillLessons: z.boolean().optional(),
    hasExperimentLedger: z.boolean().optional(),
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
  create(input: AiInfraCreate): Promise<AiInfraRun>
  advance(id: string): Promise<AiInfraRun>
  decide(id: string, input: AiInfraDecision): Promise<AiInfraRun>
  distillLessons(id: string): Promise<AiInfraRun>
  readArtifact(id: string, stageId: string, name: string): Promise<string>
  readTaskContext(id: string, stageId: string): Promise<AiInfraTaskContext>
  readTaskMaterial(id: string, stageId: string, name: string): Promise<string>
  readIsolatedChat(id: string, stageId: string, cursor?: string): Promise<AiInfraIsolatedChatPage>
  probe(target: AiInfraSsh): Promise<{ hostname: string; python: string }>
}
