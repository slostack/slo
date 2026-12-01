// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type HostStartResult } from '../src/shared/contract'
import {
  buildSidebarSession,
  composerReasonText,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  pressEnterWithDraft,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.4 §6.5 and A11: what a send does for each session state. The composer makes the
 * clientMessageId with `crypto.randomUUID`, so each test pins it to one value and can follow it
 * from the composer into `sendPrompt`.
 */

const LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f31'
const STOPPED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f32'
const HEADLESS_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f33'
/** A literal type, because `crypto.randomUUID` is typed as a template literal. */
const CLIENT_MESSAGE_ID = '5d1f0c2e-8a7b-4e3d-9c1a-2b3c4d5e6f70' as const
const DRAFT: string = 'List the files here'
const HEADLESS_REASON: string = 'Running in slo run or a workflow; send when it finishes'

let mounted: MountedDesktopApp | null = null

beforeEach(() => {
  vi.spyOn(globalThis.crypto, 'randomUUID').mockReturnValue(CLIENT_MESSAGE_ID)
})

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

/** Mounts the app. The saved selection in `preferences` opens the session during start-up. */
function mountApp(scripted: ScriptedDesktopBridge): MountedDesktopApp {
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return mounted
}

describe('DesktopApp send flow (113.a.2.4 §6.5, A11)', () => {
  it('resumes a stopped session first, then sends the prompt with the same clientMessageId', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })],
      preferences: { selectedSessionId: STOPPED_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() => expect(scripted.callsTo('sendPrompt')).toHaveLength(1))
    const hostAndSendOrder: string[] = scripted.calls
      .map((call) => call.method)
      .filter((method) => method === 'resumeSession' || method === 'sendPrompt')
    expect(hostAndSendOrder).toEqual(['resumeSession', 'sendPrompt'])
    expect(scripted.callsTo('resumeSession')[0].input).toEqual({ sessionId: STOPPED_ID, nodeId: LOCAL_NODE_ID })
    expect(scripted.callsTo('sendPrompt')[0].input).toEqual({
      sessionId: STOPPED_ID,
      nodeId: LOCAL_NODE_ID,
      clientMessageId: CLIENT_MESSAGE_ID,
      text: DRAFT
    })
    await vi.waitFor(() => expect(root.querySelector('[data-state="queued"]')).not.toBeNull())
  })

  it('sends straight to a live session without resuming it', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() => expect(scripted.callsTo('sendPrompt')).toHaveLength(1))
    expect(scripted.callsTo('resumeSession')).toHaveLength(0)
    expect(scripted.callsTo('sendPrompt')[0].input).toEqual({
      sessionId: LIVE_ID,
      nodeId: LOCAL_NODE_ID,
      clientMessageId: CLIENT_MESSAGE_ID,
      text: DRAFT
    })
  })

  it('disables the composer for a headless session and never sends to it', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: HEADLESS_ID, label: 'Nightly workflow', availability: 'headless' })],
      preferences: { selectedSessionId: HEADLESS_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    // The composer starts disabled with "select a session", so wait for the headless reason itself.
    await vi.waitFor(() => expect(composerReasonText(root)).toBe(HEADLESS_REASON))
    expect(composerTextarea(root).disabled).toBe(true)

    pressEnterWithDraft({ root, text: DRAFT })
    // Let any queued callback run before asserting that nothing was sent.
    await new Promise<void>((resolve: () => void): void => {
      setTimeout(resolve, 0)
    })

    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
    expect(scripted.callsTo('resumeSession')).toHaveLength(0)
  })

  it('sends to a session another process owned, once that session is live', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })],
      preferences: { selectedSessionId: STOPPED_ID, sidebarWidthPx: 300 }
    })
    scripted.script.resumeSession = async ({ sessionId }): Promise<HostStartResult> => {
      // Another window took the lease in the same instant. It is live when the desktop lists again.
      scripted.script.sessions = [buildSidebarSession({ sessionId, label: 'Write release notes', availability: 'live' })]
      return { outcome: 'owned_elsewhere', sessionId }
    }
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() => expect(scripted.callsTo('sendPrompt')).toHaveLength(1))
    expect(scripted.callsTo('resumeSession')).toHaveLength(1)
    expect(scripted.callsTo('sendPrompt')[0].input).toEqual({
      sessionId: STOPPED_ID,
      nodeId: LOCAL_NODE_ID,
      clientMessageId: CLIENT_MESSAGE_ID,
      text: DRAFT
    })
  })

  it('marks the bubble failed and restores the draft when resuming fails', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })],
      preferences: { selectedSessionId: STOPPED_ID, sidebarWidthPx: 300 }
    })
    scripted.script.resumeSession = async (): Promise<HostStartResult> => ({
      outcome: 'failed',
      code: 'host_start_failed',
      message: 'Slo could not start this session.'
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() =>
      expect(root.querySelector('[data-state="failed"]')?.textContent).toContain('Slo could not start this session.')
    )
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
    expect(composerTextarea(root).value).toBe(DRAFT)
  })

  it('leaves the draft out and marks the bubble unknown when the helper stops during the send', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    scripted.script.sendPrompt = async (): Promise<never> => {
      throw new DesktopBridgeError({ code: 'helper_timeout', message: 'The helper did not answer in time.' })
    }
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() => expect(root.querySelector('[data-state="unknown"]')).not.toBeNull())
    expect(composerTextarea(root).value).toBe('')
  })

  it('marks the bubble failed and restores the draft when the helper refuses the prompt before writing it', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    scripted.script.sendPrompt = async (): Promise<never> => {
      throw new DesktopBridgeError({ code: 'session_unavailable', message: 'The session is not available.' })
    }
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() => expect(root.querySelector('[data-state="failed"]')?.textContent).toContain('The session is not available.'))
    expect(composerTextarea(root).value).toBe(DRAFT)
  })

  it('marks the bubble unknown and keeps the draft out when the helper is unreachable during the send', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    scripted.script.sendPrompt = async (): Promise<never> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: 'The Slo helper is not running.' })
    }
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() => expect(root.querySelector('[data-state="unknown"]')).not.toBeNull())
    expect(composerTextarea(root).value).toBe('')
  })

  it('marks the bubble failed and restores the draft when the session is still not live after another window owned it', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })],
      preferences: { selectedSessionId: STOPPED_ID, sidebarWidthPx: 300 }
    })
    scripted.script.resumeSession = async ({ sessionId }): Promise<HostStartResult> => ({ outcome: 'owned_elsewhere', sessionId })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(composerTextarea(root).disabled).toBe(false))

    pressEnterWithDraft({ root, text: DRAFT })

    await vi.waitFor(() =>
      expect(root.querySelector('[data-state="failed"]')?.textContent).toContain(
        'The session is open in another Slo window and is not running.'
      )
    )
    expect(scripted.callsTo('sendPrompt')).toHaveLength(0)
    expect(composerTextarea(root).value).toBe(DRAFT)
  })
})
