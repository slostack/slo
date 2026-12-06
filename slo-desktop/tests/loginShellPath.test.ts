import { chmodSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { loginShellPath } from '../src/main/process/loginShellPath'

/**
 * A packaged app opened from Finder starts with launchd's PATH (/usr/bin:/bin:/usr/sbin:/sbin), which does not
 * hold `~/.local/bin`, where pipx installs `slo`. These tests run real shells: the PATH must come from the
 * user's login shell, and any failure must leave the caller with nothing rather than a broken PATH.
 */
describe('loginShellPath', () => {
  let home: string

  beforeEach(() => {
    home = mkdtempSync(join(tmpdir(), 'slo-login-shell-'))
  })

  afterEach(() => {
    rmSync(home, { recursive: true, force: true })
  })

  function fakeShell({ name, body }: { readonly name: string; readonly body: string }): string {
    const path: string = join(home, name)
    writeFileSync(path, `#!/bin/sh\n${body}\n`)
    chmodSync(path, 0o755)
    return path
  }

  it('WHEN the login profile adds a directory to PATH THEN the returned PATH contains it', async () => {
    writeFileSync(join(home, '.profile'), 'export PATH="/opt/slo-test/bin:$PATH"\n')

    const path: string | null = await loginShellPath({
      shell: '/bin/sh',
      timeoutMs: 10_000,
      env: { HOME: home, PATH: '/usr/bin:/bin', ENV: '' }
    })

    expect(path?.split(':')).toContain('/opt/slo-test/bin')
  })

  it('WHEN the shell prints banner text around the command THEN only the PATH is returned', async () => {
    const shell: string = fakeShell({
      name: 'chatty-shell',
      body: 'echo "Welcome back"\nPATH=/chatty/bin:/usr/bin\nexport PATH\n/bin/sh -c "$2"\necho "Bye"'
    })

    const path: string | null = await loginShellPath({ shell, timeoutMs: 10_000, env: { HOME: home } })

    expect(path).toBe('/chatty/bin:/usr/bin')
  })

  it('WHEN the shell does not exist THEN it returns null', async () => {
    const path: string | null = await loginShellPath({
      shell: join(home, 'no-such-shell'),
      timeoutMs: 10_000,
      env: { HOME: home }
    })

    expect(path).toBeNull()
  })

  it('WHEN the shell exits with an error THEN it returns null', async () => {
    const shell: string = fakeShell({ name: 'failing-shell', body: 'exit 3' })

    const path: string | null = await loginShellPath({ shell, timeoutMs: 10_000, env: { HOME: home } })

    expect(path).toBeNull()
  })

  it('WHEN the shell hangs past the deadline THEN it returns null', async () => {
    const shell: string = fakeShell({ name: 'hanging-shell', body: 'exec sleep 30' })

    const path: string | null = await loginShellPath({ shell, timeoutMs: 200, env: { HOME: home } })

    expect(path).toBeNull()
  })
})
