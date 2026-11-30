import { useAiInfraDecisionLabels } from './use-ai-infra-decision-labels'
import { useIntlLocale, useTranslate } from '@/i18n/use-translate'
import type { AiInfraRun } from '../../../../shared/ai-infra/workflow'
import { workflowLabel } from './ai-infra-label'

export function AiInfraDecisionHistory({ decisions }: Pick<AiInfraRun, 'decisions'>) {
  const t = useTranslate()
  const intlLocale = useIntlLocale()
  const actions = useAiInfraDecisionLabels()
  if (!decisions?.length) {
    return null
  }
  return (
    <details className="rounded-lg border border-border p-3">
      <summary className="cursor-pointer text-sm font-medium">
        {t('aiInfra.history', 'Decision history')} ({decisions.length})
      </summary>
      <ol className="mt-2 divide-y divide-border">
        {decisions.map((item) => (
          <li key={item.id} className="space-y-2 py-3 text-sm">
            <p className="font-medium">
              {workflowLabel(t, item.gate)} · {actions[item.decision] ?? item.decision}
            </p>
            {item.at && (
              <time className="text-xs text-muted-foreground" dateTime={item.at}>
                {new Date(item.at).toLocaleString(intlLocale)}
              </time>
            )}
            {item.note && <p className="whitespace-pre-wrap break-words">{item.note}</p>}
            {item.criteria && (
              <div>
                <p className="text-xs text-muted-foreground">
                  {t('aiInfra.criteria', 'Acceptance criteria, trade-offs and budget')}
                </p>
                <p className="whitespace-pre-wrap break-words">{item.criteria}</p>
              </div>
            )}
            {item.structuredGate && (
              <div className="space-y-0.5">
                <p className="text-xs text-muted-foreground">
                  {t('aiInfra.structuredGate.summaryLabel', 'Structured gate')}
                </p>
                <p className="break-words font-mono text-xs">
                  {t(
                    'aiInfra.structuredGate.summaryLine',
                    '{{direction}} {{metricKey}} ({{unit}}) · ≥{{minImprovementPct}}% · {{rule}}{{qualityFloor}}',
                    {
                      direction: item.structuredGate.direction,
                      metricKey: item.structuredGate.metricKey,
                      unit: item.structuredGate.unit,
                      minImprovementPct: item.structuredGate.minImprovementPct,
                      rule:
                        item.structuredGate.decisionRule === 'paired_ci'
                          ? t(
                              'aiInfra.structuredGate.pairedRuleSummary',
                              'paired_ci (n≥{{minPairs}})',
                              { minPairs: item.structuredGate.minPairs }
                            )
                          : item.structuredGate.minPairs
                            ? t(
                                'aiInfra.structuredGate.pointRuleWithPairsSummary',
                                'point (n≥{{minPairs}})',
                                { minPairs: item.structuredGate.minPairs }
                              )
                            : t('aiInfra.structuredGate.pointRuleSummary', 'point'),
                      qualityFloor: item.structuredGate.qualityFloor
                        ? t(
                            'aiInfra.structuredGate.qualityFloorSummary',
                            ' · {{metricKey}}≥{{minValue}}{{unit}}',
                            {
                              metricKey: item.structuredGate.qualityFloor.metricKey,
                              minValue: item.structuredGate.qualityFloor.minValue,
                              unit: item.structuredGate.qualityFloor.unit
                                ? ` ${item.structuredGate.qualityFloor.unit}`
                                : ''
                            }
                          )
                        : ''
                    }
                  )}
                </p>
              </div>
            )}
            {item.commit && (
              <p className="break-all text-xs">
                {t('aiInfra.frozenCommit', 'Base commit')} <code>{item.commit}</code>
              </p>
            )}
            {Object.keys(item.subjects).length > 0 && (
              <details className="text-xs text-muted-foreground">
                <summary className="cursor-pointer">
                  {t('aiInfra.boundEvidence', 'Evidence bound to this decision')}
                </summary>
                <dl className="mt-2 grid gap-y-1">
                  {Object.entries(item.subjects).map(([stage, sha]) => (
                    <div key={stage} className="space-y-0.5 font-mono">
                      <dt className="text-foreground">{stage}</dt>
                      <dd className="select-all break-all">{sha}</dd>
                    </div>
                  ))}
                </dl>
              </details>
            )}
          </li>
        ))}
      </ol>
    </details>
  )
}
