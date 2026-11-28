import { createHash } from 'node:crypto'
import { z } from 'zod'
import {
  aiInfraRunDefaults,
  aiInfraRunDraft,
  type AiInfraRunDefaults,
  type AiInfraRunDraft
} from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import {
  CREATION_REQUEST_MAX_BYTES,
  readContainedPrivateFile,
  WORKFLOW_DEFAULTS_MAX_BYTES,
  writeContainedPrivateFile
} from './profile-file-store'
import { frozenExecutionTargetSchema, projectNormalizedSsh } from './workflow-ssh'

const creationRequestSchema = lazyZodSchema(() =>
  aiInfraRunDraft
    .pick({ goal: true })
    .extend({
      facts: z.string().max(120000).nullish(),
      template: aiInfraRunDefaults.shape.template.optional(),
      designRoute: aiInfraRunDefaults.shape.designRoute.optional(),
      opusProvider: aiInfraRunDefaults.shape.opusProvider.optional(),
      skipFacts: aiInfraRunDefaults.shape.skipFacts,
      executionTarget: frozenExecutionTargetSchema.optional()
    })
    .strip()
)

const defaultsDirectory = ['ai-infra', 'workspace-defaults']
let sequence = 0
const latestPublishedSeq = new Map<string, number>()
const publicationTails = new Map<string, Promise<void>>()

function defaultsFile(workspaceId: string): string {
  return `${createHash('sha256').update(workspaceId).digest('hex').slice(0, 16)}.json`
}

async function readDefaults(segments: string[], file: string): Promise<AiInfraRunDefaults | null> {
  const result = await readContainedPrivateFile(segments, file, WORKFLOW_DEFAULTS_MAX_BYTES)
  if (result.kind !== 'ready') {
    return null
  }
  try {
    return aiInfraRunDefaults.parse(JSON.parse(result.bytes.toString('utf8')))
  } catch {
    return null
  }
}

export function getWorkflowDefaults(workspaceId: string): Promise<AiInfraRunDefaults | null> {
  return readDefaults(defaultsDirectory, defaultsFile(workspaceId))
}

export async function getWorkflowRunDraft(id: string): Promise<AiInfraRunDraft> {
  const segments = ['ai-infra', z.uuid().parse(id)]
  const result = await readContainedPrivateFile(
    segments,
    'creation.json',
    CREATION_REQUEST_MAX_BYTES
  )
  if (result.kind !== 'ready') {
    throw new Error('The AI Infra run creation request is missing or unreadable.')
  }
  const creation = (() => {
    try {
      return creationRequestSchema.parse(JSON.parse(result.bytes.toString('utf8')))
    } catch {
      throw new Error('The AI Infra run creation request is invalid.')
    }
  })()
  const draft = await readDefaults(segments, 'draft.json')
  return aiInfraRunDraft.parse({
    goal: creation.goal,
    facts: creation.facts ?? undefined,
    ...(draft ?? {
      template: creation.template ?? 'vllm',
      designRoute: creation.designRoute ?? 'single',
      opusProvider: creation.opusProvider ?? 'claude',
      ...(creation.skipFacts ? { skipFacts: true } : {}),
      ...(creation.executionTarget ? { ssh: projectNormalizedSsh(creation.executionTarget) } : {})
    })
  })
}

export function reserveWorkspaceDefaultsOrder(canonicalProfileDir: string, workspaceId: string) {
  return { key: `${canonicalProfileDir}\0${workspaceId}`, seq: ++sequence }
}

export async function publishWorkflowDraft(
  canonicalProfileDir: string,
  id: string,
  defaults: AiInfraRunDefaults
): Promise<void> {
  try {
    await writeContainedPrivateFile(
      ['ai-infra', id],
      'draft.json',
      Buffer.from(JSON.stringify(defaults)),
      WORKFLOW_DEFAULTS_MAX_BYTES,
      { expectedProfile: canonicalProfileDir }
    )
  } catch {
    console.warn('[AI Infra] Could not publish the run draft.')
  }
}

export async function publishWorkspaceDefaults(
  canonicalProfileDir: string,
  workspaceId: string,
  { key, seq }: ReturnType<typeof reserveWorkspaceDefaultsOrder>,
  defaults: AiInfraRunDefaults
): Promise<void> {
  const write = (publicationTails.get(key) ?? Promise.resolve()).then(async () => {
    if (seq < (latestPublishedSeq.get(key) ?? 0)) {
      return
    }
    try {
      await writeContainedPrivateFile(
        defaultsDirectory,
        defaultsFile(workspaceId),
        Buffer.from(JSON.stringify(defaults)),
        WORKFLOW_DEFAULTS_MAX_BYTES,
        { expectedProfile: canonicalProfileDir }
      )
      latestPublishedSeq.set(key, seq)
    } catch {
      console.warn('[AI Infra] Could not publish the workspace defaults.')
    }
  })
  publicationTails.set(key, write)
  try {
    await write
  } finally {
    if (publicationTails.get(key) === write) {
      publicationTails.delete(key)
    }
  }
}
