import { workflowLabel } from './ai-infra-label'
import { getAiInfraDesktop } from '@/components/ai-infra/ai-infra-desktop'
import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'
import { ArrowLeft, Plus, RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/class-names'
import { useAppStore } from '@/store'
import { useTranslate } from '@/i18n/use-translate'
import { getKnownExecutionHostIdForWorktree } from '@/lib/workspace/ownership/worktree-runtime-owner'
import { selectWorkspaceByHostTarget } from '@/store/workspaces/selection/workspace-host-target'
import { hostWorktreeTarget } from '../../../../shared/worktree/host-qualified-identity'
import {
  AI_INFRA_MAX_FAMILY_RUNS,
  type AiInfraApi,
  type AiInfraFork,
  type AiInfraRun
} from '../../../../shared/ai-infra/workflow'
import { AiInfraRunForm } from './AiInfraRunForm'
import { AiInfraRunDetail } from './AiInfraRunDetail'
import {
  discardEntryDraft,
  getEntryWorkspaceState,
  openClonedEntrySession,
  openFreshEntrySession,
  submitEntryFork,
  useEntryWorkspaceState
} from './ai-infra-entry-draft-store'

function putRun(runs: AiInfraRun[], next: AiInfraRun): AiInfraRun[] {
  return [next, ...runs.filter((run) => run.id !== next.id)]
}

type RunListError = { kind: 'list' | 'update'; detail: string }

function errorDetail(error: unknown): string {
  return error instanceof Error ? error.message : String(error)
}

export function WorkspaceRuns({ workspaceId, api }: { workspaceId: string; api: AiInfraApi }) {
  const t = useTranslate()
  const { draft, pendingCreate, pendingFork, lastCreatedRun } = useEntryWorkspaceState(workspaceId)
  const submitting = pendingCreate !== null || pendingFork
  const [runs, setRuns] = useState<AiInfraRun[]>([])
  const [selectedRunId, setSelectedRunId] = useState<string | null>(null)
  const [adoptedRun, setAdoptedRun] = useState<AiInfraRun | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<RunListError | null>(null)
  const [busy, setBusy] = useState(false)
  const [reuse, setReuse] = useState<{ runId: string; phase: 'loading' | 'error' } | null>(null)
  const mutating = useRef(false)
  const generation = useRef({ version: 0 })
  const cloneRequestRef = useRef<{ id: number; selectedRunId?: string }>({ id: 0 })
  if (lastCreatedRun && lastCreatedRun !== adoptedRun) {
    setAdoptedRun(lastCreatedRun)
    setRuns((current) => putRun(current, lastCreatedRun))
    setSelectedRunId(lastCreatedRun.id)
  }
  const selection = draft
    ? 'new'
    : (runs.find((item) => item.id === selectedRunId)?.id ?? runs[0]?.id)
  const run = runs.find((item) => item.id === selection)
  const parentRunId = run?.forkedFrom?.parentRunId ?? run?.staleForkSourceRunId
  const parentRunExists = runs.some((item) => item.id === parentRunId)
  const comparableFamilyRuns = run?.baselineFamilyKey
    ? [
        run,
        ...runs.filter(
          (item) => item.id !== run.id && item.baselineFamilyKey === run.baselineFamilyKey
        )
      ].slice(0, AI_INFRA_MAX_FAMILY_RUNS)
    : []
  const adopt = useCallback((next: AiInfraRun) => {
    setRuns((current) => putRun(current, next))
  }, [])
  const runId = run?.id
  useLayoutEffect(() => {
    const request = cloneRequestRef.current
    request.selectedRunId = runId
    return () => {
      ++request.id
      request.selectedRunId = undefined
    }
  }, [runId])
  function resetReuse() {
    ++cloneRequestRef.current.id
    setReuse(null)
  }
  async function reuseRun(id: string) {
    const state = getEntryWorkspaceState(workspaceId)
    if (state.pendingCreate || state.pendingFork || cloneRequestRef.current.selectedRunId !== id) {
      return
    }
    const request = ++cloneRequestRef.current.id
    const isCurrent = () =>
      request === cloneRequestRef.current.id && cloneRequestRef.current.selectedRunId === id
    setReuse({ runId: id, phase: 'loading' })
    try {
      const clone = await api.getRunDraft(id, workspaceId)
      const entry = getEntryWorkspaceState(workspaceId)
      if (isCurrent() && !entry.pendingCreate && !entry.pendingFork && !entry.draft) {
        openClonedEntrySession(workspaceId, clone)
        setReuse(null)
        setError(null)
      }
    } catch {
      if (isCurrent()) {
        setReuse({ runId: id, phase: 'error' })
      }
    }
  }
  const list = useCallback(async () => {
    const state = getEntryWorkspaceState(workspaceId)
    if (mutating.current || state.pendingFork) {
      return
    }
    const version = ++generation.current.version
    const createAtRequest = getEntryWorkspaceState(workspaceId).lastCreatedRun
    setLoading(true)
    try {
      const latest = await api.list(workspaceId)
      if (version !== generation.current.version) {
        return
      }
      const entry = getEntryWorkspaceState(workspaceId)
      const created = entry.lastCreatedRun
      setRuns(
        created && (created !== createAtRequest || !latest.some((item) => item.id === created.id))
          ? putRun(latest, created)
          : latest
      )
      setError(null)
      if (
        latest.length === 0 &&
        !entry.draft &&
        !entry.pendingCreate &&
        !entry.pendingFork &&
        !created
      ) {
        openFreshEntrySession(workspaceId, api)
      }
    } catch (reason) {
      if (version === generation.current.version) {
        setError({ kind: 'list', detail: errorDetail(reason) })
      }
    }
    if (version === generation.current.version) {
      setLoading(false)
    }
  }, [api, workspaceId])
  useEffect(() => {
    const request = generation.current
    void list()
    return () => {
      ++request.version
    }
  }, [list, pendingFork])
  const running = run?.status === 'running'
  useEffect(() => {
    if (!runId || !running || submitting || busy) {
      return
    }
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    const refresh = async () => {
      const version = generation.current.version
      try {
        const state = getEntryWorkspaceState(workspaceId)
        if (!document.hidden && !mutating.current && !state.pendingCreate && !state.pendingFork) {
          const next = await api.get(runId)
          if (!stopped && version === generation.current.version) {
            adopt(next)
            setError(null)
          }
        }
      } catch (reason) {
        if (!stopped && version === generation.current.version) {
          setError({ kind: 'update', detail: errorDetail(reason) })
        }
      }
      if (!stopped) {
        timer = setTimeout(() => void refresh(), 3000)
      }
    }
    timer = setTimeout(() => void refresh(), 3000)
    return () => {
      stopped = true
      clearTimeout(timer)
    }
  }, [api, runId, running, adopt, workspaceId, submitting, busy])
  async function act(operation: () => Promise<AiInfraRun>) {
    const state = getEntryWorkspaceState(workspaceId)
    if (mutating.current || state.pendingCreate || state.pendingFork) {
      return
    }
    mutating.current = true
    const version = ++generation.current.version
    setBusy(true)
    setError(null)
    try {
      const next = await operation()
      if (version === generation.current.version) {
        adopt(next)
        setSelectedRunId(next.id)
      }
    } catch (reason) {
      if (version === generation.current.version) {
        setError({ kind: 'update', detail: errorDetail(reason) })
      }
    }
    mutating.current = false
    if (version === generation.current.version) {
      setBusy(false)
    }
  }
  function fork(input: AiInfraFork) {
    resetReuse()
    setSelectedRunId(input.sourceRunId)
    ++generation.current.version
    return submitEntryFork(input, api)
  }
  function selectRun(id: string) {
    const state = getEntryWorkspaceState(workspaceId)
    if (state.pendingCreate || state.pendingFork) {
      return
    }
    resetReuse()
    discardEntryDraft(workspaceId)
    setSelectedRunId(id)
    setError(null)
  }
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-2 border-b border-border pb-3">
        <h2 className="mr-auto text-sm font-semibold">{t('aiInfra.runs', 'Workspace runs')}</h2>
        <Button
          size="sm"
          variant="ghost"
          disabled={busy || loading || submitting}
          onClick={() => void list()}
        >
          <RefreshCw />
          {t('aiInfra.refresh', 'Refresh')}
        </Button>
        {selection !== 'new' && (
          <Button
            size="sm"
            variant="outline"
            disabled={busy || loading || submitting}
            onClick={() => {
              resetReuse()
              openFreshEntrySession(workspaceId, api)
              setError(null)
            }}
          >
            <Plus />
            {t('aiInfra.new', 'New run')}
          </Button>
        )}
      </div>
      {error && (
        <p role="alert" className="whitespace-pre-wrap break-words text-sm text-destructive">
          {error.kind === 'list'
            ? t('aiInfra.listError', 'Could not load workspace runs. {{detail}}', {
                detail: error.detail
              })
            : t('aiInfra.updateError', 'Could not update the run. {{detail}}', {
                detail: error.detail
              })}
        </p>
      )}
      {runs.length > 0 && (
        <nav
          aria-label={t('aiInfra.runs', 'Workspace runs')}
          className="scrollbar-sleek flex max-h-40 flex-col gap-0.5 overflow-y-auto"
        >
          {runs.map((item) => (
            <button
              key={item.id}
              type="button"
              disabled={busy || loading || submitting}
              data-current={selection === item.id}
              aria-current={selection === item.id ? 'page' : undefined}
              className={cn(
                'flex min-w-0 gap-3 rounded-md px-2 py-1.5 text-left text-sm hover:bg-accent focus-visible:outline-ring',
                selection === item.id && 'bg-accent'
              )}
              onClick={() => selectRun(item.id)}
            >
              <span className="flex min-w-0 flex-1 flex-col">
                <span className="truncate">{item.goal}</span>
                <span className="truncate font-mono text-xs text-muted-foreground">{item.id}</span>
              </span>
              <span className="shrink-0 text-xs text-muted-foreground">
                {workflowLabel(t, item.phase)} · {workflowLabel(t, item.status)}
              </span>
            </button>
          ))}
        </nav>
      )}
      {loading && !runs.length && !draft && (
        <p role="status" className="text-sm text-muted-foreground">
          {t('aiInfra.loading', 'Loading…')}
        </p>
      )}
      {selection === 'new' ? (
        <AiInfraRunForm workspaceId={workspaceId} api={api} />
      ) : (
        run && (
          <AiInfraRunDetail
            key={run.id}
            run={run}
            api={api}
            parentRunExists={parentRunExists}
            comparableFamilyRuns={comparableFamilyRuns}
            onFork={fork}
            onRefresh={() => void list()}
            onSelectRun={selectRun}
            busy={busy || loading || submitting}
            reusing={reuse?.runId === run.id && reuse.phase === 'loading'}
            reuseError={
              reuse?.runId === run.id && reuse.phase === 'error'
                ? t(
                    'aiInfra.reuseError',
                    'Could not load this run’s setup. Select Reuse setup to try again.'
                  )
                : undefined
            }
            onReuse={() => void reuseRun(run.id)}
            onDecide={(decision) => void act(() => api.decide(run.id, decision))}
            onAdvance={() => void act(() => api.advance(run.id))}
            onPause={() => void act(() => api.pause(run.id))}
            onResume={() => void act(() => api.resume(run.id))}
            onDistillLessons={() => void act(() => api.distillLessons(run.id))}
          />
        )
      )}
    </div>
  )
}

export default function AiInfraPage() {
  const t = useTranslate()
  const close = useAppStore((s) => s.closeAiInfraPage)
  const openModal = useAppStore((s) => s.openModal)
  const workspaceId = useAppStore((s) => s.activeWorktreeId)
  const host = useAppStore((s) => getKnownExecutionHostIdForWorktree(s, s.activeWorktreeId))
  const path = useAppStore((s) =>
    s.activeWorktreeId
      ? selectWorkspaceByHostTarget(
          s,
          hostWorktreeTarget({ id: s.activeWorktreeId, hostId: 'local' })
        )?.path
      : null
  )
  const [api] = useState(getAiInfraDesktop)
  return (
    <main className="scrollbar-sleek min-h-0 flex-1 overflow-y-auto bg-background text-foreground">
      <div className="mx-auto w-full max-w-3xl space-y-6 px-6 py-6">
        <header className="flex items-start justify-between gap-4">
          <div className="space-y-1">
            <h1 className="text-xl font-semibold">{t('aiInfra.title', 'AI Infra')}</h1>
            {host === 'local' && path && (
              <p className="break-all font-mono text-xs text-muted-foreground">{path}</p>
            )}
          </div>
          <Button
            variant="ghost"
            size="sm"
            onClick={() => {
              if (workspaceId && host === 'local') {
                discardEntryDraft(workspaceId, true)
              }
              close()
            }}
          >
            <ArrowLeft />
            {t('aiInfra.back', 'Back')}
          </Button>
        </header>
        {api && workspaceId && host === 'local' ? (
          <WorkspaceRuns key={workspaceId} workspaceId={workspaceId} api={api} />
        ) : (
          <div className="space-y-4">
            <p className="text-sm text-muted-foreground">
              {t(
                'aiInfra.localWorkspace',
                'Select a local workspace to coordinate this run. You can choose a remote SSH server for the experiments.'
              )}
            </p>
            <Button variant="outline" onClick={() => openModal('worktree-palette')}>
              {t('aiInfra.chooseWorkspace', 'Choose workspace')}
            </Button>
          </div>
        )}
      </div>
    </main>
  )
}
