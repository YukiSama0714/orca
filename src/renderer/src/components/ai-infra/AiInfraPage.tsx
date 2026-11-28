import { workflowLabel } from './ai-infra-label'
import { getAiInfraDesktop } from '@/components/ai-infra/ai-infra-desktop'
import { useCallback, useEffect, useRef, useState } from 'react'
import { ArrowLeft, Plus, RefreshCw } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { cn } from '@/lib/class-names'
import { useAppStore } from '@/store'
import { useTranslate } from '@/i18n/use-translate'
import { getKnownExecutionHostIdForWorktree } from '@/lib/workspace/ownership/worktree-runtime-owner'
import { selectWorkspaceByHostTarget } from '@/store/workspaces/selection/workspace-host-target'
import { hostWorktreeTarget } from '../../../../shared/worktree/host-qualified-identity'
import type { AiInfraApi, AiInfraRun } from '../../../../shared/ai-infra/workflow'
import { AiInfraRunForm } from './AiInfraRunForm'
import { AiInfraRunDetail } from './AiInfraRunDetail'

function WorkspaceRuns({ workspaceId, api }: { workspaceId: string; api: AiInfraApi }) {
  const t = useTranslate()
  const [runs, setRuns] = useState<AiInfraRun[]>([])
  const [selection, setSelection] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const mutating = useRef(false)
  const generation = useRef(0)
  const run = runs.find((item) => item.id === selection)
  const adopt = useCallback((next: AiInfraRun) => {
    setRuns((current) => [next, ...current.filter((item) => item.id !== next.id)])
  }, [])
  const list = useCallback(async () => {
    const version = ++generation.current
    setLoading(true)
    try {
      const latest = await api.list(workspaceId)
      if (version !== generation.current) {
        return
      }
      setRuns(latest)
      setError('')
      setSelection((selected) =>
        selected === 'new' || latest.some((row) => row.id === selected)
          ? selected
          : (latest[0]?.id ?? 'new')
      )
    } catch (reason) {
      if (version === generation.current) {
        setError(reason instanceof Error ? reason.message : String(reason))
      }
    }
    if (version === generation.current) {
      setLoading(false)
    }
  }, [api, workspaceId])
  useEffect(() => {
    void list()
  }, [list])
  const runId = run?.id
  const running = run?.status === 'running'
  useEffect(() => {
    if (!runId || !running) {
      return
    }
    let stopped = false
    let timer: ReturnType<typeof setTimeout>
    const refresh = async () => {
      const version = generation.current
      try {
        if (!document.hidden && !mutating.current) {
          const next = await api.get(runId)
          if (!stopped && version === generation.current) {
            adopt(next)
            setError('')
          }
        }
      } catch (reason) {
        if (!stopped && version === generation.current) {
          setError(reason instanceof Error ? reason.message : String(reason))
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
  }, [api, runId, running, adopt])
  async function act(operation: () => Promise<AiInfraRun>) {
    if (mutating.current) {
      return
    }
    mutating.current = true
    const version = ++generation.current
    setBusy(true)
    setError('')
    try {
      const next = await operation()
      if (version === generation.current) {
        adopt(next)
        setSelection(next.id)
      }
    } catch (reason) {
      if (version === generation.current) {
        setError(reason instanceof Error ? reason.message : String(reason))
      }
    }
    mutating.current = false
    if (version === generation.current) {
      setBusy(false)
    }
  }
  return (
    <div className="space-y-5">
      <div className="flex flex-wrap items-center gap-2 border-b border-border pb-3">
        <h2 className="mr-auto text-sm font-semibold">{t('aiInfra.runs', 'Workspace runs')}</h2>
        <Button size="sm" variant="ghost" disabled={busy || loading} onClick={() => void list()}>
          <RefreshCw />
          {t('aiInfra.refresh', 'Refresh')}
        </Button>
        {selection !== 'new' && (
          <Button
            size="sm"
            variant="outline"
            disabled={busy || loading}
            onClick={() => {
              setSelection('new')
              setError('')
            }}
          >
            <Plus />
            {t('aiInfra.new', 'New run')}
          </Button>
        )}
      </div>
      {error && (
        <p role="alert" className="whitespace-pre-wrap break-words text-sm text-destructive">
          {error}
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
              disabled={busy || loading}
              data-current={selection === item.id}
              aria-current={selection === item.id ? 'page' : undefined}
              className={cn(
                'flex min-w-0 gap-3 rounded-md px-2 py-1.5 text-left text-sm hover:bg-accent focus-visible:outline-ring',
                selection === item.id && 'bg-accent'
              )}
              onClick={() => {
                setSelection(item.id)
                setError('')
              }}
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
      {loading && !runs.length && (
        <p role="status" className="text-sm text-muted-foreground">
          {t('aiInfra.loading', 'Loading…')}
        </p>
      )}
      {selection === 'new' ? (
        <AiInfraRunForm
          workspaceId={workspaceId}
          busy={busy || loading}
          onCreate={(input) => act(() => api.create(input))}
        />
      ) : (
        run && (
          <AiInfraRunDetail
            key={run.id}
            run={run}
            busy={busy || loading}
            onDecide={(decision) => void act(() => api.decide(run.id, decision))}
            onAdvance={() => void act(() => api.advance(run.id))}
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
          <Button variant="ghost" size="sm" onClick={close}>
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
