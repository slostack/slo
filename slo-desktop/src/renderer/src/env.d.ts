declare module '*.css'

/**
 * Set by the preload script. Absent under `npm run dev:web`, where the renderer
 * runs against an unavailable bridge (113.a.2.1 §6.6).
 */
interface Window {
  sloDesktop?: import('../../shared/contract').SloDesktopPreloadBridge
}
