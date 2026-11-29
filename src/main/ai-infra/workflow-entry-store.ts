import { createHash } from 'node:crypto'
import { z } from 'zod'
import {
  aiInfraRunDefaults,
  aiInfraRunDraft,
  type AiInfraCreate,
  type AiInfraRunDefaults,
  type AiInfraRunDraft
} from '../../shared/ai-infra/workflow'
import {
  CREATION_REQUEST_MAX_BYTES,
  publishContainedDirectoryWithFile,
  readContainedPrivateFile,
  WORKFLOW_DEFAULTS_MAX_BYTES,
  writeContainedPrivateFile
} from './profile-file-store'
import { readWorkflowAdmissionRecord } from './workflow-admission-record'
import { bindWorkflowRun, prepareLocalCoordinator, WorkflowBindError } from './workflow-coordinator'
import { runSegments } from './workflow-engine'
import { initializingView, trySaveView } from './workflow-run-view'
import { freezeExperimentTarget, projectNormalizedSsh } from './workflow-ssh'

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

export async function getWorkflowRunDraft(
  id: string,
  workspaceId?: string
): Promise<AiInfraRunDraft> {
  const segments = ['ai-infra', z.uuid().parse(id)]
  const admission = await readWorkflowAdmissionRecord(id)
  if (
    admission.kind === 'missing' ||
    (admission.kind === 'fork' && (admission.record.state !== 'bound' || !workspaceId))
  ) {
    throw new Error('The AI Infra run has no available setup to reuse.')
  }
  const creation = admission.record
  if (workspaceId !== undefined && creation.workspaceId !== workspaceId) {
    throw new Error('The AI Infra run belongs to a different workspace.')
  }
  const draft = await readDefaults(segments, 'draft.json')
  return aiInfraRunDraft.parse({
    goal: creation.goal,
    facts: admission.kind === 'creation' ? (admission.record.facts ?? undefined) : undefined,
    ...(draft ?? {
      template: creation.template ?? 'vllm',
      designRoute: creation.designRoute ?? 'single',
      opusProvider: creation.opusProvider ?? 'claude',
      ...(admission.kind === 'creation' && admission.record.skipFacts ? { skipFacts: true } : {}),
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

export async function admitWorkflow(id: string, input: AiInfraCreate) {
  const opusProvider = input.opusProvider ?? 'claude'
  const prepared = await prepareLocalCoordinator(input.workspaceId, opusProvider)
  const executionTarget = input.ssh ? await freezeExperimentTarget(input.ssh) : undefined
  const native = await bindWorkflowRun(prepared, input.goal).catch((error: unknown) => {
    throw error instanceof WorkflowBindError ? error.cause : error
  })
  const template = input.template ?? 'vllm'
  const skipFacts = input.skipFacts === true ? true : undefined
  const spec = {
    id,
    workspace: prepared.workspace,
    workspaceId: input.workspaceId,
    goal: input.goal,
    facts: input.facts,
    opusProvider,
    opusModel: prepared.opusModel,
    template,
    designRoute: input.designRoute,
    executionTarget,
    skipFacts,
    ...native
  }
  const { profileCanonical } = await publishContainedDirectoryWithFile(
    runSegments(id),
    'creation.json',
    Buffer.from(JSON.stringify(spec)),
    CREATION_REQUEST_MAX_BYTES
  )
  const order = reserveWorkspaceDefaultsOrder(profileCanonical, input.workspaceId)
  const draft = {
    opusProvider,
    template,
    designRoute: input.designRoute,
    skipFacts,
    ...(executionTarget ? { ssh: projectNormalizedSsh(executionTarget, input.ssh?.savedId) } : {})
  }
  await trySaveView(id, initializingView(id, input, executionTarget?.destination ?? 'local'))
  await Promise.all([
    publishWorkflowDraft(profileCanonical, id, draft),
    publishWorkspaceDefaults(profileCanonical, input.workspaceId, order, draft)
  ])
  const admission = await readWorkflowAdmissionRecord(id, { expectedProfile: profileCanonical })
  return { admission, spec }
}
