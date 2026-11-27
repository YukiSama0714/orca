import { useState } from 'react'
import { useTranslate } from '@/i18n/use-translate'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import { useAppStore } from '@/store'
import type { AiInfraCreate, AiInfraSsh } from '../../../../shared/ai-infra/workflow'
import { AiInfraSelect } from './AiInfraSelect'

type DesignRoute = AiInfraCreate['designRoute']

export function AiInfraRunForm({
  workspaceId,
  busy,
  onCreate
}: {
  workspaceId: string
  busy: boolean
  onCreate: (input: AiInfraCreate) => Promise<void>
}) {
  const t = useTranslate()
  const [goal, setGoal] = useState('')
  const [notes, setNotes] = useState('')
  const [designRoute, setDesignRoute] = useState<DesignRoute>('single')
  const [template, setTemplate] = useState<NonNullable<AiInfraCreate['template']>>('vllm')
  const [opusProvider, setOpusProvider] =
    useState<NonNullable<AiInfraCreate['opusProvider']>>('claude')
  const [target, setTarget] = useState('local')
  const [host, setHost] = useState('')
  const [port, setPort] = useState('')
  const [workdir, setWorkdir] = useState('')
  const [python, setPython] = useState('')
  const [sourceRoot, setSourceRoot] = useState('')
  const [probe, setProbe] = useState<{ key: string; message?: string; error?: string } | null>(null)
  const savedTargets = useAppStore((s) => s.sshTargetLabels)
  const savedId = target.startsWith('saved:') ? target.slice(6) : undefined
  const ssh: AiInfraSsh | undefined =
    target === 'local'
      ? undefined
      : {
          host: savedId ? '' : host.trim(),
          savedId,
          port: !savedId && port ? Number(port) : undefined,
          workdir: workdir.trim(),
          python: python.trim() || undefined,
          sourceRoot: sourceRoot.trim() || undefined
        }
  const sshValid =
    !ssh ||
    (Boolean(ssh.savedId || ssh.host) &&
      ssh.workdir.startsWith('/') &&
      (template !== 'fcfs' || Boolean(ssh.sourceRoot?.startsWith('/'))) &&
      (!port ||
        Boolean(savedId) ||
        (/^\d+$/.test(port) && Number(port) > 0 && Number(port) <= 65535)))
  const targetKey = JSON.stringify(ssh)
  const currentProbe = probe?.key === targetKey ? probe : null
  const checking = currentProbe !== null && !currentProbe.message && !currentProbe.error
  const checkTarget = async () => {
    if (!ssh || !window.api.aiInfra) {
      return
    }
    setProbe({ key: targetKey })
    try {
      const result = await window.api.aiInfra.probe(ssh)
      setProbe({
        key: targetKey,
        message: t('aiInfra.connected', 'Connected to {{host}} · {{python}}', {
          host: result.hostname,
          python: result.python
        })
      })
    } catch (error) {
      setProbe({ key: targetKey, error: error instanceof Error ? error.message : String(error) })
    }
  }
  return (
    <form
      className="space-y-5"
      onSubmit={(event) => {
        event.preventDefault()
        if (goal.trim() && sshValid && !busy) {
          void onCreate({
            workspaceId,
            goal: goal.trim(),
            facts: notes.trim() || undefined,
            designRoute,
            opusProvider,
            template,
            ssh
          })
        }
      }}
    >
      <div className="space-y-2">
        <Label htmlFor="infra-goal">{t('aiInfra.goal', 'Research goal')}</Label>
        <Textarea
          id="infra-goal"
          required
          value={goal}
          onChange={(event) => setGoal(event.target.value)}
          placeholder={t('aiInfra.goalHint', 'What should Gemini explore or help you investigate?')}
        />
      </div>
      <div className="space-y-2">
        <Label htmlFor="infra-facts">
          {t('aiInfra.facts', 'Starting notes for Gemini (optional)')}
        </Label>
        <p id="infra-facts-hint" className="text-xs text-muted-foreground">
          {t(
            'aiInfra.factsHint',
            'Gemini will draft a shared brief. You can reply with corrections or confirm the brief to start research.'
          )}
        </p>
        <Textarea
          id="infra-facts"
          aria-describedby="infra-facts-hint"
          value={notes}
          onChange={(event) => setNotes(event.target.value)}
        />
      </div>
      <div className="grid gap-4 sm:grid-cols-2">
        <AiInfraSelect
          label={t('aiInfra.template', 'Workflow')}
          value={template}
          onChange={setTemplate}
          options={[
            { value: 'vllm', label: t('aiInfra.general', 'Inference research') },
            { value: 'fcfs', label: t('aiInfra.fcfs', 'vLLM FCFS baseline') }
          ]}
        />
        <AiInfraSelect
          label={t('aiInfra.design', 'Design route')}
          value={designRoute}
          onChange={setDesignRoute}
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
          onChange={setOpusProvider}
          options={[
            { value: 'claude', label: t('aiInfra.claude', 'Claude Code · opus') },
            {
              value: 'antigravity',
              label: t('aiInfra.antigravity', 'Antigravity · claude-opus-5-5')
            }
          ]}
        />
        <AiInfraSelect
          label={t('aiInfra.target', 'Experiment host')}
          value={target}
          onChange={setTarget}
          options={[
            { value: 'local', label: t('aiInfra.local', 'This computer') },
            { value: 'ssh', label: t('aiInfra.newSsh', 'Enter SSH target…') },
            ...Array.from(savedTargets, ([id, label]) => ({ value: `saved:${id}`, label }))
          ]}
        />
      </div>
      {ssh && (
        <div className="space-y-4 border-l border-border pl-4">
          {!savedId && (
            <div className="grid gap-3 sm:grid-cols-[minmax(0,1fr)_7rem]">
              <div className="space-y-2">
                <Label htmlFor="infra-host">{t('aiInfra.ssh', 'SSH host or alias')}</Label>
                <Input
                  id="infra-host"
                  variant="code"
                  required
                  placeholder={t('aiInfra.hostExample', 'user@gpu01')}
                  value={host}
                  onChange={(e) => setHost(e.target.value)}
                />
              </div>
              <div className="space-y-2">
                <Label htmlFor="infra-port">{t('aiInfra.port', 'Port')}</Label>
                <Input
                  id="infra-port"
                  type="number"
                  min={1}
                  max={65535}
                  placeholder="22"
                  value={port}
                  onChange={(e) => setPort(e.target.value)}
                />
              </div>
            </div>
          )}
          <div className="space-y-2">
            <Label htmlFor="infra-dir">{t('aiInfra.workdir', 'Remote working directory')}</Label>
            <Input
              id="infra-dir"
              variant="code"
              required
              placeholder={t('aiInfra.workdirExample', '/srv/experiments')}
              value={workdir}
              onChange={(e) => setWorkdir(e.target.value)}
            />
          </div>
          <div className="grid gap-3 sm:grid-cols-2">
            <div className="space-y-2">
              <Label htmlFor="infra-python">{t('aiInfra.python', 'Remote Python')}</Label>
              <Input
                id="infra-python"
                variant="code"
                placeholder={t('aiInfra.pythonExample', 'python3')}
                value={python}
                onChange={(e) => setPython(e.target.value)}
              />
            </div>
            <div className="space-y-2">
              <Label htmlFor="infra-src">
                {template === 'fcfs'
                  ? t('aiInfra.pinnedSource', 'Pinned vLLM source directory')
                  : t('aiInfra.src', 'Remote source directory (optional)')}
              </Label>
              <Input
                id="infra-src"
                required={template === 'fcfs'}
                variant="code"
                placeholder={t('aiInfra.sourceExample', '/srv/vllm')}
                value={sourceRoot}
                onChange={(e) => setSourceRoot(e.target.value)}
              />
            </div>
          </div>
          <Button
            variant="outline"
            type="button"
            size="sm"
            disabled={!sshValid || checking || busy}
            onClick={() => void checkTarget()}
          >
            {checking ? t('aiInfra.checking', 'Checking…') : t('aiInfra.probe', 'Test connection')}
          </Button>
          {currentProbe?.message && (
            <p role="status" className="text-sm">
              {currentProbe.message}
            </p>
          )}
          {currentProbe?.error && (
            <p role="alert" className="break-words text-sm text-destructive">
              {currentProbe.error}
            </p>
          )}
        </div>
      )}
      <Button type="submit" disabled={!goal.trim() || !sshValid || busy}>
        {t('aiInfra.start', 'Discuss shared facts with Gemini')}
      </Button>
    </form>
  )
}
