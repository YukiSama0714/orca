import { useEffect, useLayoutEffect, useRef, useState } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import { useAppStore } from '@/store'
import type { AiInfraApi, AiInfraPreflight } from '../../../../shared/ai-infra/workflow'
import { AiInfraPreflightBanner } from './AiInfraPreflightBanner'
import { AiInfraSelect } from './AiInfraSelect'
import { opusProviderOptions } from './ai-infra-label'
import { entryDirtyFields, entrySshInput, type EntryInput } from './ai-infra-entry-fields'
import { getAiInfraDesktop } from './ai-infra-desktop'
import {
  type AiInfraEntryDraftSession,
  setEntryTarget,
  submitEntryCreate,
  updateEntryInput,
  useEntryWorkspaceState
} from './ai-infra-entry-draft-store'

type RunFormProps = {
  workspaceId: string
  api?: AiInfraApi
  initialPreflight?: AiInfraPreflight
}

export function AiInfraRunForm(props: RunFormProps) {
  const { draft, pendingCreate, createError } = useEntryWorkspaceState(props.workspaceId)
  if (!draft) {
    return null
  }
  return (
    <EntryFields
      key={draft.sessionId}
      {...props}
      draft={draft}
      submitting={pendingCreate !== null}
      createError={createError}
    />
  )
}

function EntryFields({
  workspaceId,
  api,
  initialPreflight,
  draft,
  submitting,
  createError
}: RunFormProps & { draft: AiInfraEntryDraftSession; submitting: boolean; createError: string }) {
  const t = useTranslate()
  const { sessionId, goal, notes, template, designRoute, opusProvider, skipFacts } = draft
  const { target, host, port, savedTargetFallbackNotice } = draft
  const emptyNotes = t('aiInfra.emptyNotes', 'No additional user-supplied facts.')
  const [probe, setProbe] = useState<{ key: string; message?: string; error?: string } | null>(null)
  const probeRequestRef = useRef({ id: 0, targetKey: '' })
  const savedTargets = useAppStore((s) => s.sshTargetLabels)
  const removedTargets = useAppStore((s) => s.removedSshTargetLabels)
  const hydrated = useAppStore((s) => s.sshTargetsHydrated)
  const savedId = target.startsWith('saved:') ? target.slice(6) : undefined
  const removed = Boolean(
    savedId && (removedTargets.has(savedId) || (hydrated && !savedTargets.has(savedId)))
  )
  const unresolved = Boolean(savedId && !hydrated && !removed)
  useEffect(() => {
    if (removed && !submitting) {
      setEntryTarget(workspaceId, sessionId, 'ssh', savedId)
    }
  }, [removed, savedId, sessionId, submitting, workspaceId])

  const ssh = entrySshInput(draft, savedId)
  const sshValid =
    !ssh ||
    (!removed &&
      !unresolved &&
      Boolean(ssh.savedId || ssh.host) &&
      ssh.workdir.startsWith('/') &&
      (template !== 'fcfs' || Boolean(ssh.sourceRoot?.startsWith('/'))) &&
      (!port ||
        Boolean(savedId) ||
        (/^\d+$/.test(port) && Number(port) > 0 && Number(port) <= 65535)))
  const targetKey = JSON.stringify([target, template, ssh, host, port, removed, unresolved])
  useLayoutEffect(() => {
    const request = probeRequestRef.current
    request.targetKey = targetKey
    return () => {
      ++request.id
    }
  }, [targetKey])
  if (probe && probe.key !== targetKey) {
    setProbe(null)
  }
  const currentProbe = probe?.key === targetKey ? probe : null
  const checking = currentProbe !== null && !currentProbe.message && !currentProbe.error

  function invalidateProbe() {
    ++probeRequestRef.current.id
    setProbe(null)
  }
  function updateField<K extends EntryInput>(field: K, value: AiInfraEntryDraftSession[K]) {
    if (field === 'template' || entryDirtyFields[field] === 'ssh') {
      invalidateProbe()
    }
    updateEntryInput(workspaceId, sessionId, field, value)
  }

  async function checkTarget() {
    const desktop = api ?? getAiInfraDesktop()
    if (!desktop || !ssh || !sshValid || submitting) {
      return
    }
    const request = ++probeRequestRef.current.id
    const isCurrent = () =>
      request === probeRequestRef.current.id && targetKey === probeRequestRef.current.targetKey
    setProbe({ key: targetKey })
    try {
      const result = await desktop.probe(ssh)
      if (isCurrent()) {
        setProbe({
          key: targetKey,
          message: t('aiInfra.connected', 'Connected to {{host}} · {{python}}', {
            host: result.hostname,
            python: result.python
          })
        })
      }
    } catch (error) {
      if (isCurrent()) {
        setProbe({ key: targetKey, error: error instanceof Error ? error.message : String(error) })
      }
    }
  }
  return (
    <form
      className="space-y-5"
      onSubmit={(event) => {
        event.preventDefault()
        const desktop = api ?? getAiInfraDesktop()
        if (desktop && goal.trim() && sshValid && !submitting) {
          submitEntryCreate(
            workspaceId,
            sessionId,
            {
              workspaceId,
              goal: goal.trim(),
              facts: (skipFacts ? notes : notes.trim()) || undefined,
              designRoute,
              opusProvider,
              template,
              skipFacts,
              ssh
            },
            desktop
          )
        }
      }}
    >
      <fieldset disabled={submitting} className="min-w-0 space-y-5 disabled:pointer-events-none">
        <div className="space-y-2">
          <Label htmlFor="infra-goal">{t('aiInfra.goal', 'Research goal')}</Label>
          <Textarea
            id="infra-goal"
            required
            value={goal}
            onChange={(event) => updateField('goal', event.target.value)}
            placeholder={t(
              'aiInfra.goalHint',
              'What should Gemini explore or help you investigate?'
            )}
          />
        </div>
        <div className="space-y-2">
          <Label htmlFor="infra-facts">{t('aiInfra.facts', 'Starting notes (optional)')}</Label>
          <p id="infra-facts-hint" className="text-xs text-muted-foreground">
            {skipFacts
              ? t(
                  'aiInfra.freezeNotesHint',
                  'These notes become the frozen brief. If you leave them blank, a placeholder is used.'
                )
              : t(
                  'aiInfra.factsHint',
                  'Gemini will draft a shared brief. You can reply with corrections or confirm the brief to start research.'
                )}
          </p>
          <Textarea
            id="infra-facts"
            aria-describedby="infra-facts-hint"
            placeholder={skipFacts ? emptyNotes : undefined}
            value={notes}
            onChange={(event) => updateField('notes', event.target.value)}
          />
        </div>
        <div className="flex items-start gap-2">
          <Checkbox
            id="infra-skip-facts"
            type="button"
            aria-describedby="infra-skip-facts-hint"
            checked={skipFacts}
            onCheckedChange={(v) => updateField('skipFacts', v === true)}
          />
          <div className="space-y-1">
            <Label htmlFor="infra-skip-facts">
              {t('aiInfra.skipFacts', 'Skip the shared-facts discussion')}
            </Label>
            <p id="infra-skip-facts-hint" className="text-xs text-muted-foreground">
              {t(
                'aiInfra.skipFactsHint',
                'Skips only the opening discussion. Gemini still participates in research. Using prior workspace lessons requires the shared-facts discussion.'
              )}
            </p>
          </div>
        </div>
        <div className="grid gap-4 sm:grid-cols-2">
          <AiInfraSelect
            label={t('aiInfra.template', 'Workflow')}
            value={template}
            onChange={(value) => updateField('template', value)}
            options={[
              { value: 'vllm', label: t('aiInfra.general', 'Inference research') },
              { value: 'fcfs', label: t('aiInfra.fcfs', 'vLLM FCFS baseline') }
            ]}
          />
          <AiInfraSelect
            label={t('aiInfra.design', 'Design route')}
            value={designRoute}
            onChange={(value) => updateField('designRoute', value)}
            options={[
              { value: 'single', label: t('aiInfra.single', 'Opus design') },
              { value: 'dual', label: t('aiInfra.dual', 'Independent Gemini and Opus proposals') },
              { value: 'strict', label: t('aiInfra.strict', 'Require verified isolation') }
            ]}
          />
        </div>
        {designRoute !== 'single' && (
          <p className="text-xs text-muted-foreground">
            {t(
              'aiInfra.isolation',
              'Both authors receive the same frozen brief. Strict mode requires verified isolation before dispatch.'
            )}
          </p>
        )}
        <div className="grid gap-4 sm:grid-cols-2">
          <AiInfraSelect
            label={t('aiInfra.opusProvider', 'Opus design model')}
            value={opusProvider}
            onChange={(value) => updateField('opusProvider', value)}
            options={opusProviderOptions(t)}
          />
          <AiInfraSelect
            label={t('aiInfra.target', 'Experiment host')}
            value={target}
            onChange={(next) => {
              invalidateProbe()
              setEntryTarget(workspaceId, sessionId, next)
            }}
            options={[
              { value: 'local', label: t('aiInfra.local', 'This computer') },
              { value: 'ssh', label: t('aiInfra.newSsh', 'Enter SSH target…') },
              ...(savedId && (unresolved || removed)
                ? [
                    {
                      value: target,
                      label: unresolved
                        ? t('aiInfra.savedTargetLoading', 'Loading saved SSH target…')
                        : t('aiInfra.savedTargetUnavailable', 'Saved SSH target unavailable')
                    }
                  ]
                : []),
              ...Array.from(savedTargets)
                .filter(([id]) => !removedTargets.has(id) && !(unresolved && id === savedId))
                .map(([id, label]) => ({ value: `saved:${id}`, label }))
            ]}
          />
        </div>
        {opusProvider === 'antigravity_swarm' && (
          <p className="text-xs text-muted-foreground">
            {t(
              'aiInfra.antigravitySwarmHint',
              'Runs a bounded 2–3 worker Antigravity swarm for baseline and implementation design stages.'
            )}
          </p>
        )}
        {savedTargetFallbackNotice && (
          <p role="status" className="text-sm text-status-warning-text">
            {t(
              'aiInfra.savedTargetFallback',
              'The saved SSH target is unavailable. Review the manual SSH settings before continuing.'
            )}
          </p>
        )}
        {ssh && (
          <div className="space-y-4 border-l border-border pl-4">
            <div className="grid gap-3 sm:grid-cols-4">
              {(
                [
                  {
                    field: 'host',
                    id: 'infra-host',
                    span: 'sm:col-span-3',
                    label: t('aiInfra.ssh', 'SSH host or alias'),
                    placeholder: t('aiInfra.hostExample', 'user@gpu01'),
                    required: true
                  },
                  {
                    field: 'port',
                    id: 'infra-port',
                    span: '',
                    label: t('aiInfra.port', 'Port'),
                    placeholder: '22'
                  },
                  {
                    field: 'workdir',
                    id: 'infra-dir',
                    span: 'sm:col-span-4',
                    label: t('aiInfra.workdir', 'Remote working directory'),
                    placeholder: t('aiInfra.workdirExample', '/srv/experiments'),
                    required: true
                  },
                  {
                    field: 'python',
                    id: 'infra-python',
                    span: 'sm:col-span-2',
                    label: t('aiInfra.python', 'Remote Python'),
                    placeholder: t('aiInfra.pythonExample', 'python3')
                  },
                  {
                    field: 'sourceRoot',
                    id: 'infra-src',
                    span: 'sm:col-span-2',
                    label:
                      template === 'fcfs'
                        ? t('aiInfra.pinnedSource', 'Pinned vLLM source directory')
                        : t('aiInfra.src', 'Remote source directory (optional)'),
                    placeholder: t('aiInfra.sourceExample', '/srv/vllm'),
                    required: template === 'fcfs'
                  }
                ] as const
              )
                .filter(({ field }) => !savedId || (field !== 'host' && field !== 'port'))
                .map(({ field, id, span, label, placeholder, ...rest }) => (
                  <div key={field} className={`space-y-2 ${span}`}>
                    <Label htmlFor={id}>{label}</Label>
                    <Input
                      id={id}
                      {...(field === 'port'
                        ? { type: 'number', min: 1, max: 65535 }
                        : { variant: 'code' })}
                      {...rest}
                      placeholder={placeholder}
                      value={draft[field]}
                      onChange={(event) => updateField(field, event.target.value)}
                    />
                  </div>
                ))}
            </div>
            <Button
              variant="outline"
              type="button"
              size="sm"
              disabled={!sshValid || checking || submitting}
              onClick={() => void checkTarget()}
            >
              {checking
                ? t('aiInfra.checking', 'Checking…')
                : t('aiInfra.probe', 'Test connection')}
            </Button>
            {currentProbe?.message && (
              <p role="status" className="text-sm">
                {currentProbe.message}
              </p>
            )}
            {currentProbe?.error && (
              <p role="alert" className="break-words text-sm text-destructive">
                {t('aiInfra.probeError', 'Could not connect to the SSH target. {{detail}}', {
                  detail: currentProbe.error
                })}
              </p>
            )}
          </div>
        )}
      </fieldset>
      <AiInfraPreflightBanner
        workspaceId={workspaceId}
        opusProvider={opusProvider}
        designRoute={designRoute}
        busy={submitting}
        api={api}
        initialPreflight={initialPreflight}
      />
      {createError && (
        <p role="alert" className="whitespace-pre-wrap break-words text-sm text-destructive">
          {t('aiInfra.createError', 'Could not create the run. {{detail}}', {
            detail: createError
          })}
        </p>
      )}
      <Button type="submit" disabled={!goal.trim() || !sshValid || submitting}>
        {skipFacts
          ? t('aiInfra.startResearch', 'Start research directly')
          : t('aiInfra.start', 'Discuss shared facts with Gemini')}
      </Button>
    </form>
  )
}
