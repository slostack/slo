// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { buildSidebarSession, createScriptedBridge, mountDesktopApp, type MountedDesktopApp } from './fixtures/scriptedDesktopBridge'

/** Electron on macOS keeps the `Macintosh` token in its user agent; the hidden-inset title bar is set only there. */
const MACOS_USER_AGENT: string =
  'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Electron/45.5.0 Safari/537.36'
const WINDOWS_USER_AGENT: string =
  'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Electron/45.5.0 Safari/537.36'
const LINUX_USER_AGENT: string =
  'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Electron/45.5.0 Safari/537.36'
const WINDOW_CONTROLS_INSET_CLASS: string = 'slo-brand--window-controls-inset'

let mounted: MountedDesktopApp | null = null

afterEach((): void => {
  mounted?.dispose()
  mounted = null
  Reflect.deleteProperty(window.navigator, 'userAgent')
})

function stubUserAgent({ userAgent }: { readonly userAgent: string }): void {
  Object.defineProperty(window.navigator, 'userAgent', { configurable: true, get: (): string => userAgent })
}

/** Mounts the real desktop app with the given user agent and returns the brand container in the sidebar top strip. */
function mountBrandOnPlatform({ userAgent }: { readonly userAgent: string }): HTMLElement {
  stubUserAgent({ userAgent })
  const scripted = createScriptedBridge({
    sessions: [buildSidebarSession({ sessionId: '7c2d9e41-5a3b-4f08-9b6e-1d2c3b4a5f30', label: 'Branding', availability: 'stopped' })]
  })
  mounted = mountDesktopApp({ bridge: scripted.bridge })
  const brand: HTMLElement | null = mounted.root.querySelector<HTMLElement>('.side-top .slo-brand')
  if (brand === null) throw new Error('The sidebar brand is not mounted')
  return brand
}

describe('Sidebar brand clearance for the macOS window controls', (): void => {
  it('marks the brand container with the window-controls inset class when running on macOS', (): void => {
    const brand: HTMLElement = mountBrandOnPlatform({ userAgent: MACOS_USER_AGENT })

    expect(brand.classList.contains(WINDOW_CONTROLS_INSET_CLASS)).toBe(true)
  })

  it.each([
    { platformName: 'Windows', userAgent: WINDOWS_USER_AGENT },
    { platformName: 'Linux', userAgent: LINUX_USER_AGENT }
  ])('leaves the brand container without the window-controls inset class on $platformName', ({ userAgent }): void => {
    const brand: HTMLElement = mountBrandOnPlatform({ userAgent })

    expect(brand.classList.contains(WINDOW_CONTROLS_INSET_CLASS)).toBe(false)
  })
})
