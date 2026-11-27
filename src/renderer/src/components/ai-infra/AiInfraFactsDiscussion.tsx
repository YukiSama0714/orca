import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import { useTranslate } from '@/i18n/use-translate'
import type { AiInfraDecision, AiInfraRun } from '../../../../shared/ai-infra/workflow'
import { useAiInfraDecisionLabels } from './use-ai-infra-decision-labels'

export function AiInfraFactsDiscussion({
  gate,
  busy,
  onDecide
}: {
  gate: NonNullable<AiInfraRun['gate']>
  busy: boolean
  onDecide: (decision: AiInfraDecision) => void
}) {
  const t = useTranslate()
  const actions = useAiInfraDecisionLabels()
  const [reply, setReply] = useState('')
  const response = reply.trim()
  return (
    <section className="space-y-4 rounded-lg border border-border bg-card p-4 text-card-foreground">
      <div className="space-y-2">
        <h3 className="text-sm font-semibold">
          {t('aiInfra.proposedFacts', 'Shared facts proposed by Gemini')}
        </h3>
        {gate.draft === undefined ? (
          <p role="alert" className="text-sm text-destructive">
            {t(
              'aiInfra.missingFactsPreview',
              'The draft is unavailable. Ask Gemini to send it again.'
            )}
          </p>
        ) : (
          <p className="select-text whitespace-pre-wrap break-words rounded-md bg-muted p-3 text-sm">
            {gate.draft || t('aiInfra.emptyFacts', 'No additional shared facts.')}
          </p>
        )}
      </div>
      {gate.questions && (
        <div className="space-y-1">
          <h4 className="text-sm font-medium">
            {t('aiInfra.factsQuestions', 'Questions from Gemini')}
          </h4>
          <p className="whitespace-pre-wrap break-words text-sm">{gate.questions}</p>
        </div>
      )}
      {gate.choices.includes('clarify') && (
        <div className="space-y-2">
          <Label htmlFor="infra-facts-reply">{t('aiInfra.factsReply', 'Your reply')}</Label>
          <Textarea
            id="infra-facts-reply"
            value={reply}
            onChange={(event) => setReply(event.target.value)}
            maxLength={24000}
            placeholder={t(
              'aiInfra.factsReplyHint',
              'Answer a question or tell Gemini what to change in the draft.'
            )}
          />
        </div>
      )}
      <div className="flex flex-wrap items-center gap-2">
        {gate.choices.includes('confirm') && (
          <Button
            size="sm"
            disabled={busy || gate.draft === undefined || Boolean(response)}
            onClick={() => onDecide({ gate: gate.id, token: gate.token, decision: 'confirm' })}
          >
            {actions.confirm}
          </Button>
        )}
        {gate.choices.includes('clarify') && (
          <Button
            size="sm"
            variant="secondary"
            disabled={busy || !response}
            onClick={() =>
              onDecide({ gate: gate.id, token: gate.token, decision: 'clarify', note: response })
            }
          >
            {actions.clarify}
          </Button>
        )}
        {gate.choices.includes('stop') && (
          <Button
            size="sm"
            variant="ghost"
            disabled={busy}
            onClick={() => onDecide({ gate: gate.id, token: gate.token, decision: 'stop' })}
          >
            {actions.stop}
          </Button>
        )}
      </div>
    </section>
  )
}
