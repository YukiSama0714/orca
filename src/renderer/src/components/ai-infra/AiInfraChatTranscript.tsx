import { Button } from '@/components/ui/button'
import { getStructuredAgentSessionReadOwner } from '@/components/native-chat/session/structured/read/structured-agent-session-read-owner'
import { useMemo } from 'react'
import { NativeChatMessageList } from '@/components/native-chat/NativeChatMessageList'
import { useNativeChatStoreAppearanceStyle } from '@/components/native-chat/appearance/use-native-chat-store-appearance-style'
import { useStructuredAgentSessionRead } from '@/components/native-chat/session/structured/read/use-structured-agent-session-read'
import { useStructuredChatLiveSession } from '@/components/native-chat/session/structured/use-structured-chat-live-session'
import { useStructuredAgentSessionMessages } from '@/components/native-chat/conversation/projection/use-structured-agent-session-messages'
import { structuredAgentSessionReadFailureNotice } from '@/components/native-chat/messages/notices/structured-agent-session-read-failure-notice'
import { useTranslate } from '@/i18n/use-translate'
import type { RuntimeClientTarget } from '../../../../shared/remote-runtime/host-catalog/runtime-client-target'

const local: RuntimeClientTarget = { kind: 'local' }
const noOptimisticMessages: readonly never[] = []

export default function AiInfraChatTranscript({
  sessionId,
  agent
}: {
  sessionId: string
  agent: string
}) {
  const t = useTranslate()
  const appearance = useNativeChatStoreAppearanceStyle()
  const read = useStructuredAgentSessionRead({
    sessionId,
    target: local,
    isViewed: false,
    showsReplyText: true
  })
  const { state } = read
  const projected = useStructuredAgentSessionMessages(
    state.items,
    noOptimisticMessages,
    state.submissions
  )
  const messages = useMemo(() => projected.filter((row) => row.role !== 'reasoning'), [projected])
  const isWorking = state.working ?? false
  const session = useStructuredChatLiveSession(
    {
      ...read,
      messages,
      status: state.status,
      error: null,
      hasOlder: state.hasOlder,
      isWorking
    },
    state.cursor ? 'known' : 'reading',
    sessionId,
    agent,
    read.readCurrent
  )
  const failure =
    state.status === 'error' ? structuredAgentSessionReadFailureNotice(state.readRefusal) : null
  return (
    <div
      className="native-chat-appearance flex min-h-0 flex-1 flex-col bg-chat-pane"
      style={appearance}
    >
      {failure && (
        <div className="flex flex-wrap items-center gap-2 px-4 py-2 text-sm" role="alert">
          {failure.text}
          {!failure.final && (
            <Button
              size="xs"
              variant="outline"
              onClick={() => getStructuredAgentSessionReadOwner(sessionId, local).resync?.()}
            >
              {t('aiInfra.chatRetry', 'Retry lookup')}
            </Button>
          )}
        </div>
      )}
      {messages.length === 0 ? (
        !failure &&
        (state.hasOlder ? (
          <Button
            className="self-center"
            variant="outline"
            size="sm"
            disabled={read.loadingOlder || !read.readCurrent}
            onClick={() => void read.loadOlder()}
          >
            {t('components.native-chat.loadEarlier', 'Load earlier messages')}
          </Button>
        ) : (
          <p role="status" className="px-4 py-2 text-sm text-muted-foreground">
            {state.status === 'ready'
              ? t('aiInfra.chatEmpty', 'No messages have been recorded in this session yet.')
              : t('aiInfra.loading', 'Loading…')}
          </p>
        ))
      ) : (
        <>
          {!failure && !read.readCurrent && (
            <p role="status" className="px-4 py-2 text-xs text-muted-foreground">
              {t('aiInfra.chatReconnecting', 'Reconnecting to the live conversation…')}
            </p>
          )}
          <NativeChatMessageList
            session={session}
            isWorking={isWorking}
            journalItems={state.items}
            journalSubmissions={state.submissions}
            journalLatestTurn={state.latestTurn}
            subagentRoster={state.subagentRoster}
            expandSignal={false}
          />
        </>
      )}
    </div>
  )
}
