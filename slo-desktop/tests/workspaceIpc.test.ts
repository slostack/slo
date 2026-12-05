import { createHash } from 'node:crypto'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { BrowserWindow, IpcMainInvokeEvent } from 'electron'
import type { HelperOperation, HelperPayload, HelperResult } from '../src/main/helper/helperContract'
import { registerWorkspaceIpc, type WorkspaceHelper } from '../src/main/ipc/registerWorkspaceIpc'
import { DesktopBridgeError, IpcChannel, LOCAL_NODE_ID, type BridgeResult, type NodeId } from '../src/shared/contract'

/**
 * 114.a.4 §6.4: the workspace channels check the sender and the input, route by node, and remember a helper
 * that is too old. Electron is faked at its module boundary; each node's helper is a recording stub passed in
 * through `helperFor`, because the routing decision is what these cases prove (nodeRouting.test.ts runs the
 * same channel against real helper processes).
 */

const electronFake = vi.hoisted(() => ({ handlers: new Map<string, unknown>() }))

vi.mock('electron', () => ({
  ipcMain: {
    handle: (channel: string, handler: unknown): void => void electronFake.handlers.set(channel, handler),
    removeHandler: (channel: string): void => void electronFake.handlers.delete(channel)
  }
}))

type Handler = (event: IpcMainInvokeEvent, payload?: unknown) => Promise<BridgeResult<unknown>>

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const REMOTE_NODE_ID: string = '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
const MAIN_FRAME = { routingId: 1, processId: 100 }

interface RecordedRequest {
  readonly operation: HelperOperation
  readonly payload: unknown
}

/** A helper stub that answers every workspace operation, or `unknown_operation` like a helper from before 114. */
class RecordingHelper implements WorkspaceHelper {
  readonly requests: RecordedRequest[] = []

  constructor(private readonly options: { readonly label: string; readonly isTooOld?: boolean }) {}

  async request<TOperation extends HelperOperation>(input: {
    readonly operation: TOperation
    readonly payload: HelperPayload<TOperation>
  }): Promise<HelperResult<TOperation>> {
    this.requests.push({ operation: input.operation, payload: input.payload })
    if (this.options.isTooOld === true) {
      throw new DesktopBridgeError({ code: 'unknown_operation', message: 'This helper does not serve that operation.' })
    }
    return this.answer(input.operation) as HelperResult<TOperation>
  }

  private answer(operation: HelperOperation): unknown {
    const text: Buffer = Buffer.from(`from ${this.options.label}\n`)
    switch (operation) {
      case 'workspace_read':
        return {
          path: 'src/app.ts',
          version: { mtimeNs: '9', sizeBytes: text.length, sha256: createHash('sha256').update(text).digest('hex') },
          totalBytes: text.length,
          offsetBytes: 0,
          chunkBase64: text.toString('base64'),
          isLast: true,
          isBinary: false,
          readOnlyReason: null,
          lineEnding: 'lf'
        }
      case 'workspace_list':
        return { directory: '', entries: [], truncated: false }
      case 'workspace_list_files':
        return { paths: [this.options.label], truncated: false }
      case 'workspace_stat':
        return [{ path: 'a', outcome: 'ok', entry: null, stamp: { mtimeNs: '1', sizeBytes: 1 }, error: null }]
      case 'workspace_write':
        return { path: 'src/app.ts', version: { mtimeNs: '10', sizeBytes: 2, sha256: 'd'.repeat(64) } }
      case 'workspace_head_text':
        return { path: 'src/app.ts', existsInHead: true, contentBase64: Buffer.from(`héad ${this.options.label}\n`).toString('base64'), isBinary: false, reason: null }
      case 'workspace_git_status':
        return { isRepository: true, branch: this.options.label, changes: [{ path: 'src/app.ts', change: 'modified' }], truncated: false }
      default:
        throw new Error(`unexpected ${operation}`)
    }
  }
}

function buildWindow(): BrowserWindow {
  return { webContents: { mainFrame: MAIN_FRAME } } as unknown as BrowserWindow
}

function invokeAs({
  window,
  channel,
  payload,
  frame = MAIN_FRAME
}: {
  readonly window: BrowserWindow
  readonly channel: string
  readonly payload: unknown
  readonly frame?: { readonly routingId: number; readonly processId: number }
}): Promise<BridgeResult<unknown>> {
  const handler: Handler = electronFake.handlers.get(channel) as Handler
  return handler({ sender: window.webContents, senderFrame: { ...frame } } as unknown as IpcMainInvokeEvent, payload)
}

function registerWith({ helpers }: { readonly helpers: () => Readonly<Record<string, WorkspaceHelper>> }): BrowserWindow {
  const window: BrowserWindow = buildWindow()
  registerWorkspaceIpc({ window, helperFor: ({ nodeId }: { readonly nodeId: NodeId }): WorkspaceHelper => helpers()[nodeId] })
  return window
}

afterEach(() => {
  electronFake.handlers.clear()
})

describe('registerWorkspaceIpc (114.a.4 §6.4)', () => {
  it('refuses a request that does not come from the window main frame, and never asks the helper', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local }) })

    const result = await invokeAs({
      window,
      channel: IpcChannel.readWorkspaceFile,
      payload: { sessionId: SESSION_ID, path: 'a.ts' },
      frame: { routingId: 2, processId: 100 }
    })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_sender' } })
    expect(local.requests).toEqual([])
  })

  it('refuses a path with a NUL before any helper is asked', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local }) })

    const result = await invokeAs({ window, channel: IpcChannel.readWorkspaceFile, payload: { sessionId: SESSION_ID, path: 'a\u0000' } })

    expect(result).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
    expect(local.requests).toEqual([])
  })

  it('reads from the helper of the node the input names, without sending the node id', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const remote = new RecordingHelper({ label: 'remote' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local, [REMOTE_NODE_ID]: remote }) })

    const result = await invokeAs({
      window,
      channel: IpcChannel.readWorkspaceFile,
      payload: { sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID, path: 'src/app.ts' }
    })

    expect(result).toMatchObject({ ok: true, value: { path: 'src/app.ts', text: 'from remote\n', isEditable: true } })
    expect(remote.requests).toEqual([
      { operation: 'workspace_read', payload: { sessionId: SESSION_ID, path: 'src/app.ts', offsetBytes: 0, maxBytes: 786_432 } }
    ])
    expect(local.requests).toEqual([])
  })

  it('passes listing, index and stat requests to the local helper when no node is named', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local }) })

    const listing = await invokeAs({ window, channel: IpcChannel.listWorkspaceDirectory, payload: { sessionId: SESSION_ID, directory: '' } })
    const index = await invokeAs({ window, channel: IpcChannel.listWorkspaceFiles, payload: { sessionId: SESSION_ID } })
    const stat = await invokeAs({ window, channel: IpcChannel.statWorkspacePaths, payload: { sessionId: SESSION_ID, paths: ['a'] } })

    expect(listing).toEqual({ ok: true, value: { directory: '', entries: [], truncated: false } })
    expect(index).toEqual({ ok: true, value: { paths: ['local'], truncated: false } })
    expect(stat).toMatchObject({ ok: true, value: [{ path: 'a', outcome: 'ok' }] })
    expect(local.requests.map((request: RecordedRequest) => request.payload)).toEqual([
      { sessionId: SESSION_ID, directory: '' },
      { sessionId: SESSION_ID },
      { sessionId: SESSION_ID, paths: ['a'] }
    ])
  })

  it('turns unknown_operation into workspace_unsupported and does not ask that helper again', async () => {
    const oldHelper = new RecordingHelper({ label: 'old', isTooOld: true })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [REMOTE_NODE_ID]: oldHelper }) })
    const input = { sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID, path: 'a.ts' }

    const first = await invokeAs({ window, channel: IpcChannel.readWorkspaceFile, payload: input })
    const second = await invokeAs({ window, channel: IpcChannel.listWorkspaceFiles, payload: { sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID } })

    expect(first).toMatchObject({ ok: false, error: { code: 'workspace_unsupported' } })
    expect(second).toMatchObject({ ok: false, error: { code: 'workspace_unsupported' } })
    expect(oldHelper.requests).toHaveLength(1)
  })

  it('asks again after a reconnect, because the node then runs a new helper object', async () => {
    let remote: RecordingHelper = new RecordingHelper({ label: 'old', isTooOld: true })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [REMOTE_NODE_ID]: remote }) })
    const input = { sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID }
    await invokeAs({ window, channel: IpcChannel.listWorkspaceFiles, payload: input })

    remote = new RecordingHelper({ label: 'updated' })
    const afterReconnect = await invokeAs({ window, channel: IpcChannel.listWorkspaceFiles, payload: input })

    expect(afterReconnect).toEqual({ ok: true, value: { paths: ['updated'], truncated: false } })
  })

  it('keeps the helper error code for any other failure', async () => {
    const failing: WorkspaceHelper = {
      request: async (): Promise<never> => {
        throw new DesktopBridgeError({ code: 'path_outside_worktree', message: "This path is outside the session's worktree." })
      }
    }
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: failing }) })

    const result = await invokeAs({ window, channel: IpcChannel.readWorkspaceFile, payload: { sessionId: SESSION_ID, path: '../x' } })

    expect(result).toEqual({ ok: false, error: { code: 'path_outside_worktree', message: "This path is outside the session's worktree." } })
  })

  // 114.a.5
  it('writes through the helper of the named node, as base64 with the replaced version', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const remote = new RecordingHelper({ label: 'remote' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local, [REMOTE_NODE_ID]: remote }) })
    const expectedVersion = { mtimeNs: '9', sizeBytes: 12, sha256: 'e'.repeat(64) }

    const result = await invokeAs({
      window,
      channel: IpcChannel.writeWorkspaceFile,
      payload: { sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID, path: 'src/app.ts', text: 'é\n', precondition: 'version_matches', expectedVersion }
    })

    expect(result).toEqual({ ok: true, value: { mtimeNs: '10', sizeBytes: 2, sha256: 'd'.repeat(64) } })
    expect(remote.requests).toEqual([
      {
        operation: 'workspace_write',
        payload: { sessionId: SESSION_ID, path: 'src/app.ts', contentBase64: Buffer.from('é\n').toString('base64'), precondition: 'version_matches', expectedVersion }
      }
    ])
    expect(local.requests).toEqual([])
  })

  it('refuses text over 1 MiB and a write without its version before any helper is asked', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local }) })

    const tooLarge = await invokeAs({
      window,
      channel: IpcChannel.writeWorkspaceFile,
      payload: { sessionId: SESSION_ID, path: 'a.ts', text: 'a'.repeat(1_048_577), precondition: 'must_not_exist' }
    })
    const blind = await invokeAs({
      window,
      channel: IpcChannel.writeWorkspaceFile,
      payload: { sessionId: SESSION_ID, path: 'a.ts', text: 'a', precondition: 'version_matches' }
    })

    expect(tooLarge).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
    expect(blind).toMatchObject({ ok: false, error: { code: 'invalid_request' } })
    expect(local.requests).toEqual([])
  })

  // 114.a.6
  it('reads HEAD text through the helper of the named node and hands the renderer decoded text', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const remote = new RecordingHelper({ label: 'remote' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local, [REMOTE_NODE_ID]: remote }) })

    const result = await invokeAs({
      window,
      channel: IpcChannel.readWorkspaceHeadText,
      payload: { sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID, path: 'src/app.ts' }
    })

    expect(result).toEqual({ ok: true, value: { path: 'src/app.ts', existsInHead: true, text: 'héad remote\n', isBinary: false, reason: null } })
    expect(remote.requests).toEqual([{ operation: 'workspace_head_text', payload: { sessionId: SESSION_ID, path: 'src/app.ts' } }])
    expect(local.requests).toEqual([])
  })

  it('reports workspace_unsupported for HEAD text on a helper from before 114', async () => {
    const oldHelper = new RecordingHelper({ label: 'old', isTooOld: true })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: oldHelper }) })

    const result = await invokeAs({ window, channel: IpcChannel.readWorkspaceHeadText, payload: { sessionId: SESSION_ID, path: 'a.ts' } })

    expect(result).toMatchObject({ ok: false, error: { code: 'workspace_unsupported' } })
  })

  // 114.b.E
  it('reads the git status through the helper of the named node', async () => {
    const local = new RecordingHelper({ label: 'local' })
    const remote = new RecordingHelper({ label: 'remote' })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: local, [REMOTE_NODE_ID]: remote }) })

    const result = await invokeAs({ window, channel: IpcChannel.readWorkspaceGitStatus, payload: { sessionId: SESSION_ID, nodeId: REMOTE_NODE_ID } })

    expect(result).toEqual({ ok: true, value: { isRepository: true, branch: 'remote', changes: [{ path: 'src/app.ts', change: 'modified' }], truncated: false } })
    expect(remote.requests).toEqual([{ operation: 'workspace_git_status', payload: { sessionId: SESSION_ID } }])
    expect(local.requests).toEqual([])
  })

  it('reports workspace_unsupported for the git status on a helper from before 114.b.E', async () => {
    const oldHelper = new RecordingHelper({ label: 'old', isTooOld: true })
    const window: BrowserWindow = registerWith({ helpers: () => ({ [LOCAL_NODE_ID]: oldHelper }) })

    const result = await invokeAs({ window, channel: IpcChannel.readWorkspaceGitStatus, payload: { sessionId: SESSION_ID } })

    expect(result).toMatchObject({ ok: false, error: { code: 'workspace_unsupported' } })
  })
})
