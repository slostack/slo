/**
 * Registers the workspace IPC channels of the editor (114.a.4 §6.4): stat, list, the quick-open index,
 * whole-file reads, (114.a.5) verified saves, (114.a.6) HEAD text and (114.b.E) the working-tree status. Every handler answers through {@link answerBridgeRequest}, which checks the sender,
 * validates the input and returns a BridgeResult, then routes by node exactly like prompts and history:
 * `splitNodeId` → `helperFor({ nodeId })` → request. Main never decides which paths are allowed; the helper
 * confines every path to the session's worktree.
 *
 * A helper from before 114 answers `unknown_operation`. That becomes `workspace_unsupported`, and the
 * {@link WorkspaceSupportBook} keeps later requests to the same helper object off the pipe.
 */
import { ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import {
  DesktopBridgeError,
  IpcChannel,
  SessionReferenceInputSchema,
  StatWorkspacePathsInputSchema,
  WORKSPACE_READ_CHUNK_BYTES,
  WorkspaceDirectoryInputSchema,
  WorkspacePathInputSchema,
  WriteWorkspaceFileInputSchema,
  type BridgeResult,
  type FileVersion,
  type IpcChannelName,
  type NodeId,
  type WorkspaceDirectoryListing,
  type WorkspaceFile,
  type WorkspaceFileIndex,
  type WorkspaceGitStatus,
  type WorkspaceHeadText,
  type WorkspaceStatItem
} from '../../shared/contract'
import type { HelperOperation, HelperPayload, HelperResult, WorkspaceHeadTextResult, WorkspaceReadChunk } from '../helper/helperContract'
import { createWorkspaceFileReader, type WorkspaceFileReader } from '../workspace/workspaceFileReader'
import { WorkspaceSupportBook } from '../workspace/workspaceSupportBook'
import { createWorkspaceWriteVerifier } from '../workspace/workspaceWriteVerifier'
import { answerBridgeRequest, parseBridgeInput } from './bridgeRequest'
import { splitNodeId } from './splitNodeId'

/** Every channel this file registers. Keep in step with the `ipcMain.handle` calls in {@link registerWorkspaceIpc}. */
const WORKSPACE_CHANNELS: readonly IpcChannelName[] = [
  IpcChannel.statWorkspacePaths,
  IpcChannel.listWorkspaceDirectory,
  IpcChannel.listWorkspaceFiles,
  IpcChannel.readWorkspaceFile,
  IpcChannel.writeWorkspaceFile,
  IpcChannel.readWorkspaceHeadText,
  IpcChannel.readWorkspaceGitStatus
]

const WORKSPACE_UNSUPPORTED_MESSAGE: string = 'The Slo on this node is too old for the editor. Update Slo there to use it.'

/** The part of `SloHelperProcess` the workspace channels use. */
export interface WorkspaceHelper {
  request<TOperation extends HelperOperation>(input: {
    readonly operation: TOperation
    readonly payload: HelperPayload<TOperation>
  }): Promise<HelperResult<TOperation>>
}

export interface RegisterWorkspaceIpcOptions {
  /** The only window whose main frame may call the channels. */
  readonly window: BrowserWindow
  /**
   * Returns the helper of a node, evaluated on every call so a reconnect is visible. Throws `node_not_found`
   * or `node_not_connected` like the session channels.
   */
  readonly helperFor: (input: { readonly nodeId: NodeId }) => WorkspaceHelper
}

/**
 * Registers the workspace channels for one window.
 *
 * @param {RegisterWorkspaceIpcOptions} options - The window allowed to call, and the helper of each node.
 * @returns {() => void} Disposer that removes the handlers. Call it when the window closes, because `ipcMain`
 * accepts only one handler per channel.
 */
export function registerWorkspaceIpc({ window, helperFor }: RegisterWorkspaceIpcOptions): () => void {
  const supportBook: WorkspaceSupportBook = new WorkspaceSupportBook()
  const requestOnNode = <TOperation extends HelperOperation>({
    nodeId,
    operation,
    payload
  }: {
    readonly nodeId: NodeId
    readonly operation: TOperation
    readonly payload: HelperPayload<TOperation>
  }): Promise<HelperResult<TOperation>> => requestWorkspaceOperation({ helper: helperFor({ nodeId }), nodeId, supportBook, operation, payload })
  // Each chunk is its own short request with its own 10 s timer, so the serial helper is never held long.
  const readerOnNode = ({ nodeId, sessionId }: { readonly nodeId: NodeId; readonly sessionId: string }): WorkspaceFileReader =>
    createWorkspaceFileReader({
      readChunk: ({ path, offsetBytes }): Promise<WorkspaceReadChunk> =>
        requestOnNode({ nodeId, operation: 'workspace_read', payload: { sessionId, path, offsetBytes, maxBytes: WORKSPACE_READ_CHUNK_BYTES } })
    })

  ipcMain.handle(
    IpcChannel.statWorkspacePaths,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<WorkspaceStatItem[]>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<WorkspaceStatItem[]> => {
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: StatWorkspacePathsInputSchema, payload }))
          return requestOnNode({ nodeId, operation: 'workspace_stat', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.listWorkspaceDirectory,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<WorkspaceDirectoryListing>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<WorkspaceDirectoryListing> => {
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: WorkspaceDirectoryInputSchema, payload }))
          return requestOnNode({ nodeId, operation: 'workspace_list', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.listWorkspaceFiles,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<WorkspaceFileIndex>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<WorkspaceFileIndex> => {
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: SessionReferenceInputSchema, payload }))
          return requestOnNode({ nodeId, operation: 'workspace_list_files', payload: helperInput })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.readWorkspaceFile,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<WorkspaceFile>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<WorkspaceFile> => {
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: WorkspacePathInputSchema, payload }))
          return readerOnNode({ nodeId, sessionId: helperInput.sessionId }).read({ path: helperInput.path })
        }
      })
  )

  // 114.a.5
  ipcMain.handle(
    IpcChannel.writeWorkspaceFile,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<FileVersion>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<FileVersion> => {
          // The schema refuses text over 1 MiB and a version_matches without its version before any helper is asked.
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: WriteWorkspaceFileInputSchema, payload }))
          const { sessionId, path, text, precondition, expectedVersion } = helperInput
          const verifier = createWorkspaceWriteVerifier({
            sendWrite: (input) => requestOnNode({ nodeId, operation: 'workspace_write', payload: { ...input, sessionId } }),
            readFile: (input) => readerOnNode({ nodeId, sessionId }).read(input)
          })
          return verifier.write({ path, text, precondition, expectedVersion })
        }
      })
  )

  // 114.a.6
  ipcMain.handle(
    IpcChannel.readWorkspaceHeadText,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<WorkspaceHeadText>> =>
      answerBridgeRequest({
        event,
        window,
        action: async (): Promise<WorkspaceHeadText> => {
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: WorkspacePathInputSchema, payload }))
          return toWorkspaceHeadText({ result: await requestOnNode({ nodeId, operation: 'workspace_head_text', payload: helperInput }) })
        }
      })
  )

  // 114.b.E
  ipcMain.handle(
    IpcChannel.readWorkspaceGitStatus,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<WorkspaceGitStatus>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<WorkspaceGitStatus> => {
          const { nodeId, helperInput } = splitNodeId(parseBridgeInput({ schema: SessionReferenceInputSchema, payload }))
          return requestOnNode({ nodeId, operation: 'workspace_git_status', payload: helperInput })
        }
      })
  )

  return (): void => {
    WORKSPACE_CHANNELS.forEach((channel: IpcChannelName) => {
      ipcMain.removeHandler(channel)
    })
  }
}

/**
 * Sends one workspace request, unless this helper is already known to be too old. Turns `unknown_operation`
 * into `workspace_unsupported` and remembers the helper; every other outcome passes through unchanged.
 */
async function requestWorkspaceOperation<TOperation extends HelperOperation>({
  helper,
  nodeId,
  supportBook,
  operation,
  payload
}: {
  readonly helper: WorkspaceHelper
  readonly nodeId: NodeId
  readonly supportBook: WorkspaceSupportBook
  readonly operation: TOperation
  readonly payload: HelperPayload<TOperation>
}): Promise<HelperResult<TOperation>> {
  if (supportBook.isKnownUnsupported({ helper })) throw workspaceUnsupported()
  try {
    return await helper.request({ operation, payload })
  } catch (error: unknown) {
    if (!(error instanceof DesktopBridgeError) || error.code !== 'unknown_operation') throw error
    supportBook.rememberUnsupported({ nodeId, helper })
    throw workspaceUnsupported()
  }
}

function workspaceUnsupported(): DesktopBridgeError {
  return new DesktopBridgeError({ code: 'workspace_unsupported', message: WORKSPACE_UNSUPPORTED_MESSAGE })
}

// 114.a.6
/** The helper sends HEAD bytes as base64; the renderer gets text, with invalid UTF-8 shown as U+FFFD (it is read-only). */
function toWorkspaceHeadText({ result }: { readonly result: WorkspaceHeadTextResult }): WorkspaceHeadText {
  const { contentBase64, ...rest } = result
  return { ...rest, text: contentBase64 === null ? null : new TextDecoder('utf-8').decode(Buffer.from(contentBase64, 'base64')) }
}
