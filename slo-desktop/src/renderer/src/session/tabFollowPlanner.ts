import type { SessionRef } from '../../../shared/contract'
import { isSameSessionRef } from '../nodes/sessionRef'
import type { SessionTab, SessionTabSet, TabStatus } from './sessionTabs'

/**
 * Which tabs of the viewed root are followed live (114 §5.3). Pure: `SessionFollowManager` owns the subscriptions.
 */

/** Maximum concurrent follows of one window on one node. The helper allows 8; 2 stay free for a re-follow that starts before the old stop is answered. */
export const MAX_CONCURRENT_FOLLOWS: number = 6

/** Statuses of a stopped session: `done` and `failed` only add the last outcome (114 §5.2). */
const STOPPED_STATUSES: ReadonlySet<TabStatus> = new Set<TabStatus>(['stopped', 'done', 'failed'])

export interface TabFollowPlan {
  /** Every session to follow after this plan, most important first. Hand this to `SessionFollowManager.reconcile`. */
  readonly desired: readonly SessionRef[]
  /** Desired sessions that are not followed yet. */
  readonly follow: readonly SessionRef[]
  /** Followed sessions that are no longer desired, including follows on another node. */
  readonly release: readonly SessionRef[]
}

export interface PlanTabFollowsOptions {
  readonly tabSet: SessionTabSet
  /** The viewed tab. Always followed, whatever its status. */
  readonly activeSessionId: string
  readonly currentlyFollowed: readonly SessionRef[]
  /** The follow budget of the tab set's node (`SessionFollowManager.budgetFor`). */
  readonly budget: number
}

/**
 * Plan the follows of one root under its node's budget.
 *
 * Priority: (1) the active tab, (2) Main, (3) running tabs, newest `updatedAt` first, (4) other tabs that are
 * not stopped, newest first. A stopped tab (`stopped`, `done`, `failed`) in the background is never followed: its history cannot change, and
 * the list refresh still shows its status.
 *
 * @param {PlanTabFollowsOptions} options - The tabs, the active tab, what is followed now and the budget.
 * @returns {TabFollowPlan} The desired set and the difference from the current one. Both lists are empty when nothing changes.
 */
export function planTabFollows({ tabSet, activeSessionId, currentlyFollowed, budget }: PlanTabFollowsOptions): TabFollowPlan {
  const desired: SessionRef[] = rankTabs({ tabSet, activeSessionId })
    .slice(0, Math.max(0, budget))
    .map((tab: SessionTab): SessionRef => tab.ref)
  return {
    desired,
    follow: desired.filter((ref: SessionRef): boolean => !containsRef({ refs: currentlyFollowed, ref })),
    release: currentlyFollowed.filter((ref: SessionRef): boolean => !containsRef({ refs: desired, ref }))
  }
}

/** Every tab worth following, most important first, each once. */
function rankTabs({ tabSet, activeSessionId }: { readonly tabSet: SessionTabSet; readonly activeSessionId: string }): SessionTab[] {
  const allTabs: SessionTab[] = [tabSet.main, ...tabSet.descendants]
  const active: SessionTab = allTabs.find((tab: SessionTab): boolean => tab.ref.sessionId === activeSessionId) ?? tabSet.main
  const background: SessionTab[] = tabSet.descendants.filter((tab: SessionTab): boolean => tab !== active && !STOPPED_STATUSES.has(tab.status))
  const running: SessionTab[] = newestFirst({ tabs: background.filter((tab: SessionTab): boolean => tab.status === 'running') })
  const others: SessionTab[] = newestFirst({ tabs: background.filter((tab: SessionTab): boolean => tab.status !== 'running') })
  const ranked: SessionTab[] = [active, tabSet.main, ...running, ...others]
  return ranked.filter((tab: SessionTab, index: number): boolean => ranked.indexOf(tab) === index)
}

function newestFirst({ tabs }: { readonly tabs: readonly SessionTab[] }): SessionTab[] {
  return [...tabs].sort((left: SessionTab, right: SessionTab): number => Date.parse(right.updatedAt) - Date.parse(left.updatedAt))
}

function containsRef({ refs, ref }: { readonly refs: readonly SessionRef[]; readonly ref: SessionRef }): boolean {
  return refs.some((candidate: SessionRef): boolean => isSameSessionRef({ left: candidate, right: ref }))
}
