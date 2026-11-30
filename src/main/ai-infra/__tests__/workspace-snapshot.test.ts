import { mkdir, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { runProcess } from '@orca/process-host'
import { afterEach, describe, expect, it } from 'vitest'
import { PublicError } from '../../../shared/ai-infra/public-error'
import {
  captureFolderTreeSnapshot,
  captureGitCommitSnapshot,
  captureWorkspaceSnapshot,
  resolveContainedWorkspacePath
} from '../workspace-snapshot'

const tempDirs: string[] = []

async function createTempDir(prefix: string): Promise<string> {
  const dir = await mkdtemp(join(tmpdir(), prefix))
  tempDirs.push(dir)
  return dir
}

async function runGit(cwd: string, args: string[]): Promise<string> {
  const res = await runProcess({
    program: 'git',
    args: ['-C', cwd, ...args],
    env: {
      ...process.env,
      GIT_AUTHOR_NAME: 'Orca Test',
      GIT_AUTHOR_EMAIL: 'orca-test@example.com',
      GIT_COMMITTER_NAME: 'Orca Test',
      GIT_COMMITTER_EMAIL: 'orca-test@example.com'
    }
  })
  if (res.code !== 0 || res.timedOut) {
    throw new Error(`git ${args.join(' ')} failed: ${res.stderr || res.stdout}`)
  }
  return res.stdout.trim()
}

async function expectUnsafeArtifactPath(fn: () => Promise<unknown>): Promise<void> {
  try {
    await fn()
  } catch (error) {
    if (!(error instanceof PublicError)) {
      throw error
    }
    expect(error.code).toBe('UnsafeArtifactPath')
    return
  }
  throw new Error('Expected PublicError(UnsafeArtifactPath) to be thrown')
}

afterEach(async () => {
  for (const dir of tempDirs.splice(0)) {
    await rm(dir, { recursive: true, force: true })
  }
})

describe('workspace-snapshot folder-tree mode (non-git workspaces)', () => {
  it('computes identical deterministic folderTreeSha256 regardless of file creation order', async () => {
    const dirA = await createTempDir('orca-folder-a-')
    const dirB = await createTempDir('orca-folder-b-')

    await mkdir(join(dirA, 'nested', 'deep'), { recursive: true })
    await writeFile(join(dirA, 'b.txt'), 'beta')
    await writeFile(join(dirA, 'nested', 'deep', 'z.json'), '{"v":1}')
    await writeFile(join(dirA, 'a.txt'), 'alpha')

    // Create identical files in reverse order in dirB
    await mkdir(join(dirB, 'nested', 'deep'), { recursive: true })
    await writeFile(join(dirB, 'a.txt'), 'alpha')
    await writeFile(join(dirB, 'nested', 'deep', 'z.json'), '{"v":1}')
    await writeFile(join(dirB, 'b.txt'), 'beta')

    const snapA = await captureWorkspaceSnapshot(dirA)
    const snapB = await captureFolderTreeSnapshot(dirB)

    expect(snapA.workspaceKind).toBe('folder-tree')
    if (snapA.workspaceKind !== 'folder-tree') {
      return
    }
    expect(snapA.folderTreeSha256).toMatch(/^[a-f0-9]{64}$/)
    expect(snapA.folderTreeSha256).toBe(snapB.folderTreeSha256)
    expect(snapA.entries.map((entry) => entry.relativePath)).toEqual([
      'a.txt',
      'b.txt',
      'nested/deep/z.json'
    ])
    expect(snapA.fileCount).toBe(3)
    expect(snapA.totalBytes).toBe('alpha'.length + 'beta'.length + '{"v":1}'.length)

    // Mutating one byte changes the folderTreeSha256 deterministically
    await writeFile(join(dirB, 'nested', 'deep', 'z.json'), '{"v":2}')
    const snapBMutated = await captureFolderTreeSnapshot(dirB)
    expect(snapBMutated.folderTreeSha256).not.toBe(snapA.folderTreeSha256)
  })

  it('rejects file symlinks, directory symlinks, root symlinks, and path traversal with UnsafeArtifactPath', async () => {
    const parent = await createTempDir('orca-symlink-parent-')
    const workspace = join(parent, 'workspace')
    const outside = join(parent, 'outside')
    await mkdir(workspace, { recursive: true })
    await mkdir(outside, { recursive: true })
    await writeFile(join(workspace, 'ok.txt'), 'hello')
    await writeFile(join(outside, 'secret.txt'), 'top-secret')

    // Path traversal via subpaths and resolveContainedWorkspacePath
    await expectUnsafeArtifactPath(() =>
      captureFolderTreeSnapshot(workspace, { subpaths: ['../outside/secret.txt'] })
    )
    await expectUnsafeArtifactPath(() =>
      resolveContainedWorkspacePath(workspace, 'nested/../../outside/secret.txt')
    )
    await expectUnsafeArtifactPath(() => resolveContainedWorkspacePath(workspace, '/etc/passwd'))
    await expectUnsafeArtifactPath(() => captureFolderTreeSnapshot(`${workspace}/../outside`))

    // Symlink at workspace root
    const symlinkRoot = join(parent, 'workspace-link')
    await symlink(workspace, symlinkRoot, 'dir')
    await expectUnsafeArtifactPath(() => captureFolderTreeSnapshot(symlinkRoot))
    await expectUnsafeArtifactPath(() => captureWorkspaceSnapshot(symlinkRoot))

    // File symlink inside workspace
    const fileLink = join(workspace, 'linked-secret.txt')
    await symlink(join(outside, 'secret.txt'), fileLink)
    await expectUnsafeArtifactPath(() => captureFolderTreeSnapshot(workspace))
    await rm(fileLink)

    // Directory symlink inside workspace
    const dirLink = join(workspace, 'linked-dir')
    await symlink(outside, dirLink, 'dir')
    await expectUnsafeArtifactPath(() => captureFolderTreeSnapshot(workspace))
  })
})

describe('workspace-snapshot git-commit mode', () => {
  it('captures clean HEAD commit and updates statusDigest on tracked and untracked working-tree changes', async () => {
    const repo = await createTempDir('orca-git-snapshot-')
    await runGit(repo, ['init'])
    await writeFile(join(repo, 'app.ts'), 'export const version = 1\n')
    await runGit(repo, ['add', 'app.ts'])
    await runGit(repo, ['commit', '-m', 'initial commit'])
    const expectedHead = await runGit(repo, ['rev-parse', 'HEAD'])

    const cleanSnap = await captureWorkspaceSnapshot(repo)
    expect(cleanSnap.workspaceKind).toBe('git-commit')
    if (cleanSnap.workspaceKind !== 'git-commit') {
      return
    }
    expect(cleanSnap.headCommit).toBe(expectedHead)
    expect(cleanSnap.dirty).toBe(false)
    expect(cleanSnap.workspaceRevision).toBe(expectedHead)
    expect(cleanSnap.statusDigest).toMatch(/^[a-f0-9]{64}$/)

    // Modifying a tracked file marks snapshot dirty and updates revision + statusDigest
    await writeFile(join(repo, 'app.ts'), 'export const version = 2\n')
    const dirtySnap1 = await captureGitCommitSnapshot(repo)
    expect(dirtySnap1.headCommit).toBe(expectedHead)
    expect(dirtySnap1.dirty).toBe(true)
    expect(dirtySnap1.workspaceRevision).toBe(
      `${expectedHead}+dirty:${dirtySnap1.statusDigest.slice(0, 16)}`
    )

    // Editing the same tracked file again MUST change statusDigest
    await writeFile(join(repo, 'app.ts'), 'export const version = 3\n')
    const dirtySnap2 = await captureGitCommitSnapshot(repo)
    expect(dirtySnap2.dirty).toBe(true)
    expect(dirtySnap2.statusDigest).not.toBe(dirtySnap1.statusDigest)

    // Adding and modifying an untracked file also changes statusDigest
    await writeFile(join(repo, 'notes.txt'), 'draft-1\n')
    const dirtyWithUntracked1 = await captureGitCommitSnapshot(repo)
    await writeFile(join(repo, 'notes.txt'), 'draft-2\n')
    const dirtyWithUntracked2 = await captureGitCommitSnapshot(repo)
    expect(dirtyWithUntracked1.statusDigest).not.toBe(dirtySnap2.statusDigest)
    expect(dirtyWithUntracked2.statusDigest).not.toBe(dirtyWithUntracked1.statusDigest)

    // Committing changes advances headCommit and returns to clean
    await runGit(repo, ['add', 'app.ts', 'notes.txt'])
    await runGit(repo, ['commit', '-m', 'second commit'])
    const secondHead = await runGit(repo, ['rev-parse', 'HEAD'])
    const cleanSnap2 = await captureGitCommitSnapshot(repo)
    expect(cleanSnap2.headCommit).toBe(secondHead)
    expect(cleanSnap2.dirty).toBe(false)
    expect(cleanSnap2.workspaceRevision).toBe(secondHead)
  })
})
