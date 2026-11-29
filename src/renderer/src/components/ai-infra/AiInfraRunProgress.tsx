import { Check, Circle, CircleDot, GitFork, Minus, Square } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { useTranslate, type Translate } from '@/i18n/use-translate'
import { cn } from '@/lib/class-names'
import {
  activeWorkflowStages,
  type AiInfraRun,
  type AiInfraStage
} from '../../../../shared/ai-infra/workflow'
import { workflowLabel } from './ai-infra-label'

const milestones = ['facts', 'research', 'G1', 'baseline', 'G2', 'development', 'G3'] as const
type Milestone = (typeof milestones)[number]

function currentMilestone(run: AiInfraRun): Milestone | undefined {
  const decisions = run.decisions ?? []
  const phase =
    run.phase === 'meta_review'
      ? (decisions.at(-1)?.gate ?? 'G3')
      : ((run.status === 'stopped' ? decisions.at(-1)?.gate : run.gate?.id) ?? run.phase)
  switch (phase) {
    case 'initialize':
      return undefined
    case 'facts':
    case 'G1':
    case 'G2':
    case 'G3':
      return phase
    case 'deliver':
    case 'archive':
      return 'G3'
    case 'research':
    case 'research_codebase':
    case 'research_external':
    case 'metrics':
      return 'research'
    case 'plan':
    case 'review':
    case 'baseline':
    case 'replication':
    case 'baseline_analysis':
    case 'supplement':
      return 'baseline'
    case 'design_arbiter':
      return decisions.some((d) => d.gate === 'G2' && d.decision === 'develop')
        ? 'development'
        : 'baseline'
    case 'design':
    case 'design_review':
    case 'implementation':
    case 'candidate_checks':
    case 'assessment':
      return 'development'
    default:
      // Isolation and extra review can interrupt more than one milestone.
      if (decisions.some((d) => d.gate === 'G2' && d.decision === 'develop')) {
        return 'development'
      }
      if (decisions.some((d) => d.gate === 'G1' && d.decision === 'approve')) {
        return 'baseline'
      }
      return run.stages.some((stage) => stage.role === 'facts') &&
        run.stages.every((stage) => stage.role === 'facts' || stage.role === 'meta_review')
        ? 'facts'
        : 'research'
  }
}

function workerStatus(t: Translate, stage: AiInfraStage): string {
  if (stage.wait?.kind === 'stalled' || stage.wait?.stalled) {
    return t('aiInfra.progress.stalled', 'May be stalled')
  }
  if (stage.wait?.kind === 'provider_usage_limit') {
    return t('aiInfra.progress.usageLimit', 'Waiting for provider quota')
  }
  if (stage.wait?.kind === 'waiting_worker_receipt') {
    return t('aiInfra.progress.receipt', 'Waiting for completion receipt')
  }
  return workflowLabel(t, stage.status)
}

export function aiInfraStageAnchor(id: string): string {
  return `ai-infra-stage-${id}`
}

export function revealStage(id: string) {
  const row = document.getElementById(aiInfraStageAnchor(id))
  row?.focus({ preventScroll: true })
  row?.scrollIntoView({ block: 'center' })
}

export function AiInfraRunProgress({ run }: { run: AiInfraRun }) {
  const t = useTranslate()
  const labels: Record<Milestone, string> = {
    facts: t('aiInfra.progress.facts', 'Shared facts'),
    research: t('aiInfra.progress.research', 'Research and metrics'),
    G1: t('aiInfra.progress.g1', 'G1 · Topic'),
    baseline: t('aiInfra.progress.baseline', 'Baseline and replication'),
    G2: t('aiInfra.progress.g2', 'G2 · Investment'),
    development: t('aiInfra.progress.development', 'Development and checks'),
    G3: t('aiInfra.progress.g3', 'G3 · Acceptance')
  }
  const current = currentMilestone(run)
  const hasFacts =
    (!run.forkedFrom && run.phase === 'initialize') ||
    run.stages.some((stage) => stage.role === 'facts')
  const route = milestones.filter((key) => key !== 'facts' || hasFacts)
  const endedEarly = run.status === 'stopped' || run.status === 'archived'
  const index = current ? route.indexOf(current) : -1
  const done = run.status === 'completed' ? route.length : Math.max(0, index)
  const activeWorkers = activeWorkflowStages(run)

  return (
    <section className="@container space-y-3 rounded-lg border border-border p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <h3 className="text-sm font-semibold">{t('aiInfra.progress.title', 'Run progress')}</h3>
        <span className="text-xs tabular-nums text-muted-foreground">
          {t('aiInfra.progress.count', '{{done}} of {{total}} milestones complete', {
            done,
            total: route.length
          })}
        </span>
      </div>
      <ol className="grid grid-cols-2 gap-x-3 gap-y-2 @xl:grid-cols-4">
        {route.map((key, i) => {
          const completed = i < done
          const here = !completed && i === index
          let Icon = Circle
          let status = t('aiInfra.progress.upcoming', 'Upcoming')
          if (run.forkedFrom && i < route.indexOf('G2')) {
            Icon = GitFork
            status = t('aiInfra.imported', 'Imported')
          } else if (completed) {
            Icon = Check
            status = workflowLabel(t, 'completed')
          } else if (here) {
            Icon = endedEarly ? Square : CircleDot
            status = endedEarly
              ? workflowLabel(t, run.status)
              : t('aiInfra.progress.current', 'Current')
          } else if (endedEarly) {
            Icon = Minus
            status = t('aiInfra.progress.unreached', 'Not reached')
          }
          return (
            <li
              key={key}
              aria-current={here && !endedEarly ? 'step' : undefined}
              className={cn(
                'flex items-center gap-1.5 text-xs text-muted-foreground',
                here && 'font-semibold text-foreground'
              )}
            >
              <Icon className="size-3.5 shrink-0" aria-hidden />
              {labels[key]}
              <span className={here && endedEarly ? undefined : 'sr-only'}> · {status}</span>
            </li>
          )
        })}
      </ol>
      {run.status === 'paused' && (
        <p role="status" className="text-sm text-status-warning-text">
          {t(
            'aiInfra.progress.paused',
            'Paused. Queued stages will not start until you resume. Any worker already running may finish and will be collected on resume.'
          )}
        </p>
      )}
      {run.gate && (
        <p className="text-sm">
          {t('aiInfra.progress.yourTurn', 'Waiting for you · {{stage}}', {
            stage: workflowLabel(t, run.gate.id)
          })}
        </p>
      )}
      {run.status === 'blocked' && !run.gate && (
        <p className="text-sm text-destructive">{workflowLabel(t, 'blocked')}</p>
      )}
      {activeWorkers.length > 0 && (
        <ul className="flex flex-wrap gap-x-4 gap-y-1">
          {activeWorkers.map((stage) => (
            <li key={stage.id} className="flex flex-wrap items-baseline gap-1.5 text-xs">
              <Button variant="link" size="inlineInherit" onClick={() => revealStage(stage.id)}>
                {workflowLabel(t, stage.role)}
              </Button>
              <span className="text-muted-foreground">
                {stage.designSwarm && stage.provider === 'antigravity'
                  ? t('aiInfra.antigravitySwarmStage', 'Antigravity Swarm · {{model}}', {
                      model: stage.model
                    })
                  : stage.model}{' '}
                · {workerStatus(t, stage)}
              </span>
            </li>
          ))}
        </ul>
      )}
    </section>
  )
}
