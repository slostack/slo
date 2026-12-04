// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { LOCAL_NODE_ID, type HistoryEventView, type HistoryFollowUpdate, type ModelOption } from '../src/shared/contract'
import {
  buildSidebarSession,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  pressEnterWithDraft,
  SCRIPTED_SLASH_COMMANDS,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.6 §6.1 and A9: window commands act in the renderer and send nothing; other slash lines go
 * out as ordinary prompts. A command's `restore_draft` returns to the composer of the window that sent it.
 */

const LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f81'
/** A literal type, because `crypto.randomUUID` is typed as a template literal. */
const CLIENT_MESSAGE_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f81' as const

let mounted: MountedDesktopApp | null = null

beforeEach(() => {
  vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(CLIENT_MESSAGE_ID)
})

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

async function mountSelectedSession({ hostedByThisDesktop = false }: { readonly hostedByThisDesktop?: boolean } = {}): Promise<{
  readonly scripted: ScriptedDesktopBridge
  readonly root: HTMLElement
}> {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({
    sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live', hostedByThisDesktop })],
    preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
  })
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  await vi.waitFor(() => expect(composerTextarea(mounted!.root).disabled).toBe(false))
  return { scripted, root: mounted.root }
}

function slashCommandEvent(input: Partial<HistoryEventView>): HistoryEventView {
  return {
    eventId: 'event-cmd-1',
    sequence: 1,
    turnId: 'turn-cmd',
    iteration: 0,
    kind: 'slash_command',
    recordedAt: '2026-11-28T10:00:00Z',
    text: '/queue edit 1',
    deltaKind: null,
    blockId: null,
    toolName: null,
    toolCallId: null,
    toolInputPreview: null,
    toolOutput: null,
    errorMessage: null,
    channelMessageId: CLIENT_MESSAGE_ID,
    resultText: 'Editing prompt 1',
    commandStatus: 'completed',
    restoreDraft: null,
    previousModelName: null,
    previousReasoningLevel: null,
    modelName: null,
    reasoningLevel: null,
    ...input
  }
}

function followUpdate(events: HistoryEventView[]): HistoryFollowUpdate {
  return {
    kind: 'history_events',
    page: { sessionId: LIVE_ID, events, lastSequence: events.length, revision: 'rev-1', earlierOmitted: false },
    error: null
  }
}

describe('DesktopApp window commands (113.a.2.6 A9)', () => {
  it('/new starts a session like the sidebar button and sends nothing', async () => {
    const { scripted, root } = await mountSelectedSession()

    pressEnterWithDraft({ root, text: '/new' })

    await vi.waitFor(() => expect(scripted.callsTo('startSession')).toHaveLength(1))
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
  })

  it.each(['/exit', '/quit', '/q'])('%s stops the hosted session like Stop session and sends nothing', async (line) => {
    const { scripted, root } = await mountSelectedSession({ hostedByThisDesktop: true })

    pressEnterWithDraft({ root, text: line })

    await vi.waitFor(() => expect(scripted.callsTo('stopSession')).toHaveLength(1))
    expect(scripted.callsTo('stopSession')[0].input).toEqual({ sessionId: LIVE_ID, nodeId: LOCAL_NODE_ID })
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
  })

  it('/clear hides the chat shown so far, leaves a divider, and sends nothing', async () => {
    const { scripted, root } = await mountSelectedSession()
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    scripted.emitFollowUpdate(followUpdate([slashCommandEvent({ text: '/cwd', resultText: '/work/slo' })]))
    await vi.waitFor(() => expect(root.querySelector('.command-result')).not.toBeNull())

    pressEnterWithDraft({ root, text: '/clear' })

    await vi.waitFor(() => expect(root.querySelector('.chat-cleared')).not.toBeNull())
    expect(root.querySelector('.command-result')).toBeNull()
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
    expect(composerTextarea(root).value).toBe('')
  })

  it.each([['/theme', 'The desktop follows the system theme.']])('%s shows a local notice and sends nothing', async (line, notice) => {
    const { scripted, root } = await mountSelectedSession()

    pressEnterWithDraft({ root, text: line })

    await vi.waitFor(() => expect(root.querySelector('.toast')?.textContent).toBe(notice))
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
  })

  it('sends a session command like any prompt, with the command line as its text', async () => {
    const { scripted, root } = await mountSelectedSession()

    pressEnterWithDraft({ root, text: '/compact' })

    await vi.waitFor(() => expect(scripted.callsTo('sendPrompt')).toHaveLength(1))
    expect(scripted.callsTo('sendPrompt')[0].input).toEqual({ sessionId: LIVE_ID, nodeId: LOCAL_NODE_ID, clientMessageId: CLIENT_MESSAGE_ID, text: '/compact' })
    expect(root.querySelector('.turn--user .bubble')?.textContent).toBe('/compact')
  })
})

describe('DesktopApp command results (113.a.2.6 §6.2)', () => {
  it('shows the result under the command and puts a restore draft in the composer of the sending window', async () => {
    const { scripted, root } = await mountSelectedSession()
    pressEnterWithDraft({ root, text: '/queue edit 1' })
    await vi.waitFor(() => expect(scripted.callsTo('sendPrompt')).toHaveLength(1))
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))

    scripted.emitFollowUpdate(followUpdate([slashCommandEvent({ restoreDraft: 'first prompt text' })]))

    await vi.waitFor(() => expect(composerTextarea(root).value).toBe('first prompt text'))
    expect(root.querySelector('.command-result')?.textContent).toContain('Editing prompt 1')
    expect(root.querySelectorAll('.turn--user')).toHaveLength(1)
  })

  it('does not touch the composer for a command another client sent', async () => {
    const { scripted, root } = await mountSelectedSession()
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))

    scripted.emitFollowUpdate(followUpdate([slashCommandEvent({ restoreDraft: 'not mine', channelMessageId: 'elsewhere' })]))

    await vi.waitFor(() => expect(root.querySelector('.command-result')).not.toBeNull())
    expect(composerTextarea(root).value).toBe('')
  })
})

/** 114.b.P §5.2, §5.3: the composer offers the selected node's commands; the `/` menu runs them like typed lines. */
describe('DesktopApp slash autocomplete and command menu (114.b.P)', () => {
  const OPUS: ModelOption = { modelName: 'claude-opus-5-5', displayName: 'Claude Opus 5.5', provider: 'anthropic', reasoningLevels: ['low', 'high'], defaultReasoningLevel: 'high' }

  function typeIntoComposer({ root, text }: { readonly root: HTMLElement; readonly text: string }): void {
    const textarea: HTMLTextAreaElement = composerTextarea(root)
    textarea.value = text
    textarea.dispatchEvent(new Event('input', { bubbles: true }))
  }

  function popupLabels(root: HTMLElement): string[] {
    return [...root.querySelectorAll('.slash-popup .slash-popup__label')].map((label: Element): string => label.textContent ?? '')
  }

  async function pickFromCommandMenu({ root, name }: { readonly root: HTMLElement; readonly name: string }): Promise<void> {
    root.querySelector<HTMLButtonElement>('.command-menu__button')?.click()
    await vi.waitFor(() => expect(root.querySelector(`.command-menu [data-command="${name}"]`)).not.toBeNull())
    root.querySelector<HTMLButtonElement>(`.command-menu [data-command="${name}"]`)?.click()
  }

  it("lists the selected node's commands while a slash line is typed, loading them once", async () => {
    const { scripted, root } = await mountSelectedSession()

    typeIntoComposer({ root, text: '/' })
    await vi.waitFor(() => expect(popupLabels(root)).toHaveLength(SCRIPTED_SLASH_COMMANDS.length))
    typeIntoComposer({ root, text: '/co' })

    await vi.waitFor(() => expect(popupLabels(root)).toEqual(['/code', '/compact']))
    expect(scripted.callsTo('listSlashCommands')).toEqual([{ method: 'listSlashCommands', input: { nodeId: LOCAL_NODE_ID } }])
  })

  it('offers the signed-in models after /model and the model levels after /reasoning', async () => {
    const { scripted, root } = await mountSelectedSession()
    scripted.script.models = [OPUS]

    typeIntoComposer({ root, text: '/model ' })
    await vi.waitFor(() => expect(popupLabels(root)).toEqual(['refresh', 'claude-opus-5-5']))
    typeIntoComposer({ root, text: '/reasoning ' })

    await vi.waitFor(() => expect(popupLabels(root)).toEqual(['low', 'high']))
  })

  it('sends a command picked from the menu as a session command', async () => {
    const { scripted, root } = await mountSelectedSession()

    await pickFromCommandMenu({ root, name: 'compact' })

    await vi.waitFor(() => expect(scripted.callsTo('sendPrompt')).toHaveLength(1))
    expect(scripted.callsTo('sendPrompt')[0].input).toMatchObject({ sessionId: LIVE_ID, text: '/compact' })
  })

  it('keeps a window command picked from the menu in the window', async () => {
    const { scripted, root } = await mountSelectedSession()
    await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
    scripted.emitFollowUpdate(followUpdate([slashCommandEvent({ text: '/cwd', resultText: '/work/slo' })]))
    await vi.waitFor(() => expect(root.querySelector('.command-result')).not.toBeNull())

    await pickFromCommandMenu({ root, name: 'clear' })

    await vi.waitFor(() => expect(root.querySelector('.chat-cleared')).not.toBeNull())
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
  })

  it('opens the model chip menu for /model', async () => {
    const { scripted, root } = await mountSelectedSession()
    scripted.script.models = [OPUS]
    await vi.waitFor(() => expect(root.querySelector<HTMLButtonElement>('[data-chip="model"]')?.disabled).toBe(false))

    await pickFromCommandMenu({ root, name: 'model' })

    await vi.waitFor(() => expect(root.querySelector('.settings-menu--model [data-model-name="claude-opus-5-5"]')).not.toBeNull())
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
  })
})
