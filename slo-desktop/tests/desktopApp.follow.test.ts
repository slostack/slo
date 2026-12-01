// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type HistoryEventView, type HistoryFollowUpdate, type PromptReceipt } from '../src/shared/contract'
import {
  buildSidebarSession,
  chatHeadingText,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  pressEnterWithDraft,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/** 113.a.2.1 §5.6 and 113.a.2.2 §5.6 rule 6: what a live follow does to the open chat, and how a selection retries it. */

const LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const OTHER_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f62'
/** A literal type, because `crypto.randomUUID` is typed as a template literal. */
const CLIENT_MESSAGE_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f71' as const
const DRAFT: string = 'List the files here'

let mounted: MountedDesktopApp | null = null

beforeEach(() => {
  vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(CLIENT_MESSAGE_ID)
})

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

function mountApp(scripted: ScriptedDesktopBridge): MountedDesktopApp {
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return mounted
}

function userMessageEvent({ channelMessageId }: { readonly channelMessageId: string }): HistoryEventView {
  return {
    eventId: 'event-user-1',
    sequence: 1,
    turnId: null,
    iteration: 0,
    kind: 'user_message',
    recordedAt: '2026-11-28T10:00:00Z',
    text: DRAFT,
    deltaKind: null,
    blockId: null,
    toolName: null,
    toolCallId: null,
    toolInputPreview: null,
    toolOutput: null,
    errorMessage: null,
    channelMessageId,
    resultText: null,
    commandStatus: null,
    restoreDraft: null,
    previousModelName: null,
    previousReasoningLevel: null,
    modelName: null,
    reasoningLevel: null
  }
}

function historyEventsUpdate(events: HistoryEventView[]): HistoryFollowUpdate {
  return {
    kind: 'history_events',
    page: { sessionId: LIVE_ID, events, lastSequence: events.length, revision: 'rev-1', earlierOmitted: false },
    error: null
  }
}

function sessionButton(root: HTMLElement, sessionId: string): HTMLButtonElement {
  const button: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>(
    `button[data-control="session"][data-session-id="${sessionId}"]`
  )
  if (button === null) throw new Error(`No sidebar row for ${sessionId}`)
  return button
}

function chatNoticeText(root: HTMLElement): string | null {
  return root.querySelector('.chat-notice')?.textContent ?? null
}

describe('DesktopApp replaced unknown prompts (113.a.2.2 §5.6 rule 6)', () => {
  it('asks for the receipt when history replaces an unknown prompt, and shows the state the receipt gives', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    scripted.script.sendPrompt = async (): Promise<never> => {
      throw new DesktopBridgeError({ code: 'helper_timeout', message: 'The Slo helper did not answer in time.' })
    }
    scripted.script.getPromptReceipt = async (): Promise<PromptReceipt> => ({
      clientMessageId: CLIENT_MESSAGE_ID,
      sessionId: LIVE_ID,
      state: 'accepted',
      messageIndex: 1,
      cancelReason: null
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))
    pressEnterWithDraft({ root, text: DRAFT })
    await vi.waitFor(() => expect(root.querySelector('[data-state="unknown"]')).not.toBeNull())
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    expect(scripted.callsTo('getPromptReceipt')).toHaveLength(0)

    scripted.emitFollowUpdate(historyEventsUpdate([userMessageEvent({ channelMessageId: CLIENT_MESSAGE_ID })]))

    await vi.waitFor(() => expect(root.querySelector('[data-state="accepted"]')).not.toBeNull())
    expect(scripted.callsTo('getPromptReceipt').map((call) => call.input)).toEqual([{ clientMessageId: CLIENT_MESSAGE_ID, nodeId: LOCAL_NODE_ID }])
  })
})

describe('DesktopApp follows from the page it read (113.a.2.1 §5.5)', () => {
  it('follows with the revision of the page it read, so a rewrite since that read is announced as a reset', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    mountApp(scripted)
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))

    expect(scripted.callsTo('followSessionHistory').map((call) => call.input)).toEqual([
      { sessionId: LIVE_ID, nodeId: LOCAL_NODE_ID, afterSequence: 0, revision: 'rev-1' }
    ])
  })
})

describe('DesktopApp live updates (113.a.2.1 §7.2, 113.a.2.4 §6.5)', () => {
  it('shows the failure notice and stops following when the live update stream fails', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))

    scripted.emitFollowUpdate({
      kind: 'follow_failed',
      page: null,
      error: { code: 'history_unavailable', message: 'the history file moved' }
    })

    await vi.waitFor(() => expect(chatNoticeText(root)).toContain('Live updates stopped: the history file moved.'))
    expect(scripted.openFollowCount()).toBe(0)
  })

  it('reads the history again and follows it again when the open session is re-selected after its live updates stopped', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    scripted.emitFollowUpdate({ kind: 'follow_failed', page: null, error: { code: 'history_unavailable', message: 'gone' } })
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(0))

    sessionButton(root, LIVE_ID).click()

    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    expect(scripted.callsTo('readSessionHistory')).toHaveLength(2)
    expect(chatNoticeText(root)).toBeNull()
  })

  it('does not read the history again when the open session is re-selected while its live updates run', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [
        buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' }),
        buildSidebarSession({ sessionId: OTHER_ID, label: 'Write release notes', availability: 'stopped' })
      ],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Refactor parser'))
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))

    sessionButton(root, LIVE_ID).click()
    await new Promise<void>((resolve: () => void): void => {
      setTimeout(resolve, 0)
    })

    expect(scripted.callsTo('readSessionHistory')).toHaveLength(1)
    expect(scripted.openFollowCount()).toBe(1)
  })
})
