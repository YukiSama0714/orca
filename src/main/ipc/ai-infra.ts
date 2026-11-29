import { app, ipcMain } from 'electron'
import { z } from 'zod'
import {
  aiInfraCreate,
  aiInfraCompareFamilyRequest,
  aiInfraDecision,
  aiInfraFork,
  aiInfraPreflightRequest,
  aiInfraSsh
} from '../../shared/ai-infra/workflow'
import { inspectLocalCoordinator } from '../ai-infra/workflow-coordinator'
import { getWorkflowDefaults, getWorkflowRunDraft } from '../ai-infra/workflow-entry-store'
import {
  readWorkflowArtifact,
  readWorkflowTaskContext,
  readWorkflowTaskMaterial,
  readWorkflowIsolatedChat
} from '../ai-infra/workflow-engine'
import {
  compareFamilyWorkflow,
  createWorkflow,
  forkWorkflow,
  listWorkflows,
  getWorkflow,
  advanceWorkflow,
  pauseWorkflow,
  resumeWorkflow,
  decideWorkflow,
  distillWorkflowLessons,
  stopWorkflowMonitor
} from '../ai-infra/workflow-service'
import { probeExperimentTarget } from '../ai-infra/workflow-ssh'
import { isTrustedUIRenderer } from './ui'

export function registerAiInfraHandlers() {
  function handle(name: string, handler: (...args: unknown[]) => Promise<unknown>) {
    ipcMain.handle(`aiInfra:${name}`, (event, ...args: unknown[]) => {
      if (!isTrustedUIRenderer(event.sender) || event.senderFrame !== event.sender.mainFrame) {
        throw new Error('AI Infra operations require the main Orca_plus window.')
      }
      return handler(...args)
    })
  }
  handle('list', (id) => listWorkflows(z.string().min(1).max(8192).parse(id)))
  handle('get', (id) => getWorkflow(z.uuid().parse(id)))
  handle('getDefaults', (id) => getWorkflowDefaults(z.string().min(1).max(8192).parse(id)))
  handle('getRunDraft', (id, workspaceId) =>
    getWorkflowRunDraft(z.uuid().parse(id), aiInfraCreate.shape.workspaceId.parse(workspaceId))
  )
  handle(
    'preflight',
    async (input) =>
      (await inspectLocalCoordinator(aiInfraPreflightRequest.parse(input), 'preflight')).preflight
  )
  handle('advance', (id) => advanceWorkflow(z.uuid().parse(id)))
  handle('pause', (id) => pauseWorkflow(z.uuid().parse(id)))
  handle('resume', (id) => resumeWorkflow(z.uuid().parse(id)))
  handle('create', (input) => createWorkflow(aiInfraCreate.parse(input)))
  handle('fork', (input) => forkWorkflow(aiInfraFork.parse(input)))
  handle('compareFamily', (input) =>
    compareFamilyWorkflow(aiInfraCompareFamilyRequest.parse(input))
  )
  handle('probe', (target) => probeExperimentTarget(aiInfraSsh.parse(target)))
  handle('decide', (id, input) => decideWorkflow(z.uuid().parse(id), aiInfraDecision.parse(input)))
  handle('distillLessons', (id) => distillWorkflowLessons(z.uuid().parse(id)))
  handle('context', (id, stage) =>
    readWorkflowTaskContext(z.uuid().parse(id), z.string().min(1).max(160).parse(stage))
  )
  handle('contextMaterial', (id, stage, name) =>
    readWorkflowTaskMaterial(
      z.uuid().parse(id),
      z.string().min(1).max(160).parse(stage),
      z.string().min(1).max(8192).parse(name)
    )
  )
  handle('isolatedChat', (id, stage, cursor) =>
    readWorkflowIsolatedChat(
      z.uuid().parse(id),
      z.string().min(1).max(160).parse(stage),
      z.string().min(1).max(8192).optional().parse(cursor)
    )
  )
  handle('artifact', (id, stage, name) =>
    readWorkflowArtifact(
      z.uuid().parse(id),
      z.string().min(1).max(160).parse(stage),
      z.string().min(1).max(8192).parse(name)
    )
  )
  app.once('will-quit', stopWorkflowMonitor)
}
