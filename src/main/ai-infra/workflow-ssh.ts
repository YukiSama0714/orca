import { z } from 'zod'
import { mainProcessState } from '../startup/main-process-state'
import { isOpenSshConfigBackedTarget } from '../ssh/system-transport/system-ssh-args'
import type { AiInfraSsh } from '../../shared/ai-infra/workflow'
import { runWorkflowProgram } from './workflow-process'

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

export async function freezeExperimentTarget(input: AiInfraSsh) {
  const target = login(input)
  await runWorkflowProgram('ssh_input.py', ['probe'], target)
  return runWorkflowProgram('ssh_input.py', ['normalize'], target)
}
