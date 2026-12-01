// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, type SidebarSession } from '../src/shared/contract'
import {
  buildSidebarSession,
  createScriptedBridge,
  mountDesktopApp,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/** 113.a.2.1 §7.2 and 113.a.2.2 §5.6 rule 6: Reconnect recovers once, and the banner stays honest while it runs. */

const LIVE_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f81'
const LIVE_SESSION: SidebarSession = buildSidebarSession({ sessionId: LIVE_ID, label: 'Refactor parser', availability: 'live' })

let mounted: MountedDesktopApp | null = null

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

function reconnectButton(root: HTMLElement): HTMLButtonElement {
  const button: HTMLButtonElement | null = root.querySelector<HTMLButtonElement>('.helper-banner button')
  if (button === null) throw new Error('The helper banner has no Reconnect button')
  return button
}

function bannerText(root: HTMLElement): string {
  return root.querySelector('.helper-banner')?.textContent ?? ''
}

/** Mounts the app with the helper offline, so the banner is up and the selected session is open. */
async function mountWithOfflineHelper(scripted: ScriptedDesktopBridge): Promise<HTMLElement> {
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  const { root } = mounted
  await vi.waitFor(() => expect(scripted.openFollowCount()).toBe(1))
  scripted.emitHelperStatus('offline')
  await vi.waitFor(() => expect(root.querySelector<HTMLElement>('.helper-banner')?.hidden).toBe(false))
  return root
}

describe('DesktopApp Reconnect (113.a.2.1 §7.2)', () => {
  it('runs one session list and one re-follow per Reconnect', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [LIVE_SESSION],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    scripted.script.reconnect = async (): Promise<void> => {
      // `main` publishes `connected` before the reconnect invoke resolves.
      scripted.emitHelperStatus('connected')
    }
    const root: HTMLElement = await mountWithOfflineHelper(scripted)
    const listsBefore: number = scripted.callsTo('listSessions').length
    const followsBefore: number = scripted.callsTo('followSessionHistory').length

    reconnectButton(root).click()

    await vi.waitFor(() => expect(scripted.callsTo('followSessionHistory')).toHaveLength(followsBefore + 1))
    await new Promise<void>((resolve: () => void): void => {
      setTimeout(resolve, 0)
    })
    expect(scripted.callsTo('listSessions')).toHaveLength(listsBefore + 1)
    expect(scripted.callsTo('reconnect')).toHaveLength(1)
  })

  it('disables the Reconnect button while the reconnect is in flight, and hides the banner once the helper is back', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [LIVE_SESSION],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    let finishReconnect: () => void = () => undefined
    scripted.script.reconnect = (): Promise<void> =>
      new Promise<void>((resolve: () => void): void => {
        finishReconnect = (): void => {
          scripted.emitHelperStatus('connected')
          resolve()
        }
      })
    const root: HTMLElement = await mountWithOfflineHelper(scripted)

    reconnectButton(root).click()

    await vi.waitFor(() => expect(reconnectButton(root).disabled).toBe(true))
    expect(reconnectButton(root).textContent).toBe('Reconnecting…')
    finishReconnect()
    await vi.waitFor(() => expect(root.querySelector<HTMLElement>('.helper-banner')?.hidden).toBe(true))
  })

  it('shows the reconnect failure in the banner and leaves the list alone when the reconnect is refused', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [LIVE_SESSION],
      preferences: { selectedSessionId: LIVE_ID, sidebarWidthPx: 300 }
    })
    scripted.script.reconnect = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'helper_unavailable', message: 'The Slo helper is not running.' })
    }
    const root: HTMLElement = await mountWithOfflineHelper(scripted)
    const listsBefore: number = scripted.callsTo('listSessions').length

    reconnectButton(root).click()

    await vi.waitFor(() => expect(bannerText(root)).toContain('Reconnect failed: The Slo helper is not running.'))
    expect(scripted.callsTo('listSessions')).toHaveLength(listsBefore)
    expect(reconnectButton(root).disabled).toBe(false)
  })
})
