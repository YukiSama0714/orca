import { constants } from 'node:fs'
import { randomUUID } from 'node:crypto'
import { open, readFile, rename, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { workflowProfileDirectory } from './workflow-process'

/** Only the local operator can supply author runtimes. Decisions carry no SSH commands or credentials. */
export async function freezeStrictPair(runDirectory: string, retryProbe: boolean) {
  const source = join(workflowProfileDirectory(), 'strict-pair.json')
  const file = await open(source, constants.O_RDONLY | constants.O_NOFOLLOW).catch(
    (error: unknown) => {
      if (error instanceof Error && 'code' in error && error.code === 'ENOENT') {
        return null
      }
      throw error
    }
  )
  if (!file) {
    if (retryProbe) {
      throw new Error('Configure strict-pair.json in the Plus profile before retrying isolation.')
    }
    return
  }
  try {
    const stat = await file.stat()
    if (
      !stat.isFile() ||
      stat.size > 32_768 ||
      (stat.mode & 0o077) !== 0 ||
      stat.uid !== process.getuid?.()
    ) {
      throw new Error(
        'strict-pair.json must be a private file owned by the current account (mode 0600).'
      )
    }
    const bytes = await file.readFile()
    const target = join(runDirectory, 'strict-pair.json')
    try {
      await writeFile(target, bytes, { mode: 0o600, flag: 'wx' })
    } catch (error) {
      if (!(error instanceof Error && 'code' in error && error.code === 'EEXIST')) {
        throw error
      }
      if (!(await readFile(target)).equals(bytes)) {
        if (!retryProbe) {
          throw new Error('The isolated author configuration changed after it was selected.')
        }
        // Every admitted pair has its own immutable copy. Only the failed preflight is retried.
        const next = `${target}.${randomUUID()}`
        await writeFile(next, bytes, { mode: 0o600, flag: 'wx' })
        await rename(next, target)
      }
    }
  } finally {
    await file.close()
  }
}
