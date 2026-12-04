/** How often open files are checked against the disk while the editor is in view (114 §6.6). */
export const WORKSPACE_POLL_INTERVAL_MS: number = 5_000

export interface WorkspaceChangeWatcherOptions {
  /** Whether the editor panel is open and shows a worktree; the poll runs only then. */
  readonly isPanelVisible: () => boolean
  /** One check of the shown worktree's open files (`EditorWorkspace.checkDisk`). Never rejects. */
  readonly checkDisk: () => Promise<void>
  readonly intervalMs?: number
}

/**
 * Notices disk changes to open files by polling (114.a.5 §6.6). 114.a.6 adds the event trigger (a `tool_result`
 * for `edit` or `write` of an open path asks for one check at once).
 *
 * WHAT: Every {@link WORKSPACE_POLL_INTERVAL_MS}, while the panel is visible and the window has focus, runs one
 * check; also runs one when the window regains focus. Never two checks at once: a tick during a check is skipped.
 * WHO: `EditorWiring` starts one for the window. What a changed file means is the workspace's decision.
 * WHEN: From the app start until {@link dispose}.
 */
export class WorkspaceChangeWatcher {
  private readonly options: WorkspaceChangeWatcherOptions
  private isWindowFocused: boolean = document.hasFocus()
  private runningCheck: Promise<void> | null = null
  private intervalId: number | null = null
  private readonly handleFocus = (): void => {
    this.isWindowFocused = true
    void this.checkNow()
  }
  private readonly handleBlur = (): void => {
    this.isWindowFocused = false
  }

  constructor(options: WorkspaceChangeWatcherOptions) {
    this.options = options
  }

  start(): void {
    if (this.intervalId !== null) return
    window.addEventListener('focus', this.handleFocus)
    window.addEventListener('blur', this.handleBlur)
    this.intervalId = window.setInterval((): void => void this.checkNow(), this.options.intervalMs ?? WORKSPACE_POLL_INTERVAL_MS)
  }

  /**
   * Runs one check unless the panel is hidden, the window is not focused, or a check is already running.
   *
   * @returns {Promise<void>} Settles when this check (or the one already running) is done.
   */
  checkNow(): Promise<void> {
    if (this.runningCheck !== null) return this.runningCheck
    if (!this.isWindowFocused || !this.options.isPanelVisible()) return Promise.resolve()
    this.runningCheck = this.options.checkDisk().finally((): void => {
      this.runningCheck = null
    })
    return this.runningCheck
  }

  dispose(): void {
    if (this.intervalId !== null) window.clearInterval(this.intervalId)
    this.intervalId = null
    window.removeEventListener('focus', this.handleFocus)
    window.removeEventListener('blur', this.handleBlur)
  }
}
