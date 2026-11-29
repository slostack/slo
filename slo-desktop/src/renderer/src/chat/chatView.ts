import type { SessionActivity, SidebarSession } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { renderMarkdown } from '../markdown/renderMarkdown'
import type {
  AnswerChatBlock,
  AssistantChatTurn,
  ChatBlock,
  ChatEntry,
  ChatTurnState,
  CommandResultChatEntry,
  PendingPromptState,
  PromptDelivery,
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

/** Where a block sits: its session and its turn. Block keys repeat across turns and sessions, so open state is keyed by both. */
interface OpenStateScope {
  readonly sessionId: string | null
  readonly turnKey: string
}

const ANSWER_HTML_CACHE_LIMIT: number = 200
const TAIL_TOLERANCE_PX: number = 48
const COPIED_LABEL: string = 'Copied'
const COPY_FAILED_LABEL: string = 'Copy failed'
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
  private renderedSessionId: string | null = null

  constructor() {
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
    const sessionId: string | null = state.session?.sessionId ?? null
    const isNewSession: boolean = sessionId !== this.renderedSessionId
    // Measure before the rebuild: replacing children changes scrollHeight.
    const shouldStickToTail: boolean = isNewSession || isNearBottom({ element: this.transcriptElement })
    this.renderedSessionId = sessionId

    this.headerElement.replaceChildren(...buildHeaderNodes({ session: state.session }))
    this.columnElement.replaceChildren(...this.buildColumnNodes({ state }))
    if (shouldStickToTail) this.transcriptElement.scrollTop = this.transcriptElement.scrollHeight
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
    const sessionId: string | null = state.session?.sessionId ?? null
    for (const entry of state.entries) nodes.push(this.buildEntry({ entry, sessionId }))
    return nodes
  }

  private buildEntry({ entry, sessionId }: { readonly entry: ChatEntry; readonly sessionId: string | null }): HTMLElement {
    switch (entry.kind) {
      case 'user':
      case 'pending-user':
        return buildUserTurn({ text: entry.text, delivery: entry.delivery })
      case 'assistant':
        return this.buildAssistantTurn({ turn: entry, sessionId })
      case 'command-result':
        return this.buildCommandResult({ entry })
      case 'cleared':
        return buildClearedDivider()
    }
  }

  /** A command's result: sanitized Markdown in a quiet notice, in the error style when the command did not complete. */
  private buildCommandResult({ entry }: { readonly entry: CommandResultChatEntry }): HTMLElement {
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

  private buildAssistantTurn({ turn, sessionId }: { readonly turn: AssistantChatTurn; readonly sessionId: string | null }): HTMLElement {
    const scope: OpenStateScope = { sessionId, turnKey: turn.key }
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

  private handleClick({ event }: { readonly event: Event }): void {
    const target: EventTarget | null = event.target
    if (!(target instanceof Element)) return
    const copyButton: HTMLButtonElement | null = target.closest<HTMLButtonElement>('button[data-action="copy"]')
    if (copyButton === null) return
    void copyCodeBlock({ button: copyButton })
  }
}

/**
 * The key of one `<details>` in one session and turn. JSON keeps the parts unambiguous, so no block key
 * can collide with another turn's or another session's key.
 */
function openStateKeyOf({ scope, blockKey }: { readonly scope: OpenStateScope; readonly blockKey: string }): string {
  return JSON.stringify([scope.sessionId, scope.turnKey, blockKey])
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

function buildHeaderNodes({ session }: { readonly session: SidebarSession | null }): Node[] {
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
          children: [buildElement({ tagName: 'span', text: session.projectPath })]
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

/** Copies the text of the code card that holds the clicked button. */
async function copyCodeBlock({ button }: { readonly button: HTMLButtonElement }): Promise<void> {
  const codeText: string = button.closest('.codecard')?.querySelector('code')?.textContent ?? ''
  try {
    await navigator.clipboard.writeText(codeText)
    button.textContent = COPIED_LABEL
  } catch {
    button.textContent = COPY_FAILED_LABEL
  }
}
