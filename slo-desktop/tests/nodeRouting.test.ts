import { mkdtempSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import { CatalogDatabase } from '../src/main/catalog/catalogDatabase'
import type { HelperEventFrame } from '../src/main/helper/helperContract'
import { DesktopCatalog } from '../src/main/catalog/desktopCatalog'
import { SloHelperProcess } from '../src/main/helper/sloHelperProcess'
import { NodeDirectory } from '../src/main/nodes/nodeDirectory'
import { RemoteNodeCatalog } from '../src/main/nodes/remoteNodeCatalog'
import type { RemoteNodeTimings } from '../src/main/nodes/remoteNodeConnection'
import type { ProcessCommand } from '../src/main/process/lineProcess'
import { defaultSessionHostCommand, SessionHostSupervisor } from '../src/main/sessionHost/sessionHostSupervisor'
import { registerCatalogIpc } from '../src/main/ipc/registerCatalogIpc'
import { registerSessionHostIpc } from '../src/main/ipc/registerSessionHostIpc'
import { registerSessionIpc } from '../src/main/ipc/registerSessionIpc'
import { registerWorkspaceIpc } from '../src/main/ipc/registerWorkspaceIpc'
import {
  IpcChannel,
  LOCAL_NODE_ID,
  type AddRemoteNodeInput,
  type BridgeResult,
  type NodeId,
  type NodeView,
  type SidebarSession
} from '../src/shared/contract'

/**
 * 113.a.2.9 §6 and §11.5: the bridge routes each request by its node id. Electron is faked at its module
 * boundary (`ipcMain.handle` captures the handlers, the window is a stub with a main frame); the handlers,
 * the directory, the catalog and the helpers are real. Local and remote helpers are real child processes:
 * `fake-helper.mjs` runs locally, and `fake-ssh.mjs` runs it for each remote host.
 */

const electronFake = vi.hoisted(() => ({
  handlers: new Map<string, unknown>()
}))

vi.mock('electron', () => ({
  clipboard: { writeText: (): void => undefined },
  dialog: { showOpenDialog: async (): Promise<{ canceled: true; filePaths: string[] }> => ({ canceled: true, filePaths: [] }) },
  ipcMain: {
    handle: (channel: string, handler: unknown): void => void electronFake.handlers.set(channel, handler),
    removeHandler: (channel: string): void => void electronFake.handlers.delete(channel)
  }
}))

const FAKE_SSH_PATH: string = fileURLToPath(new URL('./fixtures/fake-ssh.mjs', import.meta.url))
const FAKE_HELPER_PATH: string = fileURLToPath(new URL('./fixtures/fake-helper.mjs', import.meta.url))
const FAKE_SSH: ProcessCommand = { executable: process.execPath, args: [FAKE_SSH_PATH] }
const SESSION_ID: string = '6f1c2d3e-4a5b-4c6d-8e7f-0a1b2c3d4e5f'
const UNKNOWN_NODE_ID: string = '7d1e2f30-4a5b-4c6d-8e7f-9a0b1c2d3e4f'
const SUBSCRIPTION_ID: string = '9b8a7f6e-5d4c-4b3a-8291-0f1e2d3c4b5a'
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
const WAIT_OPTIONS = { timeout: 5_000, interval: 20 }
const MAIN_FRAME = { routingId: 1, processId: 100 }

type Handler = (event: IpcMainInvokeEvent, payload?: unknown) => Promise<BridgeResult<unknown>>

interface Harness {
  readonly nodes: NodeDirectory
  readonly localHelper: SloHelperProcess
  readonly database: CatalogDatabase
  /** Follow update frames received from any helper, in arrival order. */
  readonly historyFrames: HelperEventFrame[]
  /** Calls a registered channel as the window's main frame does. */
  readonly invoke: (input: { readonly channel: string; readonly payload?: unknown }) => Promise<BridgeResult<unknown>>
}

const cleanups: Array<() => Promise<void> | void> = []
let directory: string = ''

beforeEach(() => {
  directory = mkdtempSync(join(tmpdir(), 'slo-node-routing-'))
})

afterEach(async () => {
  electronFake.handlers.clear()
  for (const cleanup of cleanups.splice(0).reverse()) {
    await cleanup()
  }
  rmSync(directory, { recursive: true, force: true })
})

/**
 * Registers the session, session host and catalog channels for one window. The local helper runs
 * `localScenario`; the remote nodes run through fake-ssh.
 */
function buildHarness({ localScenario }: { readonly localScenario: string }): Harness {
  const database: CatalogDatabase = CatalogDatabase.open({ filePath: join(directory, 'desktop.db') })
  cleanups.push(() => database.close())
  const localHelper: SloHelperProcess = new SloHelperProcess({
    command: { executable: process.execPath, args: [FAKE_HELPER_PATH, localScenario] },
    onEvent: (): void => undefined,
    onExit: (): void => undefined
  })
  localHelper.start()
  cleanups.push(() => localHelper.stop())
  const historyFrames: HelperEventFrame[] = []
  const nodes: NodeDirectory = new NodeDirectory({
    catalog: new RemoteNodeCatalog({ database, clock: (): Date => CREATED_AT }),
    localHelper: (): SloHelperProcess => localHelper,
    localStatus: (): 'connected' => 'connected',
    ssh: FAKE_SSH,
    clock: (): Date => new Date(),
    onNodeStatus: (): void => undefined,
    onHelperEvent: (frame: HelperEventFrame): void => {
      historyFrames.push(frame)
    },
    timings: SHORT_TIMINGS
  })
  cleanups.push(() => nodes.closeAll())
  const catalog: DesktopCatalog = new DesktopCatalog({
    database,
    sessionSource: { listSessions: () => localHelper.request({ operation: 'list_sessions', payload: {} }) },
    clock: (): Date => new Date()
  })
  const window: BrowserWindow = buildWindow()
  registerChannels({ window, nodes, localHelper, catalog })
  return {
    nodes,
    localHelper,
    database,
    historyFrames,
    invoke: async ({ channel, payload }: { readonly channel: string; readonly payload?: unknown }): Promise<BridgeResult<unknown>> => {
      const handler: Handler | undefined = electronFake.handlers.get(channel) as Handler | undefined
      if (handler === undefined) throw new Error(`No handler registered for ${channel}.`)
      return handler({ sender: window.webContents, senderFrame: { ...MAIN_FRAME } } as unknown as IpcMainInvokeEvent, payload)
    }
  }
}

function buildWindow(): BrowserWindow {
  const webContents = { mainFrame: MAIN_FRAME, on: vi.fn() }
  return { webContents } as unknown as BrowserWindow
}

function registerChannels({
  window,
  nodes,
  localHelper,
  catalog
}: {
  readonly window: BrowserWindow
  readonly nodes: NodeDirectory
  readonly localHelper: SloHelperProcess
  readonly catalog: DesktopCatalog
}): void {
  const supervisor: SessionHostSupervisor = new SessionHostSupervisor({
    command: defaultSessionHostCommand(),
    onHostStopped: (): void => undefined
  })
  registerSessionIpc({
    window,
    helperFor: ({ nodeId }: { readonly nodeId: NodeId }): SloHelperProcess => nodes.helperFor({ nodeId }),
    remoteSessions: (): SidebarSession[] => nodes.remoteSessions(),
    catalog,
    reconnect: async (): Promise<void> => {
      localHelper.start()
    }
  })
  registerSessionHostIpc({ window, supervisor, catalog })
  registerCatalogIpc({ window, catalog })
  registerWorkspaceIpc({ window, helperFor: ({ nodeId }: { readonly nodeId: NodeId }): SloHelperProcess => nodes.helperFor({ nodeId }) })
}

function buildAddInput(overrides: Partial<AddRemoteNodeInput>): AddRemoteNodeInput {
  return { label: 'devbox', sshHost: 'ok.test', sshPort: null, sshUser: null, identityFile: null, sloPath: null, ...overrides }
}

/** Adds a node that answers its probe and waits until it is connected. */
async function addConnectedNode({ nodes }: { readonly nodes: NodeDirectory }): Promise<string> {
  const added: NodeView = nodes.addRemoteNode(buildAddInput({ label: 'devbox', sshHost: 'ok.test' }))
  await vi.waitFor((): void => {
    expect(nodes.listNodes().find((view: NodeView): boolean => view.nodeId === added.nodeId)?.state).toBe('connected')
  }, WAIT_OPTIONS)
  return added.nodeId
}

/**
 * Waits for the first follow update. The fixture writes a frame that contains a non-ASCII character in two parts
 * 10 ms apart, so a request sent before that finishes would interleave with it.
 */
async function waitForHistoryFrame({ harness }: { readonly harness: Harness }): Promise<void> {
  await vi.waitFor((): void => {
    expect(harness.historyFrames).toEqual([expect.objectContaining({ kind: 'history' })])
  }, WAIT_OPTIONS)
}

function errorCodeOf({ result }: { readonly result: BridgeResult<unknown> }): string | null {
  return result.ok ? null : result.error.code
}

describe('registerSessionIpc routes history and prompt requests by nodeId (113.a.2.9 §6, A13)', () => {
  it('WHEN a history read names a remote node THEN that node answers, and the local helper does not', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })

    const result = await harness.invoke({
      channel: IpcChannel.readSessionHistory,
      payload: { sessionId: SESSION_ID, afterSequence: 0, nodeId }
    })

    expect(result).toMatchObject({ ok: true, value: { sessionId: SESSION_ID, lastSequence: 1 } })
  })

  it('WHEN a history read names no node THEN the local helper answers, as before 113.a.2.9', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    await addConnectedNode({ nodes: harness.nodes })

    const result = await harness.invoke({
      channel: IpcChannel.readSessionHistory,
      payload: { sessionId: SESSION_ID, afterSequence: 0 }
    })

    expect(result).toEqual({ ok: false, error: { code: 'session_not_found', message: expect.any(String) } })
  })

  it('WHEN the session settings are read from a remote node THEN that node answers with its settings', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })

    const result = await harness.invoke({
      channel: IpcChannel.getSessionSettings,
      payload: { sessionId: SESSION_ID, nodeId }
    })

    expect(result).toMatchObject({ ok: true, value: { modelName: 'claude-opus-5-5', canChange: true } })
  })

  it('WHEN the model list names a remote node THEN that node answers, and a list without a node asks the local helper', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })

    const remote = await harness.invoke({ channel: IpcChannel.listModels, payload: { nodeId } })
    const local = await harness.invoke({ channel: IpcChannel.listModels })

    expect(remote).toMatchObject({ ok: true, value: [expect.objectContaining({ modelName: 'claude-opus-5-5' })] })
    expect(errorCodeOf({ result: local })).toBe('session_not_found')
  })

  it('WHEN a prompt names a remote node THEN the remote helper queues it and answers with its receipt, and the local helper is not asked', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })
    const prompt = { sessionId: SESSION_ID, clientMessageId: '2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f', text: 'hello' }

    const remote = await harness.invoke({ channel: IpcChannel.sendPrompt, payload: { ...prompt, nodeId } })

    // The fixture refuses a payload with any field besides the three wire fields, so `nodeId` did not reach the helper.
    expect(remote).toEqual({
      ok: true,
      value: { clientMessageId: prompt.clientMessageId, sessionId: SESSION_ID, state: 'queued', messageIndex: 1, cancelReason: null }
    })
  })

  it('WHEN the receipt of a remote prompt is asked for with its node THEN the remote helper that queued it answers', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })
    const prompt = { sessionId: SESSION_ID, clientMessageId: '2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f', text: 'hello' }
    await harness.invoke({ channel: IpcChannel.sendPrompt, payload: { ...prompt, nodeId } })

    const remote = await harness.invoke({
      channel: IpcChannel.getPromptReceipt,
      payload: { clientMessageId: prompt.clientMessageId, nodeId }
    })
    const local = await harness.invoke({ channel: IpcChannel.getPromptReceipt, payload: { clientMessageId: prompt.clientMessageId } })

    // The fixture marks a prompt answered once its receipt is read, so this receipt comes from the helper that took the prompt.
    expect(remote).toMatchObject({ ok: true, value: { clientMessageId: prompt.clientMessageId, state: 'answered', messageIndex: 1 } })
    expect(errorCodeOf({ result: local })).toBe('session_not_found')
  })

  it('WHEN a receipt is asked of a remote node that never took the prompt THEN the node answers prompt_not_found', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })

    const receipt = await harness.invoke({
      channel: IpcChannel.getPromptReceipt,
      payload: { clientMessageId: '2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f', nodeId }
    })

    expect(errorCodeOf({ result: receipt })).toBe('prompt_not_found')
  })

  it('WHEN a prompt names no node THEN the local helper is asked, as before 113.a.2.9', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    await addConnectedNode({ nodes: harness.nodes })
    const prompt = { sessionId: SESSION_ID, clientMessageId: '2c3d4e5f-6a7b-4c8d-9e0f-1a2b3c4d5e6f', text: 'hello' }

    const local = await harness.invoke({ channel: IpcChannel.sendPrompt, payload: prompt })

    expect(errorCodeOf({ result: local })).toBe('session_not_found')
  })

  it('WHEN a stop for a follow names the follow only THEN the stop reaches the node that started the follow', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })
    const follow = await harness.invoke({
      channel: IpcChannel.followSessionHistory,
      payload: { sessionId: SESSION_ID, afterSequence: 0, nodeId }
    })
    expect(follow).toMatchObject({ ok: true, value: { subscriptionId: SUBSCRIPTION_ID } })
    await waitForHistoryFrame({ harness })

    const stop = await harness.invoke({
      channel: IpcChannel.stopFollowing,
      payload: { subscriptionId: SUBSCRIPTION_ID }
    })

    expect(stop).toEqual({ ok: true, value: null })
  })

  it('WHEN the node of a follow has dropped THEN stopping the follow succeeds without a request, and the follow is forgotten', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })
    await harness.invoke({ channel: IpcChannel.followSessionHistory, payload: { sessionId: SESSION_ID, afterSequence: 0, nodeId } })
    await waitForHistoryFrame({ harness })
    await harness.nodes.disconnectRemoteNode({ nodeId })

    const stop = await harness.invoke({ channel: IpcChannel.stopFollowing, payload: { subscriptionId: SUBSCRIPTION_ID } })

    expect(stop).toEqual({ ok: true, value: null })
  })
})

describe('a follow belongs to the connection that started it (113.a.2.9 §6)', () => {
  it('WHEN a node reconnected after a follow started THEN stopping that follow asks nothing of the new helper', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })
    await harness.invoke({ channel: IpcChannel.followSessionHistory, payload: { sessionId: SESSION_ID, afterSequence: 0, nodeId } })
    await waitForHistoryFrame({ harness })
    await harness.nodes.disconnectRemoteNode({ nodeId })
    harness.nodes.connectRemoteNode({ nodeId })
    await vi.waitFor((): void => {
      expect(harness.nodes.listNodes().find((view: NodeView): boolean => view.nodeId === nodeId)?.state).toBe('connected')
    }, WAIT_OPTIONS)
    const requestsToNewHelper = vi.spyOn(harness.nodes.helperFor({ nodeId }), 'request')

    const stop = await harness.invoke({ channel: IpcChannel.stopFollowing, payload: { subscriptionId: SUBSCRIPTION_ID } })

    expect(stop).toEqual({ ok: true, value: null })
    expect(requestsToNewHelper).not.toHaveBeenCalledWith(expect.objectContaining({ operation: 'stop_following' }))
  })

  it('WHEN the node is still on the connection that started the follow THEN stopping the follow asks that helper', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })
    await harness.invoke({ channel: IpcChannel.followSessionHistory, payload: { sessionId: SESSION_ID, afterSequence: 0, nodeId } })
    await waitForHistoryFrame({ harness })
    const requestsToHelper = vi.spyOn(harness.nodes.helperFor({ nodeId }), 'request')

    await harness.invoke({ channel: IpcChannel.stopFollowing, payload: { subscriptionId: SUBSCRIPTION_ID } })

    expect(requestsToHelper).toHaveBeenCalledWith({ operation: 'stop_following', payload: { subscriptionId: SUBSCRIPTION_ID } })
  })
})

describe('registerSessionIpc refuses unknown and unreachable nodes (113.a.2.9 §6, A15)', () => {
  it('WHEN a request names a node that is not in the list THEN it is refused with node_not_found', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })

    const result = await harness.invoke({
      channel: IpcChannel.readSessionHistory,
      payload: { sessionId: SESSION_ID, afterSequence: 0, nodeId: UNKNOWN_NODE_ID }
    })

    expect(result).toEqual({ ok: false, error: { code: 'node_not_found', message: 'This node is not in the list.' } })
  })

  it('WHEN a request names a node that is still connecting THEN it is refused with node_not_connected', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })
    const connecting: NodeView = harness.nodes.addRemoteNode(buildAddInput({ label: 'silent', sshHost: 'silent.test' }))

    const result = await harness.invoke({
      channel: IpcChannel.readSessionHistory,
      payload: { sessionId: SESSION_ID, afterSequence: 0, nodeId: connecting.nodeId }
    })

    expect(result).toEqual({ ok: false, error: { code: 'node_not_connected', message: 'This node is not connected.' } })
  })
})

describe('registerSessionIpc lists local and remote sessions without waiting for a node (113.a.2.9 §6, A17)', () => {
  it('WHEN a remote node is connected THEN the list has the local sessions first and then the remote ones, with their nodeId', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })

    const result = await harness.invoke({ channel: IpcChannel.listSessions })

    expect(result).toMatchObject({
      ok: true,
      value: [
        expect.objectContaining({ sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID }),
        expect.objectContaining({ sessionId: SESSION_ID, nodeId, hostedByThisDesktop: false })
      ]
    })
  })

  it('WHEN a remote node is still connecting THEN the local list answers within 200 ms and does not wait for it', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })
    const connecting: NodeView = harness.nodes.addRemoteNode(buildAddInput({ label: 'silent', sshHost: 'silent.test' }))
    const startedAt: number = performance.now()

    const result = await harness.invoke({ channel: IpcChannel.listSessions })

    expect(performance.now() - startedAt).toBeLessThan(200)
    expect(harness.nodes.listNodes().find((view: NodeView): boolean => view.nodeId === connecting.nodeId)?.state).toBe('connecting')
    expect(result).toMatchObject({ ok: true, value: [expect.objectContaining({ sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID })] })
  })
})

describe('local-only session actions refuse a remote nodeId (113.a.2.9 §6, A16)', () => {
  const REMOTE_ID_PLACEHOLDER: string = '4b7e0c52-7d6e-4a8f-9d3e-1c2b3a4f5e60'
  const REFUSAL = { ok: false, error: { code: 'node_action_unsupported', message: expect.any(String) } }

  it('WHEN a session is resumed on a remote node THEN the action is refused before the session is looked up', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })

    const result = await harness.invoke({
      channel: IpcChannel.resumeSession,
      payload: { sessionId: SESSION_ID, nodeId: REMOTE_ID_PLACEHOLDER }
    })

    expect(result).toEqual(REFUSAL)
  })

  it('WHEN a session is stopped on a remote node THEN the action is refused', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })

    const result = await harness.invoke({
      channel: IpcChannel.stopSession,
      payload: { sessionId: SESSION_ID, nodeId: REMOTE_ID_PLACEHOLDER }
    })

    expect(result).toEqual(REFUSAL)
  })

  it('WHEN a session is hidden on a remote node THEN the action is refused and nothing is hidden', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })

    const result = await harness.invoke({
      channel: IpcChannel.hideSession,
      payload: { sessionId: SESSION_ID, nodeId: REMOTE_ID_PLACEHOLDER }
    })

    expect(result).toEqual(REFUSAL)
    expect([...harness.database.listHiddenSessionIds()]).toEqual([])
  })

  it('WHEN a session is unhidden on a remote node THEN the action is refused', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })

    const result = await harness.invoke({
      channel: IpcChannel.unhideSession,
      payload: { sessionId: SESSION_ID, nodeId: REMOTE_ID_PLACEHOLDER }
    })

    expect(result).toEqual(REFUSAL)
  })

  it('WHEN a session is hidden with no node or the local node THEN the guard lets the action through to the catalog', async () => {
    const harness: Harness = buildHarness({ localScenario: 'answer' })

    const withoutNode = await harness.invoke({ channel: IpcChannel.hideSession, payload: { sessionId: SESSION_ID } })
    const localNode = await harness.invoke({
      channel: IpcChannel.hideSession,
      payload: { sessionId: SESSION_ID, nodeId: LOCAL_NODE_ID }
    })

    expect(errorCodeOf({ result: withoutNode })).toBe('session_not_found')
    expect(errorCodeOf({ result: localNode })).toBe('session_not_found')
  })
})

describe('registerWorkspaceIpc routes file reads by nodeId (114.a.4 §2.3 rule 2)', () => {
  it('WHEN a file read names a remote node THEN the remote helper reads it over ssh, and the local helper is not asked', async () => {
    const harness: Harness = buildHarness({ localScenario: 'reject-with-error' })
    const nodeId: string = await addConnectedNode({ nodes: harness.nodes })

    const remote = await harness.invoke({
      channel: IpcChannel.readWorkspaceFile,
      payload: { sessionId: SESSION_ID, nodeId, path: 'src/auth/session.ts' }
    })
    const local = await harness.invoke({ channel: IpcChannel.readWorkspaceFile, payload: { sessionId: SESSION_ID, path: 'src/auth/session.ts' } })

    // The fixture refuses any key besides the four wire keys, so `nodeId` did not reach the remote helper.
    expect(remote).toMatchObject({
      ok: true,
      value: { path: 'src/auth/session.ts', text: 'read by fake-helper: src/auth/session.ts\n', isEditable: true }
    })
    expect(errorCodeOf({ result: local })).toBe('session_not_found')
  })
})
