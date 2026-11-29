import { lazy, Suspense, useEffect, useState } from 'react'
import { ExternalLink, MessagesSquare } from 'lucide-react'
import { Button } from '@/components/ui/button'
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle
} from '@/components/ui/sheet'
import { useTranslate } from '@/i18n/use-translate'
import { openDesktopStructuredSession } from '@/lib/agent-session/open/activate-ai-vault-structured-session'
import { callStructuredSessionParty } from '@/lib/agent-session/open/structured-session-restore'
import type { AiInfraStage } from '../../../../shared/ai-infra/workflow'
import {
  formatOrcaSessionAddress,
  isOrcaSessionId,
  parseOrcaSessionAddress
} from '../../../../shared/agent-session/identity/orca-session-address'
import { AiInfraIsolatedTranscript } from './AiInfraIsolatedTranscript'
import { workflowLabel } from './ai-infra-label'

const AiInfraChatTranscript = lazy(() => import('./AiInfraChatTranscript'))

function stageSessionAddress(session: string | undefined) {
  if (!session) {
    return undefined
  }
  const id = parseOrcaSessionAddress(session) ?? session
  return isOrcaSessionId(id) ? formatOrcaSessionAddress(id) : undefined
}

function LocatedTranscript({
  address,
  boundSession,
  workspaceId,
  agent,
  onOpened
}: {
  address: string
  boundSession?: string
  workspaceId: string
  agent: string
  onOpened: () => void
}) {
  const t = useTranslate()
  const [sessionId, setSessionId] = useState<string | null>()
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let current = true
    async function locate() {
      const resolve = (id: string) =>
        callStructuredSessionParty({ kind: 'local' }, 'orchestration.partyLocation', id, [])
      const [primary, bound] = await Promise.all([
        resolve(address),
        boundSession && address !== boundSession ? resolve(boundSession) : undefined
      ])
      const location = primary.location ?? bound?.location
      const matchesBinding =
        !bound ||
        (bound.location?.kind === 'chat' &&
          bound.location.worktreeId === workspaceId &&
          location?.kind === 'chat' &&
          bound.location.sessionId === location.sessionId)
      if (current) {
        setSessionId(
          location?.kind === 'chat' && location.worktreeId === workspaceId && matchesBinding
            ? location.sessionId
            : null
        )
      }
    }
    void locate().catch(() => {
      if (current) {
        setSessionId(null)
      }
    })
    return () => {
      current = false
    }
  }, [address, attempt, boundSession, workspaceId])
  const loading = (
    <p role="status" className="px-4 text-sm text-muted-foreground">
      {t('aiInfra.loading', 'Loading…')}
    </p>
  )
  if (sessionId === undefined) {
    return loading
  }
  if (sessionId === null) {
    return (
      <div className="space-y-2 px-4">
        <p role="status" className="text-sm text-muted-foreground">
          {t('aiInfra.chatUnavailable', 'This workspace could not locate the recorded chat.')}
        </p>
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            setSessionId(undefined)
            setAttempt((n) => n + 1)
          }}
        >
          {t('aiInfra.chatRetry', 'Retry lookup')}
        </Button>
      </div>
    )
  }
  return (
    <>
      <Button
        className="mx-4 my-2 self-start"
        variant="ghost"
        size="xs"
        onClick={async () => {
          const result = await openDesktopStructuredSession(
            { kind: 'history', structuredSession: { sessionId, workspaceId }, agent },
            { target: { kind: 'local' }, retry: 'open' }
          )
          if (result.kind === 'opened') {
            onOpened()
          }
        }}
      >
        <ExternalLink />
        {t('aiInfra.session', 'Open session')}
      </Button>
      <Suspense fallback={loading}>
        <AiInfraChatTranscript key={sessionId} sessionId={sessionId} agent={agent} />
      </Suspense>
    </>
  )
}

export function AiInfraStageChat({
  stage,
  workspaceId,
  runId
}: {
  runId: string
  stage: AiInfraStage
  workspaceId: string
}) {
  const t = useTranslate()
  const [open, setOpen] = useState(false)
  if (stage.imported) {
    return null
  }
  if (stage.chatVisibility === 'awaiting_pair') {
    return <span>{t('aiInfra.chatSealed', 'Chat is available after both drafts are sealed.')}</span>
  }
  const isolated = stage.chatVisibility === 'isolated'
  if (isolated && stage.status !== 'sealed') {
    return (
      <span>
        {t('aiInfra.chatUnpublished', 'This isolated attempt has no published transcript.')}
      </span>
    )
  }
  const session = stageSessionAddress(stage.session)
  const address = stage.dispatchId ? `dispatch:${stage.dispatchId}` : session
  if (!isolated && !address) {
    return <span>{t('aiInfra.chatPending', 'Waiting for a chat session.')}</span>
  }
  const title = workflowLabel(t, stage.role)
  return (
    <Sheet open={open} onOpenChange={setOpen}>
      <Button
        variant="outline"
        size="xs"
        aria-haspopup="dialog"
        aria-expanded={open}
        onClick={() => setOpen(true)}
      >
        <MessagesSquare />
        {t('aiInfra.chatView', 'View conversation')}
      </Button>

      <SheetContent className="w-full sm:max-w-3xl">
        <SheetHeader>
          <SheetTitle>
            {title} · {t('aiInfra.chatTitle', 'Conversation')}
          </SheetTitle>
          <SheetDescription>
            {isolated
              ? t('aiInfra.chatIsolated', 'This transcript is read from the isolated author host.')
              : t(
                  'aiInfra.chatScope',
                  'Live, read-only session history, including earlier tasks continued in this session.'
                )}
          </SheetDescription>
        </SheetHeader>
        {open && isolated && <AiInfraIsolatedTranscript runId={runId} stageId={stage.id} />}
        {open && !isolated && address && (
          <LocatedTranscript
            key={JSON.stringify([workspaceId, address, session])}
            address={address}
            boundSession={session}
            workspaceId={workspaceId}
            agent={stage.provider ?? 'unknown'}
            onOpened={() => setOpen(false)}
          />
        )}
      </SheetContent>
    </Sheet>
  )
}
