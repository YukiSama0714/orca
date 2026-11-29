import { readFile } from 'node:fs/promises'
import { runProcess } from '@orca/process-host'
import { readPsStdoutInProcess } from '../../shared/process-observation/darwin/libproc-process-table'
import { psLocaleEnvironment } from '../../shared/process-observation/tables/ps-locale-environment'

export type AttemptLockRecord = {
  schemaVersion: 1
  pid: number
  token: string
  processInstanceId: string
  hostname: string
  acquiredAt: string
  processStartTimeMs: number | null
  linuxStartTicks?: string
  bootId?: string
}

export type SelfProcessIdentity = {
  processStartTimeMs: number | null
  linuxStartTicks?: string
  bootId?: string
}

export type LinuxIncarnationResult =
  | { status: 'present'; linuxStartTicks: string; bootId: string }
  | { status: 'missing' }
  | { status: 'unknown' }

let cachedSelfIdentityPromise: Promise<SelfProcessIdentity> | undefined

export function fsErrorCode(error: unknown): string | undefined {
  return error instanceof Error && 'code' in error && typeof error.code === 'string'
    ? error.code
    : undefined
}

function parseLinuxStartTicks(statLine: string): string | null {
  const commandEnd = statLine.lastIndexOf(')')
  if (commandEnd === -1) {
    return null
  }
  // Field 22 is index 19 after pid and the parenthesized command name.
  const field = statLine
    .slice(commandEnd + 1)
    .trim()
    .split(/\s+/)[19]
  return field && /^\d+$/.test(field) ? field : null
}

export async function readLinuxIncarnation(pid: number): Promise<LinuxIncarnationResult> {
  try {
    const [statLine, bootIdRaw] = await Promise.all([
      readFile(`/proc/${pid}/stat`, 'utf8'),
      readFile('/proc/sys/kernel/random/boot_id', 'utf8')
    ])
    const linuxStartTicks = parseLinuxStartTicks(statLine)
    const bootId = bootIdRaw.trim()
    return linuxStartTicks && bootId
      ? { status: 'present', linuxStartTicks, bootId }
      : { status: 'unknown' }
  } catch (error) {
    return fsErrorCode(error) === 'ENOENT' ? { status: 'missing' } : { status: 'unknown' }
  }
}

export async function readDarwinProcessStartTimeMs(pid: number): Promise<number | null> {
  const args = ['-p', String(pid), '-o', 'lstart=']
  const env = psLocaleEnvironment()
  try {
    const inProcess = await readPsStdoutInProcess(args, { env, timeoutMs: 2_000 })
    if (inProcess !== null) {
      const parsed = Date.parse(inProcess.trim())
      return Number.isFinite(parsed) ? parsed : null
    }
  } catch {
    // Fall through to process-host ps invocation when in-process libproc cannot answer.
  }
  try {
    const result = await runProcess({ program: 'ps', args, env, timeoutMs: 2_000 })
    if (result.code !== 0 || result.timedOut) {
      return null
    }
    const parsed = Date.parse(result.stdout.trim())
    return Number.isFinite(parsed) ? parsed : null
  } catch {
    return null
  }
}

export function readSelfProcessIdentity(): Promise<SelfProcessIdentity> {
  cachedSelfIdentityPromise ??= (async () => {
    if (process.platform === 'linux') {
      const info = await readLinuxIncarnation(process.pid)
      return info.status === 'present'
        ? { processStartTimeMs: null, linuxStartTicks: info.linuxStartTicks, bootId: info.bootId }
        : { processStartTimeMs: null }
    }
    if (process.platform === 'darwin') {
      return { processStartTimeMs: await readDarwinProcessStartTimeMs(process.pid) }
    }
    return { processStartTimeMs: null }
  })()
  return cachedSelfIdentityPromise
}

export function inspectPidSignal(pid: number): 'alive' | 'dead' | 'unknown' {
  try {
    process.kill(pid, 0)
    return 'alive'
  } catch (error) {
    const code = fsErrorCode(error)
    if (code === 'ESRCH') {
      return 'dead'
    }
    if (code === 'EPERM') {
      return 'alive'
    }
    return 'unknown'
  }
}

export function parseAttemptLockRecord(raw: string): AttemptLockRecord | null {
  try {
    const parsed: unknown = JSON.parse(raw)
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return null
    }
    const entries = new Map(Object.entries(parsed))
    const schemaVersion = entries.get('schemaVersion')
    const pid = entries.get('pid')
    const token = entries.get('token')
    const host = entries.get('hostname')
    const acquiredAt = entries.get('acquiredAt')
    if (
      schemaVersion !== 1 ||
      typeof pid !== 'number' ||
      !Number.isSafeInteger(pid) ||
      pid <= 0 ||
      typeof token !== 'string' ||
      token.length === 0 ||
      typeof host !== 'string' ||
      host.length === 0 ||
      typeof acquiredAt !== 'string'
    ) {
      return null
    }
    const instanceRaw = entries.get('processInstanceId')
    const startRaw = entries.get('processStartTimeMs')
    const ticksRaw = entries.get('linuxStartTicks')
    const bootRaw = entries.get('bootId')
    return {
      schemaVersion: 1,
      pid,
      token,
      processInstanceId: typeof instanceRaw === 'string' ? instanceRaw : '',
      hostname: host,
      acquiredAt,
      processStartTimeMs:
        typeof startRaw === 'number' && Number.isFinite(startRaw) ? startRaw : null,
      ...(typeof ticksRaw === 'string' ? { linuxStartTicks: ticksRaw } : {}),
      ...(typeof bootRaw === 'string' ? { bootId: bootRaw } : {})
    }
  } catch {
    return null
  }
}
