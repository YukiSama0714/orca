import { useTranslate } from '@/i18n/use-translate'

export function useAiInfraDecisionLabels(): Record<string, string> {
  const t = useTranslate()
  return {
    confirm: t('aiInfra.confirmFacts', 'Confirm and start research'),
    clarify: t('aiInfra.clarifyFacts', 'Send reply to Gemini'),
    approve: t('aiInfra.approve', 'Approve the topic and budget'),
    develop: t('aiInfra.develop', 'Invest in development'),
    replan_baseline: t('aiInfra.replanBaseline', 'Revise baseline plan'),
    amend_criteria: t('aiInfra.amendCriteria', 'Amend criteria'),
    supplement: t('aiInfra.supplement', 'Request more evidence'),
    stop: t('aiInfra.stop', 'Stop this run'),
    deliver: t('aiInfra.deliver', 'Accept delivery'),
    revise: t('aiInfra.revise', 'Return for revision'),
    revise_design: t('aiInfra.reviseDesign', 'Return to implementation design'),
    archive: t('aiInfra.archive', 'Archive the run'),
    retry: t('aiInfra.retryIsolation', 'Retry isolation checks'),
    dual: t('aiInfra.dual', 'Independent Gemini and Opus proposals'),
    single: t('aiInfra.single', 'Opus design')
  }
}
