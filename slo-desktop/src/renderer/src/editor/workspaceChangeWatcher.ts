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
 * Notices disk changes to open files by polling (114.a.5 §6.6), and (114.a.6) at once when the agent's `edit` or
 * `write` result for the shown worktree arrives ({@link checkAfterChange}).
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
  /** The one check queued behind a running one by {@link checkAfterChange}. */
  private followingCheck: Promise<void> | null = null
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
    return this.runCheck()
  }

  private runCheck(): Promise<void> {
    this.runningCheck = this.options.checkDisk().finally((): void => {
      this.runningCheck = null
    })
    return this.runningCheck
  }

  // 114.a.6
  /**
   * The agent just changed a file of the shown worktree: check now, without waiting for the poll or for the window's
   * focus (the change came from the chat the user is reading). A check already running may have sent its stat before
   * the change, so one more check runs right after it.
   *
   * @returns {Promise<void>} Settles when the check that sees the change is done.
   */
  checkAfterChange(): Promise<void> {
    if (!this.options.isPanelVisible()) return Promise.resolve()
    const running: Promise<void> | null = this.runningCheck
    if (running === null) return this.runCheck()
    this.followingCheck ??= running.then((): Promise<void> => {
      this.followingCheck = null
      return this.runningCheck ?? this.runCheck()
    })
    return this.followingCheck
  }

  dispose(): void {
    if (this.intervalId !== null) window.clearInterval(this.intervalId)
    this.intervalId = null
    window.removeEventListener('focus', this.handleFocus)
    window.removeEventListener('blur', this.handleBlur)
  }
}
