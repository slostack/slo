import type { SessionRef } from '../../../shared/contract'

/**
 * The renderer's identity for a session (113.a.2.9 §2). A session id alone is not unique once the
 * same Slo home is reachable through two nodes, so every renderer map is keyed by `sessionKeyOf`.
 */

/**
 * Returns the map key for a session reference.
 *
 * Use the key only as a `Map` or `Set` key. Never parse it back: the node id and session id are
 * both UUIDs or `local`, so the colon is only a separator.
 *
 * @param {SessionRef} ref - The node that runs the session and the session's id.
 * @returns {string} `<nodeId>:<sessionId>`, distinct for the same session id on two nodes.
 */
export function sessionKeyOf({ nodeId, sessionId }: SessionRef): string {
  return `${nodeId}:${sessionId}`
}

/**
 * Tells whether two session references name the same session.
 *
 * Two empty references count as the same, because both mean "no session selected".
 *
 * @param {object} input - The two references to compare.
 * @param {SessionRef | null} input.left - The first reference, or `null` when none is set.
 * @param {SessionRef | null} input.right - The second reference, or `null` when none is set.
 * @returns {boolean} `true` when both are empty, or both name the same node and session.
 */
export function isSameSessionRef({
  left,
  right
}: {
  readonly left: SessionRef | null
  readonly right: SessionRef | null
}): boolean {
  if (left === null && right === null) return true
  if (left === null || right === null) return false
  return left.nodeId === right.nodeId && left.sessionId === right.sessionId
}
