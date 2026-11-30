import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CatalogDatabase } from '../src/main/catalog/catalogDatabase'
import type { HelperEventFrame } from '../src/main/helper/helperContract'
import { SloHelperProcess } from '../src/main/helper/sloHelperProcess'
import { NodeDirectory, type NodeDirectoryOptions } from '../src/main/nodes/nodeDirectory'
import { classifyLocalHelperExit } from '../src/main/nodes/nodeFailure'
import { RemoteNodeCatalog } from '../src/main/nodes/remoteNodeCatalog'
import type { RemoteNodeTimings } from '../src/main/nodes/remoteNodeConnection'
import type { ProcessCommand } from '../src/main/process/lineProcess'
import {
  DesktopBridgeError,
  LOCAL_NODE_ID,
  type AddRemoteNodeInput,
  type HelperStatus,
  type NodeFailure,
  type NodeView,
  type SidebarSession
} from '../src/shared/contract'
import { maxConcurrentSshChildren, startedRoles } from './fixtures/sshChildRecords'

/**
 * 113.a.2.9 §11.3 and §11.5: the directory runs real children. `fake-ssh.mjs` stands in for ssh and runs
 * `fake-helper.mjs` for the scenario named by the host; the local helper is a real `SloHelperProcess`.
 * The catalog is a real `desktop.db` in a temp folder.
 */

const FAKE_SSH_PATH: string = fileURLToPath(new URL('./fixtures/fake-ssh.mjs', import.meta.url))
const FAKE_HELPER_PATH: string = fileURLToPath(new URL('./fixtures/fake-helper.mjs', import.meta.url))
const FAKE_SSH: ProcessCommand = { executable: process.execPath, args: [FAKE_SSH_PATH] }
const SESSION_ID: string = '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f'
const UNKNOWN_NODE_ID: string = '7d1e2f30-4a5b-4c6d-8e7f-9a0b1c2d3e4f'
const CREATED_AT: Date = new Date('2026-11-29T10:00:00.000Z')
/** Short probes and retries, so every scenario finishes in about a second. */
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

interface StatusRecord {
  readonly view: NodeView
}

interface DirectoryRun {
  readonly directory: NodeDirectory
  readonly statuses: StatusRecord[]
  readonly events: HelperEventFrame[]
}

let directory: string = ''
const databases: CatalogDatabase[] = []
const directories: NodeDirectory[] = []
const localHelpers: SloHelperProcess[] = []

beforeEach(() => {
  directory = mkdtempSync(join(tmpdir(), 'slo-node-directory-'))
})

afterEach(async () => {
  vi.unstubAllEnvs()
  await Promise.all(directories.splice(0).map((nodes: NodeDirectory) => nodes.closeAll()))
  await Promise.all(localHelpers.splice(0).map((helper: SloHelperProcess) => helper.stop()))
  databases.splice(0).forEach((database: CatalogDatabase) => database.close())
  rmSync(directory, { recursive: true, force: true })
})

/** Opens the desktop.db of this test (or of an earlier run of the same test) and returns the node catalog over it. */
function openRemoteNodeCatalog({ filePath }: { readonly filePath: string }): RemoteNodeCatalog {
  const database: CatalogDatabase = CatalogDatabase.open({ filePath })
  databases.push(database)
  return new RemoteNodeCatalog({ database, clock: (): Date => CREATED_AT })
}

function buildLocalHelper(scenario: string): SloHelperProcess {
  const helper: SloHelperProcess = new SloHelperProcess({
    command: { executable: process.execPath, args: [FAKE_HELPER_PATH, scenario] },
    onEvent: (): void => undefined,
    onExit: (): void => undefined
  })
  localHelpers.push(helper)
  return helper
}

function buildDirectory({
  catalog,
  localHelper,
  localStatus = 'connected',
  localFailure
}: {
  readonly catalog: RemoteNodeCatalog
  readonly localHelper: SloHelperProcess
  readonly localStatus?: HelperStatus
  readonly localFailure?: () => NodeFailure
}): DirectoryRun {
  const statuses: StatusRecord[] = []
  const events: HelperEventFrame[] = []
  const options: NodeDirectoryOptions = {
    catalog,
    localHelper: (): SloHelperProcess => localHelper,
    localStatus: (): HelperStatus => localStatus,
    localFailure,
    ssh: FAKE_SSH,
    clock: (): Date => new Date(),
    onNodeStatus: (view: NodeView): void => {
      statuses.push({ view })
    },
    onHelperEvent: (frame: HelperEventFrame): void => {
      events.push(frame)
    },
    timings: SHORT_TIMINGS
  }
  const nodes: NodeDirectory = new NodeDirectory(options)
  directories.push(nodes)
  return { directory: nodes, statuses, events }
}

function buildAddInput(overrides: Partial<AddRemoteNodeInput> = {}): AddRemoteNodeInput {
  return {
    label: 'devbox',
    sshHost: 'ok.test',
    sshPort: null,
    sshUser: null,
    identityFile: null,
    sloPath: null,
    ...overrides
  }
}

function readRecordLines({ recordPath }: { readonly recordPath: string }): unknown[] {
  if (!existsSync(recordPath)) return []
  return readFileSync(recordPath, 'utf8')
    .split('\n')
    .filter((line: string): boolean => line !== '')
    .map((line: string): unknown => JSON.parse(line))
}

function statesOf({ statuses }: { readonly statuses: readonly StatusRecord[] }): string[] {
  return statuses.map((record: StatusRecord): string => record.view.state)
}

/** Runs the action and returns what it threw, so a test can assert the bridge code. */
function captureThrown({ action }: { readonly action: () => unknown }): unknown {
  try {
    action()
  } catch (error: unknown) {
    return error
  }
  throw new Error('Expected the action to throw.')
}

describe('NodeDirectory adding and connecting nodes (113.a.2.9 §5.2, A8, A9)', () => {
  it('WHEN a node that answers its probe is added THEN it goes connecting, then connected, and its sessions carry its nodeId', async () => {
    const { directory: nodes, statuses } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })

    const added: NodeView = nodes.addRemoteNode(buildAddInput({ sshHost: 'ok.test' }))

    expect(added.state).toBe('connecting')
    await vi.waitFor((): void => {
      expect(nodes.listNodes().find((view: NodeView): boolean => view.nodeId === added.nodeId)?.state).toBe('connected')
    }, WAIT_OPTIONS)
    expect(statuses.map((record: StatusRecord): string => record.view.nodeId)).toEqual([added.nodeId, added.nodeId])
    expect(statesOf({ statuses })).toEqual(['connecting', 'connected'])
    expect(nodes.remoteSessions()).toEqual([
      expect.objectContaining({ sessionId: SESSION_ID, nodeId: added.nodeId, hostedByThisDesktop: false })
    ])
  })

  it('WHEN the node refuses the login THEN it fails with auth_failed, does not retry and lists no sessions', async () => {
    const { directory: nodes, statuses } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })

    const added: NodeView = nodes.addRemoteNode(buildAddInput({ label: 'locked', sshHost: 'auth.test' }))

    await vi.waitFor((): void => {
      expect(statesOf({ statuses })).toContain('failed')
    }, WAIT_OPTIONS)
    const failedView: NodeView | undefined = statuses.at(-1)?.view
    expect(failedView).toMatchObject({
      nodeId: added.nodeId,
      state: 'failed',
      failure: { kind: 'auth_failed', willRetry: false },
      nextAttemptAt: null
    })
    expect(nodes.remoteSessions()).toEqual([])
  })

  it('WHEN a node is added with a target that is already saved THEN node_already_added is thrown and no second connection starts', () => {
    const { directory: nodes } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })
    nodes.addRemoteNode(buildAddInput({ sshHost: 'down.test' }))

    const thrown: unknown = captureThrown({
      action: (): unknown => nodes.addRemoteNode(buildAddInput({ label: 'again', sshHost: 'DOWN.test' }))
    })

    expect(thrown).toMatchObject({ code: 'node_already_added' })
    expect(nodes.listNodes()).toHaveLength(2)
  })
})

describe('NodeDirectory routing (113.a.2.9 §6, A15)', () => {
  it('WHEN the local node is asked for its helper THEN the local helper answers requests', async () => {
    const localHelper: SloHelperProcess = buildLocalHelper('answer')
    localHelper.start()
    const { directory: nodes } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper
    })

    expect(nodes.helperFor({ nodeId: LOCAL_NODE_ID })).toBe(localHelper)
    await expect(nodes.helperFor({ nodeId: LOCAL_NODE_ID }).request({ operation: 'list_sessions', payload: {} })).resolves.toEqual([
      expect.objectContaining({ sessionId: SESSION_ID })
    ])
  })

  it('WHEN a connected node is asked for its helper THEN its helper answers, and a follow update from it reaches the window callback', async () => {
    const { directory: nodes, events } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })
    const added: NodeView = nodes.addRemoteNode(buildAddInput({ sshHost: 'ok.test' }))
    await vi.waitFor((): void => {
      expect(nodes.listNodes().find((view: NodeView): boolean => view.nodeId === added.nodeId)?.state).toBe('connected')
    }, WAIT_OPTIONS)

    const follow = await nodes
      .helperFor({ nodeId: added.nodeId })
      .request({ operation: 'follow_session_history', payload: { sessionId: SESSION_ID, afterSequence: 0 } })

    expect(follow.subscriptionId).toEqual(expect.any(String))
    await vi.waitFor((): void => {
      expect(events).toEqual([expect.objectContaining({ kind: 'history' })])
    }, WAIT_OPTIONS)
  })

  it('WHEN an unknown node is asked for its helper THEN the directory refuses with node_not_found', () => {
    const { directory: nodes } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })

    const thrown: unknown = captureThrown({ action: (): unknown => nodes.helperFor({ nodeId: UNKNOWN_NODE_ID }) })

    expect(thrown).toMatchObject({ code: 'node_not_found' })
  })

  it('WHEN a node that is not connected is asked for its helper THEN the directory refuses with node_not_connected', async () => {
    const { directory: nodes, statuses } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })
    const added: NodeView = nodes.addRemoteNode(buildAddInput({ label: 'locked', sshHost: 'auth.test' }))
    await vi.waitFor((): void => {
      expect(statesOf({ statuses })).toContain('failed')
    }, WAIT_OPTIONS)

    const thrown: unknown = captureThrown({ action: (): unknown => nodes.helperFor({ nodeId: added.nodeId }) })

    expect(thrown).toBeInstanceOf(DesktopBridgeError)
    expect(thrown).toMatchObject({ code: 'node_not_connected', message: 'This node is not connected.' })
  })

  it('WHEN connect or disconnect names an unknown node THEN the directory refuses with node_not_found', async () => {
    const { directory: nodes } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })

    expect(captureThrown({ action: (): unknown => nodes.connectRemoteNode({ nodeId: UNKNOWN_NODE_ID }) })).toMatchObject({
      code: 'node_not_found'
    })
    await expect(nodes.disconnectRemoteNode({ nodeId: UNKNOWN_NODE_ID })).rejects.toMatchObject({ code: 'node_not_found' })
  })
})

describe('NodeDirectory listing (113.a.2.9 §5.5, §11.3)', () => {
  it('WHEN nodes are listed THEN the local node comes first and the remote nodes follow by label', () => {
    const { directory: nodes } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer'),
      localStatus: 'offline'
    })
    nodes.addRemoteNode(buildAddInput({ label: 'zeta', sshHost: 'down.test' }))
    nodes.addRemoteNode(buildAddInput({ label: 'Alpha', sshHost: 'auth.test' }))

    expect(nodes.listNodes().map((view: NodeView): string => view.label)).toEqual(['Local', 'Alpha', 'zeta'])
  })

  it('WHEN the local helper is stopped THEN the local node is failed with the Reconnect message, and connected again when the helper runs', () => {
    const localStatusRef: { status: HelperStatus } = { status: 'offline' }
    const nodes: NodeDirectory = new NodeDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: (): SloHelperProcess => buildLocalHelper('answer'),
      localStatus: (): HelperStatus => localStatusRef.status,
      ssh: FAKE_SSH,
      clock: (): Date => new Date(),
      onNodeStatus: (): void => undefined,
      onHelperEvent: (): void => undefined,
      timings: SHORT_TIMINGS
    })
    directories.push(nodes)

    expect(nodes.localView()).toEqual({
      nodeId: LOCAL_NODE_ID,
      kind: 'local',
      label: 'Local',
      target: null,
      state: 'failed',
      failure: {
        kind: 'connection_lost',
        message: 'The Slo helper stopped. Use Reconnect.',
        detail: null,
        willRetry: false
      },
      nextAttemptAt: null,
      sessionsReadAt: null
    })

    localStatusRef.status = 'connected'

    expect(nodes.localView()).toMatchObject({ state: 'connected', failure: null })
  })
})

describe('NodeDirectory removing nodes (113.a.2.9 A4)', () => {
  it('WHEN a connected node is removed THEN its row is deleted and its ssh child has exited', async () => {
    const recordPath: string = join(directory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const catalog: RemoteNodeCatalog = openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') })
    const { directory: nodes, statuses } = buildDirectory({ catalog, localHelper: buildLocalHelper('answer') })
    const added: NodeView = nodes.addRemoteNode(buildAddInput({ sshHost: 'ok.test' }))
    await vi.waitFor((): void => {
      expect(statesOf({ statuses })).toContain('connected')
    }, WAIT_OPTIONS)

    await nodes.removeRemoteNode({ nodeId: added.nodeId })

    expect(catalog.list()).toEqual([])
    expect(nodes.listNodes().map((view: NodeView): string => view.nodeId)).toEqual([LOCAL_NODE_ID])
    await vi.waitFor((): void => {
      expect(readRecordLines({ recordPath })).toContainEqual({ helperExitCode: 0 })
    }, WAIT_OPTIONS)
  })

  it('WHEN an unknown node is removed THEN the directory refuses with node_not_found', async () => {
    const { directory: nodes } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })

    await expect(nodes.removeRemoteNode({ nodeId: UNKNOWN_NODE_ID })).rejects.toMatchObject({ code: 'node_not_found' })
  })
})

describe('NodeDirectory across launches (113.a.2.9 §5.2 item 4, A12)', () => {
  it('WHEN the app starts again with a saved node THEN connectSavedNodes connects it', async () => {
    const filePath: string = join(directory, 'desktop.db')
    const first = buildDirectory({ catalog: openRemoteNodeCatalog({ filePath }), localHelper: buildLocalHelper('answer') })
    const added: NodeView = first.directory.addRemoteNode(buildAddInput({ sshHost: 'ok.test' }))
    await vi.waitFor((): void => {
      expect(first.statuses.at(-1)?.view.state).toBe('connected')
    }, WAIT_OPTIONS)
    await first.directory.closeAll()

    const second = buildDirectory({ catalog: openRemoteNodeCatalog({ filePath }), localHelper: buildLocalHelper('answer') })
    second.directory.connectSavedNodes()

    await vi.waitFor((): void => {
      expect(second.directory.listNodes().find((view: NodeView): boolean => view.nodeId === added.nodeId)?.state).toBe('connected')
    }, WAIT_OPTIONS)
  })
})

describe('NodeDirectory closing (113.a.2.9 §8, A12)', () => {
  it('WHEN the directory closes THEN every remote child has exited and the nodes are disconnected', async () => {
    const recordPath: string = join(directory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const { directory: nodes, statuses } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })
    nodes.addRemoteNode(buildAddInput({ sshHost: 'ok.test' }))
    await vi.waitFor((): void => {
      expect(statesOf({ statuses })).toContain('connected')
    }, WAIT_OPTIONS)

    await nodes.closeAll()

    expect(readRecordLines({ recordPath })).toContainEqual({ helperExitCode: 0 })
    expect(nodes.listNodes()[1]?.state).toBe('disconnected')
  })
})

describe('NodeDirectory keeps one connection per node (113.a.2.11 §5)', () => {
  it('WHEN connect and list repeat on a connected node THEN the list holds one view for it and its children start once', async () => {
    const recordPath: string = join(directory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const { directory: nodes, statuses } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })
    const added: NodeView = nodes.addRemoteNode(buildAddInput({ sshHost: 'ok.test' }))
    await vi.waitFor((): void => {
      expect(statesOf({ statuses })).toContain('connected')
    }, WAIT_OPTIONS)

    for (let attempt: number = 0; attempt < 3; attempt += 1) {
      nodes.connectRemoteNode({ nodeId: added.nodeId })
      nodes.listNodes()
    }

    expect(nodes.listNodes().filter((view: NodeView): boolean => view.nodeId === added.nodeId)).toHaveLength(1)
    expect(nodes.listNodes()).toHaveLength(2)
    expect(startedRoles({ recordPath })).toEqual(['probe', 'helper'])
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
  })

  it('WHEN a node is disconnected and connected again THEN the list still holds one view for it and one child runs at a time', async () => {
    const recordPath: string = join(directory, 'ssh-record.jsonl')
    vi.stubEnv('FAKE_SSH_RECORD', recordPath)
    const { directory: nodes, statuses } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer')
    })
    const added: NodeView = nodes.addRemoteNode(buildAddInput({ sshHost: 'ok.test' }))
    await vi.waitFor((): void => {
      expect(statesOf({ statuses })).toContain('connected')
    }, WAIT_OPTIONS)

    await nodes.disconnectRemoteNode({ nodeId: added.nodeId })
    nodes.connectRemoteNode({ nodeId: added.nodeId })
    await vi.waitFor((): void => {
      expect(nodes.listNodes().find((view: NodeView): boolean => view.nodeId === added.nodeId)?.state).toBe('connected')
    }, WAIT_OPTIONS)

    expect(nodes.listNodes().filter((view: NodeView): boolean => view.nodeId === added.nodeId)).toHaveLength(1)
    expect(maxConcurrentSshChildren({ recordPath })).toBe(1)
  })
})

describe('NodeDirectory local node when its helper exits 75 (113.a.2.11 §5)', () => {
  it('WHEN the local helper stopped with exit 75 THEN the local node fails with helper_already_running and plans no retry', () => {
    const { directory: nodes } = buildDirectory({
      catalog: openRemoteNodeCatalog({ filePath: join(directory, 'desktop.db') }),
      localHelper: buildLocalHelper('answer'),
      localStatus: 'offline',
      localFailure: (): NodeFailure => classifyLocalHelperExit({ exitCode: 75, stderrTail: '' })
    })

    expect(nodes.localView()).toMatchObject({
      nodeId: LOCAL_NODE_ID,
      state: 'failed',
      failure: {
        kind: 'helper_already_running',
        message: 'A Slo desktop helper is already running on this node.',
        detail: null,
        willRetry: false
      },
      nextAttemptAt: null
    })
  })
})
