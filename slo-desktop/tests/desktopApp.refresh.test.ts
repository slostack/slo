// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { SidebarSession } from '../src/shared/contract'
import {
  buildSidebarSession,
  createScriptedBridge,
  mountDesktopApp,
  type MountedDesktopApp,
  type ScriptedDesktopBridge
} from './fixtures/scriptedDesktopBridge'

/** 113.a.2.1 §7.2: two overlapping session list reads may answer out of order; only the newer answer counts. */

const OLD_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f91'
const NEW_ID: string = '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f92'

let mounted: MountedDesktopApp | null = null

afterEach(() => {
  mounted?.dispose()
  mounted = null
  vi.restoreAllMocks()
})

function sidebarRowExists(root: HTMLElement, sessionId: string): boolean {
  return root.querySelector(`button[data-control="session"][data-session-id="${sessionId}"]`) !== null
}

describe('DesktopApp session list refreshes (113.a.2.1 §7.2)', () => {
  it('ignores a session list that answers after a newer list was applied', async () => {
    const scripted: ScriptedDesktopBridge = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: OLD_ID, label: 'Old session', availability: 'stopped' })]
    })
    mounted = mountDesktopApp({ bridge: scripted.bridge })
    const { root } = mounted
    await vi.waitFor(() => expect(sidebarRowExists(root, OLD_ID)).toBe(true))

    // The first refresh is slow and answers with the old list; the second answers at once with the new list.
    let answerSlowRefresh: (sessions: SidebarSession[]) => void = () => undefined
    const slowAnswer: Promise<SidebarSession[]> = new Promise<SidebarSession[]>((resolve: (sessions: SidebarSession[]) => void): void => {
      answerSlowRefresh = resolve
    })
    const listSessionsCalls: { readonly answer: () => Promise<SidebarSession[]> }[] = [
      { answer: (): Promise<SidebarSession[]> => slowAnswer },
      {
        answer: async (): Promise<SidebarSession[]> => [
          buildSidebarSession({ sessionId: NEW_ID, label: 'New session', availability: 'stopped' })
        ]
      }
    ]
    scripted.bridge.listSessions = (): Promise<SidebarSession[]> => {
      const call = listSessionsCalls.shift()
      return call === undefined ? Promise.resolve([]) : call.answer()
    }

    window.dispatchEvent(new Event('focus'))
    window.dispatchEvent(new Event('focus'))
    await vi.waitFor(() => expect(sidebarRowExists(root, NEW_ID)).toBe(true))

    answerSlowRefresh([buildSidebarSession({ sessionId: OLD_ID, label: 'Old session', availability: 'stopped' })])
    await new Promise<void>((resolve: () => void): void => {
      setTimeout(resolve, 0)
    })

    expect(sidebarRowExists(root, NEW_ID)).toBe(true)
    expect(sidebarRowExists(root, OLD_ID)).toBe(false)
  })
})
