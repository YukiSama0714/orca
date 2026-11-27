import { ipcRenderer } from 'electron'
import type { AiInfraApi } from '../../../shared/ai-infra/workflow'

export const aiInfraApi: AiInfraApi = {
  list: (workspaceId) => ipcRenderer.invoke('aiInfra:list', workspaceId),
  get: (id) => ipcRenderer.invoke('aiInfra:get', id),
  create: (input) => ipcRenderer.invoke('aiInfra:create', input),
  advance: (id) => ipcRenderer.invoke('aiInfra:advance', id),
  decide: (id, decision) => ipcRenderer.invoke('aiInfra:decide', id, decision),
  readArtifact: (id, stageId, name) => ipcRenderer.invoke('aiInfra:artifact', id, stageId, name),
  probe: (target) => ipcRenderer.invoke('aiInfra:probe', target)
}
