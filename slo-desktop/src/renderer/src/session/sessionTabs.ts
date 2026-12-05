import type { SessionRef, SessionRole, SidebarSession } from '../../../shared/contract'
import type { ChatEntry, ChatTurnState } from '../chat/chatTranscript'
import { sessionKeyOf } from '../nodes/sessionRef'
import { buildSessionForest, type SessionTreeNode } from '../sidebar/sessionTree'
import type { TabOrderBook } from './tabOrderBook'

/**
 * The tab set of one root session (114 §5.2). Pure: it turns the node's session list into the tabs of one
 * root (Main and every descendant) and lays them out in the two rows of design variant B. Fetching, following
 * and the DOM belong to other owners.
 */

export type TabStatus = 'running' | 'idle' | 'done' | 'failed' | 'stopped'

/** Tabs of one root (Main included) before the strip offers **All N** (114 §5.10, 114.b.D). */
export const TAB_OVERFLOW_LIMIT: number = 8

export interface SessionTab {
  readonly ref: SessionRef
  /** `label` of the session (name, else topic, else "Session <short id>"). */
  readonly label: string
  readonly shortId: string
  readonly role: SessionRole
  /** The session's last activity (UTC ISO-8601) from the list. Ranks background follows, never tab order. */
  readonly updatedAt: string
  /** 0 for Main, 1 for direct children, and so on. */
  readonly depth: number
  /** The parent the tab draws under. Null for Main, even when Main is an orphan root. */
  readonly parentSessionId: string | null
  readonly status: TabStatus
  readonly hasUnread: boolean
  /** Direct children, in tab order. */
  readonly childCount: number
}

export interface SessionTabSet {
  readonly main: SessionTab
  /** Every descendant, depth-first, in stable tab order. Empty when the root has no children. */
  readonly descendants: readonly SessionTab[]
}

export interface SessionTabRows {
  /** Main + direct children. */
  readonly rowOne: readonly SessionTab[]
  /** Children of the selected group, or null when none applies. */
  readonly rowTwo: readonly SessionTab[] | null
  /** Ancestors between the group and row two when the active tab is deeper than 2; else empty. */
  readonly breadcrumb: readonly SessionTab[]
  /**
   * The depth-1 group whose children row two shows, drawn first in row two as its "overview" tab (design §1 B).
   * Null when there is no row two, or when the breadcrumb already names row two's parent.
   */
  readonly groupOverview: SessionTab | null
  /** The row-one tab that owns the active tab (highlighted). */
  readonly selectedGroupId: string
  /** The tab shown in the chat. Main when the requested tab is not in the set. */
  readonly activeSessionId: string
  /** Total tabs, Main included. */
  readonly totalCount: number
  /** True when the root has more than {@link TAB_OVERFLOW_LIMIT} tabs, so the strip offers "All N". */
  readonly isOverflowing: boolean
}

export interface BuildSessionTabSetOptions {
  readonly root: SidebarSession
  /** Every session the root's node lists. Sessions of other nodes are ignored. */
  readonly sessions: readonly SidebarSession[]
  readonly statusOf: (input: { readonly session: SidebarSession }) => TabStatus
  readonly unreadOf: (input: { readonly session: SidebarSession }) => boolean
  readonly tabOrder: TabOrderBook
}

/**
 * Map a listed session and what its transcript knows to a tab status (114 §5.2, decision D8).
 *
 * The list gives availability and activity, not the last outcome, so `done` and `failed` need the transcript.
 * A stopped session whose transcript was never loaded stays `stopped`.
 *
 * @param {object} input - The session and its last turn.
 * @param {SidebarSession} input.session - The listed session.
 * @param {ChatTurnState | null} input.lastTurnState - State of the transcript's last assistant turn; null when none is known.
 * @returns {TabStatus} The status dot to show.
 */
export function tabStatusOf({
  session,
  lastTurnState
}: {
  readonly session: SidebarSession
  readonly lastTurnState: ChatTurnState | null
}): TabStatus {
  if (session.availability !== 'stopped') return session.activity === 'idle' ? 'idle' : 'running'
  if (lastTurnState === 'completed') return 'done'
  if (lastTurnState === 'failed') return 'failed'
  return 'stopped'
}

/**
 * The state of the last assistant turn in a transcript.
 *
 * @param {object} input - The transcript's entries.
 * @param {readonly ChatEntry[]} input.entries - Entries in display order.
 * @returns {ChatTurnState | null} The last turn's state, or null when the transcript has no assistant turn.
 */
export function lastTurnStateOf({ entries }: { readonly entries: readonly ChatEntry[] }): ChatTurnState | null {
  for (let index: number = entries.length - 1; index >= 0; index -= 1) {
    const entry: ChatEntry = entries[index]
    if (entry.kind === 'assistant') return entry.state
  }
  return null
}

/**
 * Build the tabs of one root: Main, then every descendant depth-first in first-seen order.
 *
 * The forest comes from `buildSessionForest` over the root's node only, so cycles and self-parents are already
 * cut and each session appears once (114 §5.2 rule 5). A root that is no longer in the forest (for example it
 * now has a listed parent) still gets its Main tab, with no descendants.
 *
 * @param {BuildSessionTabSetOptions} options - The root, the list and the per-session status and unread rules.
 * @returns {SessionTabSet} Main and its descendants.
 */
export function buildSessionTabSet({ root, sessions, statusOf, unreadOf, tabOrder }: BuildSessionTabSetOptions): SessionTabSet {
  const nodeSessions: SidebarSession[] = sessions.filter((session: SidebarSession): boolean => session.nodeId === root.nodeId)
  const rootNode: SessionTreeNode | null = findTreeNode({ nodes: buildSessionForest({ sessions: nodeSessions }), sessionId: root.sessionId })
  const orderedRoot: OrderedTreeNode =
    rootNode === null
      ? { session: root, depth: 0, children: [] }
      : orderTree({ node: rootNode, depth: 0, rankById: rankDescendants({ rootNode, tabOrder }) })
  return {
    main: buildTab({ node: orderedRoot, parentSessionId: null, statusOf, unreadOf }),
    descendants: listDescendantTabs({ node: orderedRoot, statusOf, unreadOf })
  }
}

/**
 * Lay a tab set out in two rows (114 §5.2 row rules).
 *
 * Row one is Main and every depth-1 tab. Row two shows the active tab's children when it is depth 1, or its
 * siblings (itself included) when it is deeper. The breadcrumb holds the ancestors below the depth-1 group down
 * to the row-two parent, so it is empty unless the active tab is depth 3 or deeper; without a breadcrumb, row two
 * starts with the group's own "overview" tab. "All N" is offered above {@link TAB_OVERFLOW_LIMIT} tabs in all.
 *
 * @param {object} input - The tab set and the tab the user is viewing.
 * @param {SessionTabSet} input.tabSet - The root's tabs.
 * @param {string} input.activeSessionId - The viewed tab; an id not in the set falls back to Main.
 * @returns {SessionTabRows} What the strip draws.
 */
export function layoutTabRows({ tabSet, activeSessionId }: { readonly tabSet: SessionTabSet; readonly activeSessionId: string }): SessionTabRows {
  const allTabs: readonly SessionTab[] = [tabSet.main, ...tabSet.descendants]
  const active: SessionTab = allTabs.find((tab: SessionTab): boolean => tab.ref.sessionId === activeSessionId) ?? tabSet.main
  const path: readonly SessionTab[] = pathTo({ tabSet, tab: active })
  const rowOne: readonly SessionTab[] = [tabSet.main, ...tabSet.descendants.filter((tab: SessionTab): boolean => tab.depth === 1)]
  const rowTwo: readonly SessionTab[] | null = rowTwoFor({ tabSet, active })
  const breadcrumb: readonly SessionTab[] = active.depth >= 3 ? path.slice(2, active.depth) : []
  return {
    rowOne,
    rowTwo,
    breadcrumb,
    groupOverview: rowTwo !== null && breadcrumb.length === 0 ? (path[1] ?? null) : null,
    selectedGroupId: (path[1] ?? tabSet.main).ref.sessionId,
    activeSessionId: active.ref.sessionId,
    totalCount: allTabs.length,
    isOverflowing: allTabs.length > TAB_OVERFLOW_LIMIT
  }
}

/**
 * The tab the sidebar badge opens (114 §5.5): the first descendant that is not stopped, else the first descendant.
 *
 * @param {object} input - The tab set.
 * @param {SessionTabSet} input.tabSet - The root's tabs.
 * @returns {SessionTab} That tab, or Main when the root has no descendants.
 */
export function firstAgentTabOf({ tabSet }: { readonly tabSet: SessionTabSet }): SessionTab {
  const firstRunning: SessionTab | undefined = tabSet.descendants.find((tab: SessionTab): boolean => tab.status !== 'stopped')
  return firstRunning ?? tabSet.descendants[0] ?? tabSet.main
}

/** A forest node whose children are in tab order. */
interface OrderedTreeNode {
  readonly session: SidebarSession
  readonly depth: number
  readonly children: readonly OrderedTreeNode[]
}

function findTreeNode({ nodes, sessionId }: { readonly nodes: readonly SessionTreeNode[]; readonly sessionId: string }): SessionTreeNode | null {
  for (const node of nodes) {
    if (node.session.sessionId === sessionId) return node
    const found: SessionTreeNode | null = findTreeNode({ nodes: node.children, sessionId })
    if (found !== null) return found
  }
  return null
}

/**
 * Rank every descendant by first-seen order. Newcomers are offered oldest first within each parent (the forest
 * lists siblings newest first), so a batch seen at once reads in the order the agents started, like later arrivals.
 */
function rankDescendants({ rootNode, tabOrder }: { readonly rootNode: SessionTreeNode; readonly tabOrder: TabOrderBook }): ReadonlyMap<string, number> {
  const offeredIds: string[] = []
  const visit = (node: SessionTreeNode): void => {
    for (const child of [...node.children].reverse()) {
      offeredIds.push(child.session.sessionId)
      visit(child)
    }
  }
  visit(rootNode)
  const orderedIds: string[] = tabOrder.orderOf({ rootKey: sessionKeyOf(rootNode.session), sessionIds: offeredIds })
  return new Map(orderedIds.map((sessionId: string, index: number): [string, number] => [sessionId, index]))
}

/** The subtree with children in tab order and depth counted from the root (which the forest may place deeper). */
function orderTree({
  node,
  depth,
  rankById
}: {
  readonly node: SessionTreeNode
  readonly depth: number
  readonly rankById: ReadonlyMap<string, number>
}): OrderedTreeNode {
  const rankOf = (child: SessionTreeNode): number => rankById.get(child.session.sessionId) ?? Number.MAX_SAFE_INTEGER
  const children: SessionTreeNode[] = [...node.children].sort((left: SessionTreeNode, right: SessionTreeNode): number => rankOf(left) - rankOf(right))
  return {
    session: node.session,
    depth,
    children: children.map((child: SessionTreeNode): OrderedTreeNode => orderTree({ node: child, depth: depth + 1, rankById }))
  }
}

function listDescendantTabs({
  node,
  statusOf,
  unreadOf
}: {
  readonly node: OrderedTreeNode
  readonly statusOf: BuildSessionTabSetOptions['statusOf']
  readonly unreadOf: BuildSessionTabSetOptions['unreadOf']
}): SessionTab[] {
  return node.children.flatMap((child: OrderedTreeNode): SessionTab[] => [
    buildTab({ node: child, parentSessionId: node.session.sessionId, statusOf, unreadOf }),
    ...listDescendantTabs({ node: child, statusOf, unreadOf })
  ])
}

function buildTab({
  node,
  parentSessionId,
  statusOf,
  unreadOf
}: {
  readonly node: OrderedTreeNode
  readonly parentSessionId: string | null
  readonly statusOf: BuildSessionTabSetOptions['statusOf']
  readonly unreadOf: BuildSessionTabSetOptions['unreadOf']
}): SessionTab {
  const session: SidebarSession = node.session
  return {
    ref: { nodeId: session.nodeId, sessionId: session.sessionId },
    label: session.label,
    shortId: session.shortId,
    role: session.sessionRole,
    updatedAt: session.updatedAt,
    depth: node.depth,
    parentSessionId,
    status: statusOf({ session }),
    hasUnread: unreadOf({ session }),
    childCount: node.children.length
  }
}

function pathTo({ tabSet, tab }: { readonly tabSet: SessionTabSet; readonly tab: SessionTab }): SessionTab[] {
  const byId: ReadonlyMap<string, SessionTab> = new Map(
    [tabSet.main, ...tabSet.descendants].map((candidate: SessionTab): [string, SessionTab] => [candidate.ref.sessionId, candidate])
  )
  const path: SessionTab[] = [tab]
  let parentId: string | null = tab.parentSessionId
  while (parentId !== null) {
    const parent: SessionTab | undefined = byId.get(parentId)
    if (parent === undefined) break
    path.unshift(parent)
    parentId = parent.parentSessionId
  }
  return path
}

function childrenOf({ tabSet, parentSessionId }: { readonly tabSet: SessionTabSet; readonly parentSessionId: string }): SessionTab[] {
  return tabSet.descendants.filter((tab: SessionTab): boolean => tab.parentSessionId === parentSessionId)
}

function rowTwoFor({ tabSet, active }: { readonly tabSet: SessionTabSet; readonly active: SessionTab }): readonly SessionTab[] | null {
  if (active.depth === 0) return null
  const rowParentId: string | null = active.depth === 1 ? active.ref.sessionId : active.parentSessionId
  if (rowParentId === null) return null
  const row: SessionTab[] = childrenOf({ tabSet, parentSessionId: rowParentId })
  return row.length === 0 ? null : row
}
