import {
  LOCAL_NODE_ID,
  type NodeConnectionState,
  type NodeId,
  type NodeView
} from '../../../shared/contract'

/**
 * What one node view changed for the sidebar (113.a.2.9 §7.4). A node that leaves `connected`
 * releases the renderer's follow; a node that becomes `connected` again makes the renderer follow
 * its selected session from the last applied sequence.
 */
export interface NodeTransition {
  /** True when the node is `connected` now and was not before. */
  readonly becameConnected: boolean
  /** True when the node was `connected` before and is not now. */
  readonly leftConnected: boolean
}

/**
 * The renderer's node list (113.a.2.9 §7.1). It holds the latest view of each node, in the order
 * `listNodes` uses, and reports the connection transitions of each update.
 *
 * A node the roster has never seen counts as `disconnected`. `replaceAll` does not report
 * transitions; use it only for the first list, and `recordNodeView` for every later status.
 */
export class NodeRoster {
  private readonly viewsByNodeId: Map<NodeId, NodeView> = new Map()

  /** Replaces every node with the given views. Nodes that are not in `nodes` are forgotten. */
  replaceAll({ nodes }: { readonly nodes: readonly NodeView[] }): void {
    this.viewsByNodeId.clear()
    for (const node of nodes) this.viewsByNodeId.set(node.nodeId, node)
  }

  /**
   * Stores the latest view of one node, adding the node when it is new, and reports its transition.
   *
   * @param {object} input - The view to store.
   * @param {NodeView} input.node - The latest view of the node.
   * @returns {NodeTransition} Whether the node became connected or left connected with this view.
   */
  recordNodeView({ node }: { readonly node: NodeView }): NodeTransition {
    const previousState: NodeConnectionState = this.stateOf({ nodeId: node.nodeId })
    this.viewsByNodeId.set(node.nodeId, node)
    return {
      becameConnected: previousState !== 'connected' && node.state === 'connected',
      leftConnected: previousState === 'connected' && node.state !== 'connected'
    }
  }

  /** Forgets a node. Removing an unknown node does nothing. */
  remove({ nodeId }: { readonly nodeId: NodeId }): void {
    this.viewsByNodeId.delete(nodeId)
  }

  /** Every node in list order: the local node first, then remote nodes by label, then by node id. */
  list(): readonly NodeView[] {
    return [...this.viewsByNodeId.values()].sort(compareNodeViews)
  }

  /** The node's connection state, or `disconnected` when the roster does not know the node. */
  stateOf({ nodeId }: { readonly nodeId: NodeId }): NodeConnectionState {
    return this.viewsByNodeId.get(nodeId)?.state ?? 'disconnected'
  }

  /** The node's label, or `null` when the roster does not know the node. */
  labelOf({ nodeId }: { readonly nodeId: NodeId }): string | null {
    return this.viewsByNodeId.get(nodeId)?.label ?? null
  }
}

/** Local first; then labels compared without case; then node ids, so two equal labels keep a stable order. */
function compareNodeViews(left: NodeView, right: NodeView): number {
  const leftIsLocal: boolean = left.nodeId === LOCAL_NODE_ID
  const rightIsLocal: boolean = right.nodeId === LOCAL_NODE_ID
  if (leftIsLocal !== rightIsLocal) return leftIsLocal ? -1 : 1
  const byLabel: number = left.label.localeCompare(right.label, undefined, { sensitivity: 'base' })
  if (byLabel !== 0) return byLabel
  return left.nodeId.localeCompare(right.nodeId)
}
