import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { RemoteNodeRow } from '../src/main/catalog/catalogDatabase'
import { NODE_FAILURE_MESSAGES } from '../src/main/nodes/nodeFailure'
import {
  RemoteNodeConnection,
  type RemoteNodeConnectionOptions,
  type RemoteNodeTimings
} from '../src/main/nodes/remoteNodeConnection'
import type { ProcessCommand } from '../src/main/process/lineProcess'
import { DesktopBridgeError, type NodeFailure, type NodeFailureKind, type NodeView } from '../src/shared/contract'
import { MAX_AUTOMATIC_ATTEMPTS } from '../src/main/nodes/remoteNodeConnection'
import { isProcessAlive, maxConcurrentSshChildren, startedPids, startedRoles } from './fixtures/sshChildRecords'

/** Real child processes: `fake-ssh.mjs` stands in for ssh and runs `fake-helper.mjs` for the scenario (§11.5). */
const FAKE_SSH_PATH: string = fileURLToPath(new URL('./fixtures/fake-ssh.mjs', import.meta.url))
const FAKE_SSH: ProcessCommand = { executable: process.execPath, args: [FAKE_SSH_PATH] }
const NODE_ID: string = '4b7e0c52-7d6e-4a8f-9d3e-1c2b3a4f5e60'
const SESSION_ID: string = '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f'
const DROP_MESSAGE: string = 'Connection to drop.test closed by remote host.'
/** Two probes and polls per second, and short retries, so the scenarios finish in about a second. */
const SHORT_TIMINGS: RemoteNodeTimings = {
  capabilityProbeTimeoutMs: 5_000,
  probeTimeoutMs: 1_500,
  sessionPollMs: 100,
  reconnectDelaysMs: [100, 200],
  stableConnectionMs: 60_000,
  ownStopGraceMs: 10_000,
  helperReleaseRetryDelayMs: 3_000
}
const WAIT_OPTIONS = { timeout: 5_000, interval: 20 }
/** Tolerance for planned delays: the view is observed in the same tick that planned the retry. */
const DELAY_TOLERANCE_MS: number = 25

interface ObservedView {
  readonly view: NodeView
  /** Epoch milliseconds when `onChange` received the view. */
  readonly observedAtMs: number
}

interface ConnectionRun {
  readonly connection: RemoteNodeConnection
  readonly views: ObservedView[]
}

const runs: RemoteNodeConnection[] = []
let recordDirectory: string = ''

beforeEach(() => {
  recordDirectory = mkdtempSync(join(tmpdir(), 'slo-remote-node-'))
})

afterEach(async () => {
  vi.unstubAllEnvs()
  await Promise.all(runs.splice(0).map((connection: RemoteNodeConnection) => connection.disconnect()))
  rmSync(recordDirectory, { recursive: true, force: true })
})

function buildNodeRow(overrides: Partial<RemoteNodeRow> = {}): RemoteNodeRow {
  return {
    nodeId: NODE_ID,
    label: 'devbox',
    sshHost: 'ok.test',
    sshPort: null,
    sshUser: null,
    identityFile: null,
    sloPath: null,
    createdAt: '2026-11-29T10:00:00Z',
    ...overrides
  }
}

function createConnection(input: {
  readonly sshHost: string
  readonly timings?: RemoteNodeTimings
  readonly ssh?: ProcessCommand
  readonly maxAutomaticAttempts?: number
}): ConnectionRun {
  const views: ObservedView[] = []
  const options: RemoteNodeConnectionOptions = {
    node: buildNodeRow({ sshHost: input.sshHost }),
    ssh: input.ssh ?? FAKE_SSH,
    clock: (): Date => new Date(),
    onChange: (view: NodeView): void => {
      views.push({ view, observedAtMs: Date.now() })
    },
    onEvent: (): void => undefined,
    timings: input.timings ?? SHORT_TIMINGS,
    maxAutomaticAttempts: input.maxAutomaticAttempts
  }
  const connection: RemoteNodeConnection = new RemoteNodeConnection(options)
  runs.push(connection)
  return { connection, views }
}

function lastView({ views }: { readonly views: readonly ObservedView[] }): NodeView {
  const lastObserved: ObservedView | undefined = views.at(-1)
  if (lastObserved === undefined) throw new Error('no view was published')
  return lastObserved.view
}

function publishedStates({ views }: { readonly views: readonly ObservedView[] }): string[] {
  return views.map((observed: ObservedView): string => observed.view.state)
}

/** Views of failed attempts that planned another attempt. */
function plannedRetryViews({ views }: { readonly views: readonly ObservedView[] }): ObservedView[] {
  return views.filter((observed: ObservedView): boolean => observed.view.nextAttemptAt !== null)
}

/** Milliseconds from the moment a view was published to the planned attempt. */
function plannedDelayMs({ observed }: { readonly observed: ObservedView }): number {
  const nextAttemptAt: string | null = observed.view.nextAttemptAt
  if (nextAttemptAt === null) throw new Error('the view plans no retry')
  return Date.parse(nextAttemptAt) - observed.observedAtMs
}

/** Asserts that a planned retry is `expectedMs` away, within the tolerance of the observation. */
function expectDelayNear({ actualMs, expectedMs }: { readonly actualMs: number; readonly expectedMs: number }): void {
  expect(Math.abs(actualMs - expectedMs)).toBeLessThanOrEqual(DELAY_TOLERANCE_MS)
}

/** Returns what `action` threw, so a test can assert on the error object itself. */
function captureThrown({ action }: { readonly action: () => unknown }): unknown {
  try {
    action()
  } catch (thrown: unknown) {
    return thrown
  }
  throw new Error('expected the action to throw')
}

function sleep({ milliseconds }: { readonly milliseconds: number }): Promise<void> {
  return new Promise<void>((resolve: () => void): void => {
    setTimeout(resolve, milliseconds)
  })
}

function readRecordLines({ recordPath }: { readonly recordPath: string }): unknown[] {
  if (!existsSync(recordPath)) return []
  return readFileSync(recordPath, 'utf8')
    .split('\n')
    .filter((line: string): boolean => line !== '')
    .map((line: string): unknown => JSON.parse(line))
}

describe('RemoteNodeConnection with a reachable node (113.a.2.9 §5.2, A8)', () => {
  it('WHEN the node answers the probe THEN it goes from connecting to connected and lists its sessions with the nodeId', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)
    expect(publishedStates(run)).toEqual(['connecting', 'connected'])
    expect(run.connection.sessions()).toEqual([
      expect.objectContaining({
        sessionId: SESSION_ID,
        label: 'Refactor parser',
        nodeId: NODE_ID,
        hidden: false,
        hostedByThisDesktop: false
      })
    ])
  })

  it('WHEN the node is connected THEN its view names the node, its target and when its session list was read', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)
    const view: NodeView = run.connection.view()
    expect(view).toMatchObject({
      nodeId: NODE_ID,
      kind: 'ssh',
      label: 'devbox',
      target: 'ok.test',
      state: 'connected',
      failure: null,
      nextAttemptAt: null
    })
    expect(Date.parse(view.sessionsReadAt ?? '')).not.toBeNaN()
  })

  it('WHEN the node is connected THEN helper() reads the session history through the node', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })
    run.connection.connect()
    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)

    const page = await run.connection.helper().request({
      operation: 'read_session_history',
      payload: { sessionId: SESSION_ID, afterSequence: 3 }
    })

    expect(page).toMatchObject({ sessionId: SESSION_ID, lastSequence: 4 })
  })

  it('WHEN the session list is polled THEN sessionsReadAt advances and a poll alone publishes nothing', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })
    run.connection.connect()
    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)
    const publishedWhenConnected: number = run.views.length
    const readings: Set<string | null> = new Set<string | null>()

    await vi.waitFor((): void => {
      readings.add(run.connection.view().sessionsReadAt)
      expect(readings.size).toBeGreaterThanOrEqual(3)
    }, WAIT_OPTIONS)

    expect(run.views).toHaveLength(publishedWhenConnected)
  })

  it('WHEN the node is not connected THEN helper() throws node_not_connected and sessions() is empty', () => {
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })

    const thrown: unknown = captureThrown({ action: (): unknown => run.connection.helper() })

    expect(run.connection.sessions()).toEqual([])
    expect(thrown).toBeInstanceOf(DesktopBridgeError)
    expect(thrown).toMatchObject({ code: 'node_not_connected', message: 'This node is not connected.' })
  })
})

describe('RemoteNodeConnection failures (113.a.2.9 §5.3, A9)', () => {
  const NON_RETRYING_CASES: readonly {
    readonly name: string
    readonly sshHost: string
    readonly kind: NodeFailureKind
    readonly detail: string
  }[] = [
    {
      name: 'WHEN ssh exits 255 with "Permission denied" THEN the node fails with auth_failed and plans no retry',
      sshHost: 'auth.test',
      kind: 'auth_failed',
      detail: 'Permission denied (publickey).'
    },
    {
      name: 'WHEN ssh exits 255 with "Host key verification failed." THEN the node fails with host_key_rejected and plans no retry',
      sshHost: 'hostkey.test',
      kind: 'host_key_rejected',
      detail: 'Host key verification failed.'
    },
    {
      name: 'WHEN the remote shell exits 127 with "command not found: slo" THEN the node fails with slo_not_found and plans no retry',
      sshHost: 'noslo.test',
      kind: 'slo_not_found',
      detail: 'zsh:1: command not found: slo'
    },
    {
      name: 'WHEN the remote slo has no desktop-helper command THEN the node fails with helper_unsupported and plans no retry',
      sshHost: 'old.test',
      kind: 'helper_unsupported',
      detail: "No such command 'desktop-helper'."
    }
  ]

  it.each(NON_RETRYING_CASES)('$name', async ({ sshHost, kind, detail }) => {
    const run: ConnectionRun = createConnection({ sshHost })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    const failure: NodeFailure | null = lastView(run).failure
    expect(failure).toEqual({ kind, message: NODE_FAILURE_MESSAGES[kind], detail, willRetry: false })
    expect(lastView(run).nextAttemptAt).toBeNull()

    await sleep({ milliseconds: 500 })

    expect(lastView(run).state).toBe('failed')
    expect(plannedRetryViews(run)).toHaveLength(0)
  })

  it('WHEN the ssh executable does not exist THEN the node fails with ssh_unavailable and plans no retry', async () => {
    const run: ConnectionRun = createConnection({
      sshHost: 'ok.test',
      ssh: { executable: '/nonexistent/slo-desktop-ssh', args: [] }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toEqual({
      kind: 'ssh_unavailable',
      message: NODE_FAILURE_MESSAGES.ssh_unavailable,
      detail: 'ssh did not start (ENOENT).',
      willRetry: false
    })
    expect(lastView(run).nextAttemptAt).toBeNull()
    // No retry is planned, so the state stays failed well past the first retry delay.
    await new Promise<void>((resolve) => setTimeout(resolve, 300))
    expect(publishedStates(run)).toEqual(['connecting', 'failed'])
  })

  it('WHEN ssh exits 255 with "Connection refused" THEN the node is unreachable and retries after 100, 200 and 200 ms', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'down.test' })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(plannedRetryViews(run)).toHaveLength(3)
    }, WAIT_OPTIONS)
    const [firstRetry, ...laterRetries] = plannedRetryViews(run)
    expect(firstRetry?.view.failure).toEqual({
      kind: 'unreachable',
      message: NODE_FAILURE_MESSAGES.unreachable,
      detail: 'ssh: connect to host down.test port 22: Connection refused',
      willRetry: true
    })
    expect(firstRetry).toBeDefined()
    if (firstRetry !== undefined) expectDelayNear({ actualMs: plannedDelayMs({ observed: firstRetry }), expectedMs: 100 })
    for (const laterRetry of laterRetries) {
      expectDelayNear({ actualMs: plannedDelayMs({ observed: laterRetry }), expectedMs: 200 })
    }
  })

  it('WHEN an attempt writes more than 4096 characters of stderr THEN only the last characters classify it', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'noisy.test' })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(plannedRetryViews(run)).toHaveLength(1)
    }, WAIT_OPTIONS)
    expect(plannedRetryViews(run)[0]?.view.failure).toEqual({
      kind: 'unreachable',
      message: NODE_FAILURE_MESSAGES.unreachable,
      detail: 'x'.repeat(200),
      willRetry: true
    })
  })

  it('WHEN the probe gets no answer in time THEN the node fails with timeout, retries, and its ssh child is stopped', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'silent.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 300, sessionPollMs: 100, reconnectDelaysMs: [60_000], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toEqual({
      kind: 'timeout',
      message: NODE_FAILURE_MESSAGES.timeout,
      detail: null,
      willRetry: true
    })
    expect(lastView(run).nextAttemptAt).not.toBeNull()
    await vi.waitFor((): void => {
      expect(readRecordLines({ recordPath })).toContainEqual({ helperExitCode: 0 })
    }, WAIT_OPTIONS)
  })

  it('WHEN the connection drops after it held for the stable time THEN the node fails with connection_lost, retries after 100 ms, connects again and resets the delay', async () => {
    // drop.test drops 150 ms after its first answer, so a 20 ms stable time has passed at each drop.
    const run: ConnectionRun = createConnection({
      sshHost: 'drop.test',
      timings: { ...SHORT_TIMINGS, stableConnectionMs: 20 }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(publishedStates(run).filter((state: string): boolean => state === 'connected')).toHaveLength(2)
      expect(plannedRetryViews(run)).toHaveLength(2)
    }, WAIT_OPTIONS)
    const drops: ObservedView[] = plannedRetryViews(run)
    expect(drops[0]?.view.failure).toEqual({
      kind: 'connection_lost',
      message: NODE_FAILURE_MESSAGES.connection_lost,
      detail: DROP_MESSAGE,
      willRetry: true
    })
    for (const drop of drops) {
      expectDelayNear({ actualMs: plannedDelayMs({ observed: drop }), expectedMs: 100 })
    }
  })
})

describe('RemoteNodeConnection connect and disconnect (113.a.2.9 §5.4, A11)', () => {
  it('WHEN connect is called during a planned retry THEN the node connects at once instead of waiting', async () => {
    const run: ConnectionRun = createConnection({
      sshHost: 'down.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [60_000], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })
    run.connection.connect()
    await vi.waitFor((): void => {
      expect(plannedRetryViews(run)).toHaveLength(1)
    }, WAIT_OPTIONS)

    run.connection.connect()

    expect(lastView(run).state).toBe('connecting')
    await vi.waitFor((): void => {
      expect(plannedRetryViews(run)).toHaveLength(2)
    }, WAIT_OPTIONS)
  })

  it('WHEN disconnect is called during a planned retry THEN the node stays disconnected and no later state change is published', async () => {
    const run: ConnectionRun = createConnection({
      sshHost: 'down.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [100], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })
    run.connection.connect()
    await vi.waitFor((): void => {
      expect(plannedRetryViews(run)).toHaveLength(1)
    }, WAIT_OPTIONS)

    await run.connection.disconnect()
    const publishedAtDisconnect: number = run.views.length
    await sleep({ milliseconds: 2 * 100 })

    expect(run.views).toHaveLength(publishedAtDisconnect)
    expect(lastView(run)).toMatchObject({ state: 'disconnected', failure: null, nextAttemptAt: null })
  })

  it('WHEN disconnect is called while connecting THEN the probe answer is ignored and no later state change is published', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })
    run.connection.connect()

    await run.connection.disconnect()
    await sleep({ milliseconds: 2 * 200 })

    expect(publishedStates(run)).toEqual(['connecting', 'disconnected'])
    expect(run.connection.sessions()).toEqual([])
  })
})

describe('RemoteNodeConnection capability probe (113.a.2.11 §5)', () => {
  it('WHEN the remote Slo refuses --desktop-helper-protocol THEN the node fails with helper_unsupported, no helper starts and no retry is planned', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'probe-refused.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [100], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toEqual({
      kind: 'helper_unsupported',
      message: NODE_FAILURE_MESSAGES.helper_unsupported,
      detail: 'Error: No such option: --desktop-helper-protocol',
      willRetry: false
    })
    expect(lastView(run).nextAttemptAt).toBeNull()
    await sleep({ milliseconds: 500 })
    expect(lastView(run).state).toBe('failed')
    expect(publishedStates(run)).toEqual(['connecting', 'failed'])
    expect(startedRoles({ recordPath })).toEqual(['probe'])
  })

  it('WHEN the capability probe gets no exit in time THEN the desktop kills it, the node fails with timeout and no helper starts', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'probe-hang.test',
      timings: { capabilityProbeTimeoutMs: 300, probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [60_000], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toEqual({
      kind: 'timeout',
      message: NODE_FAILURE_MESSAGES.timeout,
      detail: null,
      willRetry: true
    })
    const probePids: number[] = startedPids({ recordPath })
    expect(probePids).toHaveLength(1)
    await vi.waitFor((): void => {
      expect(isProcessAlive({ pid: probePids[0] ?? 0 })).toBe(false)
    }, WAIT_OPTIONS)
    expect(startedRoles({ recordPath })).toEqual(['probe'])
  })

  it('WHEN the probe prints 1 and the helper exits 75 because another helper runs THEN the node fails with helper_already_running and plans no retry', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'busy.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [100], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toEqual({
      kind: 'helper_already_running',
      message: 'A Slo desktop helper is already running on this node.',
      detail: 'slo desktop-helper: another desktop helper is already running (pid 4242)',
      willRetry: false
    })
    expect(lastView(run).nextAttemptAt).toBeNull()
    await sleep({ milliseconds: 500 })
    expect(plannedRetryViews(run)).toHaveLength(0)
    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper'])
  })
})

describe('RemoteNodeConnection runs one child at a time (113.a.2.11 §5, A3)', () => {
  it('WHEN a retry is due while the previous helper is still exiting THEN no two ssh children are alive at once', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'slow-exit.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 300, sessionPollMs: 100, reconnectDelaysMs: [50], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })

    run.connection.connect()

    // The first helper never answers and ignores its stdin closing, so it takes about two seconds to stop.
    // The retry after 50 ms must wait for that exit. The third child is the retry's capability probe.
    await vi.waitFor((): void => {
      expect(startedRoles({ recordPath })).toHaveLength(3)
    }, { timeout: 10_000, interval: 20 })
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
  }, 15_000)

  it('WHEN connect is called after a disconnect while the previous helper is still exiting THEN the new child starts only after that exit', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'slow-exit.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 60_000, sessionPollMs: 100, reconnectDelaysMs: [60_000], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })
    run.connection.connect()
    await vi.waitFor((): void => {
      expect(startedRoles({ recordPath })).toContain('helper')
    }, WAIT_OPTIONS)

    const disconnecting: Promise<void> = run.connection.disconnect()
    run.connection.connect()
    await disconnecting
    // The helper has exited by now, so only the new attempt's capability probe may start, and only after it.
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)

    await vi.waitFor((): void => {
      expect(startedRoles({ recordPath })).toEqual(['probe', 'helper', 'probe'])
    }, { timeout: 10_000, interval: 20 })
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
  }, 15_000)
})

describe('RemoteNodeConnection retry cap (113.a.2.11 §5, A3)', () => {
  it('WHEN the automatic attempts in a row reach the cap THEN the node stays failed with no next attempt, and a manual connect starts a new run', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'down.test',
      timings: { capabilityProbeTimeoutMs: 5_000, probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [20], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run)).toMatchObject({ state: 'failed', nextAttemptAt: null })
    }, { timeout: 10_000, interval: 20 })
    // One attempt from connect, then MAX_AUTOMATIC_ATTEMPTS automatic ones.
    expect(startedRoles({ recordPath })).toHaveLength(1 + MAX_AUTOMATIC_ATTEMPTS)
    expect(plannedRetryViews(run)).toHaveLength(MAX_AUTOMATIC_ATTEMPTS)
    expect(lastView(run).failure).toMatchObject({ kind: 'unreachable', willRetry: false })
    await sleep({ milliseconds: 300 })
    expect(startedRoles({ recordPath })).toHaveLength(1 + MAX_AUTOMATIC_ATTEMPTS)

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(startedRoles({ recordPath })).toHaveLength(2 + MAX_AUTOMATIC_ATTEMPTS)
      expect(lastView(run)).toMatchObject({ state: 'failed', nextAttemptAt: expect.any(String) })
    }, { timeout: 10_000, interval: 20 })
  }, 20_000)

  it('WHEN the node connects and drops again before the stable time, over and over, THEN the attempts still stop at the cap', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    // drop.test connects, then drops 150 ms later. A connect that short must not start a new run of attempts.
    const run: ConnectionRun = createConnection({
      sshHost: 'drop.test',
      timings: { ...SHORT_TIMINGS, reconnectDelaysMs: [20], stableConnectionMs: 60_000, ownStopGraceMs: 10_000, helperReleaseRetryDelayMs: 3_000 }
    })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run)).toMatchObject({ state: 'failed', nextAttemptAt: null })
    }, { timeout: 20_000, interval: 20 })
    const helperStarts = (): number =>
      startedRoles({ recordPath }).filter((role: string): boolean => role === 'helper').length
    expect(helperStarts()).toBe(1 + MAX_AUTOMATIC_ATTEMPTS)
    expect(lastView(run).failure).toMatchObject({ kind: 'connection_lost', willRetry: false })
    await sleep({ milliseconds: 500 })
    expect(helperStarts()).toBe(1 + MAX_AUTOMATIC_ATTEMPTS)
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
  }, 30_000)
})

describe('RemoteNodeConnection under repeated connect and disconnect (113.a.2.11 §5, A3)', () => {
  it('WHEN connect is called many times in a row THEN one probe and one helper start', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })

    for (let call: number = 0; call < 20; call += 1) run.connection.connect()
    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)
    for (let call: number = 0; call < 20; call += 1) run.connection.connect()
    await sleep({ milliseconds: 300 })

    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper'])
  })

  it('WHEN connect and disconnect alternate quickly THEN no two ssh children are alive at once and the last connect wins', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({ sshHost: 'ok.test' })
    const disconnects: Promise<void>[] = []

    for (let round: number = 0; round < 10; round += 1) {
      run.connection.connect()
      disconnects.push(run.connection.disconnect())
    }
    run.connection.connect()
    await Promise.all(disconnects)

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, { timeout: 10_000, interval: 20 })
    await sleep({ milliseconds: 300 })
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
    // Only the first connect found no live child. Every later one waited, and all but the last were cancelled.
    // The first probe may be stopped before the fake ssh records its start, so it is not always in the record.
    const roles: string[] = startedRoles({ recordPath })
    expect(roles.filter((role: string): boolean => role === 'helper')).toHaveLength(1)
    expect(roles.filter((role: string): boolean => role === 'probe').length).toBeLessThanOrEqual(2)
  }, 15_000)

  it('WHEN disconnect is called while a retry waits for the previous helper to exit THEN nothing starts afterwards', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({
      sshHost: 'slow-exit.test',
      timings: { ...SHORT_TIMINGS, probeTimeoutMs: 300, reconnectDelaysMs: [50] }
    })
    run.connection.connect()
    // The helper times out after 300 ms and takes about two seconds to stop. The retry is due 50 ms later and waits.
    await vi.waitFor((): void => {
      expect(publishedStates(run)).toEqual(['connecting', 'failed', 'connecting'])
    }, WAIT_OPTIONS)

    await run.connection.disconnect()
    await sleep({ milliseconds: 500 })

    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper'])
    expect(lastView(run).state).toBe('disconnected')
  }, 15_000)
})

describe('RemoteNodeConnection when the helper cannot take its instance lock (113.a.2.11 §3, exit 73)', () => {
  it('WHEN the helper exits 73 THEN the node fails with helper_lock_unavailable, shows the stderr line and plans no retry', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const run: ConnectionRun = createConnection({ sshHost: 'nolock.test' })

    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toEqual({
      kind: 'helper_lock_unavailable',
      message: 'The Slo desktop helper could not take its instance lock on this node.',
      detail: 'slo desktop-helper: cannot take the instance lock /home/dev/.slo/run/desktop-helper.lock: Permission denied',
      willRetry: false
    })
    expect(lastView(run).nextAttemptAt).toBeNull()
    await sleep({ milliseconds: 500 })
    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper'])
  })
})

describe('RemoteNodeConnection exit 75 right after its own stop (113.a.2.11 §5)', () => {
  const LATE_RELEASE_TIMINGS: RemoteNodeTimings = {
    ...SHORT_TIMINGS,
    ownStopGraceMs: 5_000,
    helperReleaseRetryDelayMs: 600
  }

  /** Connects to late-release.test, whose helper holds its lock for `lingerMs` after its ssh child ended. */
  async function connectToLateReleaseNode({
    lingerMs,
    timings
  }: {
    readonly lingerMs: number
    readonly timings: RemoteNodeTimings
  }): Promise<{ readonly run: ConnectionRun; readonly recordPath: string }> {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    vi.stubEnv('FAKE_SSH_LOCK_FILE', join(recordDirectory, 'helper.lock'))
    vi.stubEnv('FAKE_SSH_LOCK_LINGER_MS', String(lingerMs))
    const run: ConnectionRun = createConnection({ sshHost: 'late-release.test', timings })
    run.connection.connect()
    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)
    return { run, recordPath }
  }

  it('WHEN a reconnect right after a disconnect meets exit 75 THEN one retry is planned after the release delay, and it connects', async () => {
    const { run, recordPath } = await connectToLateReleaseNode({ lingerMs: 400, timings: LATE_RELEASE_TIMINGS })

    await run.connection.disconnect()
    run.connection.connect()

    await vi.waitFor((): void => {
      expect(plannedRetryViews(run)).toHaveLength(1)
    }, WAIT_OPTIONS)
    const planned: ObservedView | undefined = plannedRetryViews(run)[0]
    expect(planned?.view.failure).toMatchObject({ kind: 'helper_already_running', willRetry: true })
    if (planned !== undefined) expectDelayNear({ actualMs: plannedDelayMs({ observed: planned }), expectedMs: 600 })
    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)
    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper', 'probe', 'helper', 'probe', 'helper'])
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
  }, 15_000)

  it('WHEN the retry after its own stop meets exit 75 again THEN the node stays failed and nothing else starts', async () => {
    const { run, recordPath } = await connectToLateReleaseNode({ lingerMs: 60_000, timings: LATE_RELEASE_TIMINGS })

    await run.connection.disconnect()
    run.connection.connect()

    await vi.waitFor((): void => {
      expect(startedRoles({ recordPath })).toHaveLength(6)
      expect(lastView(run)).toMatchObject({ state: 'failed', nextAttemptAt: null })
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toMatchObject({ kind: 'helper_already_running', willRetry: false })
    expect(plannedRetryViews(run)).toHaveLength(1)
    await sleep({ milliseconds: 1_000 })
    expect(startedRoles({ recordPath })).toHaveLength(6)
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
  }, 15_000)

  it('WHEN exit 75 arrives after the grace time since its own stop THEN no retry is planned', async () => {
    const { run, recordPath } = await connectToLateReleaseNode({
      lingerMs: 60_000,
      timings: { ...LATE_RELEASE_TIMINGS, ownStopGraceMs: 100 }
    })

    await run.connection.disconnect()
    await sleep({ milliseconds: 300 })
    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toMatchObject({ kind: 'helper_already_running', willRetry: false })
    expect(lastView(run).nextAttemptAt).toBeNull()
    await sleep({ milliseconds: 800 })
    expect(plannedRetryViews(run)).toHaveLength(0)
    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper', 'probe', 'helper'])
  }, 15_000)

  it('WHEN the cap is already reached THEN exit 75 right after its own stop plans no retry', async () => {
    const recordPath: string = join(recordDirectory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    vi.stubEnv('FAKE_SSH_LOCK_FILE', join(recordDirectory, 'helper.lock'))
    vi.stubEnv('FAKE_SSH_LOCK_LINGER_MS', '60000')
    const run: ConnectionRun = createConnection({
      sshHost: 'late-release.test',
      timings: LATE_RELEASE_TIMINGS,
      maxAutomaticAttempts: 0
    })
    run.connection.connect()
    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('connected')
    }, WAIT_OPTIONS)

    await run.connection.disconnect()
    run.connection.connect()

    await vi.waitFor((): void => {
      expect(lastView(run).state).toBe('failed')
    }, WAIT_OPTIONS)
    expect(lastView(run).failure).toMatchObject({ kind: 'helper_already_running', willRetry: false })
    expect(lastView(run).nextAttemptAt).toBeNull()
    await sleep({ milliseconds: 1_000 })
    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper', 'probe', 'helper'])
  }, 15_000)
})
