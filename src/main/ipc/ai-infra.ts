import { app, ipcMain } from 'electron'
import { z } from 'zod'
import { aiInfraCreate, aiInfraDecision, aiInfraSsh } from '../../shared/ai-infra/workflow'
import {
  createWorkflow,
  listWorkflows,
  getWorkflow,
  advanceWorkflow,
  decideWorkflow,
  readWorkflowArtifact,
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
  handle('advance', (id) => advanceWorkflow(z.uuid().parse(id)))
  handle('create', (input) => createWorkflow(aiInfraCreate.parse(input)))
  handle('probe', (target) => probeExperimentTarget(aiInfraSsh.parse(target)))
  handle('decide', (id, input) => decideWorkflow(z.uuid().parse(id), aiInfraDecision.parse(input)))
  handle('artifact', (id, stage, name) =>
    readWorkflowArtifact(
      z.uuid().parse(id),
      z.string().min(1).max(160).parse(stage),
      z.string().min(1).max(8192).parse(name)
    )
  )
  app.once('will-quit', stopWorkflowMonitor)
}
