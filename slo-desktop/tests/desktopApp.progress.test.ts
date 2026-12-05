// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { HistoryEventView, HistoryFollowUpdate, ModelOption, SessionSettings, SidebarSession } from '../src/shared/contract'
import {
  buildSidebarSession,
  createScriptedBridge,
  mountDesktopApp,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.7 §4-§6 through the whole renderer: the chips' pending state ends when the settings line
 * arrives, the sidebar shows topic and short id, and the header copy button reaches the bridge.
 */

const SESSION_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f61'
const CLIENT_REQUEST_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6fa0' as const
const GPT: ModelOption = {
  modelName: 'gpt-5.5',
  displayName: 'GPT 5.5',
  provider: 'openai',
  reasoningLevels: ['minimal', 'xhigh'],
  defaultReasoningLevel: 'xhigh'
}
const OPUS: ModelOption = { ...GPT, modelName: 'claude-opus-5-5', displayName: 'Claude Opus 5.5', provider: 'anthropic', reasoningLevels: ['low', 'high'] }

let mounted: MountedDesktopApp | null = null

beforeEach(() => {
  vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(CLIENT_REQUEST_ID)
})

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

function mountSelected({ session }: { readonly session?: Partial<SidebarSession> } = {}): {
  readonly scripted: ScriptedDesktopBridge
  readonly root: HTMLElement
} {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({
    sessions: [{ ...buildSidebarSession({ sessionId: SESSION_ID, label: 'Session', availability: 'live' }), ...session }],
    preferences: { selectedSessionId: SESSION_ID, sidebarWidthPx: 300 }
  })
  scripted.script.models = [OPUS, GPT]
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return { scripted, root: mounted.root }
}

function settingsLineEvent(input: Partial<HistoryEventView>): HistoryEventView {
  return {
    eventId: 'event-settings-1',
    sequence: 1,
    turnId: 'turn-settings',
    iteration: 0,
    kind: 'session_settings_changed',
    recordedAt: '2026-11-28T10:00:00Z',
    text: null,
    deltaKind: null,
    blockId: null,
    toolName: null,
    toolCallId: null,
    toolInputPreview: null,
    toolOutput: null,
    errorMessage: null,
    channelMessageId: null,
    resultText: null,
    commandStatus: null,
    restoreDraft: null,
    previousModelName: 'claude-opus-5-5',
    previousReasoningLevel: 'high',
    modelName: 'gpt-5.5',
    reasoningLevel: 'high',
    ...input
  }
}

function followUpdate(events: HistoryEventView[]): HistoryFollowUpdate {
  return {
    kind: 'history_events',
    page: { sessionId: SESSION_ID, events, lastSequence: events.length, revision: 'rev-1', earlierOmitted: false },
    error: null
  }
}

function modelChip(root: HTMLElement): HTMLButtonElement {
  return root.querySelector<HTMLButtonElement>('[data-chip="model"]')!
}

async function chooseModelStayingPending({ scripted, root }: { readonly scripted: ScriptedDesktopBridge; readonly root: HTMLElement }): Promise<void> {
  scripted.script.getSettingsReceipt = async ({ clientRequestId }) => ({
    clientRequestId,
    sessionId: SESSION_ID,
    state: 'pending',
    outcomeMessage: null
  })
  await vi.waitFor(() => expect(modelChip(root).disabled).toBe(false))
  modelChip(root).click()
  await vi.waitFor(() => expect(root.querySelector('[data-model-name="gpt-5.5"]')).not.toBeNull())
  root.querySelector<HTMLElement>('[data-model-name="gpt-5.5"]')!.click()
  await vi.waitFor(() => expect(modelChip(root).textContent).toBe('gpt-5.5…'))
}

describe('DesktopApp settings line ends the pending chip (113.a.2.7 §4)', () => {
  it('shows the line in the chat and ends the pending state when the owner applied the requested model', async () => {
    const { scripted, root } = mountSelected()
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    await chooseModelStayingPending({ scripted, root })
    scripted.script.getSessionSettings = async (): Promise<SessionSettings> => ({
      modelName: 'gpt-5.5',
      reasoningLevel: 'high',
      source: 'live',
      canChange: true
    })

    scripted.emitFollowUpdate(followUpdate([settingsLineEvent({})]))

    await vi.waitFor(() => expect(modelChip(root).textContent).toBe('gpt-5.5'))
    expect(root.querySelector('.chat-settings-line')?.textContent).toBe('Model claude-opus-5-5 → gpt-5.5')
  })

  it('keeps the pending state when the line is for a different model than the one requested', async () => {
    const { scripted, root } = mountSelected()
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    await chooseModelStayingPending({ scripted, root })

    scripted.emitFollowUpdate(followUpdate([settingsLineEvent({ modelName: 'claude-sonnet-5', previousModelName: 'claude-opus-5-5' })]))

    await vi.waitFor(() => expect(root.querySelector('.chat-settings-line')).not.toBeNull())
    expect(modelChip(root).textContent).toBe('gpt-5.5…')
  })
})

describe('Sidebar session rows (113.a.2.7 §5)', () => {
  it('shows the topic label with the muted short id, and the full id as tooltip', async () => {
    const { root } = mountSelected({ session: { label: 'Desktop table rendering fix', topicName: 'Desktop table rendering fix', shortId: SESSION_ID.slice(0, 8) } })

    await vi.waitFor(() => expect(root.querySelector('.session__title')?.textContent).toBe('Desktop table rendering fix'))
    expect(root.querySelector('.session__id')?.textContent).toBe(SESSION_ID.slice(0, 8))
    expect(root.querySelector('button.session')?.getAttribute('title')).toBe(SESSION_ID)
  })
})

describe('Header copy buttons (113.a.2.7 §6)', () => {
  it('sends the full session id through the bridge copyText call', async () => {
    const { scripted, root } = mountSelected()
    await vi.waitFor(() => expect(root.querySelector('.chat-head .id-chip')?.textContent).toBe(SESSION_ID))

    root.querySelector<HTMLButtonElement>('button[data-action="copy-session-id"]')!.click()

    await vi.waitFor(() => expect(scripted.callsTo('copyText')).toHaveLength(1))
    expect(scripted.callsTo('copyText')[0].input).toEqual({ text: SESSION_ID })
    await vi.waitFor(() => expect(root.querySelector('button[data-action="copy-session-id"]')?.textContent).toBe('Copied'))
  })

  it('copies the full worktree path from the chat header', async () => {
    const { scripted, root } = mountSelected()
    await vi.waitFor(() => expect(root.querySelector('.chat-head .crumbs > span')?.textContent).toBe('/work/slo'))

    root.querySelector<HTMLButtonElement>('button[data-action="copy-worktree-path"]')!.click()

    await vi.waitFor(() => expect(scripted.callsTo('copyText')).toHaveLength(1))
    expect(scripted.callsTo('copyText')[0].input).toEqual({ text: '/work/slo' })
    await vi.waitFor(() => expect(root.querySelector('button[data-action="copy-worktree-path"]')?.textContent).toBe('Path copied'))
  })
})
