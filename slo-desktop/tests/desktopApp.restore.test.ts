// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { LOCAL_NODE_ID } from '../src/shared/contract'
import {
  buildSidebarSession,
  chatHeadingText,
  composerReasonText,
  composerTextarea,
  createScriptedBridge,
  mountDesktopApp,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/** 113.a.2.3 §6.4 and A8: restore the saved selection, and keep the chat while the state changes. */

const LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f21'
const STOPPED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f22'
const MISSING_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f23'
const HEADLESS_REASON: string = 'Running in slo run or a workflow; send when it finishes'

const LIVE_SESSION = buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })
const STOPPED_SESSION = buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })

let mounted: MountedDesktopApp | null = null

function mountWith(scripted: ScriptedDesktopBridge): MountedDesktopApp {
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return mounted
}

function resumeButtonIsVisible(root: HTMLElement): boolean {
  const resumeButton: HTMLButtonElement | undefined = [...root.querySelectorAll<HTMLButtonElement>('.chat-actions button')].find(
    (button: HTMLButtonElement): boolean => button.textContent === 'Resume'
  )
  return resumeButton !== undefined && !resumeButton.hidden
}

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

describe('DesktopApp restore (113.a.2.3 §6.4, A8)', () => {
  it('opens the saved selection when the helper still lists that session', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [LIVE_SESSION, STOPPED_SESSION],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountWith(scripted)

    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Refactor parser'))
    expect(scripted.callsTo('readSessionHistory').map((call) => call.input)).toEqual([
      { sessionId: LIVE_ID, nodeId: LOCAL_NODE_ID, afterSequence: 0 }
    ])
    const savedSelections: unknown[] = scripted.callsTo('savePreferences').map((call) => call.input)
    expect(savedSelections).not.toContainEqual({ selectedSessionId: null })
  })

  it('clears the saved selection when the helper no longer lists that session', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [LIVE_SESSION],
      preferences: { selectedSessionId: MISSING_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountWith(scripted)

    await vi.waitFor(() =>
      expect(scripted.callsTo('savePreferences').map((call) => call.input)).toContainEqual({ selectedSessionId: null })
    )
    expect(scripted.callsTo('readSessionHistory')).toHaveLength(0)
    expect(chatHeadingText(root)).toBe('Slo')
  })

  it('keeps the chat and updates the composer when the selected session changes state, without reading history again', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [LIVE_SESSION],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountWith(scripted)
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Refactor parser'))
    expect(composerTextarea(root).disabled).toBe(false)
    expect(resumeButtonIsVisible(root)).toBe(false)

    // The owner exits: live → stopped. A stopped session accepts a prompt (it resumes on send).
    scripted.script.sessions = [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'stopped' })]
    window.dispatchEvent(new Event('focus'))
    await vi.waitFor(() => expect(resumeButtonIsVisible(root)).toBe(true))
    expect(composerTextarea(root).disabled).toBe(false)

    // A `slo run` takes the session: stopped → headless. Now the composer refuses, and says why.
    scripted.script.sessions = [buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'headless' })]
    window.dispatchEvent(new Event('focus'))
    await vi.waitFor(() => expect(composerReasonText(root)).toBe(HEADLESS_REASON))
    expect(composerTextarea(root).disabled).toBe(true)

    expect(chatHeadingText(root)).toBe('Refactor parser')
    expect(scripted.callsTo('readSessionHistory')).toHaveLength(1)
  })
})
