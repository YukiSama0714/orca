import type { AiInfraRunDefaults, AiInfraSsh } from '../../../../shared/ai-infra/workflow'

export type DefaultField = 'template' | 'designRoute' | 'opusProvider' | 'skipFacts' | 'ssh'
export type EntryFields = Pick<AiInfraRunDefaults, 'template' | 'designRoute' | 'opusProvider'> & {
  goal: string
  notes: string
  skipFacts: boolean
  target: string
  host: string
  port: string
  workdir: string
  python: string
  sourceRoot: string
  fallbackForSavedId?: string
  savedTargetFallbackNotice: boolean
}

export function sshFields(ssh?: AiInfraRunDefaults['ssh']) {
  return {
    target: ssh?.savedId ? `saved:${ssh.savedId}` : ssh ? 'ssh' : 'local',
    host: ssh?.host ?? '',
    port: ssh?.port?.toString() ?? '',
    workdir: ssh?.workdir ?? '',
    python: ssh?.python ?? '',
    sourceRoot: ssh?.sourceRoot ?? '',
    fallbackForSavedId: ssh?.savedId,
    savedTargetFallbackNotice: false
  }
}

export const entryDirtyFields = {
  goal: undefined,
  notes: undefined,
  template: 'template',
  designRoute: 'designRoute',
  opusProvider: 'opusProvider',
  skipFacts: 'skipFacts',
  host: 'ssh',
  port: 'ssh',
  workdir: 'ssh',
  python: 'ssh',
  sourceRoot: 'ssh'
} satisfies Partial<Record<keyof EntryFields, DefaultField | undefined>>

export type EntryInput = keyof typeof entryDirtyFields

export function entrySshInput(draft: EntryFields, savedId?: string): AiInfraSsh | undefined {
  if (draft.target === 'local') {
    return
  }
  return {
    host: savedId ? '' : draft.host.trim(),
    savedId,
    port: !savedId && draft.port ? Number(draft.port) : undefined,
    workdir: draft.workdir.trim(),
    python: draft.python.trim() || undefined,
    sourceRoot: draft.sourceRoot.trim() || undefined
  }
}
