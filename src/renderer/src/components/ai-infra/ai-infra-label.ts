import type { Translate } from '@/i18n/use-translate'
import type { AiInfraOpusProvider } from '../../../../shared/ai-infra/workflow'

const workflowLabels: Record<string, string> = {
  G1: 'G1 · Topic and metrics',
  G2: 'G2 · Development decision',
  G3: 'G3 · Delivery decision',
  isolation: 'Draft isolation',
  review_budget: 'Another review round',
  facts: 'Discuss shared facts',
  research: 'Topic research',
  research_codebase: 'Codebase research',
  research_external: 'External research',
  meta_review: 'Workspace lessons',
  metrics: 'Metrics and trade-offs',
  plan: 'Baseline experiment design',
  review: 'Baseline design review',
  baseline: 'Baseline measurement',
  replication: 'Independent replication',
  baseline_analysis: 'Baseline reconciliation and diagnosis',
  design_arbiter: 'Independent proposal arbitration',
  design: 'Implementation design',
  design_review: 'Implementation design review',
  implementation: 'Implementation',
  code_review: 'Independent code review',
  candidate_verification: 'Independent validation',
  candidate_checks: 'Candidate review and validation',
  deadlock_triage: 'Deadlock triage',
  assessment: 'Delivery assessment',
  gemini_draft: 'Independent Gemini proposal',
  opus_draft: 'Independent Opus proposal',
  supplement: 'Additional evidence',
  ready: 'Queued',
  running: 'Running',
  paused: 'Paused',
  sealed: 'Sealed',
  rejected: 'Returned',
  awaiting_decision: 'Awaiting your decision',
  recovery_required: 'Recovery required',
  blocked: 'Blocked',
  stale_snapshot: 'Stale baseline',
  completed: 'Completed',
  archived: 'Archived',
  stopped: 'Stopped',
  stop: 'Stopped',
  deliver: 'Delivered',
  archive: 'Archived'
}

export function workflowLabel(t: Translate, value: string): string {
  const label = workflowLabels[value]
  return label ? t(`aiInfra.phase.${value}`, label) : value
}

export function opusProviderOptions(t: Translate): { value: AiInfraOpusProvider; label: string }[] {
  return [
    { value: 'claude', label: t('aiInfra.claude', 'Claude Code · opus') },
    { value: 'antigravity', label: t('aiInfra.antigravity', 'Antigravity · claude-opus-5-5') },
    {
      value: 'antigravity_swarm',
      label: t('aiInfra.antigravitySwarm', 'Antigravity Swarm · gemini-4-neon')
    },
    {
      value: 'antigravity_gemini',
      label: t('aiInfra.antigravityGemini', 'Antigravity · gemini-4-neon')
    },
    { value: 'codex', label: t('aiInfra.codex', 'Codex · gpt-6.2-astra') }
  ]
}
