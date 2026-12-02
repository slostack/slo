import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import { CatalogDatabase } from '../src/main/catalog/catalogDatabase'
import { registerNodeIpc } from '../src/main/ipc/registerNodeIpc'
import { SloHelperProcess } from '../src/main/helper/sloHelperProcess'
import { NodeDirectory } from '../src/main/nodes/nodeDirectory'
import { RemoteNodeCatalog } from '../src/main/nodes/remoteNodeCatalog'
import type { RemoteNodeTimings } from '../src/main/nodes/remoteNodeConnection'
import type { ProcessCommand } from '../src/main/process/lineProcess'
import {
  IpcChannel,
  LOCAL_NODE_ID,
  type AddRemoteNodeInput,
  type BridgeResult,
  type NodeView
} from '../src/shared/contract'

/**
 * 113.a.2.9 §11.3 and §11.5: the node channels answer through `answerBridgeRequest`. Electron is faked at its
 * module boundary; the handlers, the directory, the catalog and `desktop.db` are real, and so are the
 * child processes of the remote nodes (`fake-ssh.mjs`).
 */

const electronFake = vi.hoisted(() => ({
  handlers: new Map<string, unknown>()
}))

vi.mock('electron', () => ({
  ipcMain: {
    handle: (channel: string, handler: unknown): void => void electronFake.handlers.set(channel, handler),
    removeHandler: (channel: string): void => void electronFake.handlers.delete(channel)
  }
}))

const FAKE_SSH: ProcessCommand = { executable: process.execPath, args: [fileURLToPath(new URL('./fixtures/fake-ssh.mjs', import.meta.url))] }
const FAKE_HELPER_PATH: string = fileURLToPath(new URL('./fixtures/fake-helper.mjs', import.meta.url))
const UNKNOWN_NODE_ID: string = '7d1e2f30-4a5b-4c6d-8e7f-9a0b1c2d3e4f'
const CREATED_AT: Date = new Date('2026-11-29T10:00:00.000Z')
const SHORT_TIMINGS: RemoteNodeTimings = {
  capabilityProbeTimeoutMs: 5_000,
  probeTimeoutMs: 1_500,
  sessionPollMs: 100,
  reconnectDelaysMs: [100, 200],
  stableConnectionMs: 60_000,
  ownStopGraceMs: 10_000,
  helperReleaseRetryDelayMs: 3_000
}
const MAIN_FRAME = { routingId: 1, processId: 100 }

type Handler = (event: IpcMainInvokeEvent, payload?: unknown) => Promise<BridgeResult<unknown>>

let directory: string = ''
let database: CatalogDatabase | null = null
let nodes: NodeDirectory | null = null
let localHelper: SloHelperProcess | null = null
let window: BrowserWindow | null = null

beforeEach(() => {
  directory = mkdtempSync(join(tmpdir(), 'slo-node-ipc-'))
  database = CatalogDatabase.open({ filePath: join(directory, 'desktop.db') })
  localHelper = new SloHelperProcess({
    command: { executable: process.execPath, args: [FAKE_HELPER_PATH, 'answer'] },
    onEvent: (): void => undefined,
    onExit: (): void => undefined
  })
  nodes = new NodeDirectory({
    catalog: new RemoteNodeCatalog({ database, clock: (): Date => CREATED_AT }),
    localHelper: (): SloHelperProcess => localHelper as SloHelperProcess,
    localStatus: () => 'connected',
    ssh: FAKE_SSH,
    clock: (): Date => new Date(),
    onNodeStatus: (): void => undefined,
    onHelperEvent: (): void => undefined,
    timings: SHORT_TIMINGS
  })
  window = { webContents: { mainFrame: MAIN_FRAME, on: vi.fn() } } as unknown as BrowserWindow
})

afterEach(async () => {
  electronFake.handlers.clear()
  await nodes?.closeAll()
  await localHelper?.stop()
  database?.close()
  rmSync(directory, { recursive: true, force: true })
  nodes = null
  localHelper = null
  database = null
  window = null
})

function registerHandlers(): () => void {
  return registerNodeIpc({ window: window as BrowserWindow, nodes: nodes as NodeDirectory })
}

/** Calls a registered channel. `fromFrame` replaces the sender's frame, to test a request from another frame. */
async function invoke({
  channel,
  payload,
  fromFrame = MAIN_FRAME
}: {
  readonly channel: string
  readonly payload?: unknown
  readonly fromFrame?: { readonly routingId: number; readonly processId: number }
}): Promise<BridgeResult<unknown>> {
  const handler: Handler | undefined = electronFake.handlers.get(channel) as Handler | undefined
  if (handler === undefined) throw new Error(`No handler registered for ${channel}.`)
  const event = { sender: (window as BrowserWindow).webContents, senderFrame: { ...fromFrame } } as unknown as IpcMainInvokeEvent
  return handler(event, payload)
}

function buildAddInput(overrides: Partial<AddRemoteNodeInput> = {}): AddRemoteNodeInput {
  return { label: 'devbox', sshHost: 'down.test', sshPort: null, sshUser: null, identityFile: null, sloPath: null, ...overrides }
}

describe('registerNodeIpc listNodes (113.a.2.9 §11.3)', () => {
  it('WHEN the window lists nodes THEN it gets the local node first', async () => {
    registerHandlers()

    const result = await invoke({ channel: IpcChannel.listNodes })

    expect(result).toMatchObject({ ok: true, value: [expect.objectContaining({ nodeId: LOCAL_NODE_ID, kind: 'local' })] })
  })
})

describe('registerNodeIpc addRemoteNode (113.a.2.9 §5.2, §11.2)', () => {
  it('WHEN a valid address is added THEN the answer is the node in state connecting and the node is saved', async () => {
    registerHandlers()

    const result = await invoke({ channel: IpcChannel.addRemoteNode, payload: buildAddInput({ label: 'devbox', sshHost: 'silent.test' }) })

    expect(result).toMatchObject({
      ok: true,
      value: { kind: 'ssh', label: 'devbox', target: 'silent.test', state: 'connecting', failure: null }
    })
    expect(database?.listRemoteNodeRows()).toEqual([expect.objectContaining({ sshHost: 'silent.test' })])
  })

  it('WHEN an address with an unsafe slo path is sent THEN it is refused with invalid_request and nothing is saved (A2)', async () => {
    registerHandlers()

    const result = await invoke({ channel: IpcChannel.addRemoteNode, payload: buildAddInput({ sloPath: 'slo;id' }) })

    expect(result).toEqual({ ok: false, error: { code: 'invalid_request', message: 'The request does not match the bridge contract.' } })
    expect(database?.listRemoteNodeRows()).toEqual([])
  })

  it('WHEN a request comes from another frame THEN it is refused with invalid_sender and nothing is saved', async () => {
    registerHandlers()

    const result = await invoke({
      channel: IpcChannel.addRemoteNode,
      payload: buildAddInput(),
      fromFrame: { routingId: 9, processId: 9 }
    })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_sender' } })
    expect(database?.listRemoteNodeRows()).toEqual([])
  })
})

describe('registerNodeIpc remove, connect and disconnect (113.a.2.9 §11.2, A2)', () => {
  it('WHEN the local node is named for remove THEN it is refused with invalid_request, because only remote nodes can be removed (A2)', async () => {
    registerHandlers()

    const result = await invoke({ channel: IpcChannel.removeRemoteNode, payload: { nodeId: LOCAL_NODE_ID } })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
  })

  it('WHEN an unknown remote node is named for remove THEN it is refused with node_not_found', async () => {
    registerHandlers()

    const result = await invoke({ channel: IpcChannel.removeRemoteNode, payload: { nodeId: UNKNOWN_NODE_ID } })

    expect(result).toEqual({ ok: false, error: { code: 'node_not_found', message: 'This node is not in the list.' } })
  })

  it('WHEN a saved node is disconnected THEN the answer is null and the node is disconnected', async () => {
    registerHandlers()
    const added = nodes?.addRemoteNode(buildAddInput({ sshHost: 'silent.test' })) as NodeView

    const result = await invoke({ channel: IpcChannel.disconnectRemoteNode, payload: { nodeId: added.nodeId } })

    expect(result).toEqual({ ok: true, value: null })
    expect(nodes?.listNodes().find((view: NodeView): boolean => view.nodeId === added.nodeId)?.state).toBe('disconnected')
  })

  it('WHEN a saved node is connected THEN the answer is null', async () => {
    registerHandlers()
    const added = nodes?.addRemoteNode(buildAddInput({ sshHost: 'silent.test' })) as NodeView
    await invoke({ channel: IpcChannel.disconnectRemoteNode, payload: { nodeId: added.nodeId } })

    const result = await invoke({ channel: IpcChannel.connectRemoteNode, payload: { nodeId: added.nodeId } })

    expect(result).toEqual({ ok: true, value: null })
  })
})

describe('registerNodeIpc disposer (113.a.2.9 §11.3)', () => {
  it('WHEN the window closes THEN the disposer removes all five node channels', () => {
    const dispose: () => void = registerHandlers()
    expect([...electronFake.handlers.keys()].sort()).toEqual(
      [
        IpcChannel.listNodes,
        IpcChannel.addRemoteNode,
        IpcChannel.removeRemoteNode,
        IpcChannel.connectRemoteNode,
        IpcChannel.disconnectRemoteNode
      ].sort()
    )

    dispose()

    expect([...electronFake.handlers.keys()]).toEqual([])
  })
})
