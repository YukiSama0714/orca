import { z } from 'zod'
import { aiInfraCreate, aiInfraRunDraft } from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { CREATION_REQUEST_MAX_BYTES, readContainedPrivateFile } from './profile-file-store'
import { frozenExecutionTargetSchema } from './workflow-ssh'

const sha256 = lazyZodSchema(() => z.string().regex(/^[0-9a-f]{64}$/))
const frozenBaseline = lazyZodSchema(() =>
  aiInfraRunDraft
    .pick({ goal: true, designRoute: true, template: true, opusProvider: true })
    .extend({
      workspaceId: aiInfraCreate.shape.workspaceId,
      location: z.string(),
      executionTarget: frozenExecutionTargetSchema.nullish(),
      baselineFamilyKey: sha256,
      snapshotSha256: sha256
    })
)
export const inspectedBaseline = lazyZodSchema(() =>
  frozenBaseline.extend({ id: z.uuid() }).strict()
)

const creationRequestSchema = lazyZodSchema(() =>
  aiInfraRunDraft
    .partial()
    .required({ goal: true })
    .omit({ ssh: true })
    .extend({
      id: z.uuid().optional(),
      workspaceId: aiInfraCreate.shape.workspaceId.optional(),
      runId: z.string().min(1).optional(),
      terminal: z.string().min(1).optional(),
      facts: z.string().max(120000).nullish(),
      executionTarget: frozenExecutionTargetSchema.optional()
    })
    .loose()
)

export const forkCreationRecord = lazyZodSchema(() => {
  const attempt = frozenBaseline
    .extend({
      id: z.uuid(),
      sourceRunId: z.uuid(),
      sourceGoal: aiInfraCreate.shape.goal,
      workspace: z.string().min(1),
      opusModel: z.string().min(1),
      updatedAt: z.iso.datetime()
    })
    .strict()
  const bound = attempt.extend({ terminal: z.string().min(1), runId: z.string().min(1) })
  return z.discriminatedUnion('state', [
    attempt.extend({ state: z.literal('pending_bind') }),
    bound.extend({ state: z.literal('bound') }),
    bound.extend({ state: z.literal('stale_snapshot'), error: z.string().min(1) })
  ])
})
export type ForkCreationRecord = z.infer<typeof forkCreationRecord>
export type BoundFork = Extract<ForkCreationRecord, { state: 'bound' }>
export type WorkflowAdmission = Awaited<ReturnType<typeof readWorkflowAdmissionRecord>>

export async function readWorkflowAdmissionRecord(
  id: string,
  options?: Parameters<typeof readContainedPrivateFile>[3]
) {
  const segments = ['ai-infra', z.uuid().parse(id)]
  const [creation, fork] = await Promise.all(
    ['creation.json', 'fork-creation.json'].map((file) =>
      readContainedPrivateFile(segments, file, CREATION_REQUEST_MAX_BYTES, options)
    )
  )
  if (creation.kind !== 'missing' && fork.kind !== 'missing') {
    throw new Error('The AI Infra run has ambiguous admission records.')
  }
  if (fork.kind !== 'missing') {
    if (fork.kind === 'ready') {
      const record = forkCreationRecord.safeParse(parseJson(fork.bytes))
      if (record.success && record.data.id === id && record.data.sourceRunId !== id) {
        return { kind: 'fork', record: record.data } as const
      }
    }
    throw new Error('The AI Infra fork creation request is invalid.')
  }
  if (creation.kind !== 'missing') {
    if (creation.kind === 'ready') {
      const raw = parseJson(creation.bytes)
      const record = creationRequestSchema.safeParse(raw)
      if (record.success && (record.data.id === undefined || record.data.id === id)) {
        return { kind: 'creation', record: record.data, raw } as const
      }
    }
    throw new Error('The AI Infra run creation request is invalid.')
  }
  return { kind: 'missing' } as const
}

function parseJson(bytes: Buffer): unknown {
  try {
    return JSON.parse(bytes.toString('utf8'))
  } catch {
    return undefined
  }
}

export function buildForkEnginePayload(record: BoundFork, sourceRoot: string) {
  const {
    id,
    workspaceId,
    workspace,
    terminal,
    runId,
    goal,
    designRoute,
    opusProvider,
    opusModel
  } = record
  return {
    id,
    workspaceId,
    workspace,
    terminal,
    runId,
    goal,
    designRoute,
    opusProvider,
    opusModel,
    sourceRoot,
    expectedSnapshotSha256: record.snapshotSha256
  }
}
