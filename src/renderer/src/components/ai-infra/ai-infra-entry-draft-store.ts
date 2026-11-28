import { useCallback, useSyncExternalStore } from 'react'
import type {
  AiInfraApi,
  AiInfraCreate,
  AiInfraRun,
  AiInfraRunDefaults,
  AiInfraRunDraft,
  AiInfraSsh
} from '../../../../shared/ai-infra/workflow'

type DefaultField = 'template' | 'designRoute' | 'opusProvider' | 'skipFacts' | 'ssh'
type EntryFields = Pick<AiInfraRunDefaults, 'template' | 'designRoute' | 'opusProvider'> & {
  goal: string
  notes: string
  skipFacts: boolean
  target: string
  host: string
  port: string
  workdir: string
  python: string
  sourceRoot: string
  fallbackForSavedId?: string
  savedTargetFallbackNotice: boolean
}
export type AiInfraEntryDraftSession = EntryFields & {
  sessionId: number
  origin: 'fresh' | 'cloned'
  defaultsStatus: 'idle' | 'loading' | 'applied' | 'failed'
  dirtyFields: Set<DefaultField>
}
type AiInfraEntryWorkspaceState = {
  draft: AiInfraEntryDraftSession | null
  pendingCreate: { sessionId: number; promise: Promise<AiInfraRun> } | null
  lastCreatedRun: AiInfraRun | null
  createError: string
}

const emptyState: AiInfraEntryWorkspaceState = {
  draft: null,
  pendingCreate: null,
  lastCreatedRun: null,
  createError: ''
}
const workspaces = new Map<string, AiInfraEntryWorkspaceState>()
const listeners = new Map<string, Set<() => void>>()
let nextSessionId = 0

export function getEntryWorkspaceState(workspaceId: string): AiInfraEntryWorkspaceState {
  return workspaces.get(workspaceId) ?? emptyState
}

function publish(workspaceId: string, state: AiInfraEntryWorkspaceState): void {
  workspaces.set(workspaceId, state)
  listeners.get(workspaceId)?.forEach((listener) => listener())
}

export function useEntryWorkspaceState(workspaceId: string): AiInfraEntryWorkspaceState {
  const subscribe = useCallback(
    (listener: () => void) => {
      const subscribers = listeners.get(workspaceId) ?? new Set<() => void>()
      listeners.set(workspaceId, subscribers)
      subscribers.add(listener)
      return () => {
        subscribers.delete(listener)
        if (!subscribers.size) {
          listeners.delete(workspaceId)
        }
      }
    },
    [workspaceId]
  )
  const snapshot = useCallback(() => getEntryWorkspaceState(workspaceId), [workspaceId])
  return useSyncExternalStore(subscribe, snapshot)
}

function sshFields(ssh?: AiInfraRunDefaults['ssh']) {
  return {
    target: ssh?.savedId ? `saved:${ssh.savedId}` : ssh ? 'ssh' : 'local',
    host: ssh?.host ?? '',
    port: ssh?.port?.toString() ?? '',
    workdir: ssh?.workdir ?? '',
    python: ssh?.python ?? '',
    sourceRoot: ssh?.sourceRoot ?? '',
    fallbackForSavedId: ssh?.savedId,
    savedTargetFallbackNotice: false
  }
}

export const entryDirtyFields = {
  goal: undefined,
  notes: undefined,
  template: 'template',
  designRoute: 'designRoute',
  opusProvider: 'opusProvider',
  skipFacts: 'skipFacts',
  host: 'ssh',
  port: 'ssh',
  workdir: 'ssh',
  python: 'ssh',
  sourceRoot: 'ssh'
} satisfies Partial<Record<keyof EntryFields, DefaultField | undefined>>

export type EntryInput = keyof typeof entryDirtyFields

export function updateEntryInput<K extends EntryInput>(
  workspaceId: string,
  sessionId: number,
  field: K,
  value: EntryFields[K]
): void {
  updateEntryDraft(workspaceId, sessionId, { [field]: value }, entryDirtyFields[field])
}

export function entrySshInput(
  draft: AiInfraEntryDraftSession,
  savedId?: string
): AiInfraSsh | undefined {
  if (draft.target === 'local') {
    return
  }
  return {
    host: savedId ? '' : draft.host.trim(),
    savedId,
    port: !savedId && draft.port ? Number(draft.port) : undefined,
    workdir: draft.workdir.trim(),
    python: draft.python.trim() || undefined,
    sourceRoot: draft.sourceRoot.trim() || undefined
  }
}

export function openFreshEntrySession(workspaceId: string, api?: AiInfraApi): void {
  const state = getEntryWorkspaceState(workspaceId)
  if (state.draft || state.pendingCreate) {
    return
  }
  const sessionId = ++nextSessionId
  publish(workspaceId, {
    ...state,
    createError: '',
    draft: {
      sessionId,
      origin: 'fresh',
      defaultsStatus: api ? 'loading' : 'idle',
      dirtyFields: new Set(),
      goal: '',
      notes: '',
      template: 'vllm',
      designRoute: 'single',
      opusProvider: 'claude',
      skipFacts: false,
      ...sshFields()
    }
  })
  if (api) {
    void loadEntryDefaults(workspaceId, sessionId, api)
  }
}

async function loadEntryDefaults(workspaceId: string, sessionId: number, api: AiInfraApi) {
  let defaults: AiInfraRunDefaults | null = null
  let defaultsStatus: 'applied' | 'failed' = 'applied'
  try {
    defaults = await api.getDefaults(workspaceId)
  } catch {
    defaultsStatus = 'failed'
  }
  const state = getEntryWorkspaceState(workspaceId)
  const { draft, pendingCreate } = state
  if (pendingCreate || draft?.sessionId !== sessionId || draft.defaultsStatus !== 'loading') {
    return
  }
  const dirty = draft.dirtyFields
  publish(workspaceId, {
    ...state,
    draft: {
      ...draft,
      ...(defaults && {
        template: dirty.has('template') ? draft.template : defaults.template,
        designRoute: dirty.has('designRoute') ? draft.designRoute : defaults.designRoute,
        opusProvider: dirty.has('opusProvider') ? draft.opusProvider : defaults.opusProvider,
        skipFacts: dirty.has('skipFacts') ? draft.skipFacts : (defaults.skipFacts ?? false),
        ...(dirty.has('ssh') ? {} : sshFields(defaults.ssh))
      }),
      defaultsStatus
    }
  })
}

export function openClonedEntrySession(workspaceId: string, clone: AiInfraRunDraft): void {
  const state = getEntryWorkspaceState(workspaceId)
  if (state.pendingCreate) {
    return
  }
  publish(workspaceId, {
    ...state,
    createError: '',
    draft: {
      sessionId: ++nextSessionId,
      origin: 'cloned',
      defaultsStatus: 'applied',
      dirtyFields: new Set(),
      goal: clone.goal,
      notes: clone.facts ?? '',
      template: clone.template,
      designRoute: clone.designRoute,
      opusProvider: clone.opusProvider,
      skipFacts: clone.skipFacts ?? false,
      ...sshFields(clone.ssh)
    }
  })
}

function updateEntryDraft(
  workspaceId: string,
  sessionId: number,
  patch: Partial<EntryFields>,
  dirtyField?: DefaultField
): void {
  const state = getEntryWorkspaceState(workspaceId)
  const { draft } = state
  if (state.pendingCreate || draft?.sessionId !== sessionId) {
    return
  }
  publish(workspaceId, {
    ...state,
    draft: {
      ...draft,
      ...patch,
      dirtyFields: dirtyField ? new Set([...draft.dirtyFields, dirtyField]) : draft.dirtyFields
    }
  })
}

export function setEntryTarget(
  workspaceId: string,
  sessionId: number,
  target: string,
  removedId?: string
) {
  const { draft } = getEntryWorkspaceState(workspaceId)
  if (!draft || (removedId && draft.target !== `saved:${removedId}`)) {
    return
  }
  const savedId = target.startsWith('saved:') ? target.slice(6) : removedId
  const clearCoordinates = savedId && savedId !== draft.fallbackForSavedId
  updateEntryDraft(
    workspaceId,
    sessionId,
    {
      target,
      ...(clearCoordinates ? { host: '', port: '' } : {}),
      fallbackForSavedId: clearCoordinates || removedId ? undefined : draft.fallbackForSavedId,
      savedTargetFallbackNotice: Boolean(removedId)
    },
    'ssh'
  )
}

export function discardEntryDraft(workspaceId: string, afterPending = false): void {
  const state = getEntryWorkspaceState(workspaceId)
  if (state.pendingCreate) {
    if (afterPending) {
      const { sessionId, promise } = state.pendingCreate
      const discard = () => {
        if (getEntryWorkspaceState(workspaceId).draft?.sessionId === sessionId) {
          discardEntryDraft(workspaceId)
        }
      }
      void promise.then(discard, discard)
    }
    return
  }
  if (state.draft || state.createError) {
    publish(workspaceId, { ...state, draft: null, createError: '' })
  }
}

export function submitEntryCreate(
  workspaceId: string,
  sessionId: number,
  input: AiInfraCreate,
  api: AiInfraApi
): void {
  const state = getEntryWorkspaceState(workspaceId)
  if (state.pendingCreate || state.draft?.sessionId !== sessionId) {
    return
  }
  const promise = Promise.resolve()
    .then(() => api.create(input))
    .then(
      (run) => {
        const latest = getEntryWorkspaceState(workspaceId)
        publish(workspaceId, {
          ...latest,
          draft: latest.draft?.sessionId === sessionId ? null : latest.draft,
          pendingCreate: null,
          lastCreatedRun: run
        })
        return run
      },
      (error: unknown) => {
        const latest = getEntryWorkspaceState(workspaceId)
        const { draft } = latest
        publish(workspaceId, {
          ...latest,
          draft: draft?.defaultsStatus === 'loading' ? { ...draft, defaultsStatus: 'idle' } : draft,
          pendingCreate: null,
          createError: error instanceof Error ? error.message : String(error)
        })
        throw error
      }
    )
  publish(workspaceId, { ...state, pendingCreate: { sessionId, promise }, createError: '' })
  void promise.catch(() => {})
}
