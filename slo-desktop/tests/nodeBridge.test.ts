import { afterEach, describe, expect, it, vi } from 'vitest'
import type { IpcRendererEvent } from 'electron'
import { createDesktopBridge } from '../src/renderer/src/app/desktopBridge'
import {
  DesktopBridgeError,
  IpcChannel,
  type AddRemoteNodeInput,
  type BridgeResult,
  type NodeView,
  type SloDesktopPreloadBridge
} from '../src/shared/contract'

/**
 * 113.a.2.9 §6 and §11.5: the node channels cross preload -> IPC -> main. Electron is faked at its
 * boundary; the real preload module, its zod parsing and the renderer unwrapping run.
 */

const electronFake = vi.hoisted(() => ({
  invoke: vi.fn(),
  on: vi.fn(),
  removeListener: vi.fn(),
  exposed: {} as Record<string, unknown>
}))

vi.mock('electron', () => ({
  ipcRenderer: {
    invoke: electronFake.invoke,
    on: electronFake.on,
    removeListener: electronFake.removeListener
  },
  contextBridge: { exposeInMainWorld: (name: string, api: unknown): void => void (electronFake.exposed[name] = api) }
}))

const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'

const LOCAL_NODE_VIEW: NodeView = {
  nodeId: 'local',
  kind: 'local',
  label: 'Local',
  target: null,
  state: 'connected',
  failure: null,
  nextAttemptAt: null,
  sessionsReadAt: '2026-11-28T10:00:00.000Z'
}

const CONNECTING_NODE_VIEW: NodeView = {
  nodeId: REMOTE_NODE_ID,
  kind: 'ssh',
  label: 'devbox',
  target: 'sid@devbox:2222',
  state: 'connecting',
  failure: null,
  nextAttemptAt: null,
  sessionsReadAt: null
}

const ADD_INPUT: AddRemoteNodeInput = {
  label: 'devbox',
  sshHost: 'devbox',
  sshPort: 2222,
  sshUser: 'sid',
  identityFile: null,
  sloPath: null
}

/** The preload runs once per test file; the exposed object is what the renderer receives. */
async function loadPreload(): Promise<SloDesktopPreloadBridge> {
  await import('../src/preload/index')
  return electronFake.exposed.sloDesktop as SloDesktopPreloadBridge
}

/** The handler the preload registered on `ipcRenderer.on` for a channel. */
function subscribedHandler({ channel }: { readonly channel: string }): (event: IpcRendererEvent, payload: unknown) => void {
  const registration: unknown[] | undefined = electronFake.on.mock.calls.find(
    (call: unknown[]): boolean => call[0] === channel
  )
  if (registration === undefined) throw new Error(`No handler subscribed to ${channel}`)
  return registration[1] as (event: IpcRendererEvent, payload: unknown) => void
}

/** The three node actions that take a remote node id and answer with no value. */
const REMOTE_NODE_ACTIONS: readonly {
  readonly method: 'removeRemoteNode' | 'connectRemoteNode' | 'disconnectRemoteNode'
  readonly channel: string
}[] = [
  { method: 'removeRemoteNode', channel: IpcChannel.removeRemoteNode },
  { method: 'connectRemoteNode', channel: IpcChannel.connectRemoteNode },
  { method: 'disconnectRemoteNode', channel: IpcChannel.disconnectRemoteNode }
]

afterEach(() => {
  electronFake.invoke.mockReset()
  electronFake.on.mockReset()
  electronFake.removeListener.mockReset()
})

describe('preload node channels', () => {
  it('WHEN listNodes succeeds THEN the preload answers the node list it parsed', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    electronFake.invoke.mockResolvedValue({ ok: true, value: [LOCAL_NODE_VIEW] })

    const result = await preload.listNodes()

    expect(electronFake.invoke).toHaveBeenCalledWith(IpcChannel.listNodes, undefined)
    expect(result).toEqual({ ok: true, value: [LOCAL_NODE_VIEW] })
  })

  it('WHEN main answers listNodes with a node the schema refuses THEN the preload answers internal_error', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    electronFake.invoke.mockResolvedValue({ ok: true, value: [{ nodeId: 'remote' }] })

    const result = await preload.listNodes()

    expect(result).toMatchObject({ ok: false, error: { code: 'internal_error' } })
  })

  it('WHEN addRemoteNode succeeds THEN the preload answers the first node view and sends the address', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    electronFake.invoke.mockResolvedValue({ ok: true, value: CONNECTING_NODE_VIEW })

    const result = await preload.addRemoteNode(ADD_INPUT)

    expect(electronFake.invoke).toHaveBeenCalledWith(IpcChannel.addRemoteNode, ADD_INPUT)
    expect(result).toEqual({ ok: true, value: CONNECTING_NODE_VIEW })
  })

  it('WHEN addRemoteNode is refused THEN the preload passes the failure envelope through with its code', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    electronFake.invoke.mockResolvedValue({
      ok: false,
      error: { code: 'node_already_added', message: 'This node is already in the list.' }
    })

    const result = await preload.addRemoteNode(ADD_INPUT)

    expect(result).toEqual({
      ok: false,
      error: { code: 'node_already_added', message: 'This node is already in the list.' }
    })
  })

  it.each(REMOTE_NODE_ACTIONS)(
    'WHEN $method succeeds THEN the preload resolves an undefined-valued envelope and sends the node id',
    async ({ method, channel }: (typeof REMOTE_NODE_ACTIONS)[number]) => {
      const preload: SloDesktopPreloadBridge = await loadPreload()
      electronFake.invoke.mockResolvedValue({ ok: true, value: null })

      const result: BridgeResult<void> = await preload[method]({ nodeId: REMOTE_NODE_ID })

      expect(electronFake.invoke).toHaveBeenCalledWith(channel, { nodeId: REMOTE_NODE_ID })
      expect(result).toEqual({ ok: true, value: undefined })
    }
  )

  it.each(REMOTE_NODE_ACTIONS)(
    'WHEN $method is refused for an unknown node THEN the preload passes node_not_found through',
    async ({ method }: (typeof REMOTE_NODE_ACTIONS)[number]) => {
      const preload: SloDesktopPreloadBridge = await loadPreload()
      const notFound = { code: 'node_not_found', message: 'This node is not in the list.' }
      electronFake.invoke.mockResolvedValue({ ok: false, error: notFound })

      const result: BridgeResult<void> = await preload[method]({ nodeId: REMOTE_NODE_ID })

      expect(result).toEqual({ ok: false, error: notFound })
    }
  )

  it('WHEN listModels is given a node THEN the preload sends that node id with the request', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    electronFake.invoke.mockResolvedValue({ ok: true, value: [] })

    await preload.listModels({ nodeId: REMOTE_NODE_ID })

    expect(electronFake.invoke).toHaveBeenCalledWith(IpcChannel.listModels, { nodeId: REMOTE_NODE_ID })
  })

  it('WHEN listModels is called without input THEN the preload sends no payload (main reads it as local)', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    electronFake.invoke.mockResolvedValue({ ok: true, value: [] })

    await preload.listModels()

    expect(electronFake.invoke).toHaveBeenCalledWith(IpcChannel.listModels, undefined)
  })
})

describe('preload onNodeStatus', () => {
  it('WHEN main publishes a node status THEN the listener receives the parsed node view', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    const listener = vi.fn()
    preload.onNodeStatus(listener)

    subscribedHandler({ channel: IpcChannel.nodeStatus })({} as IpcRendererEvent, CONNECTING_NODE_VIEW)

    expect(listener).toHaveBeenCalledWith(CONNECTING_NODE_VIEW)
  })

  it('WHEN main publishes a status the schema refuses THEN the listener is not called', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    const listener = vi.fn()
    preload.onNodeStatus(listener)

    subscribedHandler({ channel: IpcChannel.nodeStatus })({} as IpcRendererEvent, { nodeId: 'remote' })

    expect(listener).not.toHaveBeenCalled()
  })

  it('WHEN the disposer runs THEN the preload removes the handler it subscribed', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    const dispose: () => void = preload.onNodeStatus(vi.fn())

    dispose()

    const handler = subscribedHandler({ channel: IpcChannel.nodeStatus })
    expect(electronFake.removeListener).toHaveBeenCalledWith(IpcChannel.nodeStatus, handler)
  })
})

describe('renderer bridge over the real preload', () => {
  it('WHEN main refuses a node add THEN the renderer bridge throws DesktopBridgeError with the same code', async () => {
    const preload: SloDesktopPreloadBridge = await loadPreload()
    // structuredClone models the contextBridge copy: only plain data survives the trip.
    electronFake.invoke.mockResolvedValue(
      structuredClone({
        ok: false,
        error: { code: 'node_already_added', message: 'This node is already in the list.' }
      })
    )

    const thrown: unknown = await createDesktopBridge({ preload })
      .addRemoteNode(ADD_INPUT)
      .catch((error: unknown) => error)

    expect(thrown).toBeInstanceOf(DesktopBridgeError)
    expect((thrown as DesktopBridgeError).code).toBe('node_already_added')
  })
})
