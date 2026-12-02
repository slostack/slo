/**
 * Single-instance guard for the desktop app (113.a.2.11 §5.1).
 *
 * The lock is requested before anything starts, so a refused launch builds no runtime, no helper and no window.
 * Only the instance that holds the lock hears about second launches, and each one brings the main window forward.
 */

/** The Electron `App` methods the guard uses. Electron's `app` satisfies it; tests pass a fake. */
export interface SingleInstanceApp {
  requestSingleInstanceLock(): boolean
  quit(): void
  on(event: 'second-instance', listener: () => void): void
}

/** The window methods a second launch needs. Electron's BrowserWindow satisfies it. */
export interface RevealableWindow {
  isMinimized(): boolean
  restore(): void
  focus(): void
}

export interface GuardSingleInstanceOptions {
  readonly app: SingleInstanceApp
  /** Starts the app. Called only in the instance that holds the lock. */
  readonly startup: () => void
  /** The window a second launch brings forward. Read at each second launch, because the window opens after startup. */
  readonly mainWindow: () => RevealableWindow | null
}

/** Holds the lock or yields it. A refused lock quits this process and returns without calling `startup`. */
export function guardSingleInstance({ app, startup, mainWindow }: GuardSingleInstanceOptions): void {
  if (!app.requestSingleInstanceLock()) {
    app.quit()
    return
  }
  app.on('second-instance', (): void => {
    revealWindow({ window: mainWindow() })
  })
  startup()
}

/** Restores the window first when it is minimized, then focuses it. Does nothing when no window is open. */
function revealWindow({ window }: { readonly window: RevealableWindow | null }): void {
  if (window === null) return
  if (window.isMinimized()) window.restore()
  window.focus()
}
