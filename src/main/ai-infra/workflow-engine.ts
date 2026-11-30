import { readdir } from 'node:fs/promises'
import { z } from 'zod'
import {
  AI_INFRA_MAX_FAMILY_RUNS,
  aiInfraFamilyComparison,
  aiInfraIsolatedChatPage,
  aiInfraTaskContext,
  type AiInfraCompareFamilyRequest
} from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { resolveContainedProfileDirectory } from './profile-file-store'
import { readWorkflowAdmissionRecord } from './workflow-admission-record'
import { runWorkflowProgram } from './workflow-process'

const workflowText = lazyZodSchema(() => z.object({ text: z.string() }))

export function runSegments(id: string) {
  return ['ai-infra', z.uuid().parse(id)]
}

export function isMissing(error: unknown) {
  return error instanceof Error && 'code' in error && error.code === 'ENOENT'
}

export async function engine(
  id: string,
  action: string,
  input: unknown = {},
  options?: Parameters<typeof runWorkflowProgram>[3]
) {
  const directory = await resolveContainedProfileDirectory(runSegments(id))
  const args = ['--root', directory.path, action]
  return options === undefined
    ? runWorkflowProgram('engine.py', args, input)
    : runWorkflowProgram('engine.py', args, input, options)
}

export async function runIds() {
  try {
    const directory = await resolveContainedProfileDirectory(['ai-infra'])
    return (await readdir(directory.path, { withFileTypes: true }))
      .filter((file) => file.isDirectory() && z.uuid().safeParse(file.name).success)
      .map((file) => file.name)
  } catch (error) {
    if (isMissing(error)) {
      return []
    }
    throw error
  }
}

export async function compareFamilyWorkflow(input: AiInfraCompareFamilyRequest) {
  const runIds = [...new Set([input.primaryRunId, ...input.runIds])]
  if (runIds.length > AI_INFRA_MAX_FAMILY_RUNS) {
    throw new Error('Too many AI Infra family runs.')
  }
  const roots = await Promise.all(
    runIds.map(async (id) => {
      const admission = await readWorkflowAdmissionRecord(id)
      if (
        (admission.kind === 'fork' && admission.record.state !== 'bound') ||
        (admission.kind !== 'missing' &&
          admission.record.workspaceId !== undefined &&
          admission.record.workspaceId !== input.workspaceId)
      ) {
        throw new Error('The AI Infra family run is unavailable in this workspace.')
      }
      return (await resolveContainedProfileDirectory(runSegments(id))).canonical
    })
  )
  return aiInfraFamilyComparison.parse(
    await engine(input.primaryRunId, 'compare-family', {
      roots,
      expectedWorkspaceId: input.workspaceId
    })
  )
}

export async function readWorkflowArtifact(id: string, stageId: string, name: string) {
  return workflowText.parse(await engine(id, 'artifact', { stageId, name })).text
}

export async function readWorkflowTaskContext(id: string, stageId: string) {
  return aiInfraTaskContext.parse(await engine(id, 'context', { stageId }))
}

export async function readWorkflowTaskMaterial(id: string, stageId: string, name: string) {
  return workflowText.parse(await engine(id, 'context-material', { stageId, name })).text
}

export async function readWorkflowIsolatedChat(id: string, stageId: string, cursor?: string) {
  return aiInfraIsolatedChatPage.parse(await engine(id, 'isolated-chat', { stageId, cursor }))
}
