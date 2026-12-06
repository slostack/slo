// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatView, type ChatViewState } from '../src/renderer/src/chat/chatView'
import { EditContextBook } from '../src/renderer/src/chat/editContextBook'
import type { AssistantChatTurn, ChatEntry, CommandResultChatEntry, PendingPromptState, SettingsLineChatEntry, ToolChatRow } from '../src/renderer/src/chat/chatTranscript'
import { createCodeHighlighter } from '../src/renderer/src/markdown/highlighter/codeHighlighter'
import { createHighlightJsEngine } from '../src/renderer/src/markdown/highlighter/highlightJsAdapter'
import type { CodeHighlighter } from '../src/renderer/src/markdown/highlighter/types'
import { markdownCodeHighlighter } from '../src/renderer/src/markdown/renderMarkdown'
import type { SidebarSession } from '../src/shared/contract'
import { SLO_MARK_URL } from '../src/renderer/src/app/sloMark'
import { buildSidebarSession } from './fixtures/scriptedDesktopBridge'

/** 113.a.2.2 §5.6 step 3-4: a pending prompt shows its state word under its bubble. */

const CLIENT_MESSAGE_ID: string = '0b6f7c2e-5d1a-4e8b-9c3f-2a1b0c9d8e7f'
const PROMPT_TEXT: string = 'List the files here'

function pendingEntry({
  state,
  message = null
}: {
  readonly state: PendingPromptState
  readonly message?: string | null
}): ChatEntry {
  return {
    kind: 'pending-user',
    key: `pending:${CLIENT_MESSAGE_ID}`,
    clientMessageId: CLIENT_MESSAGE_ID,
    text: PROMPT_TEXT,
    delivery: { state, message }
  }
}

function renderEntries({ view, entries }: { readonly view: ChatView; readonly entries: readonly ChatEntry[] }): void {
  const state: ChatViewState = { session: null, entries, notice: null }
  view.render(state)
}

function promptStateText(view: ChatView): string | null {
  return view.element.querySelector('.turn--user .prompt-state')?.textContent ?? null
}

/** 114.b.P §5.1: a prompt written in Markdown shows as Markdown in its bubble, sanitized like an answer. */
describe('ChatView Markdown in user bubbles (114.b.P)', () => {
  function userEntry({ text }: { readonly text: string }): ChatEntry {
    return { kind: 'user', key: 'user:event-md', text, channelMessageId: null, delivery: null }
  }

  function bubble(view: ChatView): HTMLElement {
    const element: HTMLElement | null = view.element.querySelector('.turn--user .bubble')
    if (element === null) throw new Error('No user bubble')
    return element
  }

  it('renders emphasis, lists, inline code and links', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [userEntry({ text: 'Fix **the parser**:\n\n- keep `tokens`\n- see https://example.com' })] })

    expect(bubble(view).classList.contains('md')).toBe(true)
    expect(bubble(view).querySelector('strong')?.textContent).toBe('the parser')
    expect([...bubble(view).querySelectorAll('li')].map((item: Element): string | null => item.textContent)).toEqual(['keep tokens', 'see https://example.com'])
    expect(bubble(view).querySelector('code')?.textContent).toBe('tokens')
    expect(bubble(view).querySelector('a')?.getAttribute('href')).toBe('https://example.com')
  })

  it('keeps a single line break the user typed', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [userEntry({ text: 'first line\nsecond line' })] })

    expect(bubble(view).querySelectorAll('br')).toHaveLength(1)
  })

  it('renders a fenced block as a snippet card', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [userEntry({ text: '```ts\nconst answer = 42\n```' })] })

    expect(bubble(view).querySelector('.codecard--snippet')).not.toBeNull()
  })

  it('shows HTML the user typed as text, never as markup', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [userEntry({ text: '<img src=x onerror=alert(1)> <b>bold</b>' })] })

    expect(bubble(view).querySelector('img, b')).toBeNull()
    expect(bubble(view).textContent).toBe('<img src=x onerror=alert(1)> <b>bold</b>')
  })
})

describe('ChatView pending prompt bubbles (113.a.2.2 §5.6)', () => {
  it.each<{ readonly state: PendingPromptState; readonly label: string }>([
    { state: 'starting', label: 'starting session…' },
    { state: 'sending', label: 'sending…' },
    { state: 'queued', label: 'queued' },
    { state: 'accepted', label: 'accepted' },
    { state: 'answered', label: 'answered' },
    { state: 'cancelled', label: 'cancelled' },
    { state: 'unknown', label: 'unknown' }
  ])('shows the $label state word under a $state prompt bubble', ({ state, label }) => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [pendingEntry({ state })] })

    expect(view.element.querySelector('.turn--user .bubble')?.textContent).toBe(PROMPT_TEXT)
    expect(promptStateText(view)).toBe(label)
  })

  it('shows the failure message after the failed state word', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [pendingEntry({ state: 'failed', message: 'Helper rejected the prompt' })] })

    expect(promptStateText(view)).toBe('failed: Helper rejected the prompt')
  })

  it('shows only the failed state word when no failure message is set', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [pendingEntry({ state: 'failed' })] })

    expect(promptStateText(view)).toBe('failed')
  })

  it('shows the carried state on a user bubble that replaced a pending prompt', () => {
    const view: ChatView = new ChatView()
    const replacedBubble: ChatEntry = {
      kind: 'user',
      key: 'user:event-1',
      text: PROMPT_TEXT,
      channelMessageId: CLIENT_MESSAGE_ID,
      delivery: { state: 'answered', message: null }
    }

    renderEntries({ view, entries: [replacedBubble] })

    expect(promptStateText(view)).toBe('answered')
  })

  it('shows no state line on a user bubble that never had a pending prompt', () => {
    const view: ChatView = new ChatView()
    const historyBubble: ChatEntry = {
      kind: 'user',
      key: 'user:event-2',
      text: 'Typed in the TUI',
      channelMessageId: null,
      delivery: null
    }

    renderEntries({ view, entries: [historyBubble] })

    expect(view.element.querySelector('.prompt-state')).toBeNull()
  })

  it('keeps the same composer mount point across renders', () => {
    const view: ChatView = new ChatView()
    const composerRoot: HTMLElement = view.composerRoot()

    renderEntries({ view, entries: [pendingEntry({ state: 'sending' })] })
    renderEntries({ view, entries: [pendingEntry({ state: 'queued' })] })

    expect(view.composerRoot()).toBe(composerRoot)
    expect(view.element.contains(composerRoot)).toBe(true)
  })
})

describe('ChatView assistant branding', () => {
  it('renders the bundled official Slo mark for an assistant turn', () => {
    const view: ChatView = new ChatView()
    const assistantTurn: AssistantChatTurn = {
      kind: 'assistant',
      key: 'turn:branding',
      turnId: 'branding',
      state: 'completed',
      failureMessage: null,
      blocks: [{ kind: 'answer', key: 'answer:branding', iteration: 1, text: 'Hello' }]
    }

    view.render({ session: null, entries: [assistantTurn], notice: null })

    const mark: HTMLImageElement | null = view.element.querySelector('img.slo-mark')
    expect(mark).not.toBeNull()
    expect(mark?.getAttribute('src')).toBe(SLO_MARK_URL)
    expect(mark?.getAttribute('alt')).toBe('Slo')
  })
})

describe('ChatView open state of blocks (113.a.2.1 §7.2)', () => {
  const SESSION_A: SidebarSession = buildSidebarSession({ sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f31', label: 'A', availability: 'stopped' })
  const SESSION_B: SidebarSession = buildSidebarSession({ sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f32', label: 'B', availability: 'stopped' })

  /** Two turns that each hold a thinking block with the same stored block id, as an iteration-scoped id repeats. */
  function twoTurnsWithSameBlockId(): ChatEntry[] {
    const turnWith = (turnId: string): AssistantChatTurn => ({
      kind: 'assistant',
      key: `turn:${turnId}`,
      turnId,
      state: 'completed',
      failureMessage: null,
      blocks: [{ kind: 'thinking', key: 'thinking:block-1', text: `reasoning for ${turnId}` }]
    })
    return [turnWith('turn-1'), turnWith('turn-2')]
  }

  function openThinkingAt({ view, index }: { readonly view: ChatView; readonly index: number }): void {
    const details: HTMLDetailsElement = view.element.querySelectorAll<HTMLDetailsElement>('details.thinking')[index]
    details.open = true
    details.dispatchEvent(new Event('toggle'))
  }

  function thinkingOpenStates(view: ChatView): boolean[] {
    return [...view.element.querySelectorAll<HTMLDetailsElement>('details.thinking')].map((details: HTMLDetailsElement) => details.open)
  }

  it('keeps a thinking block open only in the turn the user opened it in', () => {
    const view: ChatView = new ChatView()
    const entries: ChatEntry[] = twoTurnsWithSameBlockId()
    view.render({ session: SESSION_A, entries, notice: null })
    openThinkingAt({ view, index: 0 })

    view.render({ session: SESSION_A, entries, notice: null })

    expect(thinkingOpenStates(view)).toEqual([true, false])
  })

  it('does not carry the open state of a thinking block over to the same block in another session', () => {
    const view: ChatView = new ChatView()
    const entries: ChatEntry[] = twoTurnsWithSameBlockId()
    view.render({ session: SESSION_A, entries, notice: null })
    openThinkingAt({ view, index: 0 })

    view.render({ session: SESSION_B, entries, notice: null })

    expect(thinkingOpenStates(view)).toEqual([false, false])
  })

  it('WHEN the same session id is open on another node THEN it counts as a new session and does not inherit the open state', () => {
    const sessionOnRemoteNode: SidebarSession = buildSidebarSession({
      sessionId: SESSION_A.sessionId,
      label: 'A on devbox',
      availability: 'stopped',
      nodeId: '0b7e6c52-9f1a-4d4e-8c2b-3a5f6e7d8c90'
    })
    const view: ChatView = new ChatView()
    const entries: ChatEntry[] = twoTurnsWithSameBlockId()
    view.render({ session: SESSION_A, entries, notice: null })
    openThinkingAt({ view, index: 0 })

    view.render({ session: sessionOnRemoteNode, entries, notice: null })

    expect(thinkingOpenStates(view)).toEqual([false, false])
  })
})

/** 113.a.2.6 §6.2: a command result is sanitized Markdown, quiet when completed, an error when not. */
describe('ChatView command results (113.a.2.6 §6.2)', () => {
  function resultEntry({ text, status }: { readonly text: string; readonly status: 'completed' | 'refused' | 'failed' }): ChatEntry {
    return { kind: 'command-result', key: 'command-result:1', text, status, commandLine: '/cwd', channelMessageId: null, startedAt: null }
  }

  it('renders the result as Markdown in a quiet notice', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [resultEntry({ text: 'Compacted **12** tokens', status: 'completed' })] })

    const notice = view.element.querySelector('.command-result')!
    expect(notice.querySelector('strong')?.textContent).toBe('12')
    expect(notice.classList.contains('is-error')).toBe(false)
  })

  it.each(['refused', 'failed'] as const)('uses the error style for a %s command', (status) => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [resultEntry({ text: 'Nope', status })] })

    expect(view.element.querySelector('.command-result')!.classList.contains('is-error')).toBe(true)
  })

  it('sanitizes scripts and raw HTML in the result', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [resultEntry({ text: '<img src=x onerror=alert(1)><script>alert(1)</script>ok', status: 'completed' })] })

    const notice: Element = view.element.querySelector('.command-result')!
    expect(notice.querySelector('script, img')).toBeNull()
  })

  it('shows a Cleared divider', () => {
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [{ kind: 'cleared', key: 'cleared:1' }] })

    expect(view.element.querySelector('.chat-cleared')?.textContent).toContain('Cleared')
  })
})

/** 113.a.2.7 §3: a running command shows a spinner and the seconds since its start, ticking each second. */
describe('ChatView running command (113.a.2.7 §3)', () => {
  const STARTED_AT: string = '2026-11-28T10:00:00Z'

  afterEach(() => {
    vi.useRealTimers()
  })

  function runningEntry(): ChatEntry {
    return {
      kind: 'command-result',
      key: 'command-result:1',
      text: '',
      status: 'running',
      commandLine: '/compact now',
      channelMessageId: 'msg-1',
      startedAt: STARTED_AT
    }
  }

  function runningText(view: ChatView): string | null {
    return view.element.querySelector('.command-result.is-running')?.textContent ?? null
  }

  it('shows a spinner, the command name and the elapsed seconds since the start', () => {
    vi.useFakeTimers({ now: Date.parse(STARTED_AT) + 12_000 })
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [runningEntry()] })

    expect(runningText(view)).toBe('Running /compact · 12s')
    expect(view.element.querySelector('.command-result.is-running .st--working')).not.toBeNull()
  })

  it('shows a command without a record as unfinished, not running, once its session stopped', () => {
    vi.useFakeTimers({ now: Date.parse(STARTED_AT) + 12_000 })
    const view: ChatView = new ChatView()
    const stoppedSession: SidebarSession = buildSidebarSession({
      sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f32',
      label: 'Stopped',
      availability: 'stopped'
    })

    view.render({ session: stoppedSession, entries: [runningEntry()], notice: null })

    expect(view.element.querySelector('.command-result.is-running')).toBeNull()
    expect(view.element.querySelector('.command-result[data-status="unfinished"]')?.textContent).toBe('/compact did not finish')
    expect(vi.getTimerCount()).toBe(0)
  })

  it('ticks the elapsed seconds each second without a new render', () => {
    vi.useFakeTimers({ now: Date.parse(STARTED_AT) + 12_000 })
    const view: ChatView = new ChatView()
    renderEntries({ view, entries: [runningEntry()] })

    vi.advanceTimersByTime(3_000)

    expect(runningText(view)).toBe('Running /compact · 15s')
  })

  it('never shows a negative elapsed time when the clock is behind the start', () => {
    vi.useFakeTimers({ now: Date.parse(STARTED_AT) - 5_000 })
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [runningEntry()] })

    expect(runningText(view)).toBe('Running /compact · 0s')
  })

  it('stops ticking once no running command is shown, and shows the result', () => {
    vi.useFakeTimers({ now: Date.parse(STARTED_AT) + 1_000 })
    const view: ChatView = new ChatView()
    renderEntries({ view, entries: [runningEntry()] })
    expect(vi.getTimerCount()).toBe(1)

    const finished: ChatEntry = { ...(runningEntry() as CommandResultChatEntry), status: 'completed', text: 'Compacted', startedAt: null }
    renderEntries({ view, entries: [finished] })

    expect(vi.getTimerCount()).toBe(0)
    expect(view.element.querySelector('.command-result.is-running')).toBeNull()
    expect(view.element.querySelector('.command-result')?.textContent).toContain('Compacted')
  })

  it('starts only one timer however often it renders', () => {
    vi.useFakeTimers({ now: Date.parse(STARTED_AT) })
    const view: ChatView = new ChatView()

    renderEntries({ view, entries: [runningEntry()] })
    renderEntries({ view, entries: [runningEntry()] })

    expect(vi.getTimerCount()).toBe(1)
  })
})

/** 113.a.2.7 §4: one centred divider with only the changed parts. */
describe('ChatView settings line (113.a.2.7 §4)', () => {
  function settingsLine(input: Partial<SettingsLineChatEntry>): ChatEntry {
    return {
      kind: 'settings-line',
      key: 'settings-line:1',
      previousModelName: null,
      previousReasoningLevel: null,
      modelName: null,
      reasoningLevel: null,
      ...input
    }
  }

  function lineText(entry: ChatEntry): string | null {
    const view: ChatView = new ChatView()
    renderEntries({ view, entries: [entry] })
    return view.element.querySelector('.chat-settings-line')?.textContent ?? null
  }

  it('shows both parts when both changed', () => {
    expect(
      lineText(
        settingsLine({ previousModelName: 'gpt-5.6-terra', modelName: 'gpt-6-luna', previousReasoningLevel: 'medium', reasoningLevel: 'xhigh' })
      )
    ).toBe('Model gpt-5.6-terra → gpt-6-luna · Reasoning medium → xhigh')
  })

  it('leaves out the reasoning part when only the model changed', () => {
    expect(
      lineText(
        settingsLine({ previousModelName: 'a', modelName: 'b', previousReasoningLevel: 'high', reasoningLevel: 'high' })
      )
    ).toBe('Model a → b')
  })

  it('leaves out the model part when only the reasoning changed', () => {
    expect(
      lineText(
        settingsLine({ previousModelName: 'a', modelName: 'a', previousReasoningLevel: 'low', reasoningLevel: 'max' })
      )
    ).toBe('Reasoning low → max')
  })

  it('shows only the new value when the previous one is unknown', () => {
    expect(lineText(settingsLine({ modelName: 'b', reasoningLevel: 'high' }))).toBe('Model b · Reasoning high')
  })

  it('marks the changed values in bold and the line as a separator', () => {
    const view: ChatView = new ChatView()
    renderEntries({ view, entries: [settingsLine({ previousModelName: 'a', modelName: 'b' })] })

    const line: Element = view.element.querySelector('.chat-settings-line')!
    expect(line.getAttribute('role')).toBe('separator')
    expect(line.querySelector('strong')?.textContent).toBe('a → b')
  })

  it('shows a plain line when nothing changed', () => {
    expect(lineText(settingsLine({ previousModelName: 'a', modelName: 'a' }))).toBe('Settings changed')
  })
})

/** 113.a.2.7 §6: the header carries the label, the full id as a chip, and a Copy button. */
describe('ChatView header session id (113.a.2.7 §6)', () => {
  const SESSION: SidebarSession = buildSidebarSession({
    sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f31',
    label: 'Desktop table rendering fix',
    availability: 'live'
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  function copyButton(view: ChatView): HTMLButtonElement {
    return view.element.querySelector<HTMLButtonElement>('.chat-head button[data-action="copy-session-id"]')!
  }

  function copyWorktreePathButton(view: ChatView): HTMLButtonElement {
    return view.element.querySelector<HTMLButtonElement>('.chat-head button[data-action="copy-worktree-path"]')!
  }

  function renderSession(view: ChatView): void {
    view.render({ session: SESSION, entries: [], notice: null })
  }

  it('shows the label and the full id in a monospace chip', () => {
    const view: ChatView = new ChatView({ copyText: async () => undefined })

    renderSession(view)

    expect(view.element.querySelector('.chat-head h1')?.textContent).toBe('Desktop table rendering fix')
    expect(view.element.querySelector('.chat-head .id-chip')?.textContent).toBe(SESSION.sessionId)
    expect(copyButton(view).textContent).toBe('Copy')
    expect(copyWorktreePathButton(view).textContent).toBe('Copy path')
    expect(copyWorktreePathButton(view).getAttribute('aria-label')).toBe('Copy worktree path')
  })

  it('copies the full id and shows Copied for 1.5 seconds, also across re-renders', async () => {
    vi.useFakeTimers()
    const copied: string[] = []
    const view: ChatView = new ChatView({ copyText: async ({ text }) => void copied.push(text) })
    renderSession(view)

    copyButton(view).click()
    await vi.advanceTimersByTimeAsync(0)

    expect(copied).toEqual([SESSION.sessionId])
    expect(copyButton(view).textContent).toBe('Copied')
    renderSession(view)
    expect(copyButton(view).textContent).toBe('Copied')
    await vi.advanceTimersByTimeAsync(1_499)
    expect(copyButton(view).textContent).toBe('Copied')
    await vi.advanceTimersByTimeAsync(1)
    expect(copyButton(view).textContent).toBe('Copy')
  })

  it('copies the full worktree path and shows Copied beside it for 1.5 seconds, also across re-renders', async () => {
    vi.useFakeTimers()
    const copied: string[] = []
    const view: ChatView = new ChatView({ copyText: async ({ text }) => void copied.push(text) })
    renderSession(view)

    copyWorktreePathButton(view).click()
    await vi.advanceTimersByTimeAsync(0)

    expect(copied).toEqual([SESSION.projectPath])
    expect(copyWorktreePathButton(view).textContent).toBe('Copied')
    expect(copyButton(view).textContent).toBe('Copy')
    renderSession(view)
    expect(copyWorktreePathButton(view).textContent).toBe('Copied')
    await vi.advanceTimersByTimeAsync(1_500)
    expect(copyWorktreePathButton(view).textContent).toBe('Copy path')
  })

  it('shows Copy failed on the path button when the bridge cannot copy the worktree path', async () => {
    vi.useFakeTimers()
    const view: ChatView = new ChatView({
      copyText: async (): Promise<void> => {
        throw new Error('denied')
      }
    })
    renderSession(view)

    copyWorktreePathButton(view).click()
    await vi.advanceTimersByTimeAsync(0)

    expect(copyWorktreePathButton(view).textContent).toBe('Copy failed')
    await vi.advanceTimersByTimeAsync(1_500)
    expect(copyWorktreePathButton(view).textContent).toBe('Copy path')
  })

  it('shows Copy failed when the bridge cannot copy', async () => {
    vi.useFakeTimers()
    const view: ChatView = new ChatView({
      copyText: async () => {
        throw new Error('denied')
      }
    })
    renderSession(view)

    copyButton(view).click()
    await vi.advanceTimersByTimeAsync(0)

    expect(copyButton(view).textContent).toBe('Copy failed')
  })

  it('shows no id chip when no session is open', () => {
    const view: ChatView = new ChatView({ copyText: async () => undefined })

    view.render({ session: null, entries: [], notice: null })

    expect(view.element.querySelector('.id-chip')).toBeNull()
    expect(view.element.querySelector('[data-action="copy-worktree-path"]')).toBeNull()
  })
})

describe('ChatView code and diff cards (113.a.2.10 §4)', () => {
  const CODE_TEXT: string = 'const answer = 42'
  const DIFF_TEXT: string = ['--- a/src/app.ts', '+++ b/src/app.ts', '@@ -1 +1 @@', '-const value = 1', '+const value = 42'].join('\n')
  const CODE_ANSWER: string = '```ts\n' + CODE_TEXT + '\n```\n'
  const DIFF_ANSWER: string = '```diff\n' + DIFF_TEXT + '\n```\n'

  function answerTurn({ text }: { readonly text: string }): AssistantChatTurn {
    return {
      kind: 'assistant',
      key: 'turn:cards',
      turnId: 'cards',
      state: 'completed',
      failureMessage: null,
      blocks: [{ kind: 'answer', key: 'answer:cards', iteration: 1, text }]
    }
  }

  function buttonOf({ view, action }: { readonly view: ChatView; readonly action: string }): HTMLButtonElement {
    return view.element.querySelector<HTMLButtonElement>(`button[data-action="${action}"]`)!
  }

  function failingCopy(): Promise<void> {
    return Promise.reject(new Error('denied'))
  }

  /** Lets the click's copy promise settle. */
  async function copySettled(): Promise<void> {
    await new Promise<void>((resolve: () => void): void => void setTimeout(resolve, 0))
  }

  it('WHEN Copy on a code card is clicked THEN the code goes through the copyText bridge and the button says Copied', async () => {
    const copied: string[] = []
    const view: ChatView = new ChatView({ copyText: async ({ text }) => void copied.push(text) })
    renderEntries({ view, entries: [answerTurn({ text: CODE_ANSWER })] })
    // A card is swapped once when its colours arrive (114 §2.4), which resets its button like a rebuild does.
    await markdownCodeHighlighter.settled()

    buttonOf({ view, action: 'copy' }).click()
    await copySettled()

    expect(copied).toEqual([CODE_TEXT + '\n'])
    expect(buttonOf({ view, action: 'copy' }).textContent).toBe('Copied')
  })

  it('WHEN the bridge refuses a code copy THEN the button says Copy failed', async () => {
    const view: ChatView = new ChatView({ copyText: failingCopy })
    renderEntries({ view, entries: [answerTurn({ text: CODE_ANSWER })] })
    await markdownCodeHighlighter.settled()

    buttonOf({ view, action: 'copy' }).click()
    await copySettled()

    expect(buttonOf({ view, action: 'copy' }).textContent).toBe('Copy failed')
  })

  it('WHEN Copy on a diff card is clicked THEN the raw diff goes through the copyText bridge and the button says Copied', async () => {
    const copied: string[] = []
    const view: ChatView = new ChatView({ copyText: async ({ text }) => void copied.push(text) })
    renderEntries({ view, entries: [answerTurn({ text: DIFF_ANSWER })] })
    // A diff card is repainted once when its colours arrive (114 §4.4), which resets its button like a rebuild does.
    await markdownCodeHighlighter.settled()

    buttonOf({ view, action: 'copy-diff' }).click()
    await copySettled()

    expect(copied).toEqual([DIFF_TEXT])
    expect(buttonOf({ view, action: 'copy-diff' }).textContent).toBe('Copied')
  })

  it('WHEN the bridge refuses a diff copy THEN the button says Copy failed', async () => {
    const view: ChatView = new ChatView({ copyText: failingCopy })
    renderEntries({ view, entries: [answerTurn({ text: DIFF_ANSWER })] })
    await markdownCodeHighlighter.settled()

    buttonOf({ view, action: 'copy-diff' }).click()
    await copySettled()

    expect(buttonOf({ view, action: 'copy-diff' }).textContent).toBe('Copy failed')
  })

  it('WHEN the raw diff of a card is no longer kept THEN its Copy button says Copy failed and nothing is copied', async () => {
    const copied: string[] = []
    const view: ChatView = new ChatView({ copyText: async ({ text }) => void copied.push(text) })
    renderEntries({ view, entries: [answerTurn({ text: DIFF_ANSWER })] })
    view.element.querySelector('.codecard--diff')?.setAttribute('data-diff-key', '0000000000000000')

    buttonOf({ view, action: 'copy-diff' }).click()
    await copySettled()

    expect(copied).toEqual([])
    expect(buttonOf({ view, action: 'copy-diff' }).textContent).toBe('Copy failed')
  })

  it('WHEN Split is clicked THEN the file section shows the split layout and keeps it when the chat renders again (A6)', () => {
    const view: ChatView = new ChatView()
    const entries: ChatEntry[] = [answerTurn({ text: DIFF_ANSWER })]
    renderEntries({ view, entries })

    const layoutButton = (layout: 'unified' | 'split'): HTMLButtonElement =>
      view.element.querySelector<HTMLButtonElement>(`button[data-action="diff-layout"][data-layout="${layout}"]`)!

    layoutButton('split').click()

    expect(view.element.querySelector('.diff-file')?.getAttribute('data-layout')).toBe('split')
    renderEntries({ view, entries })
    expect(view.element.querySelector('.diff-file')?.getAttribute('data-layout')).toBe('split')
    expect(layoutButton('split').getAttribute('aria-pressed')).toBe('true')

    layoutButton('unified').click()
    renderEntries({ view, entries })
    expect(view.element.querySelector('.diff-file')?.getAttribute('data-layout')).toBe('unified')
  })
})

describe('ChatView snippet cards (114 §3)', () => {
  /** Fifty lines: line numbers on, folded at thirty. */
  const LONG_CODE: string = Array.from({ length: 50 }, (_unused: unknown, index: number): string => `const value${index} = ${index}`).join('\n') + '\n'
  const LONG_ANSWER: string = 'Here:\n\n```ts src/values.ts:10\n' + LONG_CODE + '```\n'

  function answerTurn({ text, state = 'completed' }: { readonly text: string; readonly state?: 'open' | 'completed' }): AssistantChatTurn {
    return { kind: 'assistant', key: 'turn:snippets', turnId: 'snippets', state, failureMessage: null, blocks: [{ kind: 'answer', key: 'answer:snippets', iteration: 1, text }] }
  }

  function freshHighlighter(): CodeHighlighter {
    return createCodeHighlighter({ engine: createHighlightJsEngine() })
  }

  function cardOf(view: ChatView): HTMLElement {
    return view.element.querySelector<HTMLElement>('.codecard--snippet')!
  }

  function click({ view, action }: { readonly view: ChatView; readonly action: string }): void {
    view.element.querySelector<HTMLElement>(`.codecard--snippet [data-action="${action}"]`)!.click()
  }

  it('WHEN Copy is clicked on a numbered snippet THEN the raw code is copied without line numbers', async () => {
    const copied: string[] = []
    const view: ChatView = new ChatView({ copyText: async ({ text }) => void copied.push(text), highlighter: freshHighlighter() })
    renderEntries({ view, entries: [answerTurn({ text: LONG_ANSWER })] })

    click({ view, action: 'copy' })
    await new Promise<void>((resolve: () => void): void => void setTimeout(resolve, 0))

    expect(copied).toEqual([LONG_CODE])
  })

  it('WHEN Wrap and Lines are toggled THEN the card keeps both after the column renders again', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    const entries: ChatEntry[] = [answerTurn({ text: LONG_ANSWER })]
    renderEntries({ view, entries })

    click({ view, action: 'toggle-wrap' })
    click({ view, action: 'toggle-lines' })
    renderEntries({ view, entries })

    expect(cardOf(view).getAttribute('data-wrap')).toBe('on')
    expect(cardOf(view).getAttribute('data-line-numbers')).toBe('off')
  })

  it('WHEN Show all is clicked THEN the card unfolds and stays unfolded after the column renders again', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    const entries: ChatEntry[] = [answerTurn({ text: LONG_ANSWER })]
    renderEntries({ view, entries })
    expect(cardOf(view).getAttribute('data-collapsed')).toBe('on')

    click({ view, action: 'expand-snippet' })
    renderEntries({ view, entries })

    expect(cardOf(view).getAttribute('data-collapsed')).toBe('off')
  })

  it('WHEN the colours arrive after the render THEN the card on screen is coloured and keeps its toggles', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const view: ChatView = new ChatView({ highlighter })
    renderEntries({ view, entries: [answerTurn({ text: LONG_ANSWER })] })
    click({ view, action: 'toggle-wrap' })

    await highlighter.settled()

    expect(cardOf(view).hasAttribute('data-highlight')).toBe(false)
    expect(cardOf(view).querySelector('.hljs-keyword')?.textContent).toBe('const')
    expect(cardOf(view).getAttribute('data-wrap')).toBe('on')
  })

  it('WHEN a 300-line answer streams in 40 pieces THEN each closed block is tokenised once', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const view: ChatView = new ChatView({ highlighter })
    const blocks: string[] = Array.from({ length: 6 }, (_unused: unknown, block: number): string => {
      const code: string = Array.from({ length: 45 }, (_line: unknown, line: number): string => `let b${block}l${line} = ${line}`).join('\n')
      return `Step ${block}:\n\n\`\`\`ts\n${code}\n\`\`\`\n`
    })
    const answer: string = blocks.join('\n')
    expect(answer.split('\n').length).toBeGreaterThanOrEqual(300)
    const pieceLength: number = Math.ceil(answer.length / 40)

    for (let end = pieceLength; end < answer.length + pieceLength; end += pieceLength) {
      renderEntries({ view, entries: [answerTurn({ text: answer.slice(0, end), state: 'open' })] })
    }
    renderEntries({ view, entries: [answerTurn({ text: answer })] })
    await highlighter.settled()

    expect(highlighter.stats().tokenizeCalls).toBe(blocks.length)
    expect(view.element.querySelectorAll('.codecard--snippet .hljs-keyword').length).toBeGreaterThan(0)
    expect(view.element.querySelectorAll('[data-highlight="pending"]')).toHaveLength(0)
  })
})

/** 114 §4.6: an edit or write row shows its change as a diff card; other rows are as before. */
describe('ChatView tool-row diffs (114.a.2)', () => {
  function toolTurn({ row }: { readonly row: Partial<ToolChatRow> & Pick<ToolChatRow, 'toolName'> }): AssistantChatTurn {
    const toolRow: ToolChatRow = {
      kind: 'tool',
      key: `tool:${row.toolCallId ?? 'call-1'}`,
      toolCallId: 'call-1',
      inputPreview: null,
      output: null,
      errorMessage: null,
      state: 'done',
      fileChange: null,
      ...row
    }
    return { kind: 'assistant', key: 'turn:tools', turnId: 'tools', state: 'completed', failureMessage: null, blocks: [toolRow] }
  }

  function freshHighlighter(): CodeHighlighter {
    return createCodeHighlighter({ engine: createHighlightJsEngine() })
  }

  function rowOf(view: ChatView): HTMLElement {
    return view.element.querySelector<HTMLElement>('details.tool')!
  }

  it('WHEN an edit row is shown THEN its body is a coloured diff card and its header keeps the tool name and state', async () => {
    const highlighter: CodeHighlighter = freshHighlighter()
    const view: ChatView = new ChatView({ highlighter })
    renderEntries({
      view,
      entries: [
        toolTurn({
          row: {
            toolName: 'edit',
            inputPreview: '{"path": "src/a.ts"}',
            output: 'Applied 1 edit(s) to src/a.ts',
            fileChange: { operation: 'edit', path: 'src/a.ts', edits: [{ oldText: 'const value = 1', newText: 'const value = 42' }] }
          }
        })
      ]
    })

    await highlighter.settled()

    const row: HTMLElement = rowOf(view)
    expect(row.querySelector('.tool__verb')?.textContent).toBe('edit')
    expect(row.querySelector('.tool__meta')?.textContent).toBe('done')
    const card: HTMLElement = row.querySelector<HTMLElement>('.codecard--diff')!
    expect(card.querySelector('.diff-file__path')?.textContent).toBe('src/a.ts')
    expect(card.querySelector('.diff-hunk')?.textContent).toBe('edit 1 of 1')
    expect(card.hasAttribute('data-highlight')).toBe(false)
    expect(card.querySelector('tr.diff-line--add .diff-word--add .hljs-number')?.textContent).toBe('42')
    expect(row.querySelector('pre.tool__out')?.textContent).toBe('Applied 1 edit(s) to src/a.ts')
  })

  it('WHEN an edit row carries its change THEN its header names the file, not the raw input (114.b.D)', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    const preview: string = '{"path": "src/a.ts", "edits": [{"oldText": "const value = 1", "newText": "const value = 42"}]}'
    renderEntries({
      view,
      entries: [
        toolTurn({
          row: {
            toolName: 'edit',
            inputPreview: preview,
            fileChange: { operation: 'edit', path: 'src/a.ts', edits: [{ oldText: 'const value = 1', newText: 'const value = 42' }] }
          }
        })
      ]
    })
    const otherView: ChatView = new ChatView({ highlighter: freshHighlighter() })
    renderEntries({ view: otherView, entries: [toolTurn({ row: { toolName: 'bash', inputPreview: '{"command": "ls"}' } })] })

    expect(rowOf(view).querySelector('.tool__arg')?.textContent).toBe('src/a.ts')
    expect(rowOf(otherView).querySelector('.tool__arg')?.textContent).toBe('{"command": "ls"}')
  })

  it('WHEN a write creates a file THEN every line is an added line numbered from 1', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    renderEntries({ view, entries: [toolTurn({ row: { toolName: 'write', fileChange: { operation: 'write', path: 'notes/new.md', content: 'one\ntwo\n' } } })] })

    const rows: HTMLTableRowElement[] = Array.from(rowOf(view).querySelectorAll<HTMLTableRowElement>('tr.diff-line'))
    expect(rows.map((tableRow: HTMLTableRowElement): string[] => Array.from(tableRow.cells, (cell) => cell.textContent ?? ''))).toEqual([
      ['', '1', '+', 'one'],
      ['', '2', '+', 'two']
    ])
  })

  it('WHEN a tool diff has more than 40 lines THEN it is folded with Show all, and stays unfolded after a rebuild once clicked', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    const content: string = Array.from({ length: 60 }, (_: unknown, index: number): string => `line ${index}`).join('\n')
    const entries: ChatEntry[] = [toolTurn({ row: { toolName: 'write', fileChange: { operation: 'write', path: 'long.txt', content } } })]
    renderEntries({ view, entries })
    const card = (): HTMLElement => rowOf(view).querySelector<HTMLElement>('.codecard--diff')!
    expect(card().getAttribute('data-collapsed')).toBe('on')
    expect(card().querySelector('[data-action="expand-diff"]')?.textContent).toBe('Show all 60 lines')

    card().querySelector<HTMLElement>('[data-action="expand-diff"]')!.click()
    renderEntries({ view, entries })

    expect(card().hasAttribute('data-collapsed')).toBe(false)
    expect(card().querySelector('[data-action="expand-diff"]')).toBeNull()
  })

  it('WHEN an edit failed THEN the diff of the attempt shows under Not applied and the error text follows', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    renderEntries({
      view,
      entries: [
        toolTurn({
          row: {
            toolName: 'edit',
            state: 'failed',
            output: 'Error in edits[0]: oldText not found',
            fileChange: { operation: 'edit', path: 'a.py', edits: [{ oldText: 'x = 1', newText: 'x = 2' }] }
          }
        })
      ]
    })

    const body: Element[] = Array.from(rowOf(view).children).slice(1)
    expect(body.map((element: Element): string => element.className)).toEqual(['tool__note tool__note--failed', 'codecard codecard--diff', 'tool__out'])
    expect(body[0].textContent).toBe('Not applied')
    expect(body[2].textContent).toBe('Error in edits[0]: oldText not found')
  })

  it('WHEN the helper sent no change for a large edit THEN the row says the change is too large and keeps its output', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    renderEntries({ view, entries: [toolTurn({ row: { toolName: 'edit', inputPreview: '{"path": "a", "edits": [' + 'x'.repeat(2_000), output: 'Applied 1 edit(s) to a' } })] })

    expect(rowOf(view).querySelector('.codecard--diff')).toBeNull()
    expect(rowOf(view).querySelector('.tool__note')?.textContent).toBe('Change too large to show here.')
    expect(rowOf(view).querySelector('pre.tool__out')?.textContent).toBe('Applied 1 edit(s) to a')
  })

  it('WHEN an older helper sent no change for a small edit THEN the row is as before', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    renderEntries({ view, entries: [toolTurn({ row: { toolName: 'edit', inputPreview: '{"path": "a"}', output: 'Applied 1 edit(s) to a' } })] })

    expect(Array.from(rowOf(view).children).slice(1).map((element: Element): string => element.className)).toEqual(['tool__out'])
  })

  it('WHEN a row is of another tool THEN it has no diff and no note', () => {
    const view: ChatView = new ChatView({ highlighter: freshHighlighter() })
    renderEntries({ view, entries: [toolTurn({ row: { toolName: 'bash', inputPreview: 'x'.repeat(2_000), output: 'ok' } })] })

    expect(Array.from(rowOf(view).children).slice(1).map((element: Element): string => element.className)).toEqual(['tool__out'])
  })
})

/** 114.a.6 §6.7: every entry point in the chat opens the editor of the viewed worktree (`/work/slo` here). */
describe('ChatView editor entry points (114.a.6)', () => {
  const SESSION: SidebarSession = buildSidebarSession({ sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61', label: 'main', availability: 'live' })

  function toolTurn({ row }: { readonly row: Partial<ToolChatRow> & Pick<ToolChatRow, 'toolName'> }): AssistantChatTurn {
    const toolRow: ToolChatRow = {
      kind: 'tool',
      key: `tool:${row.toolCallId ?? 'call-1'}`,
      toolCallId: 'call-1',
      inputPreview: null,
      output: null,
      errorMessage: null,
      state: 'done',
      fileChange: null,
      ...row
    }
    return { kind: 'assistant', key: `turn:${toolRow.toolCallId}`, turnId: toolRow.toolCallId, state: 'completed', failureMessage: null, blocks: [toolRow] }
  }

  function answerTurn({ text }: { readonly text: string }): AssistantChatTurn {
    return { kind: 'assistant', key: 'turn:answer', turnId: 'answer', state: 'completed', failureMessage: null, blocks: [{ kind: 'answer', key: 'answer:1', iteration: 0, text }] }
  }

  interface EditorRecord {
    readonly requests: unknown[]
    readonly reads: string[]
  }

  function viewWithEditor({ fileText = '' }: { readonly fileText?: string } = {}): { readonly view: ChatView; readonly record: EditorRecord } {
    const record: EditorRecord = { requests: [], reads: [] }
    const view: ChatView = new ChatView({
      editor: {
        openInEditor: async (request) => {
          record.requests.push(request)
          return { kind: 'opened' }
        },
        showNotice: (): void => undefined,
        readFileText: async ({ path }) => {
          record.reads.push(path)
          return fileText
        }
      },
      editContexts: new EditContextBook()
    })
    document.body.append(view.element)
    return { view, record }
  }

  function renderIn({ view, entries }: { readonly view: ChatView; readonly entries: readonly ChatEntry[] }): void {
    view.render({ session: SESSION, entries, notice: null })
  }

  afterEach(() => {
    document.body.replaceChildren()
  })

  it.each([
    { toolName: 'edit', fileChange: { operation: 'edit' as const, path: 'src/a.ts', edits: [{ oldText: 'a', newText: 'b' }] }, inputPreview: null },
    { toolName: 'write', fileChange: { operation: 'write' as const, path: '/work/slo/src/new.ts', content: 'x\n' }, inputPreview: null },
    { toolName: 'read', fileChange: null, inputPreview: '{"path": "src/r.ts", "offset": 1}' }
  ])('puts Open in the header of a $toolName row, and a click opens the file without folding the row', async ({ toolName, fileChange, inputPreview }) => {
    const { view, record } = viewWithEditor()
    renderIn({ view, entries: [toolTurn({ row: { toolName, fileChange, inputPreview } })] })
    const row: HTMLDetailsElement = view.element.querySelector<HTMLDetailsElement>('details.tool')!
    const open: HTMLButtonElement | null = row.querySelector<HTMLButtonElement>('summary [data-action="open-in-editor"]')
    const wasOpen: boolean = row.open

    open?.click()

    await vi.waitFor(() => expect(record.requests).toEqual([{ path: fileChange?.path ?? 'src/r.ts', mode: 'file' }]))
    expect(row.open).toBe(wasOpen)
    expect(open?.getAttributeNames().filter((name: string) => name.startsWith('on'))).toEqual([])
  })

  it('shows no Open for a path outside the worktree, or for other tools', () => {
    const { view } = viewWithEditor()
    renderIn({
      view,
      entries: [
        toolTurn({ row: { toolCallId: 'outside', toolName: 'read', inputPreview: '{"path": "/etc/hosts"}' } }),
        toolTurn({ row: { toolCallId: 'bash', toolName: 'bash', inputPreview: '{"path": "src/a.ts"}' } })
      ]
    })

    expect(view.element.querySelectorAll('summary [data-action="open-in-editor"]')).toHaveLength(0)
  })

  it('offers Open file and Open diff in editor on the header of a write row diff', async () => {
    const { view, record } = viewWithEditor()
    renderIn({ view, entries: [toolTurn({ row: { toolName: 'write', fileChange: { operation: 'write', path: 'src/new.ts', content: 'x\n' } } })] })

    view.element.querySelector<HTMLButtonElement>('.diff-file__head [data-mode="diff"]')?.click()

    await vi.waitFor(() => expect(record.requests).toEqual([{ path: 'src/new.ts', mode: 'diff' }]))
  })

  it('opens a file link of a reply at its line', async () => {
    const { view, record } = viewWithEditor()
    renderIn({ view, entries: [answerTurn({ text: 'The fix is in `src/auth/session.ts:44`.' })] })

    view.element.querySelector<HTMLButtonElement>('button.file-link')?.click()

    await vi.waitFor(() => expect(record.requests).toEqual([{ path: 'src/auth/session.ts', line: 44, mode: 'file' }]))
  })

  it('shows an edit row with real line numbers and unchanged lines once its context is read', async () => {
    const before: string = Array.from({ length: 20 }, (_: unknown, index: number): string => `line ${index + 1}`).join('\n') + '\n'
    const after: string = before.replace('line 10\n', 'line ten\n')
    const { view, record } = viewWithEditor({ fileText: after })
    renderIn({ view, entries: [toolTurn({ row: { toolName: 'edit', fileChange: { operation: 'edit', path: 'src/a.ts', edits: [{ oldText: 'line 10', newText: 'line ten' }] } } })] })
    expect([...view.element.querySelectorAll('.diff-line--add .diff-num')].map((cell) => cell.textContent)).toEqual(['', ''])

    view.element.querySelector<HTMLButtonElement>('[data-action="show-edit-context"]')?.click()

    await vi.waitFor(() => expect(view.element.querySelector('[data-action="show-edit-context"]')).toBeNull())
    expect(record.reads).toEqual(['src/a.ts'])
    expect([...view.element.querySelectorAll('.diff-line--add .diff-num')].map((cell) => cell.textContent)).toEqual(['', '10'])
    expect(view.element.querySelector('[data-action="expand-region"]')?.textContent).toMatch(/Expand \d+ unchanged lines/)
  })

  it('says context is not available when the file changed since the edit', async () => {
    const { view } = viewWithEditor({ fileText: 'something else\n' })
    renderIn({ view, entries: [toolTurn({ row: { toolName: 'edit', fileChange: { operation: 'edit', path: 'src/a.ts', edits: [{ oldText: 'a', newText: 'b' }] } } })] })

    view.element.querySelector<HTMLButtonElement>('[data-action="show-edit-context"]')?.click()

    await vi.waitFor(() =>
      expect(view.element.querySelector('details.tool')?.textContent).toContain('The file has changed since this edit; context is not available.')
    )
  })
})
