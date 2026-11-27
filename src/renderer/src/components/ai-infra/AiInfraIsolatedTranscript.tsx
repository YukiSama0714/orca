import { useEffect, useState } from 'react'
import { Button } from '@/components/ui/button'
import { useTranslate } from '@/i18n/use-translate'
import type { AiInfraIsolatedChatPage } from '../../../../shared/ai-infra/workflow'
import { getAiInfraDesktop } from './ai-infra-desktop'

export function AiInfraIsolatedTranscript({ runId, stageId }: { runId: string; stageId: string }) {
  const t = useTranslate()
  const [path, setPath] = useState<string[]>([])
  const [page, setPage] = useState<AiInfraIsolatedChatPage | 'unavailable'>()
  const [attempt, setAttempt] = useState(0)
  const cursor = path.at(-1)
  useEffect(() => {
    const api = getAiInfraDesktop()
    if (!api) {
      setPage('unavailable')
      return
    }
    let current = true
    void api.readIsolatedChat(runId, stageId, cursor).then(
      (result) => {
        if (current) {
          setPage(result)
        }
      },
      () => {
        if (current) {
          setPage('unavailable')
        }
      }
    )
    return () => {
      current = false
    }
  }, [runId, stageId, cursor, attempt])
  const next = page && page !== 'unavailable' ? page.nextCursor : null
  return (
    <div className="scrollbar-sleek min-h-0 flex-1 space-y-3 overflow-auto p-4 text-sm">
      {page === undefined ? (
        <p role="status">{t('aiInfra.loading', 'Loading…')}</p>
      ) : page === 'unavailable' ? (
        <div className="space-y-2">
          <p role="alert">
            {t(
              'aiInfra.chatIsolatedUnavailable',
              'Could not read the transcript from the isolated author host. Check its connection and retry.'
            )}
          </p>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              setPage(undefined)
              setAttempt((n) => n + 1)
            }}
          >
            {t('aiInfra.chatRetry', 'Retry lookup')}
          </Button>
        </div>
      ) : (
        <>
          {page.clipped && (
            <p className="text-xs text-muted-foreground">
              {t('aiInfra.chatClipped', 'The author host returned a shortened transcript.')}
            </p>
          )}
          {page.messages.length === 0 ? (
            <p>{t('aiInfra.chatEmpty', 'No messages have been recorded in this session yet.')}</p>
          ) : (
            <ol className="divide-y divide-border">
              {page.messages.map((message) => (
                <li key={message.id} className="space-y-1 py-2">
                  <span className="text-xs font-medium text-muted-foreground">{message.role}</span>
                  <p className="select-text whitespace-pre-wrap break-words">{message.text}</p>
                </li>
              ))}
            </ol>
          )}
        </>
      )}
      <div className="flex gap-2">
        {path.length > 0 && (
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              setPage(undefined)
              setPath((p) => p.slice(0, -1))
            }}
          >
            {t('aiInfra.chatBack', 'Previous page')}
          </Button>
        )}
        {next && (
          <Button
            size="sm"
            variant="outline"
            onClick={() => {
              setPage(undefined)
              setPath((p) => [...p, next])
            }}
          >
            {t('aiInfra.chatMore', 'More messages')}
          </Button>
        )}
      </div>
    </div>
  )
}
