import { useAiInfraDecisionLabels } from './use-ai-infra-decision-labels'
import { workflowLabel } from './ai-infra-label'
import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Textarea } from '@/components/ui/textarea'
import { Label } from '@/components/ui/label'
import { useTranslate } from '@/i18n/use-translate'
import type { AiInfraDecision, AiInfraRun } from '../../../../shared/ai-infra/workflow'
import { revealStage } from './AiInfraRunProgress'
import { AiInfraSelect } from './AiInfraSelect'
import {
  AiInfraStructuredGateFields,
  initialStructuredGateDraft,
  parseStructuredGateDraft
} from './AiInfraStructuredGateFields'

export function AiInfraDecisionForm({
  gate,
  busy,
  onDecide
}: {
  gate: NonNullable<AiInfraRun['gate']>
  busy: boolean
  onDecide: (decision: AiInfraDecision) => void
}) {
  const t = useTranslate()
  const [decision, setDecision] = useState('')
  const [note, setNote] = useState('')
  const [amendCriteria, setAmendCriteria] = useState(false)
  const [criteria, setCriteria] = useState(gate.currentCriteria ?? '')
  const [structuredGateDraft, setStructuredGateDraft] = useState(initialStructuredGateDraft)
  const [repository, setRepository] = useState('')
  const [commit, setCommit] = useState('')
  const [designRoute, setDesignRoute] = useState<AiInfraDecision['designRoute']>()
  const isApproval = gate.id === 'G1' && decision === 'approve'
  const isAmendment = decision === 'amend_criteria'
  const canAmendWithRedesign =
    gate.id === 'G3' &&
    decision === 'revise_design' &&
    Boolean(gate.currentCriteria) &&
    !gate.choices.includes('amend_criteria')
  const criteriaRequired = isApproval || isAmendment || (canAmendWithRedesign && amendCriteria)
  const isDevelopment = gate.id === 'G2' && decision === 'develop'
  const noteRequired =
    isAmendment ||
    (['supplement', 'revise', 'revise_design', 'replan_baseline'].includes(decision) &&
      gate.id !== 'review_budget')
  const choices = useAiInfraDecisionLabels()
  const isTriage = gate.id === 'review_budget'
  const adviceStageId = isTriage ? gate.triageStageId : gate.analysisStageId
  const recommendation = gate.recommendation
    ? (choices[gate.recommendation] ?? gate.recommendation)
    : undefined
  const parsedStructuredGate = isApproval ? parseStructuredGateDraft(structuredGateDraft) : null
  const canSubmit =
    gate.choices.includes(decision) &&
    (!criteriaRequired || Boolean(criteria.trim())) &&
    (!noteRequired || Boolean(note.trim())) &&
    (!parsedStructuredGate || parsedStructuredGate.success)
  return (
    <form
      onSubmit={(e) => {
        e.preventDefault()
        if (!canSubmit || busy) {
          return
        }
        onDecide({
          gate: gate.id,
          token: gate.token,
          decision,
          note: note.trim() || undefined,
          criteria: criteriaRequired ? criteria.trim() : undefined,
          structuredGate: parsedStructuredGate?.success ? parsedStructuredGate.data : undefined,
          repository: isDevelopment ? repository.trim() || undefined : undefined,
          commit: isDevelopment ? commit.trim() || undefined : undefined,
          designRoute: isApproval || isDevelopment ? designRoute : undefined
        })
      }}
      className="space-y-4 rounded-lg border border-border bg-card p-4 text-card-foreground"
    >
      <h3 className="text-sm font-semibold">
        {t('aiInfra.gateTitle', '{{gate}} · Your decision', { gate: workflowLabel(t, gate.id) })}
      </h3>
      {gate.id === 'isolation' && (
        <p className="text-sm text-muted-foreground">
          {t(
            'aiInfra.isolationGate',
            'Review the isolation error. Retry the checks, choose a different design route or stop this run.'
          )}
        </p>
      )}
      {(gate.summary || gate.proposedAmendment) && (
        <div className="space-y-2 rounded-md border border-border p-3 text-sm">
          {gate.summary && <p className="whitespace-pre-wrap break-words">{gate.summary}</p>}
          {gate.proposedAmendment && (
            <div>
              <p className="font-medium">{t('aiInfra.proposedAmendment', 'Proposed amendment')}</p>
              <p className="whitespace-pre-wrap break-words">{gate.proposedAmendment}</p>
            </div>
          )}
          {recommendation && (
            <p className="text-muted-foreground">
              {isTriage
                ? t('aiInfra.triageRecommendation', 'Triage recommendation · {{decision}}', {
                    decision: recommendation
                  })
                : t('aiInfra.analysisRecommendation', 'Analysis recommendation · {{decision}}', {
                    decision: recommendation
                  })}
            </p>
          )}
          {adviceStageId && (
            <Button
              type="button"
              variant="link"
              size="inlineInherit"
              onClick={() => revealStage(adviceStageId)}
            >
              {isTriage
                ? t('aiInfra.viewTriageStage', 'Go to triage stage')
                : gate.id === 'G3'
                  ? t('aiInfra.viewVerificationStage', 'Go to verification stage')
                  : t('aiInfra.viewAnalysisStage', 'Go to analysis stage')}
            </Button>
          )}
        </div>
      )}
      <AiInfraSelect
        label={t('aiInfra.decision', 'Decision')}
        value={decision || 'pending-choice'}
        onChange={setDecision}
        options={[
          { value: 'pending-choice', label: t('aiInfra.choose', 'Choose a decision…') },
          ...gate.choices.map((value) => ({ value, label: choices[value] ?? value }))
        ]}
      />
      {canAmendWithRedesign && (
        <div className="flex items-center gap-2">
          <Checkbox
            id="infra-amend-criteria"
            checked={amendCriteria}
            onCheckedChange={(checked) => setAmendCriteria(checked === true)}
          />
          <Label htmlFor="infra-amend-criteria">
            {t('aiInfra.alsoAmendCriteria', 'Also amend acceptance criteria')}
          </Label>
        </div>
      )}
      {criteriaRequired && (
        <div className="space-y-2">
          <Label htmlFor="infra-criteria">
            {t('aiInfra.criteria', 'Acceptance criteria, trade-offs and budget')}
          </Label>
          <Textarea
            id="infra-criteria"
            required
            maxLength={24000}
            value={criteria}
            onChange={(e) => setCriteria(e.target.value)}
          />
        </div>
      )}
      {isApproval && (
        <AiInfraStructuredGateFields
          draft={structuredGateDraft}
          onChange={setStructuredGateDraft}
        />
      )}
      {isDevelopment && (
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-2">
            <Label htmlFor="infra-repo">
              {t('aiInfra.repo', 'Development repository (optional)')}
            </Label>
            <Input
              id="infra-repo"
              variant="code"
              value={repository}
              onChange={(e) => setRepository(e.target.value)}
            />
          </div>
          <div className="space-y-2">
            <Label htmlFor="infra-commit">{t('aiInfra.commit', 'Base commit (optional)')}</Label>
            <Input
              id="infra-commit"
              variant="code"
              pattern="[0-9A-Fa-f]{7,64}"
              value={commit}
              onChange={(e) => setCommit(e.target.value)}
            />
          </div>
        </div>
      )}
      {(isApproval || isDevelopment) && (
        <AiInfraSelect
          label={t('aiInfra.design', 'Design route')}
          value={designRoute ?? 'current'}
          onChange={(route) => setDesignRoute(route === 'current' ? undefined : route)}
          options={[
            { value: 'current', label: t('aiInfra.keep', 'Keep the current route') },
            { value: 'single', label: choices.single },
            { value: 'dual', label: choices.dual },
            { value: 'strict', label: t('aiInfra.strict', 'Require verified isolation') }
          ]}
        />
      )}
      <div className="space-y-2">
        <Label htmlFor="infra-note">
          {isAmendment
            ? t('aiInfra.amendmentReason', 'Reason for amending the criteria')
            : noteRequired
              ? t('aiInfra.changes', 'Requested changes')
              : t('aiInfra.note', 'Decision note (optional)')}
        </Label>
        <Textarea
          id="infra-note"
          required={noteRequired}
          maxLength={24000}
          value={note}
          onChange={(e) => setNote(e.target.value)}
        />
      </div>
      <Button type="submit" disabled={!canSubmit || busy}>
        {t('aiInfra.submit', 'Record decision')}
      </Button>
    </form>
  )
}
