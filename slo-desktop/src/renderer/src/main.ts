import './styles/tokens.css'
import './styles/sidebar.css'
import './styles/chat.css'
import type { SloDesktopBridge } from '../../shared/contract'
import { createDesktopBridge } from './app/desktopBridge'
import { DesktopApp } from './app/desktopApp'
import { createUnavailableBridge } from './app/unavailableBridge'

/**
 * Renderer entry. Under Electron the preload exposes `window.sloDesktop` (an envelope bridge, adapted by
 * `createDesktopBridge`). Under
 * `npm run dev:web` it is absent, so the layout runs against an unavailable bridge and
 * shows the helper-offline banner.
 */
function startDesktopApp(): void {
  const root: HTMLElement | null = document.getElementById('app')
  if (root === null) throw new Error('Renderer root #app is missing from index.html')
  const bridge: SloDesktopBridge =
    window.sloDesktop === undefined ? createUnavailableBridge() : createDesktopBridge({ preload: window.sloDesktop })
  new DesktopApp({ bridge, root }).start()
}

startDesktopApp()
