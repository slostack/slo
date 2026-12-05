/**
 * Registers the session IPC channels: the sidebar list, history reads and follows, prompts and
 * reconnect. Each handler answers through {@link answerBridgeRequest}, which checks the sender,
 * validates the input, and returns a BridgeResult. No error is thrown across IPC, because Electron
 * flattens thrown errors into strings.
 *
 * A request for a session goes to the helper of the node the input names (113.a.2.9 §6). The follow
 * subscriptions of the window are stopped in the helper of their node when the window closes, navigates
 * to another page, or its renderer process is gone, because the helper keeps them until stopped.
 */
import { clipboard, ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import type { DesktopCatalog } from '../catalog/desktopCatalog'
import { DesktopBridgeError } from '../../shared/contract'
import type { SloHelperProcess } from '../helper/sloHelperProcess'
import {
  CopyTextInputSchema,
  FollowSessionHistoryInputSchema,
  GetPromptReceiptInputSchema,
  GetSettingsReceiptInputSchema,
  IpcChannel,
  LOCAL_NODE_ID,
  NodeReferenceInputSchema,
  ReadSessionHistoryInputSchema,
  RequestSessionSettingsInputSchema,
  SendPromptInputSchema,
  SessionReferenceInputSchema,
  StopFollowingInputSchema,
  type BridgeResult,
  type FollowStarted,
  type HistoryPage,
  type IpcChannelName,
  type ModelOption,
  type NodeId,
  type PromptReceipt,
  type SessionSettings,
  type SettingsReceipt,
  type SidebarSession,
  // 114.b.P
  type SlashCommand
} from '../../shared/contract'
import { answerBridgeRequest, parseBridgeInput } from './bridgeRequest'
import { FollowRegistry, type HeldFollow } from './followRegistry'
import { splitNodeId } from './splitNodeId'

/** Every channel this file registers. Keep in step with the `ipcMain.handle` calls in {@link registerSessionIpc}. */
const SESSION_CHANNELS: readonly IpcChannelName[] = [
  IpcChannel.listSessions,
  IpcChannel.readSessionHistory,
  IpcChannel.followSessionHistory,
  IpcChannel.stopFollowing,
  IpcChannel.reconnect,
  IpcChannel.sendPrompt,
  IpcChannel.getPromptReceipt,
  IpcChannel.listModels,
  IpcChannel.getSessionSettings,
  IpcChannel.requestSessionSettings,
  IpcChannel.getSettingsReceipt,
  IpcChannel.copyText,
  // 114.b.P
  IpcChannel.listSlashCommands
]

export interface RegisterSessionIpcOptions {
  readonly window: BrowserWindow
  /**
   * Returns the helper of a node. Evaluated on every call, so a restart is visible. Throws
   * `node_not_found` for an unknown node and `node_not_connected` for a remote node that is not connected.
   */
  readonly helperFor: (input: { readonly nodeId: NodeId }) => SloHelperProcess
  /** Supplies the local sidebar list: every session, minus the hidden ones, with its hosting state. */
  readonly catalog: DesktopCatalog
  /** Restarts the helper. Resolves once the new helper has been started. */
  readonly reconnect: () => Promise<void>
  /** Supplies the sessions of the connected remote nodes, from their last lists. Synchronous: no node is awaited. */
  readonly remoteSessions: () => SidebarSession[]
}

/**
 * Registers every session channel for one window.
 *
 * @param {RegisterSessionIpcOptions} options - The window allowed to call, and the services the handlers use.
 * @returns {() => void} Disposer that removes the handlers. Call it when the window closes, because
 * `ipcMain` accepts only one handler per channel.
 */
export function registerSessionIpc({
  window,
  helperFor,
  catalog,
  reconnect,
  remoteSessions
}: RegisterSessionIpcOptions): () => void {
  const follows: FollowRegistry<SloHelperProcess> = new FollowRegistry<SloHelperProcess>({
    stopSubscription: (follow: HeldFollow<SloHelperProcess> & { readonly subscriptionId: string }): Promise<void> =>
      stopFollowWhereItStarted({ helperFor, ...follow })
  })
  window.webContents.on('did-start-navigation', (event) => {
    // A reload or a new page drops the renderer that asked for the follows. Same-document changes keep it.
    if (event.isMainFrame && !event.isSameDocument) void follows.releaseAll()
  })
  window.webContents.on('render-process-gone', () => {
    void follows.releaseAll()
  })

  ipcMain.handle(IpcChannel.listSessions, (event: IpcMainInvokeEvent): Promise<BridgeResult<SidebarSession[]>> =>
    answerBridgeRequest({
      event,
      window,
      action: async (): Promise<SidebarSession[]> => [...(await catalog.listSidebarSessions()), ...remoteSessions()]
    })
  )

  ipcMain.handle(
    IpcChannel.readSessionHistory,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<HistoryPage>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<HistoryPage> => {
          const input = parseBridgeInput({ schema: ReadSessionHistoryInputSchema, payload })
          const { nodeId, helperInput } = splitNodeId(input)
          return helperFor({ nodeId }).request({ operation: 'read_session_history', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.followSessionHistory,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<FollowStarted>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<FollowStarted> => {
          const input = parseBridgeInput({ schema: FollowSessionHistoryInputSchema, payload })
          const { nodeId, helperInput } = splitNodeId(input)
          const helper: SloHelperProcess = helperFor({ nodeId })
          return follows.track({
            nodeId,
            helper,
            start: (): Promise<FollowStarted> =>
              helper.request({ operation: 'follow_session_history', payload: helperInput })
          })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.stopFollowing,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: async (): Promise<null> => {
          const { subscriptionId } = parseBridgeInput({ schema: StopFollowingInputSchema, payload })
          // The stop goes back to the helper that started the follow, which is the local helper for an unknown id.
          const follow: HeldFollow<SloHelperProcess> = follows.followOf({ subscriptionId }) ?? {
            nodeId: LOCAL_NODE_ID,
            helper: helperFor({ nodeId: LOCAL_NODE_ID })
          }
          try {
            await stopFollowWhereItStarted({ helperFor, ...follow, subscriptionId })
          } finally {
            follows.forget({ subscriptionId })
          }
          return null
        }
      })
  )

  ipcMain.handle(IpcChannel.reconnect, (event: IpcMainInvokeEvent): Promise<BridgeResult<null>> =>
    answerBridgeRequest({
      event,
      window,
      action: async (): Promise<null> => {
        await reconnect()
        return null
      }
    })
  )

  ipcMain.handle(
    IpcChannel.sendPrompt,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<PromptReceipt>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<PromptReceipt> => {
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: SendPromptInputSchema, payload }))
          return helperFor({ nodeId }).request({ operation: 'send_prompt', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.getPromptReceipt,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<PromptReceipt>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<PromptReceipt> => {
          const input = parseBridgeInput({ schema: GetPromptReceiptInputSchema, payload })
          const { nodeId, helperInput } = splitNodeId(input)
          return helperFor({ nodeId }).request({ operation: 'get_prompt_receipt', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.listModels,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<ModelOption[]>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<ModelOption[]> => {
          const input = parseBridgeInput({ schema: NodeReferenceInputSchema.optional(), payload })
          const nodeId: NodeId = input?.nodeId ?? LOCAL_NODE_ID
          return helperFor({ nodeId }).request({ operation: 'list_models', payload: {} })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.getSessionSettings,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<SessionSettings>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<SessionSettings> => {
          const input = parseBridgeInput({ schema: SessionReferenceInputSchema, payload })
          const { nodeId, helperInput } = splitNodeId(input)
          return helperFor({ nodeId }).request({ operation: 'get_session_settings', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.requestSessionSettings,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<SettingsReceipt>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<SettingsReceipt> => {
          const input = parseBridgeInput({ schema: RequestSessionSettingsInputSchema, payload })
          const { nodeId, helperInput } = splitNodeId(input)
          return helperFor({ nodeId }).request({ operation: 'request_session_settings', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.getSettingsReceipt,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<SettingsReceipt>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<SettingsReceipt> => {
          const input = parseBridgeInput({ schema: GetSettingsReceiptInputSchema, payload })
          const { nodeId, helperInput } = splitNodeId(input)
          return helperFor({ nodeId }).request({ operation: 'get_settings_receipt', payload: helperInput })
        }
      })
  )

  // The sandboxed renderer has no clipboard permission, so the text travels here (113.a.2.7 §6).
  ipcMain.handle(
    IpcChannel.copyText,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): null => {
          clipboard.writeText(parseBridgeInput({ schema: CopyTextInputSchema, payload }).text)
          return null
        }
      })
  )

  // 114.b.P: the node's own registry, so a remote node lists the commands its Slo runs.
  ipcMain.handle(
    IpcChannel.listSlashCommands,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<SlashCommand[]>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<SlashCommand[]> => {
          const input = parseBridgeInput({ schema: NodeReferenceInputSchema.optional(), payload })
          const nodeId: NodeId = input?.nodeId ?? LOCAL_NODE_ID
          return helperFor({ nodeId }).request({ operation: 'list_slash_commands', payload: {} })
        }
      })
  )

  return (): void => {
    SESSION_CHANNELS.forEach((channel: IpcChannelName) => {
      ipcMain.removeHandler(channel)
    })
    void follows.releaseAll()
  }
}

/**
 * Stops one follow in the helper that started it. A subscription dies with its helper, so there is nothing
 * left to stop, and the call resolves without a request, when the node is not connected, was removed, or has
 * reconnected and now runs another helper (113.a.2.9 §6). The local node keeps one helper object across
 * restarts, so a local stop is always sent, as before nodes existed.
 *
 * @param {{ helperFor; nodeId; helper; subscriptionId }} input - Where the follow started, and the follow.
 * @throws {DesktopBridgeError} The helper's own error, for example `helper_timeout`, when the stop was sent.
 */
async function stopFollowWhereItStarted({
  helperFor,
  nodeId,
  helper,
  subscriptionId
}: HeldFollow<SloHelperProcess> & {
  readonly helperFor: (input: { readonly nodeId: NodeId }) => SloHelperProcess
  readonly subscriptionId: string
}): Promise<void> {
  if (currentHelperOrNull({ helperFor, nodeId }) !== helper) return
  await helper.request({ operation: 'stop_following', payload: { subscriptionId } })
}

/** The helper that answers for the node now, or null when the node is not connected or was removed. */
function currentHelperOrNull({
  helperFor,
  nodeId
}: {
  readonly helperFor: (input: { readonly nodeId: NodeId }) => SloHelperProcess
  readonly nodeId: NodeId
}): SloHelperProcess | null {
  try {
    return helperFor({ nodeId })
  } catch (error: unknown) {
    if (isNodeUnavailable({ error })) return null
    throw error
  }
}

function isNodeUnavailable({ error }: { readonly error: unknown }): boolean {
  return error instanceof DesktopBridgeError && (error.code === 'node_not_connected' || error.code === 'node_not_found')
}
