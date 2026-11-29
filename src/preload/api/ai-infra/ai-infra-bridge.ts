import { ipcRenderer } from 'electron'
import type { AiInfraApi } from '../../../shared/ai-infra/workflow'

export const aiInfraApi: AiInfraApi = {
  list: (workspaceId) => ipcRenderer.invoke('aiInfra:list', workspaceId),
  get: (id) => ipcRenderer.invoke('aiInfra:get', id),
  getDefaults: (workspaceId) => ipcRenderer.invoke('aiInfra:getDefaults', workspaceId),
  getRunDraft: (id, workspaceId) => ipcRenderer.invoke('aiInfra:getRunDraft', id, workspaceId),
  preflight: (input) => ipcRenderer.invoke('aiInfra:preflight', input),
  create: (input) => ipcRenderer.invoke('aiInfra:create', input),
  fork: (input) => ipcRenderer.invoke('aiInfra:fork', input),
  compareFamily: (input) => ipcRenderer.invoke('aiInfra:compareFamily', input),
  advance: (id) => ipcRenderer.invoke('aiInfra:advance', id),
  pause: (id) => ipcRenderer.invoke('aiInfra:pause', id),
  resume: (id) => ipcRenderer.invoke('aiInfra:resume', id),
  decide: (id, decision) => ipcRenderer.invoke('aiInfra:decide', id, decision),
  distillLessons: (id) => ipcRenderer.invoke('aiInfra:distillLessons', id),
  readArtifact: (id, stageId, name) => ipcRenderer.invoke('aiInfra:artifact', id, stageId, name),
  readTaskContext: (id, stageId) => ipcRenderer.invoke('aiInfra:context', id, stageId),
  readIsolatedChat: (id, stageId, cursor) =>
    ipcRenderer.invoke('aiInfra:isolatedChat', id, stageId, cursor),
  readTaskMaterial: (id, stageId, name) =>
    ipcRenderer.invoke('aiInfra:contextMaterial', id, stageId, name),
  probe: (target) => ipcRenderer.invoke('aiInfra:probe', target)
}
