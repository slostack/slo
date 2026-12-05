import { app, BrowserWindow, dialog, Menu, session, shell, type BrowserWindowConstructorOptions } from 'electron'
import { userInfo } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import {
  IpcChannel,
  type HelperStatus,
  type HostStoppedNotice,
  type IpcChannelName,
  type NodeView
} from '../shared/contract'
import { appMenuTemplate } from './appMenu'
import { isExternalLinkUrl } from './externalLinks'
import { createDesktopRuntime, type DesktopRuntime } from './desktopRuntime'
import type { SloHelperProcess } from './helper/sloHelperProcess'
import { registerAuthIpc, type AuthIpcHandle } from './ipc/registerAuthIpc'
import { registerCatalogIpc } from './ipc/registerCatalogIpc'
import { registerNodeIpc } from './ipc/registerNodeIpc'
import { registerSessionHostIpc } from './ipc/registerSessionHostIpc'
import { registerSessionIpc } from './ipc/registerSessionIpc'
import { registerSettingsIpc } from './ipc/registerSettingsIpc'
import { registerWorkspaceIpc } from './ipc/registerWorkspaceIpc'
import { loginShellPath } from './process/loginShellPath'
import { guardSingleInstance } from './singleInstance'

/** Services live for the whole app run. Windows come and go on macOS, so they are not tied to one. */
let helperStatus: HelperStatus = 'offline'
let mainWindow: BrowserWindow | null = null
/** The sign-in handle of the open window. Null when no window is open. */
let windowAuth: AuthIpcHandle | null = null
let runtime: DesktopRuntime | null = null
/** `before-quit` shuts the services down once. `stopping` blocks a second quit request while that runs. */
let quitState: 'running' | 'stopping' | 'stopped' = 'running'

function startDesktop(): void {
  denyBrowserPermissions()
  Menu.setApplicationMenu(Menu.buildFromTemplate(appMenuTemplate({ platform: process.platform })))
  const services: DesktopRuntime = createDesktopRuntime({
    catalogFilePath: join(app.getPath('userData'), 'desktop.db'),
    onHelperEvent: (frame) => {
      switch (frame.kind) {
        case 'history':
          sendToWindow({ channel: IpcChannel.followUpdate, payload: frame.notice })
          return
        case 'authentication':
          windowAuth?.receiveUpdate({ update: frame.update, authorizationPageUrl: frame.authorizationPageUrl })
          return
      }
    },
    onHelperExit: () => {
      publishHelperStatus('offline')
      windowAuth?.helperStopped()
    },
    onHostStopped: (notice: HostStoppedNotice) => {
      sendToWindow({ channel: IpcChannel.hostStopped, payload: notice })
    },
    onNodeStatus: (view: NodeView) => {
      sendToWindow({ channel: IpcChannel.nodeStatus, payload: view })
    },
    localStatus: () => helperStatus
  })
  runtime = services
  services.helper.start()
  publishHelperStatus('connected')
  services.nodes.connectSavedNodes()
  openMainWindow(services)

  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) openMainWindow(services)
  })
}

function openMainWindow(services: DesktopRuntime): void {
  const window = new BrowserWindow({
    width: 900,
    height: 600,
    minWidth: 480,
    minHeight: 320,
    title: 'Slo Desktop',
    ...platformTitleBarOptions(),
    webPreferences: {
      preload: join(__dirname, '../preload/index.cjs'),
      nodeIntegration: false,
      contextIsolation: true,
      sandbox: true
    }
  })
  mainWindow = window
  const disposers: Array<() => void> = [
    registerSessionIpc({
      window,
      helperFor: (input) => services.nodes.helperFor(input),
      catalog: services.catalog,
      reconnect: () => restartHelper(services.helper),
      remoteSessions: () => services.nodes.remoteSessions()
    }),
    registerCatalogIpc({ window, catalog: services.catalog }),
    registerSessionHostIpc({ window, supervisor: services.hosts, catalog: services.catalog }),
    registerNodeIpc({ window, nodes: services.nodes }),
    registerWorkspaceIpc({ window, helperFor: (input) => services.nodes.helperFor(input) }),
    // 114.b.S
    registerSettingsIpc({ window, helperFor: (input) => services.nodes.helperFor(input) })
  ]
  const authHandle: AuthIpcHandle = registerAuthIpc({ window, helper: () => services.helper })
  disposers.push(authHandle.dispose)
  windowAuth = authHandle
  guardNavigation(window)
  window.webContents.on('did-finish-load', () => {
    window.webContents.send(IpcChannel.helperStatus, helperStatus)
  })
  window.on('closed', () => {
    disposers.forEach((dispose: () => void) => {
      dispose()
    })
    mainWindow = null
    windowAuth = null
  })
  void window.loadURL(appPageUrl())
}

/**
 * Where macOS draws the traffic lights in the hidden-inset title bar. The sidebar brand clears them with
 * `--window-controls-inset` in styles/sidebar.css, so change the two together.
 */
const MACOS_TRAFFIC_LIGHT_POSITION: { readonly x: number; readonly y: number } = { x: 16, y: 20 }

function platformTitleBarOptions(): Pick<BrowserWindowConstructorOptions, 'titleBarStyle' | 'trafficLightPosition'> {
  if (process.platform !== 'darwin') return {}
  return { titleBarStyle: 'hiddenInset', trafficLightPosition: MACOS_TRAFFIC_LIGHT_POSITION }
}

/** The app uses no browser permission (camera, microphone, location, notifications), so every request is refused. */
function denyBrowserPermissions(): void {
  session.defaultSession.setPermissionRequestHandler((_webContents, _permission, callback) => {
    callback(false)
  })
  session.defaultSession.setPermissionCheckHandler(() => false)
}

/** Opens web and mail links in the user's default app, and keeps every other navigation inside the app page. */
function guardNavigation(window: BrowserWindow): void {
  window.webContents.setWindowOpenHandler(({ url }) => {
    if (isExternalLinkUrl({ url })) void shell.openExternal(url)
    return { action: 'deny' }
  })
  window.webContents.on('will-navigate', (event, url) => {
    if (!isAppPageUrl(url)) event.preventDefault()
  })
}

async function restartHelper(helper: SloHelperProcess): Promise<void> {
  await helper.stop()
  helper.start()
  publishHelperStatus('connected')
}

/** The local node's view follows the helper status (113.a.2.9 §5.5), so both are published together. */
function publishHelperStatus(status: HelperStatus): void {
  helperStatus = status
  sendToWindow({ channel: IpcChannel.helperStatus, payload: status })
  if (runtime !== null) sendToWindow({ channel: IpcChannel.nodeStatus, payload: runtime.nodes.localView() })
}

function sendToWindow(input: { readonly channel: IpcChannelName; readonly payload: unknown }): void {
  if (mainWindow === null || mainWindow.isDestroyed()) return
  mainWindow.webContents.send(input.channel, input.payload)
}

/** Dev server URL under electron-vite, otherwise the built renderer page. */
function appPageUrl(): string {
  return process.env.ELECTRON_RENDERER_URL ?? pathToFileURL(join(__dirname, '../renderer/index.html')).href
}

function isAppPageUrl(url: string): boolean {
  const target = withoutFragment(url)
  return target !== null && target === withoutFragment(appPageUrl())
}

function withoutFragment(url: string): string | null {
  if (!URL.canParse(url)) return null
  const parsed = new URL(url)
  parsed.hash = ''
  return parsed.href
}

/** Time the login shell has to print PATH at startup. A slow profile delays the window by at most this much. */
const LOGIN_SHELL_PATH_TIMEOUT_MS = 3_000

/**
 * A packaged app opened from Finder or the Dock starts with launchd's minimal PATH, so `slo` and other tools
 * the user installed are not found. Adopt the login shell's PATH before any child process starts. `npm run dev`
 * already runs from a terminal, and a failed lookup keeps the PATH the app was given.
 */
async function adoptLoginShellPath(): Promise<void> {
  if (!app.isPackaged || process.platform === 'win32') return
  const shellPath: string | null = await loginShellPath({
    shell: userInfo().shell ?? '/bin/sh',
    timeoutMs: LOGIN_SHELL_PATH_TIMEOUT_MS
  })
  if (shellPath !== null) process.env.PATH = shellPath
}

// The lock comes before any runtime, helper or window (113.a.2.11 §5.1). A refused lock quits here and starts nothing.
guardSingleInstance({
  app,
  mainWindow: () => mainWindow,
  startup: () => {
    // A failed start leaves nothing running, so exit at once rather than quit through before-quit.
    // The error box matters because an app launched from Finder has no visible console.
    app
      .whenReady()
      .then(adoptLoginShellPath)
      .then(startDesktop)
      .catch((error: unknown) => {
        console.error('[slo-desktop] startup failed', error)
        dialog.showErrorBox('Slo Desktop could not start', 'The desktop database could not be opened. See the log for details.')
        app.exit(1)
      })
  }
})

// Electron does not await async listeners, so quitting closes the services here and then quits again.
app.on('before-quit', (event) => {
  const services: DesktopRuntime | null = runtime
  if (quitState === 'stopped' || services === null) return
  event.preventDefault()
  if (quitState === 'stopping') return
  quitState = 'stopping'
  void services
    .close()
    .catch((error: unknown) => {
      console.error('[slo-desktop] shutdown failed', error)
    })
    .finally(() => {
      quitState = 'stopped'
      app.quit()
    })
})

app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') app.quit()
})
