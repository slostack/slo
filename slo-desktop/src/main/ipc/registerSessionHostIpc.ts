/**
 * Registers the session host channels: start a new session in a folder the user picks, resume a
 * stopped session, and stop a session this desktop hosts (113.a.2.4 §6.5, §7.5).
 *
 * The renderer never supplies a folder path. The folder comes from the picker that main opens, or
 * from the catalog's record of the session.
 */
import { dialog, ipcMain, type BrowserWindow, type IpcMainInvokeEvent, type OpenDialogOptions } from 'electron'
import { IpcChannel, SessionReferenceInputSchema, type BridgeResult, type HostStartResult } from '../../shared/contract'
import type { DesktopCatalog } from '../catalog/desktopCatalog'
import { ensureLocalNode } from '../nodes/nodeDirectory'
import { resumeStoppedSession, stopHostedSession } from '../sessionHost/sessionHostCommands'
import type { SessionHostSupervisor } from '../sessionHost/sessionHostSupervisor'
import { answerBridgeRequest, parseBridgeInput } from './bridgeRequest'

/** Inputs for {@link registerSessionHostIpc}. */
export interface RegisterSessionHostIpcOptions {
  /** The only window whose main frame may call these channels. Also parents the folder picker. */
  readonly window: BrowserWindow
  readonly supervisor: SessionHostSupervisor
  readonly catalog: DesktopCatalog
}

const FOLDER_PICKER_OPTIONS: OpenDialogOptions = { properties: ['openDirectory', 'createDirectory'] }

/**
 * Registers the three session host channels for one window.
 *
 * @param {RegisterSessionHostIpcOptions} options - The window allowed to call, and the services to act on.
 * @returns {() => void} Disposer that removes the handlers.
 */
export function registerSessionHostIpc({ window, supervisor, catalog }: RegisterSessionHostIpcOptions): () => void {
  ipcMain.handle(IpcChannel.startSession, (event: IpcMainInvokeEvent): Promise<BridgeResult<HostStartResult>> =>
    answerBridgeRequest({
      event,
      window,
      action: (): Promise<HostStartResult> => startNewSession({ window, supervisor })
    })
  )

  ipcMain.handle(
    IpcChannel.resumeSession,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<HostStartResult>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<HostStartResult> => {
          const { sessionId, nodeId } = parseBridgeInput({ schema: SessionReferenceInputSchema, payload })
          ensureLocalNode({ nodeId })
          return resumeStoppedSession({ sessionId, catalog, supervisor })
        }
      })
  )

  ipcMain.handle(
    IpcChannel.stopSession,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: async (): Promise<null> => {
          const { sessionId, nodeId } = parseBridgeInput({ schema: SessionReferenceInputSchema, payload })
          ensureLocalNode({ nodeId })
          await stopHostedSession({ sessionId, supervisor })
          return null
        }
      })
  )

  return (): void => {
    ipcMain.removeHandler(IpcChannel.startSession)
    ipcMain.removeHandler(IpcChannel.resumeSession)
    ipcMain.removeHandler(IpcChannel.stopSession)
  }
}

/** Opens the folder picker and starts a new session in the chosen folder. Closing the picker cancels. */
async function startNewSession({
  window,
  supervisor
}: {
  readonly window: BrowserWindow
  readonly supervisor: SessionHostSupervisor
}): Promise<HostStartResult> {
  const choice = await dialog.showOpenDialog(window, FOLDER_PICKER_OPTIONS)
  const [workdir] = choice.filePaths
  if (choice.canceled || workdir === undefined) return { outcome: 'cancelled' }
  return supervisor.start({ mode: 'new', workdir })
}
