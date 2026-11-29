import { realpath } from 'node:fs/promises'
import { basename, dirname } from 'node:path'
import { z } from 'zod'
import type { AiInfraPreflightStrictPair } from '../../shared/ai-infra/workflow'
import { lazyZodSchema } from '../../shared/schema/lazy-zod-schema'
import {
  createContainedPrivatePosixFile,
  readContainedPrivateFile,
  STRICT_PAIR_MAX_BYTES,
  writeContainedPrivateFile
} from './profile-file-store'
import { runWorkflowProgram } from './workflow-process'

const strictPairFile = 'strict-pair.json'
const validatorResult = lazyZodSchema(() =>
  z.discriminatedUnion('status', [
    z.object({ status: z.literal('ready') }),
    z.object({
      status: z.literal('invalid'),
      reasonCode: z.enum(['invalid_json', 'invalid_schema'])
    })
  ])
)

export function isStrictPairPlatformSupported(
  platform = process.platform,
  getuid = process.getuid
): boolean {
  return platform !== 'win32' && typeof getuid === 'function'
}

async function validateStrictPair(bytes: Buffer, timeoutMs = 3500) {
  return validatorResult.parse(
    await runWorkflowProgram(
      'strict_input.py',
      ['validate'],
      { rawBase64: bytes.toString('base64') },
      { timeoutMs }
    )
  )
}

export async function inspectStrictPairConfig(
  timeoutMs: number
): Promise<AiInfraPreflightStrictPair> {
  if (!isStrictPairPlatformSupported()) {
    return { status: 'unsupported', reasonCode: 'unsupported_platform' }
  }
  try {
    const result = await readContainedPrivateFile(
      ['ai-infra'],
      strictPairFile,
      STRICT_PAIR_MAX_BYTES
    )
    if (result.kind === 'missing') {
      return { status: 'missing', reasonCode: 'missing_file' }
    }
    if (result.kind === 'invalid') {
      return { status: 'invalid', reasonCode: result.reasonCode }
    }
    return await validateStrictPair(result.bytes, timeoutMs)
  } catch {
    return { status: 'invalid', reasonCode: 'validation_failed' }
  }
}

export async function freezeStrictPair(
  runDirectory: string,
  retryProbe: boolean,
  platformSupported = isStrictPairPlatformSupported
) {
  if (!platformSupported()) {
    return
  }
  const segments = ['ai-infra', basename(runDirectory)]
  const options = { expectedProfile: await realpath(dirname(dirname(runDirectory))) }
  const privateFileError =
    'strict-pair.json must be a private file owned by the current account (mode 0600).'
  async function readFrozenFile() {
    const existing = await readContainedPrivateFile(
      segments,
      strictPairFile,
      STRICT_PAIR_MAX_BYTES,
      options
    )
    if (existing.kind === 'invalid') {
      throw new Error(privateFileError)
    }
    return existing
  }
  async function readFrozen() {
    const existing = await readFrozenFile()
    if (
      existing.kind === 'ready' &&
      (await validateStrictPair(existing.bytes)).status !== 'ready'
    ) {
      throw new Error('The frozen strict-pair.json is invalid.')
    }
    return existing.kind === 'ready'
  }
  if (!retryProbe && (await readFrozen())) {
    return
  }
  const source = await readContainedPrivateFile(['ai-infra'], strictPairFile, STRICT_PAIR_MAX_BYTES)
  if (source.kind === 'missing') {
    if (retryProbe) {
      throw new Error('Configure strict-pair.json in the Plus profile before retrying isolation.')
    }
    return
  }
  if (source.kind === 'invalid') {
    throw new Error(privateFileError)
  }
  if ((await validateStrictPair(source.bytes)).status !== 'ready') {
    throw new Error('The profile strict-pair.json is invalid.')
  }
  if (retryProbe) {
    await readFrozenFile()
    await writeContainedPrivateFile(
      segments,
      strictPairFile,
      source.bytes,
      STRICT_PAIR_MAX_BYTES,
      options
    )
    return
  }
  try {
    await createContainedPrivatePosixFile(segments, strictPairFile, source.bytes, options)
  } catch (error) {
    if (!(error instanceof Error && 'code' in error && error.code === 'EEXIST')) {
      throw error
    }
    if (!(await readFrozen())) {
      throw new Error(privateFileError)
    }
  }
}
