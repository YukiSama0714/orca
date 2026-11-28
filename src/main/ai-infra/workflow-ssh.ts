import { z } from 'zod'
import { mainProcessState } from '../startup/main-process-state'
import { isOpenSshConfigBackedTarget } from '../ssh/system-transport/system-ssh-args'
import type { AiInfraSsh } from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import { runWorkflowProgram } from './workflow-process'

export const frozenExecutionTargetSchema = lazyZodSchema(() =>
  z.object({
    destination: z.string().min(1).max(512),
    port: z.number().int().min(1).max(65535).nullable().optional(),
    workdir: z.string().min(1).max(4096),
    python: z.string().min(1).max(4096).nullable().optional(),
    source_root: z.string().min(1).max(4096).nullable().optional()
  })
)
export type FrozenExecutionTarget = z.infer<typeof frozenExecutionTargetSchema>

export function projectNormalizedSsh(target: FrozenExecutionTarget, savedId?: string): AiInfraSsh {
  return {
    host: target.destination,
    workdir: target.workdir,
    ...(target.port == null ? {} : { port: target.port }),
    ...(target.python == null ? {} : { python: target.python }),
    ...(target.source_root == null ? {} : { sourceRoot: target.source_root }),
    ...(savedId === undefined ? {} : { savedId })
  }
}

function login(input: AiInfraSsh): AiInfraSsh {
  if (!input.savedId) {
    return input
  }
  const saved = mainProcessState.store?.getSshTarget(input.savedId)
  if (!saved || saved.owner) {
    throw new Error('Saved SSH target is unavailable.')
  }
  const alias = isOpenSshConfigBackedTarget(saved) && saved.configHost
  if (
    !alias &&
    (saved.identityFile ||
      saved.identityAgent ||
      saved.jumpHost ||
      saved.proxyCommand ||
      saved.identitiesOnly ||
      saved.gssapiAuthentication)
  ) {
    throw new Error(
      'This target uses app-specific authentication or routing. Import its OpenSSH Host alias so experiments and verification use the same connection.'
    )
  }
  return {
    ...input,
    host: alias || (saved.username ? `${saved.username}@${saved.host}` : saved.host),
    port: saved.port
  }
}

export async function probeExperimentTarget(input: AiInfraSsh) {
  const result = await runWorkflowProgram('ssh_input.py', ['probe'], login(input))
  return z.object({ hostname: z.string(), python: z.string() }).parse(result)
}

export async function freezeExperimentTarget(input: AiInfraSsh): Promise<FrozenExecutionTarget> {
  const target = login(input)
  await runWorkflowProgram('ssh_input.py', ['probe'], target)
  return frozenExecutionTargetSchema.parse(
    await runWorkflowProgram('ssh_input.py', ['normalize'], target)
  )
}
