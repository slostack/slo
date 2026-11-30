import type { SidebarSession } from '../../../shared/contract'
import type { SessionTreeNode } from './sessionTree'

/**
 * Which rows of a node's session forest the sidebar shows. By default a finished sub-agent is hidden. Primary
 * and headless sessions always show. The selected session never hides, and neither does the path to it.
 *
 * Pure: the sidebar passes the forest of one node and draws the forest it gets back.
 */

/**
 * Tells whether a session is in progress: it runs, and it is not idle.
 *
 * `availability` `stopped` means the session does not run, so it is never in progress, whatever its activity says.
 * `activity` `idle` is the only state that is finished while the session runs. `unknown` is not idle, so it counts
 * as in progress: a session the helper cannot read stays visible rather than being hidden as finished.
 */
export function isSessionInProgress({ session }: { readonly session: SidebarSession }): boolean {
  return session.availability !== 'stopped' && session.activity !== 'idle'
}

/**
 * The forest the sidebar draws for one node.
 *
 * A finished sub-agent is removed with its own descendants, unless one of them is in progress or is the selection.
 * Then the sub-agent stays as the path to it. Each kept node records how many direct children were removed, so the
 * sidebar can say what is hidden. When `showFinishedSubAgents` is true, the forest comes back unchanged.
 *
 * @param {object} input - The forest and the view state.
 * @param {readonly SessionTreeNode[]} input.roots - The roots from `buildSessionForest`. Not changed.
 * @param {boolean} input.showFinishedSubAgents - True when the user chose to show every sub-agent.
 * @param {string | null} input.selectedSessionId - The selected session on this node, or null. It and its ancestors stay visible.
 * @returns {readonly SessionTreeNode[]} The visible roots. Each node's `children` holds only its visible children.
 */
export function listVisibleSessionForest({
  roots,
  showFinishedSubAgents,
  selectedSessionId
}: {
  readonly roots: readonly SessionTreeNode[]
  readonly showFinishedSubAgents: boolean
  readonly selectedSessionId: string | null
}): readonly SessionTreeNode[] {
  if (showFinishedSubAgents) return roots
  return roots.flatMap((root: SessionTreeNode): SessionTreeNode[] => {
    const visibleRoot: SessionTreeNode | null = visibleNodeOf({ node: root, selectedSessionId })
    return visibleRoot === null ? [] : [visibleRoot]
  })
}

/** The node with its visible children, or null when the node itself and every descendant are hidden. */
function visibleNodeOf({
  node,
  selectedSessionId
}: {
  readonly node: SessionTreeNode
  readonly selectedSessionId: string | null
}): SessionTreeNode | null {
  const visibleChildren: SessionTreeNode[] = []
  let hiddenChildCount: number = 0
  for (const child of node.children) {
    const visibleChild: SessionTreeNode | null = visibleNodeOf({ node: child, selectedSessionId })
    if (visibleChild === null) hiddenChildCount += 1
    else visibleChildren.push(visibleChild)
  }
  if (visibleChildren.length === 0 && !keepsOwnRow({ session: node.session, selectedSessionId })) return null
  return { ...node, children: visibleChildren, hiddenChildCount }
}

/** Primary and headless sessions always keep their row. A sub-agent keeps it when it runs or when it is selected. */
function keepsOwnRow({
  session,
  selectedSessionId
}: {
  readonly session: SidebarSession
  readonly selectedSessionId: string | null
}): boolean {
  if (session.sessionRole !== 'sub_agent') return true
  return session.sessionId === selectedSessionId || isSessionInProgress({ session })
}
