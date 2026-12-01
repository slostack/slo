import type { SessionActivity, SidebarSession } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { rawDiffFor, restoreDiffLayouts, toggleDiffLayout } from '../markdown/codeDiff'
import { DIAGRAM_EXPAND_ACTION, DiagramRenderer } from '../markdown/diagramRenderer'
import { DiagramViewer } from '../markdown/diagramViewer'
import { renderMarkdown } from '../markdown/renderMarkdown'
import { sessionKeyOf } from '../nodes/sessionRef'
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
const COPIED_LABEL: string = 'Copied'
const COPY_FAILED_LABEL: string = 'Copy failed'
const COPY_LABEL: string = 'Copy'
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
  readonly copyText?: (input: { readonly text: string }) => Promise<void>
}

/** What the session id button shows after a click, until {@link COPY_FEEDBACK_MS} passes. */
type CopyFeedback = typeof COPIED_LABEL | typeof COPY_FAILED_LABEL

export class ChatView {
  readonly element: HTMLElement
  private readonly headerElement: HTMLElement
  private readonly transcriptElement: HTMLElement
  private readonly columnElement: HTMLElement
  /** Mount point for the prompt composer. Rebuilds of the transcript never touch it. */
  private readonly composerRootElement: HTMLElement
  /** Mount point for the model and reasoning chips, under the composer. */
  private readonly settingsRootElement: HTMLElement
  /** Open state by `data-key`. Set from user toggles, so it survives rebuilds. */
  private readonly openStateByKey: Map<string, boolean> = new Map()
  private readonly answerHtmlBySource: Map<string, string> = new Map()
  /** Draws the mermaid slots after each transcript rebuild (113.a.2.10 §3). One instance keeps the drawn-diagram cache. */
  private readonly diagramRenderer: DiagramRenderer
  /** Shows a drawn diagram over the whole window when its image or Expand button is clicked. */
  private readonly diagramViewer: DiagramViewer = new DiagramViewer()
  /** The session key (113.a.2.9 §7.5) of the session last rendered: a session id on another node is another session. */
  private renderedSessionKey: string | null = null
  private renderedSession: SidebarSession | null = null
  private readonly copyText: NonNullable<ChatViewOptions['copyText']>
  private copyFeedback: CopyFeedback | null = null
  private copyFeedbackTimerId: ReturnType<typeof setTimeout> | null = null
  private elapsedTimerId: ReturnType<typeof setInterval> | null = null

  constructor({ copyText = rejectCopy }: ChatViewOptions = {}) {
    this.copyText = copyText
    this.diagramRenderer = new DiagramRenderer({ applyLateChange: (change: () => void): void => this.keepTail({ change }) })
    this.headerElement = buildElement({ tagName: 'header', className: 'chat-head drag' })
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
      children: [this.headerElement, this.transcriptElement, composerWrapElement]
    })
    this.element.addEventListener('click', (event: Event): void => this.handleClick({ event }))
    this.transcriptElement.addEventListener('toggle', (event: Event): void => this.rememberOpenState({ event }), true)
  }

  render(state: ChatViewState): void {
    const sessionKey: string | null = state.session === null ? null : sessionKeyOf(state.session)
    const isNewSession: boolean = sessionKey !== this.renderedSessionKey
    // Measure before the rebuild: replacing children changes scrollHeight.
    const shouldStickToTail: boolean = isNewSession || isNearBottom({ element: this.transcriptElement })
    this.renderedSessionKey = sessionKey

    this.renderedSession = state.session
    if (isNewSession) this.clearCopyFeedback()
    this.renderHeader()
    this.columnElement.replaceChildren(...this.buildColumnNodes({ state }))
    // The rebuilt column starts from cached HTML: put back what the user chose and what was already drawn.
    restoreDiffLayouts({ root: this.columnElement })
    this.diagramRenderer.hydrate({ root: this.columnElement })
    this.syncElapsedTicker()
    if (shouldStickToTail) this.scrollToTail()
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
    this.stopElapsedTicker()
    this.clearCopyFeedback()
    this.diagramViewer.close()
  }

  /** The element the prompt composer renders into. It is the same element for the life of the view. */
  composerRoot(): HTMLElement {
    return this.composerRootElement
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
        return buildUserTurn({ text: entry.text, delivery: entry.delivery })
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

  /** Tool text is plain: the output is shown in `<pre>` and never parsed as Markdown. */
  private buildToolRow({ row, scope }: { readonly row: ToolChatRow; readonly scope: OpenStateScope }): HTMLElement {
    const bodyNodes: Node[] = []
    if (row.output !== null) bodyNodes.push(buildElement({ tagName: 'pre', className: 'tool__out', text: row.output }))
    if (row.errorMessage !== null) bodyNodes.push(buildElement({ tagName: 'p', className: 'tool__error', text: row.errorMessage }))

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
            buildElement({ tagName: 'span', className: 'tool__arg', text: row.inputPreview ?? '' }),
            buildElement({ tagName: 'span', className: 'tool__meta', text: TOOL_STATE_LABEL[row.state] })
          ]
        }),
        ...bodyNodes
      ]
    })
  }

  private answerHtml({ source }: { readonly source: string }): string {
    const cachedHtml: string | undefined = this.answerHtmlBySource.get(source)
    if (cachedHtml !== undefined) return cachedHtml
    const html: string = renderMarkdown({ source })
    if (this.answerHtmlBySource.size >= ANSWER_HTML_CACHE_LIMIT) this.answerHtmlBySource.clear()
    this.answerHtmlBySource.set(source, html)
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
    this.headerElement.replaceChildren(...buildHeaderNodes({ session: this.renderedSession, copyLabel: this.copyFeedback ?? COPY_LABEL }))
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

  private handleClick({ event }: { readonly event: Event }): void {
    const target: EventTarget | null = event.target
    if (!(target instanceof Element)) return
    if (target.closest('button[data-action="copy-session-id"]') !== null) {
      void this.copySessionId()
      return
    }
    const diffLayoutButton: HTMLButtonElement | null = target.closest<HTMLButtonElement>('button[data-action="diff-layout"]')
    if (diffLayoutButton !== null) {
      toggleDiffLayout({ button: diffLayoutButton })
      return
    }
    const copyDiffButton: HTMLButtonElement | null = target.closest<HTMLButtonElement>('button[data-action="copy-diff"]')
    if (copyDiffButton !== null) {
      void this.copyDiff({ button: copyDiffButton })
      return
    }
    const expandTarget: Element | null = target.closest(`[data-action="${DIAGRAM_EXPAND_ACTION}"]`)
    if (expandTarget !== null) {
      this.expandDiagram({ slot: expandTarget.closest('figure.diagram') })
      return
    }
    const copyButton: HTMLButtonElement | null = target.closest<HTMLButtonElement>('button[data-action="copy"]')
    if (copyButton === null) return
    void this.copyCodeBlock({ button: copyButton })
  }

  /** Opens the drawn image of a diagram slot enlarged over the window. A slot without a drawn image is ignored. */
  private expandDiagram({ slot }: { readonly slot: Element | null }): void {
    const image: HTMLImageElement | null = slot?.querySelector<HTMLImageElement>('img.diagram__image') ?? null
    if (image !== null) this.diagramViewer.open({ image })
  }

  /** Copies the raw diff of the card that holds the button. A diff that is no longer kept counts as a failed copy. */
  private async copyDiff({ button }: { readonly button: HTMLButtonElement }): Promise<void> {
    await this.copyCardText({ button, text: rawDiffFor({ button }) })
  }

  /** Copies the text of the code card that holds the button. */
  private async copyCodeBlock({ button }: { readonly button: HTMLButtonElement }): Promise<void> {
    await this.copyCardText({ button, text: button.closest('.codecard')?.querySelector('code')?.textContent ?? null })
  }

  /**
   * Copies a card's text through the bridge, the only clipboard path (113.a.2.7 §6), and shows the outcome on
   * the card's button. The label lasts until the chat renders again.
   */
  private async copyCardText({ button, text }: { readonly button: HTMLButtonElement; readonly text: string | null }): Promise<void> {
    const copyFeedback: CopyFeedback = await this.copyThroughBridge({ text })
    button.textContent = copyFeedback
  }

  /** Sends the text to the clipboard bridge. A card without text, or a refusal by the bridge, is a failed copy. */
  private async copyThroughBridge({ text }: { readonly text: string | null }): Promise<CopyFeedback> {
    if (text === null) return COPY_FAILED_LABEL
    try {
      await this.copyText({ text })
      return COPIED_LABEL
    } catch {
      return COPY_FAILED_LABEL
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

/** A user bubble. A bubble with a delivery state shows that state under the text. */
function buildUserTurn({ text, delivery }: { readonly text: string; readonly delivery: PromptDelivery | null }): HTMLElement {
  const children: Node[] = [buildElement({ tagName: 'div', className: 'bubble', text })]
  if (delivery !== null) children.push(buildPromptState({ delivery }))
  return buildElement({
    tagName: 'article',
    className: 'turn turn--user',
    attributes: { 'aria-label': 'You' },
    children
  })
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

function buildHeaderNodes({ session, copyLabel }: { readonly session: SidebarSession | null; readonly copyLabel: string }): Node[] {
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
