import type {
  NodeConnectionState,
  NodeFailure,
  NodeFailureKind,
  NodeView,
  SidebarSession
} from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import '../styles/nodes.css'

/**
 * The header of one node (113.a.2.9 §7.1): the state glyph, the name, the target of a remote node, a summary or
 * state word, the remote actions and the failure block. The sidebar draws it without actions; Settings › Remote
 * nodes draws it with them (114.b.S).
 *
 * Pure view. A button reports its intent through `data-control` and `data-node-id`; the owner handles the
 * click and calls the bridge. Every failure text is set with `textContent` (§9 item 7).
 */

/** The node to draw and the sessions it lists. */
export interface BuildNodeHeaderOptions {
  readonly node: NodeView
  /** The sessions of this node. Only the summary reads them, and only while the node is connected. */
  readonly sessions: readonly SidebarSession[]
  /**
   * Draws a remote node's Connect, Disconnect or Retry, and Remove. Defaults to true. The sidebar passes false:
   * Settings › Remote nodes owns those actions (114.b.S).
   */
  readonly showsRemoteActions?: boolean
}

/** Every `data-control` value a remote action carries. */
const NODE_ACTION_CONTROLS = ['node-connect', 'node-disconnect', 'node-remove'] as const

/** The `data-control` value of a remote action; the owner maps each one to a bridge call. */
export type NodeActionControl = (typeof NODE_ACTION_CONTROLS)[number]

/** A remote action: the `data-control` value the owner listens for, and the visible and accessible verb. */
interface NodeActionSpec {
  readonly control: NodeActionControl
  readonly label: string
}

const REMOVE_ACTION: NodeActionSpec = { control: 'node-remove', label: 'Remove' }

/**
 * Tell whether a clicked control is a remote node action, so an owner can dispatch it without trusting the DOM.
 *
 * A type predicate cannot name a destructured option, so this one-argument guard takes the value itself.
 *
 * @param {string | undefined} control - The `data-control` value of the clicked button.
 * @returns {boolean} True when the value is one of {@link NodeActionControl}.
 */
export function isNodeActionControl(control: string | undefined): control is NodeActionControl {
  return NODE_ACTION_CONTROLS.some((nodeActionControl: NodeActionControl): boolean => nodeActionControl === control)
}

/**
 * The state word of a node. A failed node with a retry planned reads `retrying`, not `failed`.
 *
 * @param {object} input - The node to describe.
 * @param {NodeView} input.node - The node view, with its state and failure.
 * @returns {string} The word shown in the header, such as `connected` or `retrying`.
 */
export function describeNodeState({ node }: { readonly node: NodeView }): string {
  switch (node.state) {
    case 'connected':
      return 'connected'
    case 'connecting':
      return 'connecting…'
    case 'disconnected':
      return 'disconnected'
    case 'failed':
      return node.failure?.willRetry === true ? 'retrying' : 'failed'
    default: {
      const unhandled: never = node.state
      throw new Error(`Unhandled node state: ${String(unhandled)}`)
    }
  }
}

/**
 * The summary of a connected node: `No sessions`, `1 session` or `N sessions`, with ` · M working` added
 * when M is not zero. A stopped session never counts as working.
 *
 * @param {object} input - The sessions of one node.
 * @param {readonly SidebarSession[]} input.sessions - Every session the node lists, stopped ones included.
 * @returns {string} The count of sessions, plus the working count when it is not zero.
 */
export function summarizeNodeSessions({ sessions }: { readonly sessions: readonly SidebarSession[] }): string {
  const countText: string = describeSessionCount({ count: sessions.length })
  const workingCount: number = sessions.filter((session: SidebarSession): boolean => isWorkingSession({ session })).length
  return workingCount === 0 ? countText : `${countText} · ${workingCount} working`
}

/**
 * Builds the header of one node.
 *
 * The header is a `div`, not a `summary`, because it holds buttons, and a button inside a `summary` is
 * fragile across browsers. A caller that wants a collapsible node puts the header beside its own `summary`.
 *
 * @param {BuildNodeHeaderOptions} options - The node, its sessions and whether to draw the remote actions.
 * @returns {HTMLElement} A `div.node-header`. Remote actions carry `data-control` and `data-node-id`.
 */
export function buildNodeHeader({ node, sessions, showsRemoteActions = true }: BuildNodeHeaderOptions): HTMLElement {
  const parts: HTMLElement[] = [buildHeaderRow({ node, sessions })]
  if (showsRemoteActions && node.kind === 'ssh') parts.push(buildActions({ node }))
  if (node.failure !== null && explainsFailureInHeader({ node, failure: node.failure })) {
    parts.push(buildFailure({ node, failure: node.failure }))
  }
  return buildElement({ tagName: 'div', className: 'node-header', children: parts })
}

/** Failure kinds of a helper that refused to start (113.a.2.11 §3). Reconnect alone does not fix them. */
const HELPER_REFUSAL_KINDS: ReadonlySet<NodeFailureKind> = new Set<NodeFailureKind>([
  'helper_already_running',
  'helper_lock_unavailable'
])

/**
 * A remote node always explains its failure in its header. The local node does so only when its helper refused
 * to start (113.a.2.11 §5): the helper banner says the helper stopped and offers Reconnect, but it cannot say
 * that Reconnect will meet the same refusal again.
 */
function explainsFailureInHeader({ node, failure }: { readonly node: NodeView; readonly failure: NodeFailure }): boolean {
  return node.kind === 'ssh' || HELPER_REFUSAL_KINDS.has(failure.kind)
}

function describeSessionCount({ count }: { readonly count: number }): string {
  if (count === 0) return 'No sessions'
  if (count === 1) return '1 session'
  return `${count} sessions`
}

/** Working means the session runs and is busy. A stopped session is not running, whatever its activity says. */
function isWorkingSession({ session }: { readonly session: SidebarSession }): boolean {
  return session.availability !== 'stopped' && session.activity === 'working'
}

function buildHeaderRow({ node, sessions }: BuildNodeHeaderOptions): HTMLElement {
  const children: HTMLElement[] = [
    buildElement({
      tagName: 'span',
      className: 'node-header__glyph',
      attributes: { 'aria-hidden': 'true', 'data-state': node.state }
    }),
    buildElement({ tagName: 'span', className: 'node__name', text: node.label })
  ]
  if (node.target !== null) {
    children.push(buildElement({ tagName: 'span', className: 'node-header__target', text: node.target }))
  }
  children.push(buildElement({ tagName: 'span', className: 'node-header__state', text: stateTextOf({ node, sessions }) }))
  return buildElement({ tagName: 'div', className: 'node__head', children })
}

/** The summary while connected; the state word otherwise (§7.1). */
function stateTextOf({ node, sessions }: BuildNodeHeaderOptions): string {
  return node.state === 'connected' ? summarizeNodeSessions({ sessions }) : describeNodeState({ node })
}

/** A remote node gets the connection action of its state, then Remove. The local node gets none. */
function buildActions({ node }: { readonly node: NodeView }): HTMLElement {
  const actions: NodeActionSpec[] = [connectionActionOf({ state: node.state }), REMOVE_ACTION]
  return buildElement({
    tagName: 'div',
    className: 'node-header__actions',
    children: actions.map((action: NodeActionSpec): HTMLButtonElement => buildActionButton({ node, action }))
  })
}

/** Disconnect while the node is or is becoming connected; Retry after a failure; Connect when disconnected. */
function connectionActionOf({ state }: { readonly state: NodeConnectionState }): NodeActionSpec {
  switch (state) {
    case 'connected':
    case 'connecting':
      return { control: 'node-disconnect', label: 'Disconnect' }
    case 'failed':
      return { control: 'node-connect', label: 'Retry' }
    case 'disconnected':
      return { control: 'node-connect', label: 'Connect' }
    default: {
      const unhandled: never = state
      throw new Error(`Unhandled node state: ${String(unhandled)}`)
    }
  }
}

function buildActionButton({ node, action }: { readonly node: NodeView; readonly action: NodeActionSpec }): HTMLButtonElement {
  return buildElement({
    tagName: 'button',
    className: 'btn node-header__action',
    attributes: {
      type: 'button',
      'data-control': action.control,
      'data-node-id': node.nodeId,
      'aria-label': `${action.label} ${node.label}`
    },
    text: action.label
  })
}

/** The message, the detail and, when a retry is planned, the time of the next try. Plain text only. */
function buildFailure({ node, failure }: { readonly node: NodeView; readonly failure: NodeFailure }): HTMLElement {
  const lines: HTMLElement[] = [buildElement({ tagName: 'p', className: 'node-header__failure-message', text: failure.message })]
  if (failure.detail !== null) {
    lines.push(buildElement({ tagName: 'p', className: 'node-header__failure-detail', text: failure.detail }))
  }
  const retryText: string | null = retryNoticeOf({ failure, nextAttemptAt: node.nextAttemptAt })
  if (retryText !== null) {
    lines.push(buildElement({ tagName: 'p', className: 'node-header__failure-retry', text: retryText }))
  }
  return buildElement({ tagName: 'div', className: 'node-header__failure', children: lines })
}

/** `Trying again at HH:MM:SS` when a retry is planned and its time is a valid time; otherwise null. */
function retryNoticeOf({
  failure,
  nextAttemptAt
}: {
  readonly failure: NodeFailure
  readonly nextAttemptAt: string | null
}): string | null {
  if (!failure.willRetry || nextAttemptAt === null) return null
  const clock: string | null = localClockOf({ isoTime: nextAttemptAt })
  return clock === null ? null : `Trying again at ${clock}`
}

/** The local clock time of a UTC ISO-8601 time, as 24-hour HH:MM:SS. Null when the text is not a time. */
function localClockOf({ isoTime }: { readonly isoTime: string }): string | null {
  const time: Date = new Date(isoTime)
  if (Number.isNaN(time.getTime())) return null
  return [time.getHours(), time.getMinutes(), time.getSeconds()]
    .map((part: number): string => String(part).padStart(2, '0'))
    .join(':')
}
