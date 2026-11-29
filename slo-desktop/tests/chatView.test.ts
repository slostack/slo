// @vitest-environment jsdom
import { describe, expect, it } from 'vitest'
import { ChatView, type ChatViewState } from '../src/renderer/src/chat/chatView'
import type { AssistantChatTurn, ChatEntry, PendingPromptState } from '../src/renderer/src/chat/chatTranscript'
import type { SidebarSession } from '../src/shared/contract'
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
    expect(mark?.getAttribute('src')).toBe('/slo-mark.svg')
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
})

/** 113.a.2.6 §6.2: a command result is sanitized Markdown, quiet when completed, an error when not. */
describe('ChatView command results (113.a.2.6 §6.2)', () => {
  function resultEntry({ text, status }: { readonly text: string; readonly status: 'completed' | 'refused' | 'failed' }): ChatEntry {
    return { kind: 'command-result', key: 'command-result:1', text, status }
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
