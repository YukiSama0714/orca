import { workflowLabel } from './ai-infra-label'
import { getAiInfraDesktop } from '@/components/ai-infra/ai-infra-desktop'
import { useEffect, useRef, useState } from 'react'
import { Trans } from 'react-i18next'
import { AlertTriangle, FileText, GitCompare, Pause, Play } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { useTranslate } from '@/i18n/use-translate'
import { i18n } from '@/i18n/i18n'
import type {
  AiInfraApi,
  AiInfraDecision,
  AiInfraFork,
  AiInfraRun
} from '../../../../shared/ai-infra/workflow'
import { AiInfraStageChat } from './AiInfraStageChat'
import { AiInfraTaskContext } from './AiInfraTaskContext'
import { AiInfraDecisionForm } from './AiInfraDecisionForm'
import { AiInfraFactsDiscussion } from './AiInfraFactsDiscussion'
import { AiInfraDecisionHistory } from './AiInfraDecisionHistory'
import { AiInfraStageWait } from './AiInfraStageWait'
import { AiInfraRunProgress, aiInfraStageAnchor } from './AiInfraRunProgress'
import { AiInfraForkDialog } from './AiInfraForkDialog'

const experimentLedgerName = 'experiments.tsv'
const variantComparisonName = 'variant-comparison.md'
const noFamilyRuns: readonly AiInfraRun[] = []

export function AiInfraRunDetail({
  run,
  busy,
  api,
  parentRunExists = false,
  comparableFamilyRuns = noFamilyRuns,
  onFork,
  onRefresh,
  onSelectRun,
  reusing,
  reuseError,
  onReuse,
  onDecide,
  onAdvance,
  onPause,
  onResume,
  onDistillLessons
}: {
  run: AiInfraRun
  busy: boolean
  api?: AiInfraApi
  parentRunExists?: boolean
  comparableFamilyRuns?: readonly AiInfraRun[]
  onFork?: (input: AiInfraFork) => Promise<AiInfraRun>
  onRefresh?: () => void
  onSelectRun?: (id: string) => void
  reusing?: boolean
  reuseError?: string
  onReuse: () => void
  onDecide: (decision: AiInfraDecision) => void
  onAdvance: () => void
  onPause: () => void
  onResume: () => void
  onDistillLessons: () => void
}) {
  const t = useTranslate()
  const [preview, setPreview] = useState<{ name: string; body?: string; error?: string } | null>(
    null
  )
  const request = useRef(0)
  const bridge = api ?? getAiInfraDesktop()
  const parentRunId = run.forkedFrom?.parentRunId
  const staleSource = run.errorCode === 'stale_fork_source'
  const staleSourceId = run.staleForkSourceRunId
  useEffect(
    () => () => {
      ++request.current
    },
    [run.id]
  )
  const open = async (name: string, load: () => Promise<string>) => {
    const current = ++request.current
    setPreview({ name })
    try {
      const body = await load()
      if (current === request.current) {
        setPreview({ name, body })
      }
    } catch (error) {
      if (current === request.current) {
        setPreview({ name, error: error instanceof Error ? error.message : String(error) })
      }
    }
  }
  function openArtifact(stageId: string, name: string) {
    if (bridge) {
      void open(name, () => bridge.readArtifact(run.id, stageId, name))
    }
  }
  function openFamilyComparison() {
    if (bridge) {
      void open(t('aiInfra.familyComparison', 'Baseline family comparison'), async () => {
        const comparison = await bridge.compareFamily({
          workspaceId: run.workspaceId,
          primaryRunId: run.id,
          runIds: comparableFamilyRuns.map((item) => item.id)
        })
        return comparison.text
      })
    }
  }
  return (
    <div className="space-y-5">
      <header className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <Badge
            variant={
              run.status === 'paused' || run.status === 'recovery_required'
                ? 'warning'
                : 'secondary'
            }
          >
            {workflowLabel(t, run.status)}
          </Badge>
          <span className="text-xs text-muted-foreground">{workflowLabel(t, run.phase)}</span>
        </div>
        <h2 className="whitespace-pre-wrap break-words text-lg font-semibold">{run.goal}</h2>
        <p className="break-all font-mono text-xs text-muted-foreground">
          {run.id} · {run.location}
        </p>
        {parentRunId && (
          <p className="break-words text-sm text-muted-foreground">
            <Trans
              i18n={i18n}
              defaults={t(
                'aiInfra.fork.lineage',
                'This run inherited its baseline from <sourceRun>the source run</sourceRun>.'
              )}
              components={{
                sourceRun:
                  parentRunExists && onSelectRun ? (
                    <Button
                      variant="link"
                      size="inlineInherit"
                      type="button"
                      disabled={busy}
                      onClick={() => onSelectRun(parentRunId)}
                    />
                  ) : (
                    <span title={parentRunId} />
                  )
              }}
            />
          </p>
        )}
        <div className="flex flex-wrap gap-2">
          {!staleSource && (
            <Button
              variant="outline"
              size="sm"
              type="button"
              disabled={busy || reusing}
              onClick={onReuse}
            >
              {t('aiInfra.reuseSetup', 'Reuse setup')}
            </Button>
          )}
          {!staleSource && onFork && (
            <AiInfraForkDialog
              run={run}
              api={bridge}
              busy={busy || Boolean(reusing)}
              onFork={onFork}
            />
          )}
          {staleSource && onRefresh && (
            <Button variant="outline" size="sm" disabled={busy} onClick={onRefresh}>
              {t('aiInfra.fork.refreshRuns', 'Refresh runs')}
            </Button>
          )}
          {staleSource && staleSourceId && parentRunExists && onSelectRun && (
            <Button
              variant="ghost"
              size="sm"
              disabled={busy}
              onClick={() => onSelectRun(staleSourceId)}
            >
              {t('aiInfra.fork.backToSource', 'Back to source run')}
            </Button>
          )}
          {run.hasVariantComparison && (
            <Button
              variant="outline"
              size="sm"
              onClick={() => openArtifact('__run__', variantComparisonName)}
            >
              <FileText />
              {variantComparisonName}
            </Button>
          )}
          {comparableFamilyRuns.length > 1 && (
            <Button
              variant="outline"
              size="sm"
              onClick={openFamilyComparison}
              title={t('aiInfra.familyEntries', '{{count}} family entries', {
                count: comparableFamilyRuns.length
              })}
            >
              <GitCompare />
              {t('aiInfra.compareFamily', 'Compare family ({{count}})', {
                count: comparableFamilyRuns.length
              })}
            </Button>
          )}
          {run.hasExperimentLedger && (
            <Button
              variant="outline"
              size="sm"
              onClick={() => openArtifact('__run__', experimentLedgerName)}
            >
              <FileText />
              {experimentLedgerName}
            </Button>
          )}
          {run.canDistillLessons && (
            <Button variant="outline" size="sm" disabled={busy} onClick={onDistillLessons}>
              {t('aiInfra.distillLessons', 'Distill lessons for future runs')}
            </Button>
          )}
          {run.status === 'running' && run.phase !== 'initialize' && (
            <Button variant="outline" size="sm" type="button" disabled={busy} onClick={onPause}>
              <Pause />
              {t('aiInfra.pause', 'Pause')}
            </Button>
          )}
          {run.status === 'paused' && (
            <Button variant="default" size="sm" type="button" disabled={busy} onClick={onResume}>
              <Play />
              {t('aiInfra.resume', 'Resume')}
            </Button>
          )}
        </div>
        {reuseError && (
          <p role="alert" className="text-sm text-destructive">
            {reuseError}
          </p>
        )}
      </header>
      {run.status === 'recovery_required' && (
        <section
          role="alert"
          aria-label={t('aiInfra.recovery.title', 'Recovery required')}
          className="space-y-3 rounded-lg border border-status-warning-border bg-status-warning-background p-4 text-foreground"
        >
          <div className="flex items-start gap-2.5">
            <AlertTriangle
              className="mt-0.5 size-4 shrink-0 text-status-warning-text"
              aria-hidden
            />
            <div className="min-w-0 space-y-1">
              <h3 className="text-sm font-semibold">
                {t('aiInfra.recovery.title', 'Recovery required')}
              </h3>
              <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">
                {run.recoveryReason ??
                  t(
                    'aiInfra.recovery.defaultReason',
                    'This run was active during a previous session and was not relaunched automatically. Inspect its stages before resuming.'
                  )}
              </p>
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <Button variant="default" size="sm" type="button" disabled={busy} onClick={onResume}>
              <Play />
              {t('aiInfra.recovery.resume', 'Recover and resume')}
            </Button>
          </div>
        </section>
      )}
      {!staleSource && <AiInfraRunProgress run={run} />}
      {run.error && (
        <p role="alert" className="whitespace-pre-wrap break-words text-sm text-destructive">
          {run.error}
        </p>
      )}
      {run.gate &&
        (run.gate.id === 'facts' ? (
          <AiInfraFactsDiscussion
            key={run.gate.token}
            gate={run.gate}
            busy={busy}
            onDecide={onDecide}
          />
        ) : (
          <AiInfraDecisionForm
            key={run.gate.token}
            gate={run.gate}
            busy={busy}
            onDecide={onDecide}
          />
        ))}
      <AiInfraDecisionHistory decisions={run.decisions} />
      {run.status === 'blocked' && !run.gate && !staleSource && (
        <Button variant="outline" size="sm" disabled={busy} onClick={onAdvance}>
          {t('aiInfra.retry', 'Retry this stage')}
        </Button>
      )}
      {!staleSource && (
        <section aria-label={t('aiInfra.stages', 'Stages and evidence')}>
          <h3 className="mb-2 text-sm font-semibold">
            {t('aiInfra.stages', 'Stages and evidence')}
          </h3>
          <ol className="divide-y divide-border border-y border-border">
            {run.stages.map((stage) => (
              <li
                key={stage.id}
                id={aiInfraStageAnchor(stage.id)}
                tabIndex={-1}
                className="space-y-2 py-3"
              >
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-mono text-xs text-muted-foreground">{stage.id}</span>
                  <span className="font-medium">{workflowLabel(t, stage.role)}</span>
                  {stage.imported && (
                    <Badge variant="outline">{t('aiInfra.imported', 'Imported')}</Badge>
                  )}
                  <span className="ml-auto text-xs">{workflowLabel(t, stage.status)}</span>
                </div>
                <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                  <span>
                    {t('aiInfra.dispatchedModel', 'Requested model')} ·{' '}
                    {stage.provider === 'claude' && stage.model === 'opus'
                      ? t('aiInfra.claude', 'Claude Code · opus')
                      : stage.designSwarm && stage.provider === 'antigravity'
                        ? t('aiInfra.antigravitySwarmStage', 'Antigravity Swarm · {{model}}', {
                            model: stage.model
                          })
                        : [stage.provider, stage.model].filter(Boolean).join(' · ')}
                  </span>
                  <AiInfraStageChat runId={run.id} stage={stage} workspaceId={run.workspaceId} />
                  <AiInfraTaskContext runId={run.id} stage={stage} />
                </div>
                {stage.wait && <AiInfraStageWait wait={stage.wait} />}
                {stage.artifacts.length > 0 && (
                  <div className="flex flex-wrap gap-1">
                    {stage.artifacts.map((name) => (
                      <Button
                        key={name}
                        variant="outline"
                        size="xs"
                        onClick={() => openArtifact(stage.id, name)}
                      >
                        <FileText />
                        {name}
                      </Button>
                    ))}
                  </div>
                )}
              </li>
            ))}
          </ol>
        </section>
      )}
      {preview && (
        <section className="space-y-2 rounded-lg border border-border p-4">
          <div className="flex items-center justify-between gap-3">
            <h3 className="break-all font-mono text-sm font-semibold">{preview.name}</h3>
            <Button
              size="xs"
              variant="ghost"
              onClick={() => {
                ++request.current
                setPreview(null)
              }}
            >
              {t('aiInfra.close', 'Close')}
            </Button>
          </div>
          {preview.error ? (
            <p role="alert" className="text-sm text-destructive">
              {preview.error}
            </p>
          ) : (
            <pre
              tabIndex={0}
              className="scrollbar-sleek max-h-96 overflow-auto whitespace-pre-wrap break-words font-mono text-xs"
            >
              {preview.body ?? t('aiInfra.loading', 'Loading…')}
            </pre>
          )}
        </section>
      )}
    </div>
  )
}
