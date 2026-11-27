import { join } from 'node:path'
import { MAC_CLI_COMMAND } from '../../../shared/app-lifecycle/identity/desktop-flavor'

export const DEFAULT_MAC_COMMAND_PATH = `/usr/local/bin/${MAC_CLI_COMMAND}`
export const DEV_COMMAND_NAME = 'orca-dev'
export const LEGACY_LINUX_COMMAND_NAME = 'orca'
export const DEV_LAUNCHER_DIR = ['cli', 'bin'] as const
export function devCliLauncherPath(
  userDataPath: string,
  platform: NodeJS.Platform,
  commandName = DEV_COMMAND_NAME
): string {
  return join(
    userDataPath,
    ...DEV_LAUNCHER_DIR,
    platform === 'win32' ? `${commandName}.cmd` : commandName
  )
}
// Cold PowerShell start plus the WM_SETTINGCHANGE broadcast exceeded 5 s on low-spec machines.
export const WINDOWS_PATH_WRITE_TIMEOUT_MS = 15_000
