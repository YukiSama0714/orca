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

export async function inspectStrictPairConfig(
  timeoutMs: number
): Promise<AiInfraPreflightStrictPair> {
  if (process.platform === 'win32' || !process.getuid) {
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
    return validatorResult.parse(
      await runWorkflowProgram(
        'strict_input.py',
        ['validate'],
        { rawBase64: result.bytes.toString('base64') },
        { timeoutMs }
      )
    )
  } catch {
    return { status: 'invalid', reasonCode: 'validation_failed' }
  }
}

export async function freezeStrictPair(runDirectory: string, retryProbe: boolean) {
  if (process.platform === 'win32' || !process.getuid) {
    return
  }
  const source = await readContainedPrivateFile(['ai-infra'], strictPairFile, STRICT_PAIR_MAX_BYTES)
  if (source.kind === 'missing') {
    if (retryProbe) {
      throw new Error('Configure strict-pair.json in the Plus profile before retrying isolation.')
    }
    return
  }
  const privateFileError =
    'strict-pair.json must be a private file owned by the current account (mode 0600).'
  if (source.kind === 'invalid') {
    throw new Error(privateFileError)
  }
  const segments = ['ai-infra', basename(runDirectory)]
  const options = { expectedProfile: await realpath(dirname(dirname(runDirectory))) }
  try {
    await createContainedPrivatePosixFile(segments, strictPairFile, source.bytes, options)
  } catch (error) {
    if (!(error instanceof Error && 'code' in error && error.code === 'EEXIST')) {
      throw error
    }
    const existing = await readContainedPrivateFile(
      segments,
      strictPairFile,
      STRICT_PAIR_MAX_BYTES,
      options
    )
    if (existing.kind !== 'ready') {
      throw new Error(privateFileError)
    }
    if (existing.bytes.equals(source.bytes)) {
      return
    }
    if (!retryProbe) {
      throw new Error('The isolated author configuration changed after it was selected.')
    }
    await writeContainedPrivateFile(
      segments,
      strictPairFile,
      source.bytes,
      STRICT_PAIR_MAX_BYTES,
      options
    )
  }
}
