import type { WorkspaceChangedFile, WorkspaceGitStatus } from '../../../shared/contract'
import { TimedCopyFeedback, type CopyText } from '../chat/actions/cardCopy'
import { buildElement } from '../dom/buildElement'
import { ChangesList } from './changesList'
import type { CaretReport } from './codeEditorEngine'
import { ConflictBanner, type BannerAction, type BannerPrompt } from './conflictBanner'
import { EditorStatusBar } from './editorStatusBar'
import type { EditorWorkspace, OpenDocument, ShownDiff } from './editorWorkspace'
import { FileExplorer } from './fileExplorer'
import { FileTabs } from './fileTabs'
import { QuickOpen } from './quickOpen'

/** Where the panel width is kept between launches (114 §6.10). */
export const EDITOR_WIDTH_STORAGE_KEY: string = 'slo.editor.widthPx'
export const EDITOR_WIDTH_MIN_PX: number = 320
/** Largest share of the window the panel may take when not maximised. */
export const EDITOR_WIDTH_MAX_RATIO: number = 0.7
const EDITOR_WIDTH_DEFAULT_PX: number = 560
const MAXIMISED_CLASS: string = 'editor-panel--maximised'

/** The header's buttons, in the order the header shows them. */
const PANEL_ACTIONS = ['copy-path', 'wrap', 'maximise', 'close'] as const
type PanelAction = (typeof PANEL_ACTIONS)[number]
const COPY_PATH_LABEL: string = 'Copy path'
/** A button of the diff bar (114.a.6). */
type DiffBarAction = 'layout' | 'close'
const DIFF_LAYOUT_BUTTON_LABEL: Readonly<Record<ShownDiff['layout'], string>> = { side_by_side: 'Inline', inline: 'Side by side' }
/** What the left column shows (114.b.E): the file tree or the Changes list. */
type SidebarView = 'files' | 'changes'
const DETACHED_HEAD_LABEL: string = 'detached HEAD'
/** One shared empty list, so the explorer sees "no change" as the same answer on every redraw and skips its redraw. */
const NO_CHANGES: readonly WorkspaceChangedFile[] = []

export interface EditorPanelOptions {
  /** A file chosen in the explorer or quick open. The owner opens it and reports failures. */
  readonly onOpenFile: (input: { readonly path: string }) => void
  /** Window width for the 70 % limit. Defaults to `window.innerWidth`. */
  readonly viewportWidthPx?: () => number
  /** Compare on the conflict banner (the slice 6 hook): shows the disk text beside the buffer. Absent hides the button. */
  readonly onCompare?: (input: { readonly workspace: EditorWorkspace; readonly documentId: string }) => void
  /** The Wrap button (114.a.6): long lines wrap in the file and diff views, or stop wrapping. */
  readonly onWordWrapChanged?: (input: { readonly isOn: boolean }) => void
  /** 114.b.E: a row of the Changes list was chosen; the owner shows its diff against HEAD. Absent hides the list. */
  readonly onOpenDiff?: (input: { readonly path: string }) => void
  /** The clipboard (the bridge's `copyText`) for the header's Copy path button (113.a.2.7 §6). Absent leaves the button out. */
  readonly copyText?: CopyText
}

/**
 * The editor panel right of the chat (114 §6.5.1): explorer, file tabs, the banner (conflicts, read-only reasons and
 * questions), the diff bar (114.a.6: what a shown diff compares, Inline / Side by side, Close), the engine's surface and
 * quick open. It is layout only: it tells the shown {@link EditorWorkspace}
 * what the user chose (activate, save, close, a conflict choice) and redraws from it. The one state it keeps is the
 * question it is asking (discard before Reload, Save/Discard/Cancel before closing unsaved text).
 *
 * Keys are bound on the panel root, so the composer keeps its own: ⌘P quick open, ⌘S save the active file (Monaco
 * also reports ⌘S typed inside it), ⌘W close the active tab.
 */
export class EditorPanel {
  readonly element: HTMLElement
  private readonly options: EditorPanelOptions
  private readonly titleElement: HTMLElement = buildElement({ tagName: 'span', className: 'editor-panel__title', text: 'Editor' })
  /** 114.b.E: the worktree's path and branch beside the title. */
  private readonly locationElement: HTMLElement = buildElement({ tagName: 'span', className: 'editor-panel__location' })
  /** Copies the worktree path, as the chat header does; null when the owner gave no clipboard. */
  private readonly worktreePathCopy: TimedCopyFeedback | null
  private readonly copyPathButton: HTMLButtonElement = buildPanelButton({ action: 'copy-path', label: COPY_PATH_LABEL })
  private readonly panelActions: Readonly<Record<PanelAction, () => void>> = {
    'copy-path': (): void => void this.copyWorktreePath(),
    wrap: (): void => this.toggleWordWrap(),
    maximise: (): void => void this.element.classList.toggle(MAXIMISED_CLASS),
    close: (): void => this.close()
  }
  private readonly surfaceElement: HTMLElement = buildElement({ tagName: 'div', className: 'editor-panel__surface' })
  private readonly explorerSlot: HTMLElement = buildElement({ tagName: 'div', className: 'editor-panel__files' })
  // 114.b.E
  private readonly sidebarTabs: HTMLElement = buildSidebarTabs()
  private readonly changesList: ChangesList
  private sidebarView: SidebarView = 'files'
  private readonly statusBar: EditorStatusBar = new EditorStatusBar()
  private readonly diffBar: HTMLElement = buildDiffBar()
  private readonly wrapButton: HTMLButtonElement = buildPanelButton({ action: 'wrap', label: 'Wrap' })
  private readonly tabs: FileTabs
  private readonly quickOpen: QuickOpen
  private readonly banner: ConflictBanner
  private workspace: EditorWorkspace | null = null
  private explorer: FileExplorer | null = null
  /** The question the banner asks, and about which document; null when it asks nothing. */
  private prompt: { readonly documentId: string; readonly kind: BannerPrompt } | null = null

  constructor(options: EditorPanelOptions) {
    this.options = options
    this.worktreePathCopy =
      options.copyText === undefined ? null : new TimedCopyFeedback({ copyText: options.copyText, onLabelChange: (): void => this.renderCopyPathButton() })
    this.tabs = new FileTabs({
      onActivate: ({ documentId }: { readonly documentId: string }): void => this.updateWorkspace({ change: (workspace: EditorWorkspace) => workspace.activate({ documentId }) }),
      onClose: ({ documentId }: { readonly documentId: string }): void => this.requestClose({ documentId })
    })
    this.banner = new ConflictBanner({
      showsCompare: options.onCompare !== undefined,
      onAction: ({ action, documentId }: { readonly action: BannerAction; readonly documentId: string }): void =>
        void this.runBannerAction({ action, documentId })
    })
    this.changesList = new ChangesList({ onOpenDiff: (input: { readonly path: string }): void => this.options.onOpenDiff?.(input) })
    this.sidebarTabs.addEventListener('click', (event: MouseEvent): void => {
      const tab: HTMLElement | null = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-sidebar-view]') : null
      if (tab !== null) this.showSidebarView({ view: tab.dataset.sidebarView as SidebarView })
    })
    this.quickOpen = new QuickOpen({
      listFiles: () => this.requireWorkspace().listFiles(),
      onOpenFile: (input: { readonly path: string }): void => this.options.onOpenFile(input)
    })
    this.diffBar.addEventListener('click', (event: MouseEvent): void => {
      const button: HTMLElement | null = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-diff-action]') : null
      if (button !== null) this.runDiffBarAction({ action: button.dataset.diffAction as DiffBarAction })
    })
    this.element = this.buildLayout()
    this.element.hidden = true
    this.element.addEventListener('keydown', (event: KeyboardEvent): void => this.handleShortcut({ event }))
    this.applyWidth({ widthPx: readSavedWidthPx() ?? EDITOR_WIDTH_DEFAULT_PX })
  }

  /** The element the engine draws into. */
  surfaceHost(): HTMLElement {
    return this.surfaceElement
  }

  isOpen(): boolean {
    return !this.element.hidden
  }

  open(): void {
    this.element.hidden = false
  }

  close(): void {
    this.quickOpen.close()
    this.element.hidden = true
  }

  /** Binds the explorer, tabs and quick open to one worktree's workspace and draws it. */
  showWorkspace({ workspace }: { readonly workspace: EditorWorkspace }): void {
    if (this.workspace !== workspace) {
      this.workspace = workspace
      this.explorer = new FileExplorer({
        listDirectory: (input: { readonly directory: string }) => workspace.listDirectory(input),
        onOpenFile: (input: { readonly path: string }): void => this.options.onOpenFile(input),
        onRefresh: (): void => workspace.refreshListings()
      })
      this.explorerSlot.replaceChildren(this.explorer.element)
      this.titleElement.textContent = worktreeNameOf({ key: workspace.key })
      this.titleElement.title = workspace.key
      this.worktreePathCopy?.clear()
      void this.explorer.load().catch((): void => undefined)
      workspace.showActive()
    }
    this.render()
  }

  /** Expands the explorer down to a folder and marks it. */
  async revealDirectory({ path }: { readonly path: string }): Promise<void> {
    await this.explorer?.revealDirectory({ path })
  }

  // 114.b.E
  /** The engine's caret moved (or another document shows): only the status bar redraws. */
  showCaret({ caret }: { readonly caret: CaretReport }): void {
    this.statusBar.caretMoved({ caret })
    this.renderStatusBar()
  }

  /** Redraws the tabs, the banner, the diff bar, the git status and the status bar from the shown workspace. */
  render(): void {
    const workspace: EditorWorkspace | null = this.workspace
    this.tabs.render({ documents: workspace?.documents() ?? [], activeDocumentId: workspace?.activeDocumentId() ?? null })
    const active: OpenDocument | null = workspace?.activeDocument() ?? null
    if (this.prompt !== null && this.prompt.documentId !== active?.documentId) this.prompt = null
    this.banner.render({
      document: active,
      prompt: this.prompt?.kind ?? null,
      isConnected: workspace?.isConnected() ?? true,
      nodeLabel: workspace?.nodeLabel ?? ''
    })
    this.renderDiffBar({ diff: workspace?.shownDiff() ?? null })
    this.renderGitStatus({ gitStatus: workspace?.gitStatus() ?? null })
    this.renderStatusBar()
  }

  private renderStatusBar(): void {
    this.statusBar.render({ document: this.workspace?.activeDocument() ?? null, nodeLabel: this.workspace?.nodeLabel ?? '' })
  }

  // 114.b.E
  /** The header's path and branch, the explorer markers, and the Files / Changes switch with its count. */
  private renderGitStatus({ gitStatus }: { readonly gitStatus: WorkspaceGitStatus | null }): void {
    const locationText: string = locationTextOf({ worktreePath: this.workspace?.worktreePath ?? null, gitStatus })
    this.locationElement.textContent = locationText
    this.locationElement.title = locationText
    this.renderCopyPathButton()
    this.explorer?.showChanges({ changes: gitStatus?.changes ?? NO_CHANGES })
    const hasChangesList: boolean = gitStatus?.isRepository === true && this.options.onOpenDiff !== undefined
    if (!hasChangesList) this.sidebarView = 'files'
    this.sidebarTabs.hidden = !hasChangesList
    if (gitStatus !== null) this.changesList.render({ gitStatus })
    const countElement: Element | null = this.sidebarTabs.querySelector('.editor-panel__sidebar-count')
    if (countElement !== null) countElement.textContent = changeCountTextOf({ gitStatus })
    for (const tab of this.sidebarTabs.querySelectorAll<HTMLElement>('[data-sidebar-view]')) {
      tab.setAttribute('aria-selected', String(tab.dataset.sidebarView === this.sidebarView))
    }
    this.explorerSlot.hidden = this.sidebarView !== 'files'
    this.changesList.element.hidden = this.sidebarView !== 'changes'
  }

  /** Switches the left column; opening the Changes list reads the status again, so it shows the disk as it is now. */
  private showSidebarView({ view }: { readonly view: SidebarView }): void {
    this.sidebarView = view
    if (view === 'changes') void this.workspace?.refreshGitStatus()
    this.render()
  }

  // 114.a.6
  private renderDiffBar({ diff }: { readonly diff: ShownDiff | null }): void {
    this.diffBar.hidden = diff === null
    if (diff === null) return
    const title: Element | null = this.diffBar.querySelector('.editor-panel__diffbar-title')
    const layoutButton: Element | null = this.diffBar.querySelector('[data-diff-action="layout"]')
    if (title !== null) title.textContent = diff.title
    if (layoutButton !== null) layoutButton.textContent = DIFF_LAYOUT_BUTTON_LABEL[diff.layout]
  }

  private runDiffBarAction({ action }: { readonly action: DiffBarAction }): void {
    this.updateWorkspace({ change: (workspace: EditorWorkspace) => (action === 'layout' ? workspace.switchDiffLayout() : workspace.closeDiff()) })
  }

  // 114.a.5
  /** Closes a tab, first asking Save / Discard / Cancel when it holds unsaved text (114 §6.10). */
  private requestClose({ documentId }: { readonly documentId: string }): void {
    const workspace: EditorWorkspace | null = this.workspace
    const closing: OpenDocument | undefined = workspace?.documents().find((document: OpenDocument) => document.documentId === documentId)
    if (workspace === null || closing === undefined) return
    if (closing.hasUnsavedChanges) {
      workspace.activate({ documentId })
      this.prompt = { documentId, kind: 'unsaved_on_close' }
    } else {
      workspace.close({ documentId })
    }
    this.render()
  }

  /** Saves the active document; the workspace ignores a read-only, clean or conflicted one. */
  private async saveActive(): Promise<void> {
    const documentId: string | null = this.workspace?.activeDocumentId() ?? null
    if (documentId !== null) await this.runWorkspace({ change: (workspace: EditorWorkspace) => workspace.save({ documentId }) })
  }

  private async runBannerAction({ action, documentId }: { readonly action: BannerAction; readonly documentId: string }): Promise<void> {
    const document: OpenDocument | undefined = this.workspace?.documents().find((open: OpenDocument) => open.documentId === documentId)
    if (this.workspace === null || document === undefined) return
    this.prompt = null
    switch (action) {
      case 'compare':
        this.options.onCompare?.({ workspace: this.workspace, documentId })
        break
      case 'overwrite':
        await this.runWorkspace({ change: (workspace: EditorWorkspace) => workspace.resolveConflict({ documentId, choice: 'overwrite' }) })
        break
      case 'reload':
        if (document.hasUnsavedChanges) this.prompt = { documentId, kind: 'discard_on_reload' }
        else await this.runWorkspace({ change: (workspace: EditorWorkspace) => workspace.resolveConflict({ documentId, choice: 'reload' }) })
        break
      case 'confirm_discard':
        await this.runWorkspace({ change: (workspace: EditorWorkspace) => workspace.resolveConflict({ documentId, choice: 'reload' }) })
        break
      case 'keep_buffer':
        await this.runWorkspace({ change: (workspace: EditorWorkspace) => workspace.resolveConflict({ documentId, choice: 'keep_buffer' }) })
        break
      case 'save_then_close':
        await this.runWorkspace({ change: (workspace: EditorWorkspace) => workspace.save({ documentId }) })
        if (!document.hasUnsavedChanges) this.workspace.close({ documentId })
        break
      case 'close':
      case 'discard_then_close':
        this.workspace.close({ documentId })
        break
      case 'cancel':
        break
    }
    this.render()
  }

  /** Runs one workspace action that may take a helper round trip, then redraws. */
  private async runWorkspace({ change }: { readonly change: (workspace: EditorWorkspace) => Promise<void> }): Promise<void> {
    if (this.workspace === null) return
    const running: Promise<void> = change(this.workspace)
    this.render()
    await running
    this.render()
  }

  private updateWorkspace({ change }: { readonly change: (workspace: EditorWorkspace) => void }): void {
    if (this.workspace === null) return
    change(this.workspace)
    this.render()
  }

  private requireWorkspace(): EditorWorkspace {
    if (this.workspace === null) throw new Error('The editor panel shows no workspace yet.')
    return this.workspace
  }

  private handleShortcut({ event }: { readonly event: KeyboardEvent }): void {
    if (!(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey) return
    const key: string = event.key.toLowerCase()
    if (key === 'p' && this.workspace !== null) {
      event.preventDefault()
      void this.quickOpen.open().catch((): void => this.quickOpen.close())
      return
    }
    if (key === 's') {
      event.preventDefault()
      void this.saveActive()
      return
    }
    const activeId: string | null = this.workspace?.activeDocumentId() ?? null
    if (key === 'w' && activeId !== null) {
      event.preventDefault()
      this.requestClose({ documentId: activeId })
    }
  }

  /** Copy path shows while the shown worktree has a path; its label is the last copy's outcome for 1.5 s. */
  private renderCopyPathButton(): void {
    this.copyPathButton.hidden = (this.workspace?.worktreePath ?? null) === null
    this.copyPathButton.textContent = this.worktreePathCopy?.labelOr({ idleLabel: COPY_PATH_LABEL }) ?? COPY_PATH_LABEL
  }

  private async copyWorktreePath(): Promise<void> {
    await this.worktreePathCopy?.copy({ text: this.workspace?.worktreePath ?? null })
  }

  private toggleWordWrap(): void {
    const isOn: boolean = this.wrapButton.getAttribute('aria-pressed') !== 'true'
    this.wrapButton.setAttribute('aria-pressed', String(isOn))
    this.options.onWordWrapChanged?.({ isOn })
  }

  private buildLayout(): HTMLElement {
    const resizer: HTMLElement = buildElement({ tagName: 'div', className: 'editor-panel__resizer', attributes: { role: 'separator', 'aria-orientation': 'vertical', 'aria-label': 'Resize the editor' } })
    resizer.addEventListener('pointerdown', (event: PointerEvent): void => this.startResize({ event }))
    const head: HTMLElement = buildElement({
      tagName: 'header',
      className: 'editor-panel__head',
      children: [
        this.titleElement,
        this.locationElement,
        ...(this.worktreePathCopy === null ? [] : [this.copyPathButton]),
        this.wrapButton,
        buildPanelButton({ action: 'maximise', label: 'Maximise' }),
        buildPanelButton({ action: 'close', label: 'Close' })
      ]
    })
    head.addEventListener('click', (event: MouseEvent): void => {
      const action: string | undefined = event.target instanceof Element ? event.target.closest<HTMLElement>('[data-panel-action]')?.dataset.panelAction : undefined
      if (isPanelAction(action)) this.panelActions[action]()
    })
    const main: HTMLElement = buildElement({ tagName: 'div', className: 'editor-panel__main', children: [this.tabs.element, this.banner.element, this.diffBar, this.surfaceElement, this.statusBar.element] })
    return buildElement({
      tagName: 'aside',
      className: 'editor-panel',
      attributes: { 'aria-label': 'Editor' },
      children: [resizer, head, buildElement({ tagName: 'div', className: 'editor-panel__body', children: [this.buildSidebar(), main] }), this.quickOpen.element]
    })
  }

  /** The left column (114.b.E): the Files / Changes switch above the explorer or the Changes list. */
  private buildSidebar(): HTMLElement {
    this.changesList.element.hidden = true
    return buildElement({ tagName: 'div', className: 'editor-panel__explorer', children: [this.sidebarTabs, this.explorerSlot, this.changesList.element] })
  }

  /** Dragging the left edge: the panel's width is the distance from the pointer to the window's right edge. */
  private startResize({ event }: { readonly event: PointerEvent }): void {
    event.preventDefault()
    let widthPx: number = this.clampWidth({ widthPx: this.viewportWidthPx() - event.clientX })
    const move = (moveEvent: PointerEvent): void => {
      widthPx = this.clampWidth({ widthPx: this.viewportWidthPx() - moveEvent.clientX })
      this.applyWidth({ widthPx })
    }
    const stop = (): void => {
      window.removeEventListener('pointermove', move)
      window.removeEventListener('pointerup', stop)
      saveWidthPx({ widthPx })
    }
    window.addEventListener('pointermove', move)
    window.addEventListener('pointerup', stop)
  }

  private clampWidth({ widthPx }: { readonly widthPx: number }): number {
    const maxPx: number = Math.max(EDITOR_WIDTH_MIN_PX, Math.floor(this.viewportWidthPx() * EDITOR_WIDTH_MAX_RATIO))
    return Math.round(Math.min(maxPx, Math.max(EDITOR_WIDTH_MIN_PX, widthPx)))
  }

  /** CSSOM, not a style attribute: the CSP allows inline styles for Monaco alone (D17), not for our markup. */
  private applyWidth({ widthPx }: { readonly widthPx: number }): void {
    this.element.style.setProperty('--editor-w', `${this.clampWidth({ widthPx })}px`)
  }

  private viewportWidthPx(): number {
    return this.options.viewportWidthPx?.() ?? window.innerWidth
  }
}

/** True when a header button's `data-panel-action` names a panel action. One argument: a type predicate cannot name a destructured option. */
function isPanelAction(action: string | undefined): action is PanelAction {
  return PANEL_ACTIONS.some((panelAction: PanelAction): boolean => panelAction === action)
}

function buildPanelButton({ action, label }: { readonly action: PanelAction; readonly label: string }): HTMLButtonElement {
  return buildElement({ tagName: 'button', className: 'editor-panel__action', text: label, attributes: { type: 'button', 'data-panel-action': action } })
}

/** The diff bar, hidden until a diff shows; {@link EditorPanel.render} fills its title and layout label. */
function buildDiffBar(): HTMLElement {
  const bar: HTMLElement = buildElement({
    tagName: 'div',
    className: 'editor-panel__diffbar',
    children: [
      buildElement({ tagName: 'span', className: 'editor-panel__diffbar-title' }),
      buildElement({ tagName: 'button', className: 'editor-panel__action', text: 'Inline', attributes: { type: 'button', 'data-diff-action': 'layout' } }),
      buildElement({ tagName: 'button', className: 'editor-panel__action', text: 'Close diff', attributes: { type: 'button', 'data-diff-action': 'close' } })
    ]
  })
  bar.hidden = true
  return bar
}

// 114.b.E
/** The Files / Changes switch, hidden until the shown worktree turns out to be a git repository. */
function buildSidebarTabs(): HTMLElement {
  const tabs: HTMLElement = buildElement({
    tagName: 'div',
    className: 'editor-panel__sidebar-tabs',
    attributes: { role: 'tablist' },
    children: [
      buildElement({ tagName: 'button', className: 'editor-panel__sidebar-tab', text: 'Files', attributes: { type: 'button', role: 'tab', 'data-sidebar-view': 'files' } }),
      buildElement({
        tagName: 'button',
        className: 'editor-panel__sidebar-tab',
        attributes: { type: 'button', role: 'tab', 'data-sidebar-view': 'changes' },
        children: ['Changes', buildElement({ tagName: 'span', className: 'editor-panel__sidebar-count' })]
      })
    ]
  })
  tabs.hidden = true
  return tabs
}

/** `path · branch`, `path · detached HEAD`, or the path alone for a worktree without git (or before the status is known). */
function locationTextOf({ worktreePath, gitStatus }: { readonly worktreePath: string | null; readonly gitStatus: WorkspaceGitStatus | null }): string {
  const branchText: string | null = gitStatus?.isRepository === true ? (gitStatus.branch ?? DETACHED_HEAD_LABEL) : null
  return [worktreePath, branchText].filter((part: string | null): part is string => part !== null).join(' · ')
}

/** The count after "Changes": empty for none, `2000+` when the list was cut. */
function changeCountTextOf({ gitStatus }: { readonly gitStatus: WorkspaceGitStatus | null }): string {
  const count: number = gitStatus?.changes.length ?? 0
  if (count === 0) return ''
  return ` ${count}${gitStatus?.truncated === true ? '+' : ''}`
}

/** The last folder of the worktree path in a workspace key (`nodeId:projectPath`). */
function worktreeNameOf({ key }: { readonly key: string }): string {
  return key.slice(key.lastIndexOf('/') + 1) || key
}

/** `localStorage` may throw (blocked storage); a missing or unreadable width falls back to the default. */
function readSavedWidthPx(): number | null {
  try {
    const saved: number = Number.parseInt(window.localStorage.getItem(EDITOR_WIDTH_STORAGE_KEY) ?? '', 10)
    return Number.isFinite(saved) ? saved : null
  } catch {
    return null
  }
}

function saveWidthPx({ widthPx }: { readonly widthPx: number }): void {
  try {
    window.localStorage.setItem(EDITOR_WIDTH_STORAGE_KEY, String(widthPx))
  } catch {
    // The width is a convenience; losing it is harmless.
  }
}
