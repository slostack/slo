/**
 * Registers the provider sign-in channels for one window (113.a.2.8 §9.7). The attempt state and its rules
 * live in {@link AuthAttemptRegistry}; this file connects the registry to Electron and to the helper, and
 * keeps each handler a single call. Every handler answers through {@link answerBridgeRequest}, as the
 * session channels do.
 */
import { clipboard, ipcMain, shell, type BrowserWindow, type IpcMainInvokeEvent } from 'electron'
import { AuthAttemptRegistry } from '../auth/authAttemptRegistry'
import type { SloHelperProcess } from '../helper/sloHelperProcess'
import {
  IpcChannel,
  ProviderSignInReferenceInputSchema,
  StartProviderSignInInputSchema,
  SubmitAuthorizationResponseInputSchema,
  type BridgeResult,
  type IpcChannelName,
  type ProviderAuthentication,
  type ProviderSignInUpdate
} from '../../shared/contract'
import { answerBridgeRequest, parseBridgeInput } from './bridgeRequest'

/** Every channel this file registers. Keep in step with the `ipcMain.handle` calls in {@link registerAuthIpc}. */
const AUTH_CHANNELS: readonly IpcChannelName[] = [
  IpcChannel.listProviderAuthentications,
  IpcChannel.startProviderSignIn,
  IpcChannel.submitAuthorizationResponse,
  IpcChannel.cancelProviderSignIn,
  IpcChannel.openAuthorizationPage,
  IpcChannel.copyAuthorizationLink
]

/** Inputs for {@link registerAuthIpc}. */
export interface RegisterAuthIpcOptions {
  /** The only window whose main frame may call the channels. */
  readonly window: BrowserWindow
  /** Returns the helper that answers requests. Evaluated on every call, so a restart is visible. */
  readonly helper: () => SloHelperProcess
}

/** What the app feeds one window's sign-in. Returned by {@link registerAuthIpc}. */
export interface AuthIpcHandle {
  /** Applies one helper update. An update for an attempt the window does not own is dropped. */
  readonly receiveUpdate: (input: {
    readonly update: ProviderSignInUpdate
    readonly authorizationPageUrl: string | null
  }) => void
  /** Fails the window's active attempt because the helper process exited. */
  readonly helperStopped: () => void
  /**
   * Cancels the active attempt and removes the handlers. Call when the window closes, because `ipcMain`
   * accepts one handler per channel.
   */
  readonly dispose: () => void
}

/**
 * Registers the six sign-in handlers for one window and returns the handle that receives helper events.
 *
 * @param {RegisterAuthIpcOptions} options - The window allowed to call, and the helper that answers.
 * @returns {AuthIpcHandle} The handle the app uses to feed updates in and to dispose the registration.
 */
export function registerAuthIpc({ window, helper }: RegisterAuthIpcOptions): AuthIpcHandle {
  const registry: AuthAttemptRegistry = new AuthAttemptRegistry({
    request: (input) => helper().request(input),
    publishUpdate: (update: ProviderSignInUpdate): void => {
      if (window.isDestroyed()) return
      window.webContents.send(IpcChannel.providerSignInUpdate, update)
    },
    openExternal: (url: string): Promise<void> => shell.openExternal(url),
    writeClipboard: (text: string): void => {
      clipboard.writeText(text)
    }
  })
  window.webContents.on('did-start-navigation', (event) => {
    // A reload or a new page drops the renderer that started the attempt. Same-document changes keep it.
    if (event.isMainFrame && !event.isSameDocument) void registry.releaseAll()
  })
  window.webContents.on('render-process-gone', () => {
    void registry.releaseAll()
  })

  ipcMain.handle(
    IpcChannel.listProviderAuthentications,
    (event: IpcMainInvokeEvent): Promise<BridgeResult<ProviderAuthentication[]>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<ProviderAuthentication[]> =>
          helper().request({ operation: 'list_provider_authentications', payload: {} })
      })
  )

  ipcMain.handle(
    IpcChannel.startProviderSignIn,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<null> =>
          registry.start(parseBridgeInput({ schema: StartProviderSignInInputSchema, payload }))
      })
  )

  ipcMain.handle(
    IpcChannel.submitAuthorizationResponse,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<null> =>
          registry.submitResponse(parseBridgeInput({ schema: SubmitAuthorizationResponseInputSchema, payload }))
      })
  )

  ipcMain.handle(
    IpcChannel.cancelProviderSignIn,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<null> =>
          registry.cancel(parseBridgeInput({ schema: ProviderSignInReferenceInputSchema, payload }))
      })
  )

  ipcMain.handle(
    IpcChannel.openAuthorizationPage,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): Promise<null> =>
          registry.openAuthorizationPage(parseBridgeInput({ schema: ProviderSignInReferenceInputSchema, payload }))
      })
  )

  // The sandboxed renderer has no clipboard permission, so the page link is copied here (113.a.2.8 §9.5).
  ipcMain.handle(
    IpcChannel.copyAuthorizationLink,
    (event: IpcMainInvokeEvent, payload: unknown): Promise<BridgeResult<null>> =>
      answerBridgeRequest({
        event,
        window,
        action: (): null =>
          registry.copyAuthorizationLink(parseBridgeInput({ schema: ProviderSignInReferenceInputSchema, payload }))
      })
  )

  return {
    receiveUpdate: (input): void => {
      registry.receiveUpdate(input)
    },
    helperStopped: (): void => {
      registry.helperStopped()
    },
    dispose: (): void => {
      AUTH_CHANNELS.forEach((channel: IpcChannelName): void => {
        ipcMain.removeHandler(channel)
      })
      void registry.releaseAll()
    }
  }
}
