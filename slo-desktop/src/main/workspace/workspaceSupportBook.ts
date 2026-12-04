import type { NodeId } from '../../shared/contract'

/**
 * Remembers, per helper process object, that the helper does not know the workspace operations (114 §2.3
 * rule 5). Capability is learned by use: a helper from before 114 answers `unknown_operation`, and there is
 * no protocol bump (D4).
 *
 * Keyed by the helper **object**: a remote node gets a new helper object per connection, so the memory ends
 * with the connection. The local node keeps one object across restarts, so its memory lasts until the app
 * restarts.
 */
export class WorkspaceSupportBook {
  private readonly unsupportedHelpers: WeakSet<object> = new WeakSet()

  /**
   * True when this helper already answered `unknown_operation` to a workspace request.
   *
   * @param {{ helper: object }} options - The helper about to be asked.
   * @returns {boolean} Whether the request should fail at once without writing to the pipe.
   */
  isKnownUnsupported({ helper }: { readonly helper: object }): boolean {
    return this.unsupportedHelpers.has(helper)
  }

  /**
   * Records that the helper of a node is too old, and logs it once per helper object.
   *
   * @param {{ nodeId: NodeId; helper: object }} options - The node, for the log, and its helper.
   */
  rememberUnsupported({ nodeId, helper }: { readonly nodeId: NodeId; readonly helper: object }): void {
    if (this.unsupportedHelpers.has(helper)) return
    this.unsupportedHelpers.add(helper)
    console.warn(`[slo-desktop] the Slo helper of node ${nodeId} does not serve the workspace operations; the editor is off there`)
  }
}
