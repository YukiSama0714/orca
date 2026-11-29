import { useEffect, useId, useRef, useState } from 'react'
import { GitFork, Loader2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger
} from '@/components/ui/dialog'
import { DialogCancel } from '@/components/ui/dialog-parts'
import { Label } from '@/components/ui/label'
import { Textarea } from '@/components/ui/textarea'
import { useTranslate } from '@/i18n/use-translate'
import type { AiInfraApi, AiInfraFork, AiInfraRun } from '../../../../shared/ai-infra/workflow'
import { AiInfraPreflightBanner } from './AiInfraPreflightBanner'
import { AiInfraSelect } from './AiInfraSelect'
import { opusProviderOptions } from './ai-infra-label'

export function AiInfraForkDialog({
  run,
  api,
  busy,
  onFork
}: {
  run: AiInfraRun
  api?: AiInfraApi
  busy: boolean
  onFork: (input: AiInfraFork) => Promise<AiInfraRun>
}) {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  const [goal, setGoal] = useState(run.goal)
  const [designRoute, setDesignRoute] = useState(run.designRoute ?? 'single')
  const [opusProvider, setOpusProvider] = useState(run.opusProvider ?? 'claude')
  const [submitting, setSubmitting] = useState(false)
  const [showProgress, setShowProgress] = useState(false)
  const [error, setError] = useState('')
  const pending = useRef(false)
  const formId = useId()
  const goalId = useId()
  useEffect(() => {
    if (submitting) {
      const timer = setTimeout(() => setShowProgress(true), 200)
      return () => {
        clearTimeout(timer)
        setShowProgress(false)
      }
    }
    return undefined
  }, [submitting])

  if (!run.canForkBaseline && !open) {
    return null
  }

  async function submit() {
    if (pending.current || busy || !goal.trim()) {
      return
    }
    pending.current = true
    setSubmitting(true)
    setError('')
    try {
      await onFork({
        sourceRunId: run.id,
        workspaceId: run.workspaceId,
        goal,
        designRoute,
        opusProvider
      })
      setOpen(false)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason))
    }
    pending.current = false
    setSubmitting(false)
  }

  const title = t('aiInfra.fork.title', 'Fork from baseline')
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        if (next) {
          setGoal(run.goal)
          setDesignRoute(run.designRoute ?? 'single')
          setOpusProvider(run.opusProvider ?? 'claude')
          setError('')
        }
        setOpen(next)
      }}
    >
      <DialogTrigger asChild>
        <Button type="button" variant="outline" size="sm" disabled={busy || !run.canForkBaseline}>
          <GitFork />
          {title}
        </Button>
      </DialogTrigger>
      <DialogContent size="form" scrollable busy={submitting}>
        <DialogHeader>
          <DialogTitle>{title}</DialogTitle>
          <DialogDescription>
            {t(
              'aiInfra.fork.description',
              'Start a new run at G2 with this frozen baseline and its approved criteria.'
            )}
          </DialogDescription>
        </DialogHeader>
        <section className="space-y-1 rounded-md border border-border bg-muted/30 p-3">
          <h3 className="text-sm font-medium">{t('aiInfra.fork.baseline', 'Frozen baseline')}</h3>
          <p className="break-words text-sm">{run.goal}</p>
          {run.template && (
            <p className="text-xs text-muted-foreground">
              {run.template === 'fcfs'
                ? t('aiInfra.fcfs', 'vLLM FCFS baseline')
                : t('aiInfra.general', 'Inference research')}
            </p>
          )}
          <p className="break-all font-mono text-xs text-muted-foreground">
            {run.id} · {run.location}
          </p>
        </section>
        <form
          id={formId}
          onSubmit={(event) => {
            event.preventDefault()
            void submit()
          }}
          className="space-y-4"
        >
          <fieldset disabled={submitting} className="space-y-4">
            <div className="space-y-2">
              <Label htmlFor={goalId}>{t('aiInfra.goal', 'Research goal')}</Label>
              <Textarea
                id={goalId}
                value={goal}
                required
                maxLength={24000}
                onChange={(event) => setGoal(event.target.value)}
              />
            </div>
            <AiInfraSelect
              label={t('aiInfra.design', 'Design route')}
              value={designRoute}
              onChange={setDesignRoute}
              options={[
                { value: 'single', label: t('aiInfra.single', 'Opus design') },
                {
                  value: 'dual',
                  label: t('aiInfra.dual', 'Independent Gemini and Opus proposals')
                },
                { value: 'strict', label: t('aiInfra.strict', 'Require verified isolation') }
              ]}
            />
            <AiInfraSelect
              label={t('aiInfra.opusProvider', 'Opus design model')}
              value={opusProvider}
              onChange={setOpusProvider}
              options={opusProviderOptions(t)}
            />
            {opusProvider === 'antigravity_swarm' && (
              <p className="text-xs text-muted-foreground">
                {t(
                  'aiInfra.antigravitySwarmHint',
                  'Runs a bounded 2–3 worker Antigravity swarm for baseline and implementation design stages.'
                )}
              </p>
            )}
          </fieldset>
          <AiInfraPreflightBanner
            workspaceId={run.workspaceId}
            designRoute={designRoute}
            opusProvider={opusProvider}
            busy={submitting}
            api={api}
          />
        </form>
        {error && (
          <p role="alert" className="break-words text-sm text-destructive">
            {t('aiInfra.fork.error', 'Could not fork the baseline. {{detail}}', { detail: error })}
          </p>
        )}
        <DialogFooter>
          <DialogCancel variant="ghost" />
          <Button
            form={formId}
            type="submit"
            size="sm"
            disabled={submitting || !goal.trim() || !run.canForkBaseline}
          >
            <Loader2
              className={showProgress ? 'animate-spin motion-reduce:animate-none' : 'invisible'}
            />
            {t('aiInfra.fork.submit', 'Create fork')}
          </Button>
          {showProgress && (
            <span role="status" className="sr-only">
              {t('aiInfra.fork.working', 'Creating fork…')}
            </span>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}
