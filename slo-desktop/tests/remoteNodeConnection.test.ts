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

/** Real child processes: `fake-ssh.mjs` stands in for ssh and runs `fake-helper.mjs` for the scenario (§11.5). */
const FAKE_SSH_PATH: string = fileURLToPath(new URL('./fixtures/fake-ssh.mjs', import.meta.url))
const FAKE_SSH: ProcessCommand = { executable: process.execPath, args: [FAKE_SSH_PATH] }
const NODE_ID: string = '4b7e0c52-7d6e-4a8f-9d3e-1c2b3a4f5e60'
const SESSION_ID: string = '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f'
const DROP_MESSAGE: string = 'Connection to drop.test closed by remote host.'
/** Two probes and polls per second, and short retries, so the scenarios finish in about a second. */
const SHORT_TIMINGS: RemoteNodeTimings = { probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [100, 200] }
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
    timings: input.timings ?? SHORT_TIMINGS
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
      timings: { probeTimeoutMs: 300, sessionPollMs: 100, reconnectDelaysMs: [60_000] }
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

  it('WHEN the connection drops after it was connected THEN the node fails with connection_lost, retries after 100 ms, connects again and resets the delay', async () => {
    const run: ConnectionRun = createConnection({ sshHost: 'drop.test' })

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
      timings: { probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [60_000] }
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
      timings: { probeTimeoutMs: 1_500, sessionPollMs: 100, reconnectDelaysMs: [100] }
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
