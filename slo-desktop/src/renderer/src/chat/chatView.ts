import type { SessionActivity, SidebarSession } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { DiagramRenderer } from '../markdown/diagramRenderer'
import { DiagramViewer } from '../markdown/diagramViewer'
import { DiffCardController } from '../markdown/diff/diffCardController'
import { HighlightRepaint } from '../markdown/highlighter/highlightRepaint'
import type { CodeHighlighter } from '../markdown/highlighter/types'
import { markdownCodeHighlighter, renderMarkdown, renderSnippetCardHtml } from '../markdown/renderMarkdown'
import { SnippetViewStateStore } from '../markdown/snippet/snippetViewState'
import { sessionKeyOf } from '../nodes/sessionRef'
import { COPIED_LABEL, COPY_FAILED_LABEL, type CopyFeedback, type CopyText } from './actions/cardCopy'
import { registerDiagramActions } from './actions/diagramActions'
import { registerDiffActions } from './actions/diffActions'
import { registerEditorActions, type ChatEditor } from './actions/editorActions'
import { registerSessionActions } from './actions/sessionActions'
import { registerSnippetActions } from './actions/snippetActions'
import { ChatActionRegistry } from './chatActionRegistry'
import { chatEditContexts, type EditContextBook } from './editContextBook'
import type {
  AnswerChatBlock,
  AssistantChatTurn,
  ChatBlock,
  ChatEntry,
  ChatTurnState,
  CommandResultChatEntry,
  PendingPromptState,
  PromptDelivery,
  SettingsLineChatEntry,
  ThinkingChatBlock,
  ToolChatRow,
  ToolRowState
} from './chatTranscript'
import { createChatToolRowSections, type ToolRowSections } from './toolRowSections'

/**
 * Renders the chat (113.a.2.1 §7.2). The column is rebuilt from the entries on each change.
 * `<details>` open state is kept by key, and sanitized Markdown HTML is cached by source, so
 * a streaming update does not re-parse finished answers or collapse what the user opened.
 */

export interface ChatViewState {
  readonly session: SidebarSession | null
  readonly entries: readonly ChatEntry[]
  /** A one-line status: loading, a read error, or a stopped live-update stream. */
  readonly notice: string | null
}

type BlockGroup =
  | { readonly kind: 'block'; readonly block: ChatBlock }
  | { readonly kind: 'tools'; readonly rows: ToolChatRow[] }

/**
 * Where a block sits: its session (by session key, so the same id on two nodes differs) and its turn.
 * Block keys repeat across turns and sessions, so open state is keyed by both.
 */
interface OpenStateScope {
  readonly sessionKey: string | null
  readonly turnKey: string
}

const ANSWER_HTML_CACHE_LIMIT: number = 200
const TAIL_TOLERANCE_PX: number = 48
const COPY_LABEL: string = 'Copy'
const COPY_PATH_LABEL: string = 'Copy path'
const COPY_PATH_FAILED_LABEL: string = 'Copy path failed'
/** How long the session id button keeps showing its result (113.a.2.7 §6). */
const COPY_FEEDBACK_MS: number = 1_500
/** How often a running command's elapsed seconds are refreshed (113.a.2.7 §3). */
const ELAPSED_TICK_MS: number = 1_000
const SETTINGS_UNCHANGED_LABEL: string = 'Settings changed'
const TOOL_GLYPH_CLASS: Record<ToolRowState, string> = {
  running: 'st--working',
  done: 'st--done',
  failed: 'st--failed'
}
const TOOL_STATE_LABEL: Record<ToolRowState, string> = { running: 'running', done: 'done', failed: 'failed' }
const ACTIVITY_GLYPH_CLASS: Record<SessionActivity, string> = {
  working: 'st--working',
  idle: 'st--idle',
  unknown: 'st--unknown'
}
const PROMPT_STATE_GLYPH_CLASS: Record<PendingPromptState, string> = {
  starting: 'st--working',
  sending: 'st--working',
  queued: 'st--idle',
  accepted: 'st--working',
  answered: 'st--done',
  cancelled: 'st--idle',
  failed: 'st--failed',
  unknown: 'st--unknown'
}
const PROMPT_STATE_LABEL: Record<PendingPromptState, string> = {
  starting: 'starting session…',
  sending: 'sending…',
  queued: 'queued',
  accepted: 'accepted',
  answered: 'answered',
  cancelled: 'cancelled',
  failed: 'failed',
  unknown: 'unknown'
}

export interface ChatViewOptions {
  /** Puts text on the system clipboard (the bridge's `copyText`). Without it every Copy button reports a failure. */
  readonly copyText?: CopyText
  /** Colours code fences (114 §3.3). Defaults to the window's shared highlighter; tests pass their own to read its counters. */
  readonly highlighter?: CodeHighlighter
  /** The tool-row body sections (114 §3.5). Defaults to the chat's sections. */
  readonly toolRowSections?: ToolRowSections
  /** A spawn chip asked for a sub-agent tab of the open root (114 §5.7). Without it the chips do nothing. */
  readonly onOpenSessionTab?: (input: { readonly sessionId: string }) => void
  /**
   * 114.a.6: the editor behind every "open in editor" button and file link, bound by the app to the viewed session.
   * Without it those buttons do nothing.
   */
  readonly editor?: ChatEditor
  /** 114.a.6: edit-row contexts; defaults to the window's book (the tool-row section reads the same one). */
  readonly editContexts?: EditContextBook
}

/** Where the transcript of one session was scrolled when the user left it (114 §5.9). */
interface ScrollMemory {
  readonly scrollTop: number
  readonly wasAtTail: boolean
}

export class ChatView {
  readonly element: HTMLElement
  private readonly headerElement: HTMLElement
  /** Mount point for the sub-agent tab strip (114 §5.1), between the header and the transcript. */
  private readonly tabsRootElement: HTMLElement
  private readonly transcriptElement: HTMLElement
  private readonly columnElement: HTMLElement
  /** Mount point for the prompt composer. Rebuilds of the transcript never touch it. */
  private readonly composerRootElement: HTMLElement
  /** Mount point for the model and reasoning chips, under the composer. */
  private readonly settingsRootElement: HTMLElement
  /** Open state by `data-key`. Set from user toggles, so it survives rebuilds. */
  private readonly openStateByKey: Map<string, boolean> = new Map()
  /** Sanitized answer HTML by worktree and source (114.a.6: the worktree decides the editor buttons). */
  private readonly answerHtmlBySource: Map<string, string> = new Map()
  /** Draws the mermaid slots after each transcript rebuild (113.a.2.10 §3). One instance keeps the drawn-diagram cache. */
  private readonly diagramRenderer: DiagramRenderer
  /** Shows a drawn diagram over the whole window when its image or Expand button is clicked. */
  private readonly diagramViewer: DiagramViewer = new DiagramViewer()
  /** The session key (113.a.2.9 §7.5) of the session last rendered: a session id on another node is another session. */
  private renderedSessionKey: string | null = null
  private renderedSession: SidebarSession | null = null
  private readonly copyText: CopyText
  private readonly highlighter: CodeHighlighter
  /** Snippet toggles by snippet key, put back after each rebuild (114 §3.4). */
  private readonly snippetViewStates: SnippetViewStateStore = new SnippetViewStateStore()
  /** Colours snippet cards drawn before their colours were cached (114 §2.4). */
  private readonly highlightRepaint: HighlightRepaint
  /** Owns the diff cards: their layout, folds and late colours, each re-rendered alone (114 §4.4). */
  private readonly diffCards: DiffCardController
  /** Every click in the chat that names a `data-action` (114 §3.5). */
  private readonly actionRegistry: ChatActionRegistry = new ChatActionRegistry()
  private readonly toolRowSections: ToolRowSections
  private readonly onOpenSessionTab: NonNullable<ChatViewOptions['onOpenSessionTab']>
  private readonly editor: ChatEditor | null
  private readonly editContexts: EditContextBook
  /** The last state drawn, so a late change (an edit row's context) can redraw without the app. */
  private lastState: ChatViewState | null = null
  /** Scroll position per session key, saved when a render switches away from that session. Memory only. */
  private readonly scrollMemoryBySessionKey: Map<string, ScrollMemory> = new Map()
  /** What the session id button shows after a click, until {@link COPY_FEEDBACK_MS} passes. */
  private copyFeedback: CopyFeedback | null = null
  private copyFeedbackTimerId: ReturnType<typeof setTimeout> | null = null
  /** What the worktree path button shows after a copy attempt. */
  private copyPathFeedback: string | null = null
  private copyPathFeedbackTimerId: ReturnType<typeof setTimeout> | null = null
  private elapsedTimerId: ReturnType<typeof setInterval> | null = null

  constructor({
    copyText = rejectCopy,
    highlighter = markdownCodeHighlighter,
    toolRowSections,
    onOpenSessionTab = (): void => undefined,
    editor,
    editContexts = chatEditContexts
  }: ChatViewOptions = {}) {
    this.copyText = copyText
    this.onOpenSessionTab = onOpenSessionTab
    this.highlighter = highlighter
    this.editor = editor ?? null
    this.editContexts = editContexts
    this.toolRowSections = toolRowSections ?? createChatToolRowSections({ highlighter, editContexts, worktreePathOf: (): string | null => this.worktreePath() })
    this.diagramRenderer = new DiagramRenderer({ applyLateChange: (change: () => void): void => this.keepTail({ change }) })
    this.headerElement = buildElement({ tagName: 'header', className: 'chat-head drag' })
    this.tabsRootElement = buildElement({ tagName: 'div', className: 'tabs-root' })
    this.columnElement = buildElement({ tagName: 'div', className: 'col' })
    this.transcriptElement = buildElement({ tagName: 'div', className: 'transcript', children: [this.columnElement] })
    this.composerRootElement = buildElement({ tagName: 'div', className: 'composer-root' })
    this.settingsRootElement = buildElement({ tagName: 'div', className: 'settings-root', attributes: { hidden: '' } })
    const composerWrapElement: HTMLElement = buildElement({
      tagName: 'div',
      className: 'composer-wrap',
      children: [this.composerRootElement, this.settingsRootElement]
    })
    this.element = buildElement({
      tagName: 'main',
      className: 'chat',
      attributes: { 'aria-label': 'Session' },
      children: [this.headerElement, this.tabsRootElement, this.transcriptElement, composerWrapElement]
    })
    this.highlightRepaint = new HighlightRepaint({
      highlighter,
      root: this.columnElement,
      renderSnippetCard: ({ code, info }: { readonly code: string; readonly info: string }): string =>
        renderSnippetCardHtml({ code, info, highlighter, worktreePath: this.worktreePath() }),
      applyLateChange: (change: () => void): void => this.keepTail({ change })
    })
    this.diffCards = new DiffCardController({
      root: this.columnElement,
      highlighter,
      worktreePathOf: (): string | null => this.worktreePath(),
      applyLateChange: (change: () => void): void => this.keepTail({ change })
    })
    this.registerActions()
    this.element.addEventListener('click', (event: MouseEvent): void => void this.actionRegistry.dispatch({ event }))
    this.transcriptElement.addEventListener('toggle', (event: Event): void => this.rememberOpenState({ event }), true)
  }

  render(state: ChatViewState): void {
    this.lastState = state
    const sessionKey: string | null = state.session === null ? null : sessionKeyOf(state.session)
    const isNewSession: boolean = sessionKey !== this.renderedSessionKey
    // Measure before the rebuild: replacing children changes scrollHeight.
    const shouldStickToTail: boolean = isNearBottom({ element: this.transcriptElement })
    if (isNewSession) this.rememberScroll({ sessionKey: this.renderedSessionKey })
    this.renderedSessionKey = sessionKey

    this.renderedSession = state.session
    if (isNewSession) {
      this.clearCopyFeedback()
      this.clearCopyPathFeedback()
    }
    this.renderHeader()
    this.columnElement.replaceChildren(...this.buildColumnNodes({ state }))
    // The rebuilt column starts from cached HTML: put back what the user chose and what was already drawn.
    this.diffCards.restore()
    // Cached answer HTML may hold cards drawn before their colours were ready; swap them before putting toggles back.
    this.highlightRepaint.repaintReadyCards()
    this.snippetViewStates.restore({ root: this.columnElement })
    this.diagramRenderer.hydrate({ root: this.columnElement })
    this.syncElapsedTicker()
    if (isNewSession) this.restoreScroll({ sessionKey })
    else if (shouldStickToTail) this.scrollToTail()
  }

  /**
   * The viewed session's worktree (114.a.6): editor buttons and file links show only for paths likely inside it. It
   * is part of every cache key of rendered HTML, because the same answer shows other buttons in another worktree.
   */
  private worktreePath(): string | null {
    return this.renderedSession?.projectPath ?? null
  }

  /** Draws the last state again, for a change that arrived between renders. */
  private redraw(): void {
    if (this.lastState !== null) this.render(this.lastState)
  }

  /** Saves where the leaving session was scrolled, so a tab switch back lands there (114 §5.9). */
  private rememberScroll({ sessionKey }: { readonly sessionKey: string | null }): void {
    if (sessionKey === null) return
    this.scrollMemoryBySessionKey.set(sessionKey, {
      scrollTop: this.transcriptElement.scrollTop,
      wasAtTail: isNearBottom({ element: this.transcriptElement })
    })
  }

  /** A session seen before returns to its place, or to the tail when it was there; a new one opens at the tail. */
  private restoreScroll({ sessionKey }: { readonly sessionKey: string | null }): void {
    const memory: ScrollMemory | undefined = sessionKey === null ? undefined : this.scrollMemoryBySessionKey.get(sessionKey)
    if (memory === undefined || memory.wasAtTail) {
      this.scrollToTail()
      return
    }
    this.transcriptElement.scrollTop = memory.scrollTop
  }

  /** Applies a change made between renders, such as a diagram that finished drawing, and stays at the tail if the transcript was there. */
  private keepTail({ change }: { readonly change: () => void }): void {
    // Measure before the change: a slot that grows changes scrollHeight.
    const wasAtTail: boolean = isNearBottom({ element: this.transcriptElement })
    change()
    if (wasAtTail) this.scrollToTail()
  }

  private scrollToTail(): void {
    this.transcriptElement.scrollTop = this.transcriptElement.scrollHeight
  }

  /** Stops the timers. The view is unusable for ticking afterwards, so call it when the window goes away. */
  dispose(): void {
    this.highlightRepaint.dispose()
    this.stopElapsedTicker()
    this.clearCopyFeedback()
    this.clearCopyPathFeedback()
    this.diagramViewer.close()
  }

  /** The element the prompt composer renders into. It is the same element for the life of the view. */
  composerRoot(): HTMLElement {
    return this.composerRootElement
  }

  /** The element the sub-agent tab strip renders into. It is the same element for the life of the view. */
  tabsRoot(): HTMLElement {
    return this.tabsRootElement
  }

  /** The element the settings chips render into. It is the same element for the life of the view. */
  settingsRoot(): HTMLElement {
    return this.settingsRootElement
  }

  private buildColumnNodes({ state }: { readonly state: ChatViewState }): Node[] {
    const nodes: Node[] = []
    if (state.notice !== null) nodes.push(buildElement({ tagName: 'p', className: 'chat-notice', text: state.notice }))
    if (state.session === null) {
      nodes.push(buildElement({ tagName: 'p', className: 'chat-empty', text: 'Select a session on the left to read its conversation.' }))
    } else if (state.entries.length === 0 && state.notice === null) {
      nodes.push(buildElement({ tagName: 'p', className: 'chat-empty', text: 'No messages yet.' }))
    }
    const sessionKey: string | null = state.session === null ? null : sessionKeyOf(state.session)
    const isSessionStopped: boolean = state.session?.availability === 'stopped'
    for (const entry of state.entries) nodes.push(this.buildEntry({ entry, sessionKey, isSessionStopped }))
    return nodes
  }

  private buildEntry({
    entry,
    sessionKey,
    isSessionStopped
  }: {
    readonly entry: ChatEntry
    readonly sessionKey: string | null
    readonly isSessionStopped: boolean
  }): HTMLElement {
    switch (entry.kind) {
      case 'user':
      case 'pending-user':
        return this.buildUserTurn({ text: entry.text, delivery: entry.delivery })
      case 'assistant':
        return this.buildAssistantTurn({ turn: entry, sessionKey })
      case 'command-result':
        return this.buildCommandResult({ entry, isSessionStopped })
      case 'settings-line':
        return buildSettingsLine({ entry })
      case 'cleared':
        return buildClearedDivider()
    }
  }

  /**
   * A command's result: sanitized Markdown in a quiet notice, in the error style when the command did not complete.
   * A command with no record yet is running only while its session has an owner: nothing runs in a stopped session.
   */
  private buildCommandResult({
    entry,
    isSessionStopped
  }: {
    readonly entry: CommandResultChatEntry
    readonly isSessionStopped: boolean
  }): HTMLElement {
    if (entry.status === 'running' && isSessionStopped) return buildUnfinishedCommand({ entry })
    if (entry.status === 'running') return buildRunningCommand({ entry, nowMs: Date.now() })
    const isError: boolean = entry.status !== 'completed'
    const body: HTMLElement = buildElement({ tagName: 'div', className: 'md' })
    // Safe: renderMarkdown output is sanitized by DOMPurify and raw HTML in the source is escaped.
    body.innerHTML = this.answerHtml({ source: entry.text })
    return buildElement({
      tagName: 'article',
      className: isError ? 'command-result is-error' : 'command-result',
      attributes: { 'aria-label': 'Command result', 'data-status': entry.status },
      children: [body]
    })
  }

  /** A user bubble (114.b.P §5.1): the prompt as Markdown with its line breaks kept, then its delivery state, if any. */
  private buildUserTurn({ text, delivery }: { readonly text: string; readonly delivery: PromptDelivery | null }): HTMLElement {
    const bubble: HTMLElement = buildElement({ tagName: 'div', className: 'bubble md' })
    // Safe: renderMarkdown output is sanitized by DOMPurify and raw HTML in the source is escaped.
    bubble.innerHTML = this.answerHtml({ source: text, keepLineBreaks: true })
    const children: Node[] = [bubble]
    if (delivery !== null) children.push(buildPromptState({ delivery }))
    return buildElement({ tagName: 'article', className: 'turn turn--user', attributes: { 'aria-label': 'You' }, children })
  }

  private buildAssistantTurn({ turn, sessionKey }: { readonly turn: AssistantChatTurn; readonly sessionKey: string | null }): HTMLElement {
    const scope: OpenStateScope = { sessionKey, turnKey: turn.key }
    return buildElement({
      tagName: 'article',
      className: 'turn turn--slo',
      attributes: { 'aria-label': 'Slo' },
      children: [
        buildElement({
          tagName: 'div',
          className: 'who',
          children: [
            buildElement({
              tagName: 'img',
              className: 'slo-mark',
              attributes: { src: '/slo-mark.svg', alt: 'Slo' }
            }),
            buildElement({ tagName: 'b', text: 'Slo' })
          ]
        }),
        ...this.buildBlockNodes({ blocks: turn.blocks, scope }),
        ...buildTurnStatusNodes({ turn })
      ]
    })
  }

  private buildBlockNodes({ blocks, scope }: { readonly blocks: readonly ChatBlock[]; readonly scope: OpenStateScope }): Node[] {
    const visibleBlocks: ChatBlock[] = blocks.filter((block: ChatBlock): boolean => !isEmptyAnswer({ block }))
    return groupBlocks({ blocks: visibleBlocks }).map(
      (group: BlockGroup): Node =>
        group.kind === 'tools' ? this.buildToolGroup({ rows: group.rows, scope }) : this.buildBlock({ block: group.block, scope })
    )
  }

  private buildBlock({ block, scope }: { readonly block: ChatBlock; readonly scope: OpenStateScope }): HTMLElement {
    switch (block.kind) {
      case 'thinking':
        return this.buildThinking({ block, scope })
      case 'answer':
        return this.buildAnswer({ block })
      case 'tool':
        return this.buildToolRow({ row: block, scope })
    }
  }

  private buildThinking({ block, scope }: { readonly block: ThinkingChatBlock; readonly scope: OpenStateScope }): HTMLElement {
    return buildElement({
      tagName: 'details',
      className: 'thinking',
      attributes: this.detailsAttributes({ key: openStateKeyOf({ scope, blockKey: block.key }), defaultOpen: false }),
      children: [
        buildElement({ tagName: 'summary', text: 'Thinking' }),
        buildElement({ tagName: 'div', className: 'thinking__body', text: block.text })
      ]
    })
  }

  private buildAnswer({ block }: { readonly block: AnswerChatBlock }): HTMLElement {
    const element: HTMLElement = buildElement({ tagName: 'div', className: 'md' })
    // Safe: renderMarkdown output is sanitized by DOMPurify and raw HTML in the source is escaped.
    element.innerHTML = this.answerHtml({ source: block.text })
    return element
  }

  private buildToolGroup({ rows, scope }: { readonly rows: readonly ToolChatRow[]; readonly scope: OpenStateScope }): HTMLElement {
    const key: string = openStateKeyOf({ scope, blockKey: `tools:${rows[0].key}` })
    const countLabel: string = `${rows.length} tool call${rows.length === 1 ? '' : 's'}`
    return buildElement({
      tagName: 'details',
      className: 'tools',
      attributes: this.detailsAttributes({ key, defaultOpen: true }),
      children: [
        buildElement({ tagName: 'summary', children: [buildElement({ tagName: 'span', text: countLabel })] }),
        ...rows.map((row: ToolChatRow): HTMLElement => this.buildToolRow({ row, scope }))
      ]
    })
  }

  /** The row's body comes from the tool-row sections (114 §3.5); tool text is plain and never parsed as Markdown. */
  private buildToolRow({ row, scope }: { readonly row: ToolChatRow; readonly scope: OpenStateScope }): HTMLElement {
    return buildElement({
      tagName: 'details',
      className: 'tool',
      attributes: this.detailsAttributes({ key: openStateKeyOf({ scope, blockKey: row.key }), defaultOpen: row.state === 'failed' }),
      children: [
        buildElement({
          tagName: 'summary',
          children: [
            buildElement({ tagName: 'span', className: `st ${TOOL_GLYPH_CLASS[row.state]}`, attributes: { 'aria-hidden': 'true' } }),
            buildElement({ tagName: 'span', className: 'tool__verb', text: row.toolName }),
            // 114.b.D: an edit or write names its file; its whole input is drawn as the diff in the body.
            buildElement({ tagName: 'span', className: 'tool__arg', text: row.fileChange?.path ?? row.inputPreview ?? '' }),
            buildElement({ tagName: 'span', className: 'tool__meta', text: TOOL_STATE_LABEL[row.state] }),
            ...this.toolRowSections.buildHeader({ row })
          ]
        }),
        ...this.toolRowSections.buildBody({ row })
      ]
    })
  }

  /** Sanitized Markdown HTML for an answer, a command result or (114.b.P) a user prompt, cached by worktree and mode. */
  private answerHtml({ source, keepLineBreaks = false }: { readonly source: string; readonly keepLineBreaks?: boolean }): string {
    const worktreePath: string | null = this.worktreePath()
    const cacheKey: string = `${worktreePath ?? ''}\u0000${keepLineBreaks ? 'lines' : 'soft'}\u0000${source}`
    const cachedHtml: string | undefined = this.answerHtmlBySource.get(cacheKey)
    if (cachedHtml !== undefined) return cachedHtml
    // markdown-it ends each block with a newline; trimmed, a bubble's text is exactly what the user wrote.
    const html: string = renderMarkdown({ source, highlighter: this.highlighter, worktreePath, keepLineBreaks }).trim()
    if (this.answerHtmlBySource.size >= ANSWER_HTML_CACHE_LIMIT) this.answerHtmlBySource.clear()
    this.answerHtmlBySource.set(cacheKey, html)
    return html
  }

  private detailsAttributes({ key, defaultOpen }: { readonly key: string; readonly defaultOpen: boolean }): Record<string, string> {
    const isOpen: boolean = this.openStateByKey.get(key) ?? defaultOpen
    return isOpen ? { 'data-key': key, open: '' } : { 'data-key': key }
  }

  private rememberOpenState({ event }: { readonly event: Event }): void {
    const target: EventTarget | null = event.target
    if (!(target instanceof HTMLDetailsElement)) return
    const key: string | undefined = target.dataset.key
    if (key !== undefined) this.openStateByKey.set(key, target.open)
  }

  private renderHeader(): void {
    this.headerElement.replaceChildren(
      ...buildHeaderNodes({
        session: this.renderedSession,
        copyLabel: this.copyFeedback ?? COPY_LABEL,
        copyPathLabel: this.copyPathFeedback ?? COPY_PATH_LABEL
      })
    )
  }

  /** Copies the full id of the open session and shows the outcome on the button for 1.5 s. */
  private async copySessionId(): Promise<void> {
    const sessionId: string | undefined = this.renderedSession?.sessionId
    if (sessionId === undefined) return
    try {
      await this.copyText({ text: sessionId })
      this.showCopyFeedback({ feedback: COPIED_LABEL })
    } catch {
      this.showCopyFeedback({ feedback: COPY_FAILED_LABEL })
    }
  }

  /** Copies the open session's worktree path and briefly reports success or failure beside the path. */
  private async copyWorktreePath(): Promise<void> {
    const worktreePath: string | undefined = this.renderedSession?.projectPath
    if (worktreePath === undefined) return
    try {
      await this.copyText({ text: worktreePath })
      this.showCopyPathFeedback({ feedback: 'Path copied' })
    } catch {
      this.showCopyPathFeedback({ feedback: COPY_PATH_FAILED_LABEL })
    }
  }

  private showCopyPathFeedback({ feedback }: { readonly feedback: string }): void {
    this.clearCopyPathFeedback()
    this.copyPathFeedback = feedback
    this.copyPathFeedbackTimerId = setTimeout((): void => {
      this.copyPathFeedback = null
      this.copyPathFeedbackTimerId = null
      this.renderHeader()
    }, COPY_FEEDBACK_MS)
    this.renderHeader()
  }

  private clearCopyPathFeedback(): void {
    if (this.copyPathFeedbackTimerId !== null) clearTimeout(this.copyPathFeedbackTimerId)
    this.copyPathFeedbackTimerId = null
    this.copyPathFeedback = null
  }

  private showCopyFeedback({ feedback }: { readonly feedback: CopyFeedback }): void {
    this.clearCopyFeedback()
    this.copyFeedback = feedback
    this.copyFeedbackTimerId = setTimeout((): void => {
      this.copyFeedback = null
      this.copyFeedbackTimerId = null
      this.renderHeader()
    }, COPY_FEEDBACK_MS)
    this.renderHeader()
  }

  private clearCopyFeedback(): void {
    if (this.copyFeedbackTimerId !== null) clearTimeout(this.copyFeedbackTimerId)
    this.copyFeedbackTimerId = null
    this.copyFeedback = null
  }

  /** Runs the one-second tick while a running command is on screen, and only then. */
  private syncElapsedTicker(): void {
    const hasRunningCommand: boolean = this.columnElement.querySelector(RUNNING_LABEL_SELECTOR) !== null
    if (!hasRunningCommand) {
      this.stopElapsedTicker()
      return
    }
    if (this.elapsedTimerId === null) this.elapsedTimerId = setInterval((): void => this.refreshElapsedLabels(), ELAPSED_TICK_MS)
  }

  private stopElapsedTicker(): void {
    if (this.elapsedTimerId !== null) clearInterval(this.elapsedTimerId)
    this.elapsedTimerId = null
  }

  private refreshElapsedLabels(): void {
    const nowMs: number = Date.now()
    for (const label of this.columnElement.querySelectorAll<HTMLElement>(RUNNING_LABEL_SELECTOR)) {
      label.textContent = runningLabelText({
        commandLine: label.dataset.commandLine ?? '',
        startedAt: label.dataset.startedAt ?? null,
        nowMs
      })
    }
  }

  /** Registers every chat action, one module per area (114 §3.5). */
  private registerActions(): void {
    const registry: ChatActionRegistry = this.actionRegistry
    registerSnippetActions({ registry, copyText: this.copyText, viewStates: this.snippetViewStates })
    registerDiffActions({ registry, copyText: this.copyText, diffCards: this.diffCards })
    registerSessionActions({
      registry,
      copySessionId: (): Promise<void> => this.copySessionId(),
      copyWorktreePath: (): Promise<void> => this.copyWorktreePath(),
      openSessionTab: (input: { readonly sessionId: string }): void => this.onOpenSessionTab(input)
    })
    registerDiagramActions({ registry, diagramViewer: this.diagramViewer })
    if (this.editor !== null) {
      registerEditorActions({ registry, editor: this.editor, editContexts: this.editContexts, onEditContextChanged: (): void => this.redraw() })
    }
  }
}

/**
 * The key of one `<details>` in one session and turn. JSON keeps the parts unambiguous, so no block key
 * can collide with another turn's or another session's key.
 */
function openStateKeyOf({ scope, blockKey }: { readonly scope: OpenStateScope; readonly blockKey: string }): string {
  return JSON.stringify([scope.sessionKey, scope.turnKey, blockKey])
}

function buildPromptState({ delivery }: { readonly delivery: PromptDelivery }): HTMLElement {
  return buildElement({
    tagName: 'p',
    className: 'prompt-state',
    attributes: { 'data-state': delivery.state },
    children: [
      buildElement({
        tagName: 'span',
        className: `st ${PROMPT_STATE_GLYPH_CLASS[delivery.state]}`,
        attributes: { 'aria-hidden': 'true' }
      }),
      buildElement({ tagName: 'span', text: promptStateLabel({ delivery }) })
    ]
  })
}

/** `failed` adds its message after a colon. Every other state shows its word alone. */
function promptStateLabel({ delivery }: { readonly delivery: PromptDelivery }): string {
  const label: string = PROMPT_STATE_LABEL[delivery.state]
  if (delivery.state !== 'failed' || !delivery.message) return label
  return `${label}: ${delivery.message}`
}

/** The divider `/clear` leaves where it hid earlier entries. */
function buildClearedDivider(): HTMLElement {
  return buildElement({ tagName: 'div', className: 'chat-cleared', attributes: { role: 'separator' }, text: 'Cleared' })
}

function buildTurnStatusNodes({ turn }: { readonly turn: AssistantChatTurn }): Node[] {
  return turnStatusNodesByState[turn.state]({ failureMessage: turn.failureMessage })
}

/** One status line per non-completed state. A completed turn shows nothing extra. */
const turnStatusNodesByState: Record<ChatTurnState, (input: { readonly failureMessage: string | null }) => Node[]> = {
  open: (): Node[] => [
    buildElement({
      tagName: 'p',
      className: 'live',
      children: [buildElement({ tagName: 'span', className: 'st st--working', attributes: { 'aria-hidden': 'true' } }), 'working']
    })
  ],
  completed: (): Node[] => [],
  failed: ({ failureMessage }: { readonly failureMessage: string | null }): Node[] => [
    buildElement({
      tagName: 'p',
      className: 'turn-status is-failed',
      text: failureMessage === null ? 'Run failed' : `Run failed: ${failureMessage}`
    })
  ],
  aborted: (): Node[] => [buildElement({ tagName: 'p', className: 'turn-status', text: 'Run stopped' })]
}

const RUNNING_LABEL_SELECTOR: string = '.command-running__label'

function rejectCopy(): Promise<void> {
  return Promise.reject(new Error('Copying is not available.'))
}

/** The command name is the first word of the command line. */
function commandNameOf({ commandLine }: { readonly commandLine: string }): string {
  return commandLine.trim().split(/\s+/)[0] ?? ''
}

/** A start whose owner stopped (a crash, a kill) before it wrote the record: "/compact did not finish". No spinner, no tick. */
function buildUnfinishedCommand({ entry }: { readonly entry: CommandResultChatEntry }): HTMLElement {
  return buildElement({
    tagName: 'article',
    className: 'command-result is-error',
    attributes: { 'aria-label': 'Command result', 'data-status': 'unfinished' },
    text: `${commandNameOf({ commandLine: entry.commandLine })} did not finish`
  })
}

/** "Running /compact · 12s". */
function runningLabelText({
  commandLine,
  startedAt,
  nowMs
}: {
  readonly commandLine: string
  readonly startedAt: string | null
  readonly nowMs: number
}): string {
  const startedMs: number = startedAt === null ? nowMs : Date.parse(startedAt)
  const elapsedSeconds: number = Number.isNaN(startedMs) ? 0 : Math.max(0, Math.floor((nowMs - startedMs) / 1_000))
  return `Running ${commandNameOf({ commandLine })} · ${elapsedSeconds}s`
}

/** A command that began and has no record yet: a spinner and the elapsed time (113.a.2.7 §3). */
function buildRunningCommand({ entry, nowMs }: { readonly entry: CommandResultChatEntry; readonly nowMs: number }): HTMLElement {
  const attributes: Record<string, string> = { 'data-command-line': entry.commandLine }
  if (entry.startedAt !== null) attributes['data-started-at'] = entry.startedAt
  return buildElement({
    tagName: 'article',
    className: 'command-result is-running',
    attributes: { 'aria-label': 'Command running', 'data-status': 'running' },
    children: [
      buildElement({ tagName: 'span', className: 'st st--working', attributes: { 'aria-hidden': 'true' } }),
      buildElement({
        tagName: 'span',
        className: 'command-running__label',
        attributes,
        text: runningLabelText({ commandLine: entry.commandLine, startedAt: entry.startedAt, nowMs })
      })
    ]
  })
}

/** One centred divider with only the parts that changed: "Model a → b · Reasoning x → y". */
function buildSettingsLine({ entry }: { readonly entry: SettingsLineChatEntry }): HTMLElement {
  const parts: Node[][] = [
    settingsPart({ name: 'Model', previous: entry.previousModelName, current: entry.modelName }),
    settingsPart({ name: 'Reasoning', previous: entry.previousReasoningLevel, current: entry.reasoningLevel })
  ].filter((part: Node[]): boolean => part.length > 0)
  const children: (Node | string)[] = []
  parts.forEach((part: Node[], index: number): void => {
    if (index > 0) children.push(' · ')
    children.push(...part)
  })
  if (children.length === 0) children.push(SETTINGS_UNCHANGED_LABEL)
  return buildElement({
    tagName: 'div',
    className: 'chat-settings-line',
    attributes: { role: 'separator' },
    children: [buildElement({ tagName: 'span', className: 'chat-settings-line__text', children })]
  })
}

/** Empty when the value did not change. A change from an unknown previous value shows the new value alone. */
function settingsPart({
  name,
  previous,
  current
}: {
  readonly name: string
  readonly previous: string | null
  readonly current: string | null
}): Node[] {
  if (current === null || previous === current) return []
  const value: string = previous === null ? current : `${previous} → ${current}`
  return [document.createTextNode(`${name} `), buildElement({ tagName: 'strong', text: value })]
}

function buildHeaderNodes({
  session,
  copyLabel,
  copyPathLabel
}: {
  readonly session: SidebarSession | null
  readonly copyLabel: string
  readonly copyPathLabel: string
}): Node[] {
  if (session === null) return [buildElement({ tagName: 'h1', text: 'Slo' })]
  return [
    buildElement({
      tagName: 'div',
      className: 'head-main',
      children: [
        buildElement({
          tagName: 'div',
          className: 'head-row',
          children: [
            buildElement({ tagName: 'h1', text: session.label }),
            buildElement({
              tagName: 'span',
              className: 'state-badge',
              attributes: { 'data-status': session.activity },
              children: [
                buildElement({ tagName: 'span', className: `st ${ACTIVITY_GLYPH_CLASS[session.activity]}`, attributes: { 'aria-hidden': 'true' } }),
                buildElement({ tagName: 'span', className: 'txt', text: session.activity })
              ]
            })
          ]
        }),
        buildElement({
          tagName: 'div',
          className: 'crumbs',
          attributes: { title: session.projectPath },
          children: [
            buildElement({ tagName: 'span', text: session.projectPath }),
            buildElement({
              tagName: 'button',
              className: 'path-copy',
              attributes: { type: 'button', 'data-action': 'copy-worktree-path', 'aria-label': 'Copy worktree path', title: 'Copy worktree path' },
              text: copyPathLabel
            }),
            buildElement({ tagName: 'code', className: 'id-chip', attributes: { title: 'Session id' }, text: session.sessionId }),
            buildElement({
              tagName: 'button',
              className: 'id-copy',
              attributes: { type: 'button', 'data-action': 'copy-session-id', 'aria-label': 'Copy session id' },
              text: copyLabel
            })
          ]
        })
      ]
    })
  ]
}

/** Consecutive tool rows form one `.tools` group. Other blocks stand alone. */
function groupBlocks({ blocks }: { readonly blocks: readonly ChatBlock[] }): BlockGroup[] {
  const groups: BlockGroup[] = []
  for (const block of blocks) {
    const lastGroup: BlockGroup | undefined = groups[groups.length - 1]
    if (block.kind !== 'tool') {
      groups.push({ kind: 'block', block })
    } else if (lastGroup?.kind === 'tools') {
      lastGroup.rows.push(block)
    } else {
      groups.push({ kind: 'tools', rows: [block] })
    }
  }
  return groups
}

function isEmptyAnswer({ block }: { readonly block: ChatBlock }): boolean {
  return block.kind === 'answer' && block.text === ''
}

function isNearBottom({ element }: { readonly element: HTMLElement }): boolean {
  return element.scrollHeight - element.scrollTop - element.clientHeight <= TAIL_TOLERANCE_PX
}
