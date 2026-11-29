import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useTranslate } from '@/i18n/use-translate'
import {
  PAIRED_CI_MIN_PAIRS,
  aiInfraStructuredGate,
  type AiInfraStructuredGate
} from '../../../../shared/ai-infra/workflow'
import { AiInfraSelect } from './AiInfraSelect'

export type StructuredGateDraft = {
  enabled: boolean
  metricKey: string
  unit: string
  direction: AiInfraStructuredGate['direction']
  minImprovementPct: string
  decisionRule: AiInfraStructuredGate['decisionRule']
  minPairs: string
  qualityMetricKey: string
  qualityMinValue: string
  qualityUnit: string
}

export function initialStructuredGateDraft(): StructuredGateDraft {
  return {
    enabled: false,
    metricKey: '',
    unit: '',
    direction: 'minimize',
    minImprovementPct: '',
    decisionRule: 'paired_ci',
    minPairs: String(PAIRED_CI_MIN_PAIRS),
    qualityMetricKey: '',
    qualityMinValue: '',
    qualityUnit: ''
  }
}

function parseOptionalNumber(raw: string): number | undefined {
  const trimmed = raw.trim()
  if (!trimmed) {
    return undefined
  }
  const value = Number(trimmed)
  return Number.isFinite(value) ? value : Number.NaN
}

export function parseStructuredGateDraft(draft: StructuredGateDraft) {
  if (!draft.enabled) {
    return null
  }
  const parsedImprovement = parseOptionalNumber(draft.minImprovementPct)
  const parsedMinPairs = parseOptionalNumber(draft.minPairs)
  const hasQualityFloor = Boolean(
    draft.qualityMetricKey.trim() || draft.qualityMinValue.trim() || draft.qualityUnit.trim()
  )
  const parsedQualityMin = parseOptionalNumber(draft.qualityMinValue)
  return aiInfraStructuredGate.safeParse({
    metricKey: draft.metricKey.trim(),
    unit: draft.unit.trim(),
    direction: draft.direction,
    minImprovementPct: parsedImprovement,
    decisionRule: draft.decisionRule,
    ...(parsedMinPairs !== undefined ? { minPairs: parsedMinPairs } : {}),
    ...(hasQualityFloor
      ? {
          qualityFloor: {
            metricKey: draft.qualityMetricKey.trim(),
            minValue: parsedQualityMin,
            ...(draft.qualityUnit.trim() ? { unit: draft.qualityUnit.trim() } : {})
          }
        }
      : {})
  })
}

export function AiInfraStructuredGateFields({
  draft,
  onChange
}: {
  draft: StructuredGateDraft
  onChange: (next: StructuredGateDraft) => void
}) {
  const t = useTranslate()
  const patch = (updates: Partial<StructuredGateDraft>) => onChange({ ...draft, ...updates })
  const parsedImprovement = parseOptionalNumber(draft.minImprovementPct)
  const improvementInvalid =
    draft.minImprovementPct.trim() !== '' &&
    !(
      parsedImprovement !== undefined &&
      Number.isFinite(parsedImprovement) &&
      parsedImprovement > 0
    )
  const parsedMinPairs = parseOptionalNumber(draft.minPairs)
  const minPairsInvalid =
    draft.minPairs.trim() !== '' &&
    !(
      parsedMinPairs !== undefined &&
      Number.isInteger(parsedMinPairs) &&
      parsedMinPairs >= (draft.decisionRule === 'paired_ci' ? PAIRED_CI_MIN_PAIRS : 1)
    )
  const hasQualityFloor = Boolean(
    draft.qualityMetricKey.trim() || draft.qualityMinValue.trim() || draft.qualityUnit.trim()
  )
  const parsedQualityMin = parseOptionalNumber(draft.qualityMinValue)
  const qualityMetricInvalid = hasQualityFloor && !draft.qualityMetricKey.trim()
  const qualityMinInvalid =
    hasQualityFloor && !(parsedQualityMin !== undefined && Number.isFinite(parsedQualityMin))

  return (
    <div className="space-y-3 rounded-md border border-border p-3">
      <div className="flex items-start gap-2">
        <Checkbox
          id="infra-structured-gate"
          className="mt-0.5"
          checked={draft.enabled}
          onCheckedChange={(checked) => patch({ enabled: checked === true })}
        />
        <div className="space-y-0.5">
          <Label htmlFor="infra-structured-gate">
            {t('aiInfra.structuredGate.toggle', 'Add structured numeric gate (optional)')}
          </Label>
          <p className="text-xs text-muted-foreground">
            {t(
              'aiInfra.structuredGate.hint',
              'Freeze a target metric, improvement threshold, decision rule and optional quality floor alongside the prose criteria.'
            )}
          </p>
        </div>
      </div>
      {draft.enabled && (
        <div className="space-y-3 border-t border-border pt-3">
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-2">
              <Label htmlFor="infra-gate-metric">
                {t('aiInfra.structuredGate.metricKey', 'Primary metric key')}
              </Label>
              <Input
                id="infra-gate-metric"
                variant="code"
                required
                maxLength={160}
                placeholder={t('aiInfra.structuredGate.metricKeyPlaceholder', 'p99_latency_ms')}
                value={draft.metricKey}
                onChange={(e) => patch({ metricKey: e.target.value })}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="infra-gate-unit">{t('aiInfra.structuredGate.unit', 'Unit')}</Label>
              <Input
                id="infra-gate-unit"
                variant="code"
                required
                maxLength={64}
                placeholder={t('aiInfra.structuredGate.unitPlaceholder', 'ms')}
                value={draft.unit}
                onChange={(e) => patch({ unit: e.target.value })}
              />
            </div>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <AiInfraSelect
              label={t('aiInfra.structuredGate.direction', 'Optimization direction')}
              value={draft.direction}
              onChange={(direction) => patch({ direction })}
              options={[
                {
                  value: 'minimize',
                  label: t('aiInfra.structuredGate.minimize', 'Minimize (lower is better)')
                },
                {
                  value: 'maximize',
                  label: t('aiInfra.structuredGate.maximize', 'Maximize (higher is better)')
                }
              ]}
            />
            <div className="space-y-2">
              <Label htmlFor="infra-gate-improvement">
                {t('aiInfra.structuredGate.minImprovementPct', 'Minimum improvement (%)')}
              </Label>
              <Input
                id="infra-gate-improvement"
                type="number"
                inputMode="decimal"
                step="any"
                min="0"
                required
                placeholder="5"
                aria-invalid={improvementInvalid || undefined}
                value={draft.minImprovementPct}
                onChange={(e) => patch({ minImprovementPct: e.target.value })}
              />
              {improvementInvalid && (
                <p className="text-xs text-destructive">
                  {t(
                    'aiInfra.structuredGate.improvementError',
                    'Enter a finite number greater than 0.'
                  )}
                </p>
              )}
            </div>
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <AiInfraSelect
              label={t('aiInfra.structuredGate.decisionRule', 'Decision rule')}
              value={draft.decisionRule}
              onChange={(decisionRule) =>
                patch({
                  decisionRule,
                  ...(decisionRule === 'paired_ci' && !draft.minPairs.trim()
                    ? { minPairs: String(PAIRED_CI_MIN_PAIRS) }
                    : {})
                })
              }
              options={[
                {
                  value: 'paired_ci',
                  label: t('aiInfra.structuredGate.pairedCi', 'Paired 95% CI (AB/BA)')
                },
                {
                  value: 'point',
                  label: t('aiInfra.structuredGate.point', 'Point estimate')
                }
              ]}
            />
            <div className="space-y-2">
              <Label htmlFor="infra-gate-pairs">
                {draft.decisionRule === 'paired_ci'
                  ? t('aiInfra.structuredGate.minPairs', 'Minimum pairs')
                  : t('aiInfra.structuredGate.minPairsOptional', 'Minimum pairs (optional)')}
              </Label>
              <Input
                id="infra-gate-pairs"
                type="number"
                inputMode="numeric"
                step="1"
                min={draft.decisionRule === 'paired_ci' ? PAIRED_CI_MIN_PAIRS : 1}
                placeholder={draft.decisionRule === 'paired_ci' ? String(PAIRED_CI_MIN_PAIRS) : '1'}
                aria-invalid={minPairsInvalid || undefined}
                value={draft.minPairs}
                onChange={(e) => patch({ minPairs: e.target.value })}
              />
              {minPairsInvalid ? (
                <p className="text-xs text-destructive">
                  {draft.decisionRule === 'paired_ci'
                    ? t(
                        'aiInfra.structuredGate.pairedMinPairsError',
                        'Paired 95% CI requires an integer of at least 6 pairs.'
                      )
                    : t('aiInfra.structuredGate.pointMinPairsError', 'Enter a positive integer.')}
                </p>
              ) : (
                draft.decisionRule === 'paired_ci' && (
                  <p className="text-xs text-muted-foreground">
                    {t(
                      'aiInfra.structuredGate.pairedMinPairsHint',
                      'Defaults to 6 pairs for a two-sided 95% order-statistic CI.'
                    )}
                  </p>
                )
              )}
            </div>
          </div>
          <div className="space-y-2 border-t border-border pt-3">
            <p className="text-xs font-medium text-muted-foreground">
              {t('aiInfra.structuredGate.qualityFloorTitle', 'Quality floor (optional)')}
            </p>
            <div className="grid gap-3 sm:grid-cols-3">
              <div className="space-y-2">
                <Label htmlFor="infra-gate-quality-metric">
                  {t('aiInfra.structuredGate.qualityMetric', 'Quality metric')}
                </Label>
                <Input
                  id="infra-gate-quality-metric"
                  variant="code"
                  maxLength={160}
                  placeholder={t('aiInfra.structuredGate.qualityMetricPlaceholder', 'exact_match')}
                  aria-invalid={qualityMetricInvalid || undefined}
                  value={draft.qualityMetricKey}
                  onChange={(e) => patch({ qualityMetricKey: e.target.value })}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="infra-gate-quality-min">
                  {t('aiInfra.structuredGate.qualityMinValue', 'Minimum value')}
                </Label>
                <Input
                  id="infra-gate-quality-min"
                  type="number"
                  inputMode="decimal"
                  step="any"
                  placeholder="0.98"
                  aria-invalid={qualityMinInvalid || undefined}
                  value={draft.qualityMinValue}
                  onChange={(e) => patch({ qualityMinValue: e.target.value })}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="infra-gate-quality-unit">
                  {t('aiInfra.structuredGate.qualityUnit', 'Unit (optional)')}
                </Label>
                <Input
                  id="infra-gate-quality-unit"
                  variant="code"
                  maxLength={64}
                  placeholder={t('aiInfra.structuredGate.qualityUnitPlaceholder', 'ratio')}
                  value={draft.qualityUnit}
                  onChange={(e) => patch({ qualityUnit: e.target.value })}
                />
              </div>
            </div>
            {(qualityMetricInvalid || qualityMinInvalid) && (
              <p className="text-xs text-destructive">
                {t(
                  'aiInfra.structuredGate.qualityFloorError',
                  'Specify both a quality metric key and a finite minimum value.'
                )}
              </p>
            )}
          </div>
        </div>
      )}
    </div>
  )
}
