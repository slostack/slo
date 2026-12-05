// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { buildSidebarSession, createScriptedBridge, mountDesktopApp, type MountedDesktopApp } from './fixtures/scriptedDesktopBridge'

let mounted: MountedDesktopApp | null = null

afterEach((): void => {
  mounted?.dispose()
  mounted = null
})

describe('Desktop application branding', (): void => {
  it('renders the bundled official Slo mark in persistent application chrome with an accessible label', (): void => {
    const scripted = createScriptedBridge({
      sessions: [buildSidebarSession({ sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f30', label: 'Branding', availability: 'stopped' })]
    })
    mounted = mountDesktopApp({ bridge: scripted.bridge })

    const logo: HTMLImageElement | null = mounted.root.querySelector('.side-top .slo-brand__mark')
    expect(logo).not.toBeNull()
    expect(logo?.getAttribute('src')).toBe('/slo-mark.svg')
    expect(logo?.getAttribute('alt')).toBe('Slo')
    // The wordmark moved to the footer beside Settings, so New session keeps the top strip's right side.
    expect(mounted.root.querySelector('.side-top .slo-brand__wordmark')).toBeNull()
    expect(mounted.root.querySelector('.side-foot .side-foot__wordmark')?.textContent).toBe('Slo')
    expect(mounted.root.querySelector('.side-top button[data-control="new-session"]')?.textContent).toBe('New session')
  })
})
