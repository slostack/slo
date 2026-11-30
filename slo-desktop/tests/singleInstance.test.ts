import { describe, expect, it } from 'vitest'
import { guardSingleInstance, type RevealableWindow, type SingleInstanceApp } from '../src/main/singleInstance'

/** 113.a.2.11 §5.1: one app instance holds the lock; a second launch only brings the main window forward. */

/** Stands in for Electron's App: records quit calls and delivers second launches to the registered listeners. */
class FakeApp implements SingleInstanceApp {
  readonly lockGranted: boolean
  quitCount: number = 0
  private readonly secondInstanceListeners: Array<() => void> = []

  constructor({ lockGranted }: { readonly lockGranted: boolean }) {
    this.lockGranted = lockGranted
  }

  requestSingleInstanceLock(): boolean {
    return this.lockGranted
  }

  quit(): void {
    this.quitCount += 1
  }

  on(event: 'second-instance', listener: () => void): void {
    if (event === 'second-instance') this.secondInstanceListeners.push(listener)
  }

  /** Electron emits `second-instance` in the lock holder when another launch of the app starts. */
  emitSecondInstance(): void {
    this.secondInstanceListeners.forEach((listener: () => void): void => {
      listener()
    })
  }
}

/** Stands in for BrowserWindow: counts restore and focus calls. */
class FakeWindow implements RevealableWindow {
  private minimized: boolean
  restoreCount: number = 0
  focusCount: number = 0

  constructor({ minimized }: { readonly minimized: boolean }) {
    this.minimized = minimized
  }

  isMinimized(): boolean {
    return this.minimized
  }

  restore(): void {
    this.restoreCount += 1
    this.minimized = false
  }

  focus(): void {
    this.focusCount += 1
  }
}

describe('guardSingleInstance (113.a.2.11 §5.1)', (): void => {
  it('quits and starts nothing when another instance already holds the lock', (): void => {
    const app: FakeApp = new FakeApp({ lockGranted: false })
    let startupCount: number = 0

    guardSingleInstance({
      app,
      startup: (): void => {
        startupCount += 1
      },
      mainWindow: (): null => null
    })

    expect(app.quitCount).toBe(1)
    expect(startupCount).toBe(0)
  })

  it('starts once and does not quit when this instance holds the lock', (): void => {
    const app: FakeApp = new FakeApp({ lockGranted: true })
    let startupCount: number = 0

    guardSingleInstance({
      app,
      startup: (): void => {
        startupCount += 1
      },
      mainWindow: (): null => null
    })

    expect(startupCount).toBe(1)
    expect(app.quitCount).toBe(0)
  })

  it('restores a minimized main window and focuses it when a second launch arrives', (): void => {
    const app: FakeApp = new FakeApp({ lockGranted: true })
    const window: FakeWindow = new FakeWindow({ minimized: true })
    guardSingleInstance({ app, startup: (): void => {}, mainWindow: (): FakeWindow => window })

    app.emitSecondInstance()

    expect(window.restoreCount).toBe(1)
    expect(window.focusCount).toBe(1)
  })

  it('focuses without restoring when the main window is not minimized', (): void => {
    const app: FakeApp = new FakeApp({ lockGranted: true })
    const window: FakeWindow = new FakeWindow({ minimized: false })
    guardSingleInstance({ app, startup: (): void => {}, mainWindow: (): FakeWindow => window })

    app.emitSecondInstance()

    expect(window.restoreCount).toBe(0)
    expect(window.focusCount).toBe(1)
  })

  it('focuses the window that is open at the second launch, not the one open at startup', (): void => {
    const app: FakeApp = new FakeApp({ lockGranted: true })
    let openWindow: FakeWindow | null = null
    guardSingleInstance({ app, startup: (): void => {}, mainWindow: (): FakeWindow | null => openWindow })

    const laterWindow: FakeWindow = new FakeWindow({ minimized: false })
    openWindow = laterWindow
    app.emitSecondInstance()

    expect(laterWindow.focusCount).toBe(1)
  })

  it('does nothing and does not throw when a second launch arrives with no main window open', (): void => {
    const app: FakeApp = new FakeApp({ lockGranted: true })
    guardSingleInstance({ app, startup: (): void => {}, mainWindow: (): null => null })

    expect((): void => app.emitSecondInstance()).not.toThrow()
    expect(app.quitCount).toBe(0)
  })
})
