import type { NodeId } from '../../../shared/contract'
import { bridgeErrorCodeOf, describeError } from '../app/bridgeErrors'

/** The node whose settings and skills the page shows (114.b.S): its id for requests, its label for messages. */
export interface SettingsNode {
  readonly nodeId: NodeId
  readonly label: string
}

/** One section of the Settings page. The page tells it which node to show; it reports through the page's status line. */
export interface SettingsSection {
  readonly element: HTMLElement
  /** Loads and draws the section for a node. Never rejects: failures go to the status line. */
  showNode(options: { readonly node: SettingsNode }): Promise<void>
}

/** Shows one message in the page's status line (role=status); '' clears it. */
export type ReportStatus = (input: { readonly message: string }) => void

/**
 * The message for a failed settings request. An older helper answers `unknown_operation`; everything else carries
 * the helper's own UI-safe message (it never contains a value or a path).
 *
 * @returns {string} The text for the status line.
 */
export function describeSettingsFailure({ error, node }: { readonly error: unknown; readonly node: SettingsNode }): string {
  if (bridgeErrorCodeOf(error) === 'unknown_operation') return `The Slo on ${node.label} is too old for settings. Update Slo there to use them.`
  return describeError(error)
}
