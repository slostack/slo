import { ipcMain, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import type { DesktopCatalog } from '../catalog/desktopCatalog'
import { ensureLocalNode } from '../nodes/nodeDirectory'
import {
  IpcChannel,
  PreferencesUpdateSchema,
  SessionReferenceInputSchema,
  type BridgeResult,
  type DesktopPreferences,
  type LocalSessionSummary
} from '../../shared/contract'
import { answerBridgeRequest, parseBridgeInput } from './bridgeRequest'

/** Inputs for {@link registerCatalogIpc}. */
export interface RegisterCatalogIpcOptions {
  /** The only window whose main frame may call these channels. */
  readonly window: BrowserWindow
  readonly catalog: DesktopCatalog
}

/**
 * Register the catalog's IPC handlers for hiding sessions and reading and saving preferences.
 *
 * Each handler answers through {@link answerBridgeRequest}, so it rejects senders other than the
 * window's main frame, validates its payload against the contract schema, and returns a `BridgeResult`.
 *
 * @param {RegisterCatalogIpcOptions} options - The window allowed to call, and the catalog to act on.
 * @returns {() => void} Disposer that removes the catalog handlers.
 */
export function registerCatalogIpc({ window, catalog }: RegisterCatalogIpcOptions): () => void {
  ipcMain.handle(IpcChannel.hideSession, (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
    answerBridgeRequest({
      event,
      window,
      action: async (): Promise<null> => {
        const input = parseBridgeInput({ schema: SessionReferenceInputSchema, payload })
        ensureLocalNode({ nodeId: input.nodeId })
        await catalog.hideSession(input)
        return null
      }
    })
  )

  ipcMain.handle(
    IpcChannel.getPreferences,
    (event: IpcMainInvokeEvent): Promise<BridgeResult<DesktopPreferences>> =>
      answerBridgeRequest({ event, window, action: (): DesktopPreferences => catalog.getPreferences() })
  )

  ipcMain.handle(
    IpcChannel.savePreferences,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<DesktopPreferences>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): DesktopPreferences =>
          catalog.savePreferences(parseBridgeInput({ schema: PreferencesUpdateSchema, payload }))
      })
  )

  ipcMain.handle(
    IpcChannel.listHiddenSessions,
    (event: IpcMainInvokeEvent): Promise<BridgeResult<LocalSessionSummary[]>> =>
      answerBridgeRequest({ event, window, action: (): Promise<LocalSessionSummary[]> => catalog.listHiddenSessions() })
  )

  ipcMain.handle(IpcChannel.unhideSession, (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
    answerBridgeRequest({
      event,
      window,
      action: (): null => {
        const input = parseBridgeInput({ schema: SessionReferenceInputSchema, payload })
        ensureLocalNode({ nodeId: input.nodeId })
        catalog.unhideSession(input)
        return null
      }
    })
  )

  return (): void => {
    ipcMain.removeHandler(IpcChannel.listHiddenSessions)
    ipcMain.removeHandler(IpcChannel.unhideSession)
    ipcMain.removeHandler(IpcChannel.hideSession)
    ipcMain.removeHandler(IpcChannel.getPreferences)
    ipcMain.removeHandler(IpcChannel.savePreferences)
  }
}
