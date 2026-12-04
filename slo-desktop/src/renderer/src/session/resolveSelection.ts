import type { SessionRef, SidebarSession } from '../../../shared/contract'
import { buildSessionForest, type SessionTreeNode } from '../sidebar/sessionTree'

/**
 * Selecting any session (a row, a deep link, a notification, a saved preference) means selecting its root
 * with that session's tab active (114 §5.6). Only the root is the sidebar selection and the saved preference.
 */

export interface ResolvedSelection {
  /** The top-level session that owns the tab set: the sidebar row and the saved preference. */
  readonly root: SidebarSession
  /** The tab to show: the session that was asked for. */
  readonly activeSessionId: string
}

/**
 * Find the root of a session and make the session the active tab.
 *
 * The root is the forest root above the session on its own node, so an orphan (parent not listed) is its own
 * root, and a cycle is cut the way the sidebar cuts it.
 *
 * @param {object} input - The session asked for and the current list.
 * @param {SessionRef} input.ref - The session to open.
 * @param {readonly SidebarSession[]} input.sessions - Every listed session, all nodes.
 * @returns {ResolvedSelection | null} The root and the active tab, or null when the session is not listed.
 */
export function resolveSelection({
  ref,
  sessions
}: {
  readonly ref: SessionRef
  readonly sessions: readonly SidebarSession[]
}): ResolvedSelection | null {
  const nodeSessions: SidebarSession[] = sessions.filter((session: SidebarSession): boolean => session.nodeId === ref.nodeId)
  for (const root of buildSessionForest({ sessions: nodeSessions })) {
    if (holdsSession({ node: root, sessionId: ref.sessionId })) return { root: root.session, activeSessionId: ref.sessionId }
  }
  return null
}

function holdsSession({ node, sessionId }: { readonly node: SessionTreeNode; readonly sessionId: string }): boolean {
  if (node.session.sessionId === sessionId) return true
  return node.children.some((child: SessionTreeNode): boolean => holdsSession({ node: child, sessionId }))
}
