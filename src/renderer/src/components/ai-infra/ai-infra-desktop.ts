import type { AiInfraApi } from '../../../../shared/ai-infra/workflow'

/** The paired web bridge returns a callable proxy even for missing methods. */
export function getAiInfraDesktop(): AiInfraApi | undefined {
  const api = globalThis.window?.api
  return api && Object.hasOwn(api, 'aiInfra') ? api.aiInfra : undefined
}
