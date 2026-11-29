import { describe, expect, it } from 'vitest'
import { DesktopBridgeError, type NodeFailure, type NodeFailureKind } from '../src/shared/contract'
import {
  LOCAL_HELPER_STOPPED_FAILURE,
  NODE_FAILURE_MESSAGES,
  RETRYABLE_FAILURE_KINDS,
  classifyNodeExit,
  classifyProbeError,
  stderrDetail
} from '../src/main/nodes/nodeFailure'

interface ExitCase {
  readonly name: string
  readonly exitCode: number | null
  readonly stderrTail: string
  readonly wasConnected: boolean
  readonly kind: NodeFailureKind
  readonly willRetry: boolean
  readonly detail: string | null
}

/** One row per rule of 113.a.2.9 §5.3 (rules 3 to 9). Stderr lines are what OpenSSH and zsh print. */
const EXIT_CASES: readonly ExitCase[] = [
  {
    name: 'WHEN the node was connected and ssh exits 255 THEN the node fails with connection_lost and retries',
    exitCode: 255,
    stderrTail: 'Connection to devbox.example closed by remote host.\n',
    wasConnected: true,
    kind: 'connection_lost',
    willRetry: true,
    detail: 'Connection to devbox.example closed by remote host.'
  },
  {
    name: 'WHEN the node was connected and stderr says Permission denied THEN connection_lost wins over auth_failed',
    exitCode: 255,
    stderrTail: 'Permission denied (publickey).\n',
    wasConnected: true,
    kind: 'connection_lost',
    willRetry: true,
    detail: 'Permission denied (publickey).'
  },
  {
    name: 'WHEN ssh exits 255 with "Host key verification failed." THEN the node fails with host_key_rejected and plans no retry',
    exitCode: 255,
    stderrTail: 'Host key verification failed.\n',
    wasConnected: false,
    kind: 'host_key_rejected',
    willRetry: false,
    detail: 'Host key verification failed.'
  },
  {
    name: 'WHEN ssh warns that the remote host identification has changed THEN the node fails with host_key_rejected',
    exitCode: 255,
    stderrTail: '    WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!    \n',
    wasConnected: false,
    kind: 'host_key_rejected',
    willRetry: false,
    detail: 'WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED!'
  },
  {
    name: 'WHEN ssh says that no ED25519 host key is known THEN the node fails with host_key_rejected',
    exitCode: 255,
    stderrTail: 'No ED25519 host key is known for devbox.example and you have requested strict checking.\n',
    wasConnected: false,
    kind: 'host_key_rejected',
    willRetry: false,
    detail: 'No ED25519 host key is known for devbox.example and you have requested strict checking.'
  },
  {
    name: 'WHEN ssh exits 255 with "Permission denied (publickey)." THEN the node fails with auth_failed and plans no retry',
    exitCode: 255,
    stderrTail: 'Permission denied (publickey).\n',
    wasConnected: false,
    kind: 'auth_failed',
    willRetry: false,
    detail: 'Permission denied (publickey).'
  },
  {
    name: 'WHEN the server reports too many authentication failures THEN the node fails with auth_failed',
    exitCode: 255,
    stderrTail: 'Received disconnect from 192.0.2.10 port 22:2: Too many authentication failures\n',
    wasConnected: false,
    kind: 'auth_failed',
    willRetry: false,
    detail: 'Received disconnect from 192.0.2.10 port 22:2: Too many authentication failures'
  },
  {
    name: 'WHEN the remote shell exits 127 with "command not found: slo" THEN the node fails with slo_not_found',
    exitCode: 127,
    stderrTail: 'zsh:1: command not found: slo\n',
    wasConnected: false,
    kind: 'slo_not_found',
    willRetry: false,
    detail: 'zsh:1: command not found: slo'
  },
  {
    name: 'WHEN the remote command exits 127 without stderr THEN the node fails with slo_not_found',
    exitCode: 127,
    stderrTail: '',
    wasConnected: false,
    kind: 'slo_not_found',
    willRetry: false,
    detail: null
  },
  {
    name: 'WHEN ssh exits 255 and its last line ends with "not found" THEN the node is unreachable, not slo_not_found',
    exitCode: 255,
    stderrTail: 'devbox.example: Name or service not found\n',
    wasConnected: false,
    kind: 'unreachable',
    willRetry: true,
    detail: 'devbox.example: Name or service not found'
  },
  {
    name: 'WHEN the remote slo prints the usage and "No such command" THEN the node fails with helper_unsupported and plans no retry',
    exitCode: 2,
    stderrTail: "Usage: slo [OPTIONS] COMMAND [ARGS]...\nNo such command 'desktop-helper'.\n",
    wasConnected: false,
    kind: 'helper_unsupported',
    willRetry: false,
    detail: "No such command 'desktop-helper'."
  },
  {
    name: 'WHEN the remote command exits 2 without stderr THEN the node fails with helper_unsupported',
    exitCode: 2,
    stderrTail: '',
    wasConnected: false,
    kind: 'helper_unsupported',
    willRetry: false,
    detail: null
  },
  {
    name: 'WHEN ssh exits 255 because the host refuses the connection THEN the node is unreachable and retries',
    exitCode: 255,
    stderrTail: 'ssh: connect to host down.test port 22: Connection refused\n',
    wasConnected: false,
    kind: 'unreachable',
    willRetry: true,
    detail: 'ssh: connect to host down.test port 22: Connection refused'
  },
  {
    name: 'WHEN the child exits with an unexpected code THEN the node fails with connection_lost and retries',
    exitCode: 1,
    stderrTail: '',
    wasConnected: false,
    kind: 'connection_lost',
    willRetry: true,
    detail: null
  },
  {
    name: 'WHEN the child ends by a signal THEN the node fails with connection_lost and retries',
    exitCode: null,
    stderrTail: '',
    wasConnected: false,
    kind: 'connection_lost',
    willRetry: true,
    detail: null
  }
]

describe('classifyNodeExit (113.a.2.9 §5.3 rules 3 to 10)', () => {
  it.each(EXIT_CASES)('$name', ({ exitCode, stderrTail, wasConnected, kind, willRetry, detail }) => {
    const failure: NodeFailure = classifyNodeExit({ exitCode, stderrTail, wasConnected, spawnErrorCode: null })

    expect(failure).toEqual({
      kind,
      message: NODE_FAILURE_MESSAGES[kind],
      detail,
      willRetry
    })
  })
})

describe('classifyNodeExit when ssh itself cannot start (113.a.2.9 §5.3 rule 3)', () => {
  it('WHEN the ssh executable is missing THEN the node fails with ssh_unavailable, names the errno and plans no retry', () => {
    const failure: NodeFailure = classifyNodeExit({ exitCode: null, stderrTail: '', wasConnected: false, spawnErrorCode: 'ENOENT' })

    expect(failure).toEqual({
      kind: 'ssh_unavailable',
      message:
        'Could not start ssh on this computer. Install OpenSSH, or set SLO_DESKTOP_SSH_PATH to the ssh executable and restart Slo Desktop.',
      detail: 'ssh did not start (ENOENT).',
      willRetry: false
    })
  })

  it('WHEN a signal ends ssh without a spawn error THEN the node fails with connection_lost, not ssh_unavailable', () => {
    const failure: NodeFailure = classifyNodeExit({ exitCode: null, stderrTail: '', wasConnected: false, spawnErrorCode: null })

    expect(failure).toMatchObject({ kind: 'connection_lost', willRetry: true })
  })
})

describe('classifyProbeError (113.a.2.9 §5.3 rules 1 and 2)', () => {
  it('WHEN the probe answers unsupported_version THEN the node fails with helper_unsupported and plans no retry', () => {
    const failure: NodeFailure | null = classifyProbeError({
      error: new DesktopBridgeError({ code: 'unsupported_version', message: 'Version 2 is not supported.' }),
      stderrTail: ''
    })

    expect(failure).toEqual({
      kind: 'helper_unsupported',
      message: 'The Slo on this node does not support Slo Desktop. Update Slo on the node.',
      detail: null,
      willRetry: false
    })
  })

  it('WHEN the probe answer does not match the contract THEN the node fails with helper_unsupported', () => {
    const failure: NodeFailure | null = classifyProbeError({
      error: new DesktopBridgeError({ code: 'internal_error', message: 'The response does not match the contract.' }),
      stderrTail: ''
    })

    expect(failure).toMatchObject({ kind: 'helper_unsupported', willRetry: false })
  })

  it('WHEN the probe answers with another error code THEN the node fails with helper_unsupported', () => {
    const failure: NodeFailure | null = classifyProbeError({
      error: new DesktopBridgeError({ code: 'invalid_request', message: 'Invalid request.' }),
      stderrTail: ''
    })

    expect(failure).toMatchObject({ kind: 'helper_unsupported', willRetry: false })
  })

  it('WHEN the probe times out THEN the node fails with timeout and retries', () => {
    const failure: NodeFailure | null = classifyProbeError({
      error: new DesktopBridgeError({ code: 'helper_timeout', message: 'The Slo helper did not answer in time.' }),
      stderrTail: 'Warning: Permanently added devbox.example to the list of known hosts.\n'
    })

    expect(failure).toEqual({
      kind: 'timeout',
      message: 'The node did not answer in time.',
      detail: 'Warning: Permanently added devbox.example to the list of known hosts.',
      willRetry: true
    })
  })

  it('WHEN the helper is unavailable THEN no failure is classified, because the child exit decides', () => {
    const failure: NodeFailure | null = classifyProbeError({
      error: new DesktopBridgeError({ code: 'helper_unavailable', message: 'The Slo helper is not running.' }),
      stderrTail: ''
    })

    expect(failure).toBeNull()
  })
})

describe('NODE_FAILURE_MESSAGES and retry kinds (113.a.2.9 §5.3)', () => {
  it('WHEN each kind is named THEN its message is the fixed wording of the spec', () => {
    expect(NODE_FAILURE_MESSAGES).toEqual({
      auth_failed: 'SSH refused the login. Load your key into ssh-agent (ssh-add) or set an identity file, then retry.',
      host_key_rejected:
        'SSH does not trust this host key. Connect once with ssh in a terminal to check and accept it, then retry.',
      unreachable: 'Could not reach the node. Check the host, port and network.',
      slo_not_found:
        'The node has no slo command on the SSH PATH. Set the Slo command to its full path, for example ~/.local/bin/slo.',
      helper_unsupported: 'The Slo on this node does not support Slo Desktop. Update Slo on the node.',
      timeout: 'The node did not answer in time.',
      connection_lost: 'The connection to the node was lost.',
      ssh_unavailable:
        'Could not start ssh on this computer. Install OpenSSH, or set SLO_DESKTOP_SSH_PATH to the ssh executable and restart Slo Desktop.'
    })
  })

  it('WHEN retryable kinds are listed THEN they are unreachable, timeout and connection_lost only', () => {
    expect([...RETRYABLE_FAILURE_KINDS].sort()).toEqual(['connection_lost', 'timeout', 'unreachable'])
  })

  it('WHEN the local helper stops THEN the failure is connection_lost with the Reconnect message and does not retry', () => {
    expect(LOCAL_HELPER_STOPPED_FAILURE).toEqual({
      kind: 'connection_lost',
      message: 'The Slo helper stopped. Use Reconnect.',
      detail: null,
      willRetry: false
    })
  })
})

describe('stderrDetail (113.a.2.9 §5.3)', () => {
  it('WHEN stderr has ANSI colour codes and control characters THEN the detail is plain text', () => {
    expect(stderrDetail({ stderrTail: '\u001b[31mPermission denied (publickey).\u001b[0m\u0007\n' })).toBe(
      'Permission denied (publickey).'
    )
  })

  it('WHEN stderr has several lines THEN the detail is the last non-empty line', () => {
    expect(stderrDetail({ stderrTail: 'first line\nsecond line\n\n' })).toBe('second line')
  })

  it('WHEN the last line holds only control characters THEN the detail is the line before it', () => {
    expect(stderrDetail({ stderrTail: 'Connection refused\n\u001b[0m\n' })).toBe('Connection refused')
  })

  it('WHEN the line is longer than 200 characters THEN the detail is cut to 200 characters', () => {
    expect(stderrDetail({ stderrTail: 'x'.repeat(300) })).toHaveLength(200)
  })

  it('WHEN the cut would split a surrogate pair THEN the detail stops before the pair', () => {
    expect(stderrDetail({ stderrTail: `${'a'.repeat(199)}\u{1F600}tail` })).toBe('a'.repeat(199))
  })

  it('WHEN stderr holds only whitespace THEN the detail is null', () => {
    expect(stderrDetail({ stderrTail: '  \n\t\n' })).toBeNull()
  })

  it('WHEN stderr is empty THEN the detail is null', () => {
    expect(stderrDetail({ stderrTail: '' })).toBeNull()
  })
})
