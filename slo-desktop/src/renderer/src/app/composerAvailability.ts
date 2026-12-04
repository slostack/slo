import { LOCAL_NODE_ID, type HelperStatus, type NodeConnectionState, type SidebarSession } from '../../../shared/contract'
import type { ComposerAvailability } from '../chat/composer'

/** Reasons shown in the disabled composer. One owner, so the wording lives in one place. */
export const HELPER_STOPPED_REASON: string = 'Slo helper stopped'
export const NO_SESSION_REASON: string = 'Select a session on the left to send a message.'
/** 113.a.2.3 §2.1. The spec writes `slo run` in code style; the composer shows plain text. */
export const HEADLESS_SEND_REASON: string = 'Running in slo run or a workflow; send when it finishes'
/** 113.a.2.9 §7.3 rule 3: the selected session's node is not connected. */
export const NODE_NOT_CONNECTED_REASON: string = 'This node is not connected.'
/** 113.a.2.9 §7.3 rule 5: a remote session is stopped; resuming it is not possible from this desktop. */
export const REMOTE_STOPPED_REASON: string = 'Stopped on a remote node. Resume it there with slo --resume to send from here.'
/** 114 §5.6 (`sub_agent_read_only`): a sub-agent tab is viewed. Only its orchestrator prompts it. */
export const SUB_AGENT_READ_ONLY_REASON: string = 'Sub-agents are driven by their orchestrator.'
/** The composer action of a sub-agent tab: show the root's own tab. */
export const BACK_TO_MAIN_LABEL: string = 'Back to Main'

export interface ComposerAvailabilityInput {
  readonly session: SidebarSession | null
  /** The local helper's state. It only disables sends to sessions on this computer. */
  readonly helperStatus: HelperStatus
  /** The connection state of the selected session's node. Only remote sessions read it. */
  readonly nodeState: NodeConnectionState
  /**
   * True while a resume or stop for the selected session is in flight. A send does not lock the
   * composer: the composer already blocks a second send, and the user may type the next prompt.
   */
  readonly isBusy: boolean
  /** True while a sub-agent tab of the selected session is viewed (114 §5.6). Defaults to false: Main is viewed. */
  readonly isSubAgentTab?: boolean
}

/**
 * Which state disables the composer, and why (113.a.2.3 §2.1, 113.a.2.4 §6.5, 113.a.2.9 §7.3).
 * A sub-agent tab is read-only before any other rule (114 §5.6).
 * The rules are checked in order; the first one that applies gives the reason. `live` and `stopped`
 * local sessions accept a prompt: a stopped session is resumed on send. A stopped remote session
 * cannot be resumed from here, so it does not accept one. `headless` never accepts one, because its
 * poller does not run queued prompts.
 */
export function composerAvailabilityFor(input: ComposerAvailabilityInput): ComposerAvailability {
  // Checked first: the composer of a sub-agent tab never sends, whatever the helper or node says.
  if (input.isSubAgentTab === true) return { enabled: false, reason: SUB_AGENT_READ_ONLY_REASON, actionLabel: BACK_TO_MAIN_LABEL }
  const reason: string | null = blockingReasonOf(input)
  if (reason !== null) return { enabled: false, reason }
  if (input.isBusy) return { enabled: false, reason: null }
  return { enabled: true, reason: null }
}

/**
 * Why a remote session takes nothing from this desktop (113.a.2.9 §7.3 rules 3 and 5): its node is not
 * connected, or it is stopped and can only be resumed on its node. The composer and the settings chips
 * both read it, so they are disabled together and say the same thing.
 *
 * @param {object} input - The selected session and the connection state of its node.
 * @returns {string | null} The reason, or null for no session, a local session, and a remote session that can be sent to.
 */
export function remoteReadOnlyReasonOf({
  session,
  nodeState
}: {
  readonly session: SidebarSession | null
  readonly nodeState: NodeConnectionState
}): string | null {
  if (session === null || !isRemoteSession({ session })) return null
  if (nodeState !== 'connected') return NODE_NOT_CONNECTED_REASON
  if (session.availability === 'stopped') return REMOTE_STOPPED_REASON
  return null
}

function blockingReasonOf({ session, helperStatus, nodeState }: ComposerAvailabilityInput): string | null {
  if (helperStatus === 'offline' && !isRemoteSession({ session })) return HELPER_STOPPED_REASON
  if (session === null) return NO_SESSION_REASON
  // Rules 3 and 5. A stopped session is never headless, so reading rule 5 before rule 4 changes no answer.
  const remoteReason: string | null = remoteReadOnlyReasonOf({ session, nodeState })
  if (remoteReason !== null) return remoteReason
  if (session.availability === 'headless') return HEADLESS_SEND_REASON
  return null
}

function isRemoteSession({ session }: { readonly session: SidebarSession | null }): boolean {
  return session !== null && session.nodeId !== LOCAL_NODE_ID
}
