import { workflowLabel } from './ai-infra-label'
import { getAiInfraDesktop } from '@/components/ai-infra/ai-infra-desktop'
import { useEffect, useRef, useState } from 'react'
import { ExternalLink, FileText } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { openOrchestrationDispatch } from '@/lib/agent-session/open/open-agent-message-sender'
import { useTranslate } from '@/i18n/use-translate'
import type {
  AiInfraDecision,
  AiInfraRun,
  AiInfraStage
} from '../../../../shared/ai-infra/workflow'
import {
  parseOrcaSessionAddress,
  isOrcaSessionId,
  formatOrcaSessionAddress
} from '../../../../shared/agent-session/identity/orca-session-address'
import { AiInfraDecisionForm } from './AiInfraDecisionForm'
import { AiInfraFactsDiscussion } from './AiInfraFactsDiscussion'
import { AiInfraDecisionHistory } from './AiInfraDecisionHistory'
import { AiInfraStageWait } from './AiInfraStageWait'

function sessionAddress(stage: AiInfraStage): string | undefined {
  if (stage.dispatchId) {
    return `dispatch:${stage.dispatchId}`
  }
  if (!stage.session) {
    return undefined
  }
  const id = parseOrcaSessionAddress(stage.session) ?? stage.session
  return isOrcaSessionId(id) ? formatOrcaSessionAddress(id) : undefined
}

export function AiInfraRunDetail({
  run,
  busy,
  onDecide,
  onAdvance
}: {
  run: AiInfraRun
  busy: boolean
  onDecide: (decision: AiInfraDecision) => void
  onAdvance: () => void
}) {
  const t = useTranslate()
  const [preview, setPreview] = useState<{ name: string; body?: string; error?: string } | null>(
    null
  )
  const request = useRef(0)
  useEffect(
    () => () => {
      ++request.current
    },
    []
  )
  const open = async (stageId: string, name: string) => {
    const api = getAiInfraDesktop()
    if (!api) {
      return
    }
    const current = ++request.current
    setPreview({ name })
    try {
      const body = await api.readArtifact(run.id, stageId, name)
      if (current === request.current) {
        setPreview({ name, body })
      }
    } catch (error) {
      if (current === request.current) {
        setPreview({ name, error: error instanceof Error ? error.message : String(error) })
      }
    }
  }
  return (
    <div className="space-y-5">
      <header className="space-y-2">
        <div className="flex flex-wrap items-center gap-2">
          <Badge variant="secondary">{workflowLabel(t, run.status)}</Badge>
          <span className="text-xs text-muted-foreground">{workflowLabel(t, run.phase)}</span>
        </div>
        <h2 className="whitespace-pre-wrap break-words text-lg font-semibold">{run.goal}</h2>
        <p className="break-all font-mono text-xs text-muted-foreground">
          {run.id} · {run.location}
        </p>
      </header>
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
      {run.status === 'blocked' && !run.gate && (
        <Button variant="outline" size="sm" disabled={busy} onClick={onAdvance}>
          {t('aiInfra.retry', 'Retry this stage')}
        </Button>
      )}
      <section aria-label={t('aiInfra.stages', 'Stages and evidence')}>
        <h3 className="mb-2 text-sm font-semibold">{t('aiInfra.stages', 'Stages and evidence')}</h3>
        <ol className="divide-y divide-border border-y border-border">
          {run.stages.map((stage) => (
            <li key={stage.id} className="space-y-2 py-3">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-mono text-xs text-muted-foreground">{stage.id}</span>
                <span className="font-medium">{workflowLabel(t, stage.role)}</span>
                <span className="ml-auto text-xs">{workflowLabel(t, stage.status)}</span>
              </div>
              <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
                <span>
                  {t('aiInfra.dispatchedModel', 'Requested model')} ·{' '}
                  {stage.provider === 'claude' && stage.model === 'opus'
                    ? t('aiInfra.claude', 'Claude Code · opus')
                    : [stage.provider, stage.model].filter(Boolean).join(' · ')}
                </span>
                {(stage.session || stage.dispatchId) && (
                  <Button
                    variant="ghost"
                    size="xs"
                    onClick={() => {
                      const address = sessionAddress(stage)
                      if (address) {
                        void openOrchestrationDispatch(address, stage.role, { kind: 'local' })
                      }
                    }}
                  >
                    <ExternalLink />
                    {t('aiInfra.session', 'Open session')}
                  </Button>
                )}
              </div>
              {stage.wait && <AiInfraStageWait wait={stage.wait} />}
              {stage.artifacts.length > 0 && (
                <div className="flex flex-wrap gap-1">
                  {stage.artifacts.map((name) => (
                    <Button
                      key={name}
                      variant="outline"
                      size="xs"
                      onClick={() => void open(stage.id, name)}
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
