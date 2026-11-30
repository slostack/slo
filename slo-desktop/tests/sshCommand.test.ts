import { afterEach, describe, expect, it, vi } from 'vitest'
import type { RemoteNodeRow } from '../src/main/catalog/catalogDatabase'
import {
  buildRemoteCapabilityProbeCommand,
  buildRemoteHelperCommand,
  defaultSshCommand,
  formatNodeTarget
} from '../src/main/nodes/sshCommand'
import type { ProcessCommand } from '../src/main/process/lineProcess'

const NODE_ID: string = '4b7e0c52-7d6e-4a8f-9d3e-1c2b3a4f5e60'
const PLAIN_SSH: ProcessCommand = { executable: 'ssh', args: [] }

/** The fixed options of 113.a.2.9 §5.1, in the order the spec lists them. */
const FIXED_SSH_OPTIONS: readonly string[] = [
  '-T',
  '-e',
  'none',
  '-o',
  'BatchMode=yes',
  '-o',
  'ConnectTimeout=10',
  '-o',
  'ServerAliveInterval=15',
  '-o',
  'ServerAliveCountMax=3',
  '-o',
  'ClearAllForwardings=yes',
  '-o',
  'PermitLocalCommand=no'
]

function buildRow(overrides: Partial<RemoteNodeRow> = {}): RemoteNodeRow {
  return {
    nodeId: NODE_ID,
    label: 'devbox',
    sshHost: 'devbox.example',
    sshPort: null,
    sshUser: null,
    identityFile: null,
    sloPath: null,
    createdAt: '2026-11-29T10:00:00Z',
    ...overrides
  }
}

afterEach(() => {
  vi.unstubAllEnvs()
})

describe('buildRemoteHelperCommand (113.a.2.9 §5.1)', () => {
  it('WHEN the row has only a host THEN the argv is the fixed options, the host, slo and desktop-helper', () => {
    const command: ProcessCommand = buildRemoteHelperCommand({ ssh: PLAIN_SSH, node: buildRow() })

    expect(command).toEqual({
      executable: 'ssh',
      args: [...FIXED_SSH_OPTIONS, '--', 'devbox.example', 'slo', 'desktop-helper']
    })
  })

  it('WHEN the row has a port, user, identity file and slo path THEN the argv adds -p, -l and -i in the §5.1 order', () => {
    const command: ProcessCommand = buildRemoteHelperCommand({
      ssh: PLAIN_SSH,
      node: buildRow({
        sshPort: 2222,
        sshUser: 'sid',
        identityFile: '/Users/sid/.ssh/id_ed25519',
        sloPath: '~/bin/slo'
      })
    })

    expect(command).toEqual({
      executable: 'ssh',
      args: [
        ...FIXED_SSH_OPTIONS,
        '-p',
        '2222',
        '-l',
        'sid',
        '-i',
        '/Users/sid/.ssh/id_ed25519',
        '-o',
        'IdentitiesOnly=yes',
        '--',
        'devbox.example',
        '~/bin/slo',
        'desktop-helper'
      ]
    })
  })

  it('WHEN the ssh command has leading arguments THEN they come before the fixed options', () => {
    const command: ProcessCommand = buildRemoteHelperCommand({
      ssh: { executable: '/usr/bin/ssh', args: ['-F', '/Users/sid/.ssh/work_config'] },
      node: buildRow()
    })

    expect(command.executable).toBe('/usr/bin/ssh')
    expect(command.args.slice(0, 4)).toEqual(['-F', '/Users/sid/.ssh/work_config', '-T', '-e'])
  })

  it.each([
    {
      name: 'WHEN the slo path has a shell operator THEN it throws the address error',
      overrides: { sloPath: 'slo; rm -rf ~' }
    },
    {
      name: 'WHEN the host starts with a dash THEN it throws the address error',
      overrides: { sshHost: '-oProxyCommand=x' }
    },
    {
      name: 'WHEN the user starts with a dash THEN it throws the address error',
      overrides: { sshUser: '-x' }
    }
  ])('$name', ({ overrides }) => {
    expect(() => buildRemoteHelperCommand({ ssh: PLAIN_SSH, node: buildRow(overrides) })).toThrow(
      'Remote node address is not valid.'
    )
  })
})

describe('buildRemoteCapabilityProbeCommand (113.a.2.11 §5)', () => {
  it('WHEN the row has only a host THEN the argv is the fixed options, the host, slo and --desktop-helper-protocol', () => {
    const command: ProcessCommand = buildRemoteCapabilityProbeCommand({ ssh: PLAIN_SSH, node: buildRow() })

    expect(command).toEqual({
      executable: 'ssh',
      args: [...FIXED_SSH_OPTIONS, '--', 'devbox.example', 'slo', '--desktop-helper-protocol']
    })
  })

  it('WHEN the row has a port, user, identity file and slo path THEN the argv adds the same groups as the helper command', () => {
    const command: ProcessCommand = buildRemoteCapabilityProbeCommand({
      ssh: PLAIN_SSH,
      node: buildRow({
        sshPort: 2222,
        sshUser: 'sid',
        identityFile: '/Users/sid/.ssh/id_ed25519',
        sloPath: '~/bin/slo'
      })
    })

    expect(command.args).toEqual([
      ...FIXED_SSH_OPTIONS,
      '-p',
      '2222',
      '-l',
      'sid',
      '-i',
      '/Users/sid/.ssh/id_ed25519',
      '-o',
      'IdentitiesOnly=yes',
      '--',
      'devbox.example',
      '~/bin/slo',
      '--desktop-helper-protocol'
    ])
  })

  it('WHEN the slo path has a shell operator THEN it throws the address error', () => {
    expect(() => buildRemoteCapabilityProbeCommand({ ssh: PLAIN_SSH, node: buildRow({ sloPath: 'slo; rm -rf ~' }) })).toThrow(
      'Remote node address is not valid.'
    )
  })
})

describe('defaultSshCommand (113.a.2.9 §4.3)', () => {
  it('WHEN SLO_DESKTOP_SSH_PATH is set THEN the executable is that path', () => {
    vi.stubEnv('SLO_DESKTOP_SSH_PATH', '/opt/openssh/bin/ssh')

    expect(defaultSshCommand()).toEqual({ executable: '/opt/openssh/bin/ssh', args: [] })
  })

  it('WHEN SLO_DESKTOP_SSH_PATH is blank THEN the executable is ssh from PATH, because an empty executable cannot be spawned', () => {
    vi.stubEnv('SLO_DESKTOP_SSH_PATH', '  ')

    expect(defaultSshCommand()).toEqual({ executable: 'ssh', args: [] })
  })

  it('WHEN SLO_DESKTOP_SSH_PATH is not set THEN the executable is ssh from PATH', () => {
    vi.stubEnv('SLO_DESKTOP_SSH_PATH', undefined)

    expect(defaultSshCommand()).toEqual({ executable: 'ssh', args: [] })
  })
})

describe('formatNodeTarget (113.a.2.9 §11.3)', () => {
  it.each([
    {
      name: 'WHEN only the host is set THEN the target is the host',
      overrides: {},
      expected: 'devbox.example'
    },
    {
      name: 'WHEN the user and port are set THEN the target is user@host:port',
      overrides: { sshUser: 'sid', sshPort: 2222 },
      expected: 'sid@devbox.example:2222'
    },
    {
      name: 'WHEN the host is IPv6 and has a port THEN the host is bracketed before the port',
      overrides: { sshHost: '2001:db8::1', sshUser: 'sid', sshPort: 2222 },
      expected: 'sid@[2001:db8::1]:2222'
    },
    {
      name: 'WHEN the host is IPv6 and has no port THEN the host is written without brackets',
      overrides: { sshHost: '2001:db8::1' },
      expected: '2001:db8::1'
    }
  ])('$name', ({ overrides, expected }) => {
    expect(formatNodeTarget({ node: buildRow(overrides) })).toBe(expected)
  })
})
