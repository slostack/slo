/**
 * The Slo mark, served from `src/renderer/public/`. The path is relative to index.html on purpose: the packaged app
 * loads the page from `file://…/app.asar/out/renderer/`, where `/slo-mark.svg` would point at the root of the disk.
 */
export const SLO_MARK_URL: string = 'slo-mark.svg'
