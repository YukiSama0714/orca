import { readFile } from 'node:fs/promises'
import { z } from 'zod'
import type { AgentSessionModelOption } from '../../shared/agent-session/options/model-catalog/agent-session-model-option'
import { listedModelDescribing } from '../../shared/agent-session/options/model-catalog/structured-agent-session-listed-model'
import type { AiInfraPreflightCheck, AiInfraPreflightRequest } from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { workflowResourcePath } from './workflow-process'

const modelRoutesSchema = lazyZodSchema(() => {
  const model = z.string().min(1)
  const provider = z.enum(['antigravity', 'claude', 'codex'])
  const route = z.strictObject({
    provider,
    model,
    roles: z.string().min(1)
  })
  const opusProviderRoute = z.strictObject({
    provider,
    model,
    effort: z.string().min(1).optional(),
    swarm: z.boolean().optional()
  })
  return z.strictObject({
    gemini: route,
    opus: route.extend({
      providerRoutes: z.strictObject({
        claude: opusProviderRoute,
        antigravity: opusProviderRoute,
        antigravity_swarm: opusProviderRoute,
        antigravity_gemini: opusProviderRoute,
        codex: opusProviderRoute
      })
    }),
    sol: route,
    astra: route
  })
})

export type WorkflowRouteAgent = AiInfraPreflightCheck['agent']
export type WorkflowRouteRoleId = AiInfraPreflightCheck['roleIds'][number]
export type WorkflowOpusProvider = NonNullable<AiInfraPreflightRequest['opusProvider']>
export type WorkflowModelRoute = {
  model: string
  roles: string[]
  roleIds: WorkflowRouteRoleId[]
  efforts: string[]
}

export async function loadWorkflowModelRoutes(opusProvider: WorkflowOpusProvider): Promise<{
  opusModel: string
  routes: Map<WorkflowRouteAgent, WorkflowModelRoute[]>
}> {
  const { gemini, opus, astra, sol } = modelRoutesSchema.parse(
    JSON.parse(await readFile(workflowResourcePath('model-routes.json'), 'utf8'))
  )
  const opusRoute = opus.providerRoutes[opusProvider]
  const opusModel = opusRoute.model
  const routes = new Map<WorkflowRouteAgent, WorkflowModelRoute[]>()
  const selected: {
    provider: WorkflowRouteAgent
    model: string
    roles: string
    roleId: WorkflowRouteRoleId
    effort?: string
  }[] = [
    { ...gemini, roleId: 'gemini' },
    { ...astra, roleId: 'astra' },
    { ...sol, roleId: 'sol' },
    {
      ...opus,
      provider: opusRoute.provider,
      model: opusModel,
      effort: opusRoute.effort,
      roleId: 'opus'
    }
  ]
  for (const { provider, model, roles, roleId, effort } of selected) {
    const entries = routes.get(provider) ?? []
    const existing = entries.find((entry) => entry.model === model)
    if (existing) {
      existing.roles.push(roles)
      existing.roleIds.push(roleId)
      if (effort && !existing.efforts.includes(effort)) {
        existing.efforts.push(effort)
      }
    } else {
      entries.push({ model, roles: [roles], roleIds: [roleId], efforts: effort ? [effort] : [] })
    }
    routes.set(provider, entries)
  }
  return { opusModel, routes }
}

export function listedModelsSatisfyRoute(
  agent: WorkflowRouteAgent,
  models: readonly AgentSessionModelOption[],
  verifiedIds: readonly string[],
  route: Pick<WorkflowModelRoute, 'model' | 'efforts'>
): boolean {
  const listed =
    agent === 'claude'
      ? models.find((row) => row.id === route.model && verifiedIds.includes(row.id))
      : listedModelDescribing(models, verifiedIds, route.model)
  if (!listed) {
    return false
  }
  // Empty or unobserved efforts preserve compatibility with bare model-ID catalog entries.
  if (route.efforts.length === 0 || listed.effortsKnown === false || listed.efforts.length === 0) {
    return true
  }
  return route.efforts.every((effort) => listed.efforts.some((choice) => choice.value === effort))
}
