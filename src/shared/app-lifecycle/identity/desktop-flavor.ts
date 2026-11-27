import plus from './orca-plus.json'

declare const ORCA_PLUS_BUILD: boolean

export const IS_ORCA_PLUS = typeof ORCA_PLUS_BUILD === 'boolean' && ORCA_PLUS_BUILD
export const DESKTOP_NAME = IS_ORCA_PLUS ? plus.productName : 'Orca'
export const DESKTOP_BUNDLE_ID = IS_ORCA_PLUS ? plus.appId : 'com.stablyai.orca'
export const MAC_CLI_COMMAND = IS_ORCA_PLUS ? plus.cliCommand : 'orca'
export const MAC_PROFILE_DIRECTORY = IS_ORCA_PLUS ? plus.profileDirectory : 'orca'

/** The share parsers keep one canonical format, including in the fork. */
export function normalizeDesktopLink(value: string): string {
  const prefix = `${plus.scheme}://`
  return IS_ORCA_PLUS && value.startsWith(prefix) ? `orca://${value.slice(prefix.length)}` : value
}
