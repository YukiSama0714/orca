import { app } from 'electron'
import { join } from 'node:path'
import { runProcess } from '@orca/process-host'
import { devCliLauncherPath } from '../cli/installation/cli-install-constants'
import { getBundledLauncherPath } from '../cli/packaged-assets/bundled-cli-launcher-path'
import { mainProcessState } from '../startup/main-process-state'

export function workflowResourcePath(...segments: string[]): string {
  const resources = app.isPackaged ? process.resourcesPath : join(app.getAppPath(), 'resources')
  return join(resources, 'ai-infra', ...segments)
}

export async function runWorkflowProgram(
  script: string,
  args: string[],
  input: unknown,
  options?: { timeoutMs?: number; env?: Record<string, string> }
): Promise<unknown> {
  const userData = app.getPath('userData')
  const env: Record<string, string> = {}
  for (const [name, value] of Object.entries(process.env)) {
    if (value !== undefined) {
      env[name] = value
    }
  }
  delete env.ORCA_AI_INFRA_COORDINATOR_RUN
  delete env.ORCA_AI_INFRA_COORDINATOR_TERMINAL
  if (options?.env) {
    Object.assign(env, options.env)
  }
  const launcher = app.isPackaged
    ? getBundledLauncherPath(process.platform, process.resourcesPath)
    : devCliLauncherPath(userData, process.platform)
  if (!launcher) {
    throw new Error('Orca_plus CLI is unavailable in this installation.')
  }
  env.ORCA_CLI_COMMAND = launcher
  env.ORCA_USER_DATA_PATH = userData
  env.ORCA_BACKGROUND_LAUNCH = '1'
  const res = await runProcess({
    program: 'python3',
    args: ['-I', '-B', workflowResourcePath(script), ...args],
    env,
    input: JSON.stringify(input),
    timeoutMs: options?.timeoutMs ?? 210_000,
    maxOutputBytes: 8 * 1024 * 1024,
    killOnOutputLimit: true
  })
  if (res.code !== 0 || res.timedOut || res.outputTruncated) {
    throw new Error(
      (res.stderr || res.stdout || 'Workflow process stopped before returning a receipt.')
        .trim()
        .slice(-2200)
    )
  }
  return JSON.parse(res.stdout)
}

export function workflowProfileDirectory(): string {
  const directory = mainProcessState.activeOrcaProfile?.profileDirectory
  if (!directory) {
    throw new Error('The Orca_plus profile is still opening.')
  }
  return join(directory, 'ai-infra')
}
