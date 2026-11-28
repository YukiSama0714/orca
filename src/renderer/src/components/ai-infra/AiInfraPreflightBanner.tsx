import { useLayoutEffect, useRef, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { openAgentSettingsAction } from '@/components/settings/navigation/open-agent-settings'
import { useTranslate } from '@/i18n/use-translate'
import type {
  AiInfraApi,
  AiInfraPreflight,
  AiInfraPreflightCheck,
  AiInfraPreflightStrictPair,
  AiInfraRunDefaults
} from '../../../../shared/ai-infra/workflow'
import { getAiInfraDesktop } from './ai-infra-desktop'

type PreflightProps = Pick<AiInfraRunDefaults, 'opusProvider' | 'designRoute'> & {
  workspaceId: string
  busy: boolean
  api?: AiInfraApi | null
  initialPreflight?: AiInfraPreflight
}
type Verdict =
  | { phase: 'checking'; visible: boolean; preflight?: AiInfraPreflight }
  | { phase: 'loaded'; preflight: AiInfraPreflight }
  | { phase: 'error'; preflight?: AiInfraPreflight }

function withStrictPair(
  preflight: AiInfraPreflight,
  strictPair?: AiInfraPreflightStrictPair,
  strictRequired = false
): AiInfraPreflight {
  return {
    ...preflight,
    strictPair,
    ready:
      !preflight.runtimeErrorCode &&
      preflight.checks.length > 0 &&
      preflight.checks.every((check) => check.status === 'ready') &&
      (!strictRequired || strictPair?.status === 'ready')
  }
}

export function AiInfraPreflightBanner({
  workspaceId,
  opusProvider,
  designRoute,
  busy,
  api,
  initialPreflight
}: PreflightProps) {
  const t = useTranslate()
  const [desktop] = useState(getAiInfraDesktop)
  const bridge = api ?? desktop
  const [attempt, setAttempt] = useState(0)
  const requestRef = useRef(0)
  const lastAttempt = useRef(0)
  const lastLoaded = useRef<{ baseKey: string; preflight: AiInfraPreflight } | null>(null)
  const baseKey = JSON.stringify([workspaceId, opusProvider, attempt])
  const key = JSON.stringify([baseKey, designRoute])
  const [result, setResult] = useState<{ key: string; baseKey: string; verdict: Verdict }>({
    key,
    baseKey,
    verdict: { phase: 'checking', visible: false }
  })
  if (result.key !== key) {
    const carried =
      result.baseKey === baseKey && result.verdict.preflight?.checks.length
        ? withStrictPair(result.verdict.preflight)
        : undefined
    setResult({
      key,
      baseKey,
      verdict:
        carried && designRoute !== 'strict'
          ? { phase: 'loaded', preflight: carried }
          : { phase: 'checking', visible: false, preflight: carried }
    })
  }
  useLayoutEffect(() => {
    if (!bridge || initialPreflight) {
      return
    }
    const request = ++requestRef.current
    let active = true
    const isCurrent = () => active && request === requestRef.current
    const relist = attempt !== lastAttempt.current
    lastAttempt.current = attempt
    const cached = lastLoaded.current
    const models =
      !relist && cached?.baseKey === baseKey && cached.preflight.checks.length > 0
        ? withStrictPair(cached.preflight)
        : undefined
    if (!models) {
      lastLoaded.current = null
    }
    const publish = (verdict: Verdict) => {
      if (isCurrent()) {
        setResult({ key, baseKey, verdict })
      }
    }
    const timer = setTimeout(
      () => publish({ phase: 'checking', visible: true, preflight: models }),
      200
    )
    async function check(desktopApi: AiInfraApi) {
      try {
        let preflight: AiInfraPreflight
        if (models && designRoute !== 'strict') {
          preflight = await Promise.resolve(models)
        } else {
          const response = await desktopApi.preflight({
            workspaceId,
            opusProvider,
            designRoute,
            ...(models ? { scope: 'strict' } : {}),
            ...(relist ? { relist: true } : {})
          })
          preflight = models ? withStrictPair(models, response.strictPair, true) : response
        }
        if (isCurrent()) {
          lastLoaded.current = { baseKey, preflight }
          publish({ phase: 'loaded', preflight })
        }
      } catch {
        publish({ phase: 'error', preflight: models })
      }
      clearTimeout(timer)
    }
    void check(bridge)
    return () => {
      active = false
      clearTimeout(timer)
    }
  }, [attempt, baseKey, bridge, designRoute, initialPreflight, key, opusProvider, workspaceId])

  if (!bridge && !initialPreflight) {
    return null
  }
  const verdict: Verdict = initialPreflight
    ? { phase: 'loaded', preflight: initialPreflight }
    : result.verdict

  return (
    <section
      aria-label={t('aiInfra.preflight.title', 'Readiness check')}
      className="space-y-3 rounded-xl border border-border bg-card p-4 text-card-foreground"
    >
      <div className="flex flex-wrap items-center gap-2">
        <h2 className="mr-auto text-sm font-semibold">
          {t('aiInfra.preflight.title', 'Readiness check')}
        </h2>
        <Button
          type="button"
          size="sm"
          variant="ghost"
          disabled={busy || verdict.phase === 'checking' || Boolean(initialPreflight)}
          onClick={() => setAttempt((current) => current + 1)}
        >
          {t('aiInfra.preflight.recheck', 'Re-check')}
        </Button>
        <Button
          type="button"
          size="sm"
          variant="outline"
          disabled={busy}
          onClick={() => openAgentSettingsAction({ kind: 'local' }, t).onClick()}
        >
          {t('aiInfra.preflight.openSettings', 'Open Agent Settings')}
        </Button>
      </div>
      {verdict.phase === 'checking' && verdict.visible && (
        <p role="status" className="text-sm text-muted-foreground">
          {t('aiInfra.checking', 'Checking…')}
        </p>
      )}
      {verdict.phase === 'error' && (
        <p role="status" className="text-sm text-status-warning-text">
          {t(
            'aiInfra.preflight.requestError',
            'Could not check readiness. Use Re-check to try again.'
          )}
        </p>
      )}
      {verdict.preflight && <PreflightResults preflight={verdict.preflight} />}
    </section>
  )
}

function PreflightResults({ preflight }: { preflight: AiInfraPreflight }) {
  const t = useTranslate()
  const { checks, runtimeErrorCode, strictPair } = preflight
  const issues = checks.filter((check) => check.status !== 'ready')
  const runtimeLabels = {
    runtime_unavailable: t(
      'aiInfra.preflight.runtimeUnavailable',
      'The local runtime is unavailable.'
    ),
    workspace_not_local: t(
      'aiInfra.preflight.workspaceNotLocal',
      'Select a local workspace for the readiness check.'
    ),
    catalog_unavailable: t(
      'aiInfra.preflight.catalogUnavailable',
      'The agent model catalog is unavailable.'
    )
  }
  return (
    <div className="space-y-2">
      {runtimeErrorCode && (
        <p className="text-sm text-status-warning-text">{runtimeLabels[runtimeErrorCode]}</p>
      )}
      {checks.length > 0 && (
        <Badge variant={issues.length ? 'warning' : 'secondary'}>
          {issues.length
            ? t('aiInfra.preflight.modelIssues', 'Model checks need attention')
            : t('aiInfra.preflight.modelsReady', '{{count}} models ready', {
                count: checks.length
              })}
        </Badge>
      )}
      {issues.length > 0 && (
        <ul className="space-y-2">
          {issues.map((check) => (
            <ModelIssue
              key={JSON.stringify([check.agent, check.model, check.roleIds])}
              check={check}
            />
          ))}
        </ul>
      )}
      {strictPair && <StrictPairStatus strictPair={strictPair} />}
    </div>
  )
}

function ModelIssue({ check }: { check: AiInfraPreflightCheck }) {
  const t = useTranslate()
  const roleLabels = {
    gemini: t('aiInfra.preflight.roleGemini', 'Gemini'),
    opus: t('aiInfra.preflight.roleOpus', 'Opus'),
    sol: t('aiInfra.preflight.roleSol', 'Sol'),
    astra: t('aiInfra.preflight.roleAstra', 'Astra')
  }
  const statusLabels = {
    ready: t('aiInfra.preflight.modelReady', 'Ready'),
    missing_model: t('aiInfra.preflight.missingModel', 'Model missing from the listing'),
    listing_pending: t('aiInfra.preflight.listingPending', 'Model listing still in progress'),
    listing_unavailable: t('aiInfra.preflight.listingUnavailable', 'Model listing unavailable'),
    chat_surface_disabled: t('aiInfra.preflight.chatDisabled', 'Chat is disabled for this agent'),
    chat_surface_unsupported: t(
      'aiInfra.preflight.chatUnsupported',
      'Chat is unavailable for this agent'
    )
  }
  const launchReasons = new Map([
    [
      'user_default',
      t('aiInfra.preflight.launch.userDefault', 'The agent is configured to open in Terminal.')
    ],
    ['requested', t('aiInfra.preflight.launch.requested', 'The launch requested Terminal.')],
    [
      'chat_lineage',
      t('aiInfra.preflight.launch.chatLineage', 'The parent session uses Terminal.')
    ],
    [
      'remote_execution_host',
      t('aiInfra.preflight.launch.remoteHost', 'The session uses a remote execution host.')
    ],
    [
      'reused_terminal',
      t('aiInfra.preflight.launch.reusedTerminal', 'The session uses an existing terminal.')
    ],
    [
      'agent_without_structured_session',
      t('aiInfra.preflight.launch.noChat', 'This agent does not support Chat.')
    ],
    [
      'tui_launch_command',
      t('aiInfra.preflight.launch.startDirectory', 'The start directory is outside the workspace.')
    ],
    [
      'structured_sessions_unavailable',
      t('aiInfra.preflight.launch.sessionsUnavailable', 'Chat sessions are unavailable.')
    ],
    [
      'structured_support_unknown',
      t('aiInfra.preflight.launch.supportUnknown', 'Chat support could not be confirmed.')
    ],
    [
      'wsl_execution_runtime',
      t('aiInfra.preflight.launch.wsl', 'Chat is unavailable in this WSL runtime.')
    ],
    [
      'codex_on_windows',
      t('aiInfra.preflight.launch.codexWindows', 'Codex Chat is unavailable on Windows.')
    ],
    [
      'chat_unavailable_on_windows',
      t('aiInfra.preflight.launch.windows', 'This agent’s Chat is unavailable on Windows.')
    ],
    [
      'structured_unsupported_on_host',
      t(
        'aiInfra.preflight.launch.hostUnsupported',
        'This host does not support Chat for the agent.'
      )
    ],
    [
      'chat_runtime_not_installed',
      t('aiInfra.preflight.launch.runtimeMissing', 'The Chat runtime is not installed.')
    ],
    [
      'chat_cannot_run_orca_commands',
      t(
        'aiInfra.preflight.launch.commandsUnavailable',
        'Chat cannot run Orca commands on this host.'
      )
    ]
  ])
  const reason = check.launchReason
    ? (launchReasons.get(check.launchReason) ??
      t('aiInfra.preflight.launch.unknown', 'No further Chat diagnostic is available.'))
    : undefined
  return (
    <li className="space-y-0.5 text-xs">
      <p className="break-words">
        <span className="font-mono">
          {check.agent} · {check.model}
        </span>
        {' · '}
        {check.roleIds.map((role) => roleLabels[role]).join(', ')}
      </p>
      <p className="text-status-warning-text">
        {statusLabels[check.status]}
        {reason && <> · {reason}</>}
      </p>
    </li>
  )
}

function StrictPairStatus({ strictPair }: { strictPair: AiInfraPreflightStrictPair }) {
  const t = useTranslate()
  const statusLabels = {
    ready: t('aiInfra.preflight.strictReady', 'Strict isolation config valid'),
    missing: t('aiInfra.preflight.strictMissing', 'Strict isolation config missing'),
    invalid: t('aiInfra.preflight.strictInvalid', 'Strict isolation config invalid'),
    unsupported: t('aiInfra.preflight.strictUnsupported', 'Strict isolation unavailable')
  }
  const reasons = {
    missing_file: t(
      'aiInfra.preflight.strictReason.missingFile',
      'No local strict-pair.json was found.'
    ),
    not_private_file: t(
      'aiInfra.preflight.strictReason.notPrivate',
      'The config must be a private regular file.'
    ),
    too_large: t('aiInfra.preflight.strictReason.tooLarge', 'The config exceeds the size limit.'),
    invalid_json: t('aiInfra.preflight.strictReason.invalidJson', 'The config is not valid JSON.'),
    invalid_schema: t(
      'aiInfra.preflight.strictReason.invalidSchema',
      'The config does not match the strict isolation schema.'
    ),
    unsupported_platform: t(
      'aiInfra.preflight.strictReason.unsupportedPlatform',
      'Strict isolation requires a POSIX coordinator.'
    ),
    validation_failed: t(
      'aiInfra.preflight.strictReason.validationFailed',
      'The local validator did not complete the check.'
    )
  }
  const status = strictPair.status
  const detail =
    status === 'ready'
      ? t('aiInfra.preflight.remoteAttestation', 'Remote attestation runs at G1 and G2.')
      : strictPair.reasonCode && reasons[strictPair.reasonCode]
  return (
    <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
      <Badge variant={status === 'ready' ? 'secondary' : 'warning'}>{statusLabels[status]}</Badge>
      {detail && <p className="text-xs text-muted-foreground">{detail}</p>}
    </div>
  )
}
