import { LOCAL_NODE_ID, type NodeId } from '../../shared/contract'

/**
 * Separates the node from a parsed bridge input. The helper never receives `nodeId` (113.a.2.9 §6), so the
 * payload it gets is the same as before nodes existed. An absent node id means the local node.
 *
 * @param {TInput} input - A bridge input that already passed its schema.
 * @returns {{ nodeId: NodeId; helperInput: Omit<TInput, 'nodeId'> }} The node, and the input without it.
 */
export function splitNodeId<TInput extends { readonly nodeId?: NodeId }>(
  input: TInput
): { readonly nodeId: NodeId; readonly helperInput: Omit<TInput, 'nodeId'> } {
  const { nodeId = LOCAL_NODE_ID, ...helperInput } = input
  return { nodeId, helperInput }
}
