import type { SidebarRoot } from './sessionTree'

/**
 * Which roots the sidebar lists (114.b.S2): sessions nobody has touched for {@link SIDEBAR_ACTIVITY_WINDOW_DAYS} days
 * leave the sidebar. The helper still lists them (its 200 newest), so the sub-agent tabs, the saved selection and the
 * spawn chips keep seeing every session; only the rows are filtered.
 */

/** How long a quiet session keeps its row. */
export const SIDEBAR_ACTIVITY_WINDOW_DAYS: number = 40

const DAY_MS: number = 24 * 60 * 60 * 1000

/**
 * Tells whether a root keeps its sidebar row.
 *
 * A root is shown when the newest update of its tree (the root or any sub-agent) is inside the window, when it is the
 * selected session (an open session never vanishes), or when it still runs. A `latestUpdatedAt` that does not parse
 * counts as outside the window.
 *
 * @returns {boolean} True when the row stays.
 */
export function isRootShown({ root, nowMs, isSelected }: { readonly root: SidebarRoot; readonly nowMs: number; readonly isSelected: boolean }): boolean {
  const windowStartMs: number = nowMs - SIDEBAR_ACTIVITY_WINDOW_DAYS * DAY_MS
  return isSelected || root.session.availability !== 'stopped' || Date.parse(root.latestUpdatedAt) >= windowStartMs
}
