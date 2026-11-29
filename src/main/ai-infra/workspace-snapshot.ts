import { createHash } from 'node:crypto'
import { lstat, realpath } from 'node:fs/promises'
import { runProcess } from '@orca/process-host'
import { PublicError } from '../../shared/ai-infra/public-error'
import { validateFullGitObjectId } from '../filesystem/local-file-io/filesystem-path-containment'
import {
  gitOptionalLocksDisabledEnv,
  nonInteractiveGitEnv,
  offlineGitEnv
} from '../git/command-runner/git-environment/git-process-env'
import { resolveCommandOnLocalPath } from '../ipc/command-path/command-path-resolver'
import {
  assertSafeWorkspaceRoot,
  captureFolderTreeSnapshot,
  compareCodePoints,
  DEFAULT_MAX_SNAPSHOT_FILE_BYTES,
  hashContainedRegularFile,
  resolveContainedWorkspacePath,
  type FolderTreeSnapshotOptions,
  type FolderTreeWorkspaceSnapshot
} from './folder-tree-snapshot'

export {
  captureFolderTreeSnapshot,
  resolveContainedWorkspacePath,
  type FolderTreeManifestEntry,
  type FolderTreeSnapshotOptions,
  type FolderTreeWorkspaceSnapshot
} from './folder-tree-snapshot'

export type GitCommitWorkspaceSnapshot = {
  readonly workspaceKind: 'git-commit'
  readonly workspaceRoot: string
  readonly headCommit: string
  readonly dirty: boolean
  readonly statusDigest: string
  readonly workspaceRevision: string
  readonly capturedAt: string
}

export type WorkspaceSnapshot = GitCommitWorkspaceSnapshot | FolderTreeWorkspaceSnapshot

export type GitSnapshotOptions = {
  readonly timeoutMs?: number
}

export type WorkspaceSnapshotOptions = FolderTreeSnapshotOptions &
  GitSnapshotOptions & {
    readonly preferredKind?: 'auto' | 'git-commit' | 'folder-tree'
  }

const DEFAULT_GIT_TIMEOUT_MS = 15_000

async function runReadOnlyGit(
  cwd: string,
  args: readonly string[],
  timeoutMs: number,
  captureStdoutAsBytes = false
) {
  const env = gitOptionalLocksDisabledEnv(offlineGitEnv(nonInteractiveGitEnv(process.env)))
  const gitProgram = (await resolveCommandOnLocalPath('git', { env, cwd })) ?? 'git'
  return runProcess({
    program: gitProgram,
    args: ['-C', cwd, ...args],
    env,
    timeoutMs,
    maxOutputBytes: 16 * 1024 * 1024,
    captureStdoutAsBytes
  })
}

function parseUntrackedPorcelainPaths(statusBytes: Uint8Array): string[] {
  const parts = Buffer.from(statusBytes).toString('utf8').split('\0')
  const untracked: string[] = []
  for (let index = 0; index < parts.length; index += 1) {
    const entry = parts[index]
    if (!entry) {
      continue
    }
    if (entry.startsWith('?? ')) {
      untracked.push(entry.slice(3))
    } else if (/^[RC]/.test(entry)) {
      // Porcelain v1 -z emits an extra NUL-separated source path after rename/copy entries.
      index += 1
    }
  }
  return untracked.sort(compareCodePoints)
}

export async function captureGitCommitSnapshot(
  workspaceRoot: string,
  options: GitSnapshotOptions = {}
): Promise<GitCommitWorkspaceSnapshot> {
  const { canonicalRoot } = await assertSafeWorkspaceRoot(workspaceRoot)
  const timeoutMs = options.timeoutMs ?? DEFAULT_GIT_TIMEOUT_MS
  const headResult = await runReadOnlyGit(
    canonicalRoot,
    ['rev-parse', '--verify', 'HEAD'],
    timeoutMs
  )
  if (headResult.timedOut || headResult.code !== 0) {
    throw new PublicError('InvalidRequest', {
      stage: 'workspace-snapshot',
      message: `Unable to resolve git HEAD in workspace: ${headResult.stderr.trim() || 'git failed'}`
    })
  }
  let headCommit: string
  try {
    headCommit = validateFullGitObjectId(headResult.stdout.trim(), 'HEAD').toLowerCase()
  } catch {
    throw new PublicError('InvalidRequest', {
      stage: 'workspace-snapshot',
      message: 'Git HEAD did not resolve to a valid commit object ID.'
    })
  }

  const statusResult = await runReadOnlyGit(
    canonicalRoot,
    ['status', '--porcelain=v1', '-z', '-uall'],
    timeoutMs,
    true
  )
  if (statusResult.timedOut || statusResult.code !== 0 || statusResult.outputTruncated) {
    throw new PublicError('ExecutionPersistenceError', {
      stage: 'workspace-snapshot',
      message: 'Unable to capture git working-tree status.'
    })
  }
  const statusBytes = statusResult.stdoutBytes ?? Buffer.alloc(0)
  const dirty = statusBytes.byteLength > 0
  const hasher = createHash('sha256')
  hasher.update(statusBytes)

  if (dirty) {
    const diffResult = await runReadOnlyGit(
      canonicalRoot,
      ['diff', '--binary', '--no-ext-diff', 'HEAD'],
      timeoutMs,
      true
    )
    if (diffResult.timedOut || diffResult.code !== 0 || diffResult.outputTruncated) {
      throw new PublicError('ExecutionPersistenceError', {
        stage: 'workspace-snapshot',
        message: 'Unable to capture git diff for dirty workspace.'
      })
    }
    hasher.update('\0DIFF\0')
    hasher.update(diffResult.stdoutBytes ?? Buffer.alloc(0))

    const topLevelResult = await runReadOnlyGit(
      canonicalRoot,
      ['rev-parse', '--show-toplevel'],
      timeoutMs
    )
    const gitRoot =
      !topLevelResult.timedOut && topLevelResult.code === 0 && topLevelResult.stdout.trim()
        ? await realpath(topLevelResult.stdout.trim())
        : canonicalRoot
    for (const relPath of parseUntrackedPorcelainPaths(statusBytes)) {
      const contained = await resolveContainedWorkspacePath(gitRoot, relPath)
      const stats = await lstat(contained.resolvedPath)
      if (!stats.isFile()) {
        continue
      }
      const digest = await hashContainedRegularFile(
        contained.resolvedPath,
        DEFAULT_MAX_SNAPSHOT_FILE_BYTES
      )
      hasher.update(
        `\0UNTRACKED\0${contained.relativePosix}\0${digest.sha256}\0${digest.sizeBytes}`
      )
    }
  }

  const statusDigest = hasher.digest('hex')
  const workspaceRevision = dirty ? `${headCommit}+dirty:${statusDigest.slice(0, 16)}` : headCommit
  return {
    workspaceKind: 'git-commit',
    workspaceRoot: canonicalRoot,
    headCommit,
    dirty,
    statusDigest,
    workspaceRevision,
    capturedAt: new Date().toISOString()
  }
}

export async function captureWorkspaceSnapshot(
  workspaceRoot: string,
  options: WorkspaceSnapshotOptions = {}
): Promise<WorkspaceSnapshot> {
  const kind = options.preferredKind ?? 'auto'
  if (kind === 'git-commit') {
    return captureGitCommitSnapshot(workspaceRoot, options)
  }
  if (kind === 'folder-tree') {
    return captureFolderTreeSnapshot(workspaceRoot, options)
  }
  const { canonicalRoot } = await assertSafeWorkspaceRoot(workspaceRoot)
  const timeoutMs = options.timeoutMs ?? DEFAULT_GIT_TIMEOUT_MS
  const probe = await runReadOnlyGit(
    canonicalRoot,
    ['rev-parse', '--is-inside-work-tree'],
    timeoutMs
  ).catch(() => null)
  if (probe && !probe.timedOut && probe.code === 0 && probe.stdout.trim() === 'true') {
    return captureGitCommitSnapshot(canonicalRoot, options)
  }
  return captureFolderTreeSnapshot(canonicalRoot, options)
}
