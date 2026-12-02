/**
 * Registers the node channels: the node list, add, remove, connect and disconnect for remote nodes (113.a.2.9
 * §11.2). Each handler answers through {@link answerBridgeRequest}, so it checks the sender, validates the
 * payload and returns a BridgeResult. The status channel (`nodeStatus`) is main-to-renderer and is sent by index.ts.
 */
import { ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import {
  AddRemoteNodeInputSchema,
  IpcChannel,
  RemoteNodeReferenceInputSchema,
  type BridgeResult,
  type IpcChannelName,
  type NodeView
} from '../../shared/contract'
import type { NodeDirectory } from '../nodes/nodeDirectory'
import { answerBridgeRequest, parseBridgeInput } from './bridgeRequest'

/** Every channel this file registers. Keep in step with the `ipcMain.handle` calls in {@link registerNodeIpc}. */
const NODE_CHANNELS: readonly IpcChannelName[] = [
  IpcChannel.listNodes,
  IpcChannel.addRemoteNode,
  IpcChannel.removeRemoteNode,
  IpcChannel.connectRemoteNode,
  IpcChannel.disconnectRemoteNode
]

/** Inputs for {@link registerNodeIpc}. */
export interface RegisterNodeIpcOptions {
  /** The only window whose main frame may call these channels. */
  readonly window: BrowserWindow
  readonly nodes: NodeDirectory
}

/**
 * Registers the five node channels for one window.
 *
 * @param {RegisterNodeIpcOptions} options - The window allowed to call, and the directory to act on.
 * @returns {() => void} Disposer that removes the handlers. Call it when the window closes.
 */
export function registerNodeIpc({ window, nodes }: RegisterNodeIpcOptions): () => void {
  ipcMain.handle(IpcChannel.listNodes, (event: IpcMainInvokeEvent): Promise<BridgeResult<NodeView[]>> =>
    answerBridgeRequest({ event, window, action: (): NodeView[] => nodes.listNodes() })
  )

  ipcMain.handle(
    IpcChannel.addRemoteNode,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<NodeView>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): NodeView => nodes.addRemoteNode(parseBridgeInput({ schema: AddRemoteNodeInputSchema, payload }))
      })
  )

  ipcMain.handle(
    IpcChannel.removeRemoteNode,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: async (): Promise<null> => {
          await nodes.removeRemoteNode(parseBridgeInput({ schema: RemoteNodeReferenceInputSchema, payload }))
          return null
        }
      })
  )

  ipcMain.handle(
    IpcChannel.connectRemoteNode,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): null => {
          nodes.connectRemoteNode(parseBridgeInput({ schema: RemoteNodeReferenceInputSchema, payload }))
          return null
        }
      })
  )

  ipcMain.handle(
    IpcChannel.disconnectRemoteNode,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: async (): Promise<null> => {
          await nodes.disconnectRemoteNode(parseBridgeInput({ schema: RemoteNodeReferenceInputSchema, payload }))
          return null
        }
      })
  )

  return (): void => {
    NODE_CHANNELS.forEach((channel: IpcChannelName) => {
      ipcMain.removeHandler(channel)
    })
  }
}
