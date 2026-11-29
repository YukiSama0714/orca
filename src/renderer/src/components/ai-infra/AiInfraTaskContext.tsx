import { useEffect, useState } from 'react'
import { FileText } from 'lucide-react'
import type {
  AiInfraStage,
  AiInfraTaskContext as TaskContext
} from '../../../../shared/ai-infra/workflow'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger
} from '@/components/ui/dialog'
import { useTranslate } from '@/i18n/use-translate'
import { getAiInfraDesktop } from './ai-infra-desktop'
import { workflowLabel } from './ai-infra-label'

function TaskMaterials({
  runId,
  stageId,
  name,
  onSelect
}: {
  runId: string
  stageId: string
  name: string | null
  onSelect: (name: string) => void
}) {
  const t = useTranslate()
  const [result, setResult] = useState<TaskContext | string | Error>()
  useEffect(() => {
    const api = getAiInfraDesktop()
    if (!api) {
      return
    }
    let active = true
    const read =
      name === null
        ? api.readTaskContext(runId, stageId)
        : api.readTaskMaterial(runId, stageId, name)
    void read.then(
      (value) => {
        if (active) {
          setResult(value)
        }
      },
      (reason: unknown) => {
        if (active) {
          setResult(reason instanceof Error ? reason : new Error(String(reason)))
        }
      }
    )
    return () => {
      active = false
    }
  }, [runId, stageId, name])
  if (result instanceof Error) {
    return (
      <p role="alert" className="break-words text-sm text-destructive">
        {result.message}
      </p>
    )
  }
  if (result === undefined) {
    return (
      <p role="status" className="text-sm text-muted-foreground">
        {t('aiInfra.loading', 'Loading…')}
      </p>
    )
  }
  if (typeof result === 'string') {
    return (
      <pre className="select-text whitespace-pre-wrap break-words rounded-md bg-muted p-3 font-mono text-xs">
        {result}
      </pre>
    )
  }
  return (
    <div className="space-y-4 text-sm">
      <section className="space-y-1">
        <h3 className="font-medium">{t('aiInfra.contextMaterials', 'Inputs for this dispatch')}</h3>
        <ul className="space-y-0.5">
          {result.materials.map((input) => (
            <li key={input}>
              <Button
                size="xs"
                variant="link"
                className="max-w-full justify-start whitespace-normal break-all text-left"
                onClick={() => onSelect(input)}
              >
                <code>{input}</code>
              </Button>
            </li>
          ))}
        </ul>
      </section>
      <section className="space-y-1">
        <h3 className="font-medium">{t('aiInfra.contextPrompt', 'Task sent to the agent')}</h3>
        <pre className="whitespace-pre-wrap break-words rounded-md bg-muted p-3 font-mono text-xs">
          {result.prompt}
        </pre>
      </section>
    </div>
  )
}

export function AiInfraTaskContext({ runId, stage }: { runId: string; stage: AiInfraStage }) {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  const [name, setName] = useState<string | null>(null)
  if (stage.imported) {
    return null
  }
  const available =
    stage.chatVisibility === 'isolated'
      ? stage.status === 'sealed'
      : !stage.chatVisibility && Boolean(stage.dispatchId || stage.session)
  if (!available) {
    return null
  }
  return (
    <Dialog
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        if (!next) {
          setName(null)
        }
      }}
    >
      <DialogTrigger asChild>
        <Button variant="ghost" size="xs">
          <FileText />
          {t('aiInfra.contextTitle', 'Task context')}
        </Button>
      </DialogTrigger>
      <DialogContent scrollable>
        <DialogHeader>
          <DialogTitle className="break-all">
            {name ?? t('aiInfra.contextTitle', 'Task context')}
          </DialogTitle>
          <DialogDescription>
            {workflowLabel(t, stage.role)} · {stage.id}
          </DialogDescription>
        </DialogHeader>
        {name !== null && (
          <Button
            size="sm"
            variant="outline"
            className="justify-self-start"
            onClick={() => setName(null)}
          >
            {t('aiInfra.contextBack', 'Back to task context')}
          </Button>
        )}
        {open && (
          <TaskMaterials
            key={JSON.stringify([stage.id, name])}
            runId={runId}
            stageId={stage.id}
            name={name}
            onSelect={setName}
          />
        )}
      </DialogContent>
    </Dialog>
  )
}
