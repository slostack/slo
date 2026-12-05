// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, LOCAL_NODE_ID, type HostStartResult, type SessionReferenceInput, type SidebarSession } from '../src/shared/contract'
import {
  buildSidebarSession,
  chatHeadingText,
  createScriptedBridge,
  mountDesktopApp,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/**
 * 113.a.2.3 §6.4 (Hide on a sidebar row; the hidden list and Restore now live in Settings › Sessions) and
 * 113.a.2.4 §6.5 (New session, Stop session, unexpected stop). These behaviors sit in the orchestrator, the
 * sidebar and the Settings page, so each one gets a test here.
 */

const HOSTED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f41'
const STOPPED_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f42'
const NEW_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f43'
const UNEXPECTED_NOTICE: string = 'Session stopped unexpectedly. Prompts already queued stay queued.'

let mounted: MountedDesktopApp | null = null

function mountApp(scripted: ScriptedDesktopBridge): MountedDesktopApp {
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  return mounted
}

function controlButton(root: HTMLElement, control: string): HTMLButtonElement {
  const button: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>(`button[data-control="${control}"]`)
  if (button === null) throw new Error(`No ${control} control is mounted`)
  return button
}

function chatActionButton(root: HTMLElement, label: string): HTMLButtonElement | undefined {
  return [...root.querySelectorAll<HTMLButtonElement>('.chat-actions button')].find(
    (button: HTMLButtonElement): boolean => button.textContent === label
  )
}

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

describe('DesktopApp hosting actions (113.a.2.3, 113.a.2.4 §6.5)', () => {
  it('offers Stop session only for a session this desktop hosts', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: HOSTED_ID, label: 'Hosted here', availability: 'live', hostedByThisDesktop: true })],
      preferences: { selectedSessionId: HOSTED_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Hosted here'))

    expect(chatActionButton(root, 'Stop session')?.hidden).toBe(false)
    expect(chatActionButton(root, 'Resume')?.hidden).toBe(true)
  })

  it('stops a hosted session on request and shows no notice for the expected stop', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: HOSTED_ID, label: 'Hosted here', availability: 'live', hostedByThisDesktop: true })],
      preferences: { selectedSessionId: HOSTED_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(chatActionButton(root, 'Stop session')?.hidden).toBe(false))
    // The host exits while the stop is in flight, so its exit notice arrives before the stop settles.
    scripted.script.stopSession = async ({ sessionId }: SessionReferenceInput): Promise<void> => {
      scripted.emitHostStopped({ sessionId, reason: 'signal' })
    }
    const listSessionsBeforeStop: number = scripted.callsTo('listSessions').length

    chatActionButton(root, 'Stop session')?.click()

    await vi.waitFor(() => expect(scripted.callsTo('listSessions')).toHaveLength(listSessionsBeforeStop + 1))
    expect(scripted.callsTo('stopSession')[0].input).toEqual({ sessionId: HOSTED_ID, nodeId: LOCAL_NODE_ID })
    expect(root.querySelector('.chat-notice')).toBeNull()
  })

  it('shows the unexpected-stop notice when a session crashes after a requested stop and a resume', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: HOSTED_ID, label: 'Hosted here', availability: 'live', hostedByThisDesktop: true })],
      preferences: { selectedSessionId: HOSTED_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(chatActionButton(root, 'Stop session')?.hidden).toBe(false))
    const listSessionsBeforeStop: number = scripted.callsTo('listSessions').length

    chatActionButton(root, 'Stop session')?.click()
    await vi.waitFor(() => expect(scripted.callsTo('listSessions')).toHaveLength(listSessionsBeforeStop + 1))
    scripted.script.sessions = [buildSidebarSession({ sessionId: HOSTED_ID, label: 'Hosted here', availability: 'stopped' })]
    scripted.script.resumeSession = async ({ sessionId }: SessionReferenceInput): Promise<HostStartResult> => {
      scripted.script.sessions = [buildSidebarSession({ sessionId, label: 'Hosted here', availability: 'live', hostedByThisDesktop: true })]
      return { outcome: 'ready', sessionId }
    }
    window.dispatchEvent(new Event('focus'))
    await vi.waitFor(() => expect(chatActionButton(root, 'Resume')?.hidden).toBe(false))
    chatActionButton(root, 'Resume')?.click()
    await vi.waitFor(() => expect(scripted.callsTo('resumeSession')).toHaveLength(1))
    await vi.waitFor(() => expect(chatActionButton(root, 'Stop session')?.hidden).toBe(false))

    scripted.emitHostStopped({ sessionId: HOSTED_ID, reason: 'lease_lost' })

    await vi.waitFor(() => expect(root.querySelector('.chat-notice')?.textContent).toBe(UNEXPECTED_NOTICE))
  })

  it('shows the unexpected-stop notice in the chat when a host exits without a request', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: HOSTED_ID, label: 'Hosted here', availability: 'live', hostedByThisDesktop: true })],
      preferences: { selectedSessionId: HOSTED_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Hosted here'))

    scripted.emitHostStopped({ sessionId: HOSTED_ID, reason: 'lease_lost' })

    await vi.waitFor(() => expect(root.querySelector('.chat-notice')?.textContent).toBe(UNEXPECTED_NOTICE))
  })

  it('clears the selection when the selected stopped session is hidden', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })],
      preferences: { selectedSessionId: STOPPED_ID, sidebarWidthPx: 300 }
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Write release notes'))

    controlButton(root, 'hide').click()

    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Slo'))
    expect(scripted.callsTo('hideSession')[0].input).toEqual({ sessionId: STOPPED_ID, nodeId: LOCAL_NODE_ID })
    expect(scripted.callsTo('savePreferences').map((call) => call.input)).toContainEqual({ selectedSessionId: null })
  })

  it('shows the helper refusal as a toast when a session cannot be hidden', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })]
    })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(controlButton(root, 'hide')).toBeDefined())

    // The session started between the refresh and the click, so the helper refuses to hide it.
    scripted.script.hideSession = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'session_is_running', message: 'Session is running. Stop it before hiding it.' })
    }
    controlButton(root, 'hide').click()

    await vi.waitFor(() => expect(root.querySelector('.toast')?.textContent).toContain('Session is running. Stop it before hiding it.'))
  })

  it('shows Starting… on New session while the folder picker is open, and a second click starts nothing', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
    let finishStart: (result: HostStartResult) => void = (): void => undefined
    scripted.script.startSession = (): Promise<HostStartResult> =>
      new Promise<HostStartResult>((resolve: (result: HostStartResult) => void): void => {
        finishStart = resolve
      })
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(scripted.callsTo('listSessions')).not.toHaveLength(0))

    controlButton(root, 'new-session').click()

    await vi.waitFor(() => expect(controlButton(root, 'new-session').textContent).toBe('Starting…'))
    expect(controlButton(root, 'new-session').disabled).toBe(true)
    controlButton(root, 'new-session').click()
    finishStart({ outcome: 'cancelled' })
    await vi.waitFor(() => expect(controlButton(root, 'new-session').textContent).toBe('New session'))
    expect(controlButton(root, 'new-session').disabled).toBe(false)
    expect(scripted.callsTo('startSession')).toHaveLength(1)
  })

  it('opens the session that the folder picker returned and selects it', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
    scripted.script.startSession = async (): Promise<HostStartResult> => {
      scripted.script.sessions = [buildSidebarSession({ sessionId: NEW_ID, label: 'Fresh session', availability: 'live', hostedByThisDesktop: true })]
      return { outcome: 'ready', sessionId: NEW_ID }
    }
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(scripted.callsTo('listSessions')).not.toHaveLength(0))

    controlButton(root, 'new-session').click()

    await vi.waitFor(() => expect(chatHeadingText(root)).toBe('Fresh session'))
    expect(scripted.callsTo('readSessionHistory').map((call) => call.input)).toEqual([{ sessionId: NEW_ID, nodeId: LOCAL_NODE_ID, afterSequence: 0 }])
  })
})

describe('DesktopApp hidden sessions in Settings › Sessions (113.a.2.3 §6.4)', () => {
  /** Opens Settings from the sidebar footer and shows its Sessions section. */
  async function openSessionsSection(root: HTMLElement): Promise<HTMLElement> {
    controlButton(root, 'settings').click()
    await vi.waitFor(() => expect(root.querySelector<HTMLElement>('.settings-view')?.hidden).toBe(false))
    root.querySelector<HTMLButtonElement>('button[data-settings-section="sessions"]')!.click()
    const section: HTMLElement = root.querySelector<HTMLElement>('.settings-view section[aria-label="Hidden sessions"]')!
    await vi.waitFor(() => expect(section.hidden).toBe(false))
    return section
  }

  function restoreButtonOf({ section, sessionId }: { readonly section: HTMLElement; readonly sessionId: string }): HTMLButtonElement | null {
    return section.querySelector<HTMLButtonElement>(`button[data-hidden-action="restore"][data-session-id="${sessionId}"]`)
  }

  it('hides a stopped row from the sidebar, lists it in Settings › Sessions, and Restore brings the row back', async () => {
    const stoppedSession: SidebarSession = buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [stoppedSession] })
    // The catalog moves a session between the sidebar list and the hidden list.
    scripted.script.hideSession = async ({ sessionId }: SessionReferenceInput): Promise<void> => {
      scripted.script.sessions = scripted.script.sessions.filter((session: SidebarSession): boolean => session.sessionId !== sessionId)
      scripted.script.hiddenSessions = [stoppedSession]
    }
    scripted.script.unhideSession = async (): Promise<void> => {
      scripted.script.hiddenSessions = []
      scripted.script.sessions = [stoppedSession]
    }
    const { root } = mountApp(scripted)
    await vi.waitFor(() => expect(controlButton(root, 'hide')).toBeDefined())
    controlButton(root, 'hide').click()
    await vi.waitFor(() => expect(root.querySelector(`button[data-control="session"][data-session-id="${STOPPED_ID}"]`)).toBeNull())

    const section: HTMLElement = await openSessionsSection(root)

    await vi.waitFor(() => expect(restoreButtonOf({ section, sessionId: STOPPED_ID })).not.toBeNull())
    expect(section.querySelector('.hidden-session__title')?.textContent).toBe('Write release notes')
    expect(section.querySelector('.hidden-session__state')?.textContent).toBe('stopped')
    expect(root.querySelector<HTMLElement>('.settings-view__node-label')?.hidden).toBe(true)

    restoreButtonOf({ section, sessionId: STOPPED_ID })!.click()

    await vi.waitFor(() => expect(section.textContent).toContain('No hidden sessions.'))
    expect(scripted.callsTo('unhideSession').map((call) => call.input)).toEqual([{ sessionId: STOPPED_ID, nodeId: LOCAL_NODE_ID }])
    await vi.waitFor(() => expect(root.querySelector(`button[data-control="session"][data-session-id="${STOPPED_ID}"]`)).not.toBeNull())
  })

  it('keeps the hidden row and shows a toast when the helper refuses Restore', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
    scripted.script.hiddenSessions = [buildSidebarSession({ sessionId: STOPPED_ID, label: 'Write release notes', availability: 'stopped' })]
    scripted.script.unhideSession = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'session_unavailable', message: 'The session is no longer in the catalog.' })
    }
    const { root } = mountApp(scripted)
    const section: HTMLElement = await openSessionsSection(root)
    await vi.waitFor(() => expect(restoreButtonOf({ section, sessionId: STOPPED_ID })).not.toBeNull())

    restoreButtonOf({ section, sessionId: STOPPED_ID })!.click()

    await vi.waitFor(() => expect(root.querySelector('.toast')?.textContent).toBe('Could not restore session: The session is no longer in the catalog.'))
    expect(restoreButtonOf({ section, sessionId: STOPPED_ID })).not.toBeNull()
  })

  it('says so in the Settings status line when the hidden list cannot be read', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
    scripted.bridge.listHiddenSessions = async (): Promise<never> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: 'The catalog is not available.' })
    }
    const { root } = mountApp(scripted)

    const section: HTMLElement = await openSessionsSection(root)

    await vi.waitFor(() => expect(root.querySelector('.settings-status')?.textContent).toBe('Could not read hidden sessions: The catalog is not available.'))
    expect(section.querySelector('button[data-hidden-action="restore"]')).toBeNull()
  })
})
