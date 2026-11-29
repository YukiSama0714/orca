import {
  chmod,
  mkdir,
  mkdtemp,
  readFile,
  readdir,
  realpath,
  rename,
  rm,
  symlink,
  writeFile
} from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import {
  createFakeWindowsSecurity,
  daclFromSddl,
  FAKE_USER_SID,
  INHERITED_SDDL
} from '../../../shared/secure-storage/windows-security-addon.test-fixture'
import {
  resetWindowsSecurityLoadForTests,
  setWindowsSecurityForTests
} from '../../../shared/secure-storage/windows-security-addon'
import { hardenedDaclSddl } from '../../../shared/secure-storage/windows-secure-dacl'
import {
  publishContainedDirectoryWithFile,
  readContainedPrivateFile,
  writeContainedPrivateFile
} from '../profile-file-store'

vi.mock('../../startup/main-process-state', () => ({ mainProcessState: {} }))

const segments = ['ai-infra', 'workspace-defaults']
const file = 'defaults.json'
const payload = Buffer.from('{"private":true}')
const maxBytes = 256
const invalid = { kind: 'invalid', reasonCode: 'not_private_file' }
let root: string
let paths: { userData: string; profileDirectory: string }
let owned: string

beforeEach(async () => {
  root = await mkdtemp(join(await realpath(tmpdir()), 'orca-profile-store-'))
  const userData = join(root, 'userData')
  const profileDirectory = join(userData, 'profiles', 'profile-a')
  paths = { userData, profileDirectory }
  await mkdir(profileDirectory, { recursive: true, mode: 0o755 })
  owned = join(profileDirectory, ...segments)
})

afterEach(async () => {
  resetWindowsSecurityLoadForTests()
  await rm(root, { recursive: true, force: true })
})

describe.skipIf(process.platform === 'win32')('POSIX private profile storage', () => {
  it.each(['userData', 'profiles', 'profileDirectory'] as const)(
    'refuses group-writable enclosing directory %s',
    async (ancestor) => {
      await writeContainedPrivateFile(segments, file, payload, maxBytes, { paths })
      const dir = ancestor === 'profiles' ? join(paths.userData, 'profiles') : paths[ancestor]
      await chmod(dir, 0o775)
      await expect(readContainedPrivateFile(segments, file, maxBytes, { paths })).resolves.toEqual(
        invalid
      )
      await expect(
        writeContainedPrivateFile(segments, file, Buffer.from('replacement'), maxBytes, { paths })
      ).rejects.toThrow()
      expect(await readFile(join(owned, file))).toEqual(payload)
    }
  )

  it('rejects a symlink at the profile boundary', async () => {
    await writeContainedPrivateFile(segments, file, payload, maxBytes, { paths })
    const replacement = join(root, 'other-profile')
    await rename(paths.profileDirectory, replacement)
    await symlink(replacement, paths.profileDirectory, 'dir')
    await expect(readContainedPrivateFile(segments, file, maxBytes, { paths })).resolves.toEqual(
      invalid
    )
  })

  it('rejects oversized files and symlinks inside a private directory', async () => {
    await writeContainedPrivateFile(segments, file, payload, maxBytes, { paths })
    await expect(readContainedPrivateFile(segments, file, 1, { paths })).resolves.toEqual({
      kind: 'invalid',
      reasonCode: 'too_large'
    })
    await rename(join(owned, file), join(owned, 'real.json'))
    await symlink(join(owned, 'real.json'), join(owned, file))
    await expect(readContainedPrivateFile(segments, file, maxBytes, { paths })).resolves.toEqual(
      invalid
    )
  })
})

describe('Windows private profile DACL policy', () => {
  const platform = 'win32' as const
  const inheritedPrivate = `D:AI(A;ID;FA;;;SY)(A;ID;FA;;;BA)(A;ID;FA;;;${FAKE_USER_SID})`
  let native: ReturnType<typeof createFakeWindowsSecurity>

  beforeEach(async () => {
    await mkdir(owned, { recursive: true })
    await writeFile(join(owned, file), payload)
    native = createFakeWindowsSecurity()
    setWindowsSecurityForTests(native)
    native.dacls.set(root, hardenedDaclSddl(FAKE_USER_SID, true))
    for (const part of [
      paths.userData,
      join(paths.userData, 'profiles'),
      paths.profileDirectory,
      join(paths.profileDirectory, 'ai-infra'),
      owned,
      join(owned, file)
    ]) {
      native.dacls.set(part, inheritedPrivate)
    }
  })

  it('reads inherited private children under a protected private ancestor', async () => {
    await expect(
      readContainedPrivateFile(segments, file, maxBytes, { platform, paths })
    ).resolves.toEqual({
      kind: 'ready',
      bytes: payload
    })
    expect(native.callsFor('set')).toEqual([])
  })

  it('publishes a directory with a native DACL-protected staged file', async () => {
    const id = '7000fc54-f9c6-4e00-958f-c76b27ab6d04'
    const published = await publishContainedDirectoryWithFile(
      ['ai-infra', id],
      'fork-creation.json',
      payload,
      maxBytes,
      { platform, paths }
    )
    expect(await readFile(join(published.path, 'fork-creation.json'))).toEqual(payload)
    expect(native.callsFor('create')).toContainEqual(
      expect.objectContaining({
        path: expect.stringMatching(/\.fork-stage-.+fork-creation\.json\..+\.tmp$/),
        sddl: hardenedDaclSddl(FAKE_USER_SID, false)
      })
    )
    expect((await readdir(join(paths.profileDirectory, 'ai-infra'))).sort()).toEqual([
      id,
      'workspace-defaults'
    ])
  })

  it.each(['no protected parent', 'foreign access'])(
    'refuses custom roots with %s',
    async (policy) => {
      const path = policy === 'no protected parent' ? root : paths.userData
      native.dacls.set(path, policy === 'no protected parent' ? inheritedPrivate : INHERITED_SDDL)
      if (policy === 'no protected parent') {
        native.getDaclAces = () => daclFromSddl(inheritedPrivate)
        setWindowsSecurityForTests(native)
      }
      await expect(
        readContainedPrivateFile(segments, file, maxBytes, { platform, paths })
      ).resolves.toEqual(invalid)
      await expect(
        writeContainedPrivateFile(segments, file, payload, maxBytes, { platform, paths })
      ).rejects.toThrow()
      expect(native.callsFor('set')).toEqual([])
    }
  )

  it('rejects an app-owned directory replaced by a reparse point', async () => {
    const moved = join(root, 'relocated')
    await rename(owned, moved)
    await symlink(moved, owned, 'junction')
    await expect(
      readContainedPrivateFile(segments, file, maxBytes, { platform, paths })
    ).resolves.toEqual(invalid)
  })

  it.each(['false', 'reject'])(
    'cleans up staging when Windows stage returns %s',
    async (failure) => {
      const create = native.createFileWithDacl
      native.createFileWithDacl = (path, sddl, bytes, strict) => {
        create(path, sddl, bytes, strict)
        if (failure === 'reject') {
          throw new Error('stage verification failed')
        }
      }
      const getDaclAces = native.getDaclAces
      native.getDaclAces = (path) =>
        path.endsWith('.tmp') ? daclFromSddl(INHERITED_SDDL) : getDaclAces(path)
      setWindowsSecurityForTests(native)
      await expect(
        writeContainedPrivateFile(segments, file, Buffer.from('replacement'), maxBytes, {
          platform,
          paths
        })
      ).rejects.toThrow()
      expect(await readdir(owned)).toEqual([file])
      expect(await readFile(join(owned, file))).toEqual(payload)
    }
  )

  it('refuses an insecure directory replacement after hardening succeeded at the same pathname', async () => {
    await writeContainedPrivateFile(segments, file, payload, maxBytes, { platform, paths })
    await rename(owned, join(root, 'old-defaults'))
    await mkdir(owned)
    native.dacls.set(owned, INHERITED_SDDL)
    await expect(
      writeContainedPrivateFile(segments, file, payload, maxBytes, { platform, paths })
    ).rejects.toThrow()
    expect(await readdir(owned)).toEqual([])
  })

  it('rejects bytes read while the verified parent is replaced with another private directory', async () => {
    const readWindowsFile = async () => {
      const bytes = await readFile(join(owned, file))
      await rename(owned, join(root, 'old-defaults'))
      await mkdir(owned)
      return bytes
    }
    await expect(
      readContainedPrivateFile(segments, file, maxBytes, { platform, paths, readWindowsFile })
    ).resolves.toEqual(invalid)
  })
})
