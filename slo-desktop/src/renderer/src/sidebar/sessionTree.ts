import type { SidebarSession } from '../../../shared/contract'

/**
 * The session forest of one node (113.a.2.12 §4). A session nests under its parent when the parent is in the
 * same list, at any depth. A session is a root when it names no parent, or when its parent is not listed
 * (an orphan root, which records that parent). Corrupt data can name a loop; the link that closes the loop
 * is cut, so the cut session becomes a root and nothing repeats or loops.
 *
 * Order: roots keep the order of the list they came in, which is the sidebar order main decides (live, then
 * headless, then stopped, each newest first). Only the children of one parent are sorted here, newest first.
 *
 * Pure: the sidebar passes the sessions of one node and draws the forest it gets back.
 */

/** One session in the forest, with its place in it. */
export interface SessionTreeNode {
  readonly session: SidebarSession
  /** 0 for a root; a child is one level deeper than its parent. */
  readonly depth: number
  /** The missing parent of an orphan root. Null for every other node, including a root that broke a loop. */
  readonly orphanParentId: string | null
  /** Children in display order: newest `updatedAt` first. */
  readonly children: readonly SessionTreeNode[]
  /** Direct children the finished sub-agent filter removed (sessionVisibility.ts). Always 0 from `buildSessionForest`. */
  readonly hiddenChildCount: number
}

/**
 * Builds the forest of one node's sessions.
 *
 * Session ids are unique within the list. A session missing `parentSessionId` (an older helper) is a
 * root, so the list draws flat.
 *
 * @param {object} input - The sessions of one node, in the order the sidebar lists them.
 * @param {readonly SidebarSession[]} input.sessions - Every session the node lists, stopped ones included.
 * @returns {readonly SessionTreeNode[]} The roots, in input order. Every input session appears exactly once.
 */
export function buildSessionForest({ sessions }: { readonly sessions: readonly SidebarSession[] }): readonly SessionTreeNode[] {
  const newestFirstSessions: SidebarSession[] = [...sessions].sort(compareNewestFirst)
  const sessionsById: ReadonlyMap<string, SidebarSession> = new Map(
    newestFirstSessions.map((session: SidebarSession): [string, SidebarSession] => [session.sessionId, session])
  )
  const displayParentIdBySessionId: ReadonlyMap<string, string | null> = decideDisplayParents({ newestFirstSessions, sessionsById })
  const childSessionsByParentId: ReadonlyMap<string, readonly SidebarSession[]> = groupChildSessions({
    newestFirstSessions,
    displayParentIdBySessionId
  })
  return sessions
    .filter((session: SidebarSession): boolean => displayParentIdBySessionId.get(session.sessionId) === null)
    .map(
      (root: SidebarSession): SessionTreeNode =>
        buildTreeNode({
          session: root,
          depth: 0,
          orphanParentId: orphanParentIdOf({ session: root, sessionsById }),
          childSessionsByParentId
        })
    )
}

/**
 * The rows a sidebar draws from a forest, in display order: each node, then its visible descendants.
 *
 * A node whose `isExpanded` is false keeps its own row and hides every descendant. Collapsing is a view
 * decision, so the forest itself never changes.
 *
 * @param {object} input - The forest and the expansion rule.
 * @param {readonly SessionTreeNode[]} input.roots - The roots from `buildSessionForest`.
 * @param {(input: {node: SessionTreeNode}) => boolean} input.isExpanded - Tells whether a node shows its children.
 * @returns {SessionTreeNode[]} The nodes to draw, depth first.
 */
export function listVisibleSessionTreeNodes({
  roots,
  isExpanded
}: {
  readonly roots: readonly SessionTreeNode[]
  readonly isExpanded: (input: { readonly node: SessionTreeNode }) => boolean
}): SessionTreeNode[] {
  return roots.flatMap((root: SessionTreeNode): SessionTreeNode[] => visibleSubtreeOf({ node: root, isExpanded }))
}

/**
 * The ancestors of one session, from its root down to its parent. The sidebar expands them so the session's
 * row shows, and marks a collapsed one that hides it.
 *
 * @param {object} input - The forest and the session to find.
 * @param {readonly SessionTreeNode[]} input.roots - The roots from `buildSessionForest`.
 * @param {string} input.sessionId - The session whose ancestors are wanted.
 * @returns {string[]} Ancestor session ids, root first. Empty for a root and for a session not in the forest.
 */
export function listAncestorSessionIds({
  roots,
  sessionId
}: {
  readonly roots: readonly SessionTreeNode[]
  readonly sessionId: string
}): string[] {
  for (const root of roots) {
    const ancestorIds: string[] | null = ancestorIdsBelow({ node: root, sessionId })
    if (ancestorIds !== null) return ancestorIds
  }
  return []
}

/** The ids from `node` down to the parent of `sessionId`; empty when `node` is that session, null when it is not below `node`. */
function ancestorIdsBelow({ node, sessionId }: { readonly node: SessionTreeNode; readonly sessionId: string }): string[] | null {
  if (node.session.sessionId === sessionId) return []
  for (const child of node.children) {
    const ancestorIds: string[] | null = ancestorIdsBelow({ node: child, sessionId })
    if (ancestorIds !== null) return [node.session.sessionId, ...ancestorIds]
  }
  return null
}

function compareNewestFirst(left: SidebarSession, right: SidebarSession): number {
  return Date.parse(right.updatedAt) - Date.parse(left.updatedAt)
}

/**
 * Decides the parent each session is shown under. Sessions are decided newest first, so a loop is cut at
 * the link added last, which belongs to the oldest session of the loop.
 */
function decideDisplayParents({
  newestFirstSessions,
  sessionsById
}: {
  readonly newestFirstSessions: readonly SidebarSession[]
  readonly sessionsById: ReadonlyMap<string, SidebarSession>
}): ReadonlyMap<string, string | null> {
  const displayParentIdBySessionId: Map<string, string | null> = new Map()
  for (const session of newestFirstSessions) {
    const listedParentId: string | null = listedParentIdOf({ session, sessionsById })
    const keepsLink: boolean =
      listedParentId !== null &&
      !closesLoop({ sessionId: session.sessionId, parentId: listedParentId, displayParentIdBySessionId })
    displayParentIdBySessionId.set(session.sessionId, keepsLink ? listedParentId : null)
  }
  return displayParentIdBySessionId
}

/** The parent a session names, when that parent is in the list and is not the session itself. */
function listedParentIdOf({
  session,
  sessionsById
}: {
  readonly session: SidebarSession
  readonly sessionsById: ReadonlyMap<string, SidebarSession>
}): string | null {
  const parentId: string | null = session.parentSessionId ?? null
  if (parentId === null || parentId === session.sessionId) return null
  return sessionsById.has(parentId) ? parentId : null
}

/**
 * Tells whether linking `sessionId` under `parentId` would close a loop. It walks up the parents decided so
 * far. A session not decided yet has no parent in the walk, so it cannot close a loop.
 */
function closesLoop({
  sessionId,
  parentId,
  displayParentIdBySessionId
}: {
  readonly sessionId: string
  readonly parentId: string
  readonly displayParentIdBySessionId: ReadonlyMap<string, string | null>
}): boolean {
  const walkedSessionIds: Set<string> = new Set()
  let ancestorId: string | null = parentId
  while (ancestorId !== null && !walkedSessionIds.has(ancestorId)) {
    if (ancestorId === sessionId) return true
    walkedSessionIds.add(ancestorId)
    ancestorId = displayParentIdBySessionId.get(ancestorId) ?? null
  }
  return false
}

/** The parent a root names when that parent is missing from the list; null when it names none or names a listed one. */
function orphanParentIdOf({
  session,
  sessionsById
}: {
  readonly session: SidebarSession
  readonly sessionsById: ReadonlyMap<string, SidebarSession>
}): string | null {
  const parentId: string | null = session.parentSessionId ?? null
  if (parentId === null || sessionsById.has(parentId)) return null
  return parentId
}

function groupChildSessions({
  newestFirstSessions,
  displayParentIdBySessionId
}: {
  readonly newestFirstSessions: readonly SidebarSession[]
  readonly displayParentIdBySessionId: ReadonlyMap<string, string | null>
}): ReadonlyMap<string, readonly SidebarSession[]> {
  const childSessionsByParentId: Map<string, SidebarSession[]> = new Map()
  for (const session of newestFirstSessions) {
    const displayParentId: string | null = displayParentIdBySessionId.get(session.sessionId) ?? null
    if (displayParentId === null) continue
    const siblings: SidebarSession[] = childSessionsByParentId.get(displayParentId) ?? []
    siblings.push(session)
    childSessionsByParentId.set(displayParentId, siblings)
  }
  return childSessionsByParentId
}

/**
 * Builds one node and its subtree. The decided parents form no loop, so the recursion ends.
 */
function buildTreeNode({
  session,
  depth,
  orphanParentId,
  childSessionsByParentId
}: {
  readonly session: SidebarSession
  readonly depth: number
  readonly orphanParentId: string | null
  readonly childSessionsByParentId: ReadonlyMap<string, readonly SidebarSession[]>
}): SessionTreeNode {
  const childSessions: readonly SidebarSession[] = childSessionsByParentId.get(session.sessionId) ?? []
  return {
    session,
    depth,
    orphanParentId,
    hiddenChildCount: 0,
    children: childSessions.map(
      (child: SidebarSession): SessionTreeNode =>
        buildTreeNode({ session: child, depth: depth + 1, orphanParentId: null, childSessionsByParentId })
    )
  }
}

function visibleSubtreeOf({
  node,
  isExpanded
}: {
  readonly node: SessionTreeNode
  readonly isExpanded: (input: { readonly node: SessionTreeNode }) => boolean
}): SessionTreeNode[] {
  if (!isExpanded({ node })) return [node]
  return [
    node,
    ...node.children.flatMap((child: SessionTreeNode): SessionTreeNode[] => visibleSubtreeOf({ node: child, isExpanded }))
  ]
}
