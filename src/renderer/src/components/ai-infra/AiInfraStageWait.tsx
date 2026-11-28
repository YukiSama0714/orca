import { useIntlLocale, useTranslate } from '@/i18n/use-translate'
import type { AiInfraStage } from '../../../../shared/ai-infra/workflow'

export function AiInfraStageWait({ wait }: { wait: NonNullable<AiInfraStage['wait']> }) {
  const t = useTranslate()
  const locale = useIntlLocale()
  if (wait.kind === 'stalled' || wait.stalled) {
    const since = new Date(wait.endedAt)
    return (
      <div
        role="status"
        className="space-y-1 rounded-md border border-destructive/40 bg-destructive/10 px-3 py-2 text-xs"
      >
        <p className="font-medium">{t('aiInfra.progress.stalled', 'May be stalled')}</p>
        <p>
          {t('aiInfra.stallLastActivity', 'Last known activity')} ·{' '}
          <time dateTime={since.toISOString()}>{since.toLocaleString(locale)}</time>
        </p>
        <p>
          {t(
            'aiInfra.stallAdvice',
            "Open the worker's live chat to inspect or steer it. If a long benchmark is running, you can keep waiting."
          )}
        </p>
      </div>
    )
  }
  return (
    <div className="space-y-1 rounded-md bg-muted px-3 py-2 text-xs">
      <p className="font-medium">
        {wait.kind === 'provider_usage_limit'
          ? t('aiInfra.providerLimit', 'The provider reported a usage limit.')
          : t(
              'aiInfra.awaitReceipt',
              'The native turn ended. Waiting for the worker completion receipt.'
            )}
      </p>
      {wait.retryAt && (
        <p>
          {t('aiInfra.providerReset', 'Provider reset time')} ·{' '}
          <time dateTime={new Date(wait.retryAt).toISOString()}>
            {new Date(wait.retryAt).toLocaleString(locale)}
          </time>
        </p>
      )}
      <p className="text-muted-foreground">
        {t(
          'aiInfra.keepDispatch',
          'Orca keeps checking the same Task and Dispatch. If the worker needs another turn, continue in its original session when the provider is available.'
        )}
      </p>
    </div>
  )
}
