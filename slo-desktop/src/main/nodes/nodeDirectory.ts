/**
 * Every node the desktop shows: the local node and the saved remote nodes (113.a.2.9 §2.1, §11.3). The
 * directory owns one {@link RemoteNodeConnection} per saved node, hands out the helper that answers a
 * request for a node, and lists the sessions of the connected remote nodes.
 *
 * IPC handlers ask the directory for a helper and never inspect a connection. Connection state changes
 * only inside the connection.
 */
import type { RemoteNodeRow } from '../catalog/catalogDatabase'
import type { HelperEventFrame } from '../helper/helperContract'
import type { SloHelperProcess } from '../helper/sloHelperProcess'
import type { ProcessCommand } from '../process/lineProcess'
import {
  DesktopBridgeError,
  LOCAL_NODE_ID,
  type AddRemoteNodeInput,
  type HelperStatus,
  type NodeFailure,
  type NodeId,
  type NodeView,
  type RemoteNodeReferenceInput,
  type SidebarSession
} from '../../shared/contract'
import { nodeNotFoundError, type RemoteNodeCatalog } from './remoteNodeCatalog'
import { LOCAL_HELPER_STOPPED_FAILURE } from './nodeFailure'
import { RemoteNodeConnection, type RemoteNodeTimings } from './remoteNodeConnection'

const LOCAL_NODE_LABEL: string = 'Local'
/** The §11.2 wording of `node_action_unsupported`. */
const NODE_ACTION_UNSUPPORTED_MESSAGE: string =
  'Starting, resuming, stopping and hiding sessions work only on this computer for now.'

/** Inputs for {@link NodeDirectory}. */
export interface NodeDirectoryOptions {
  /** The saved remote nodes. Read once, when the directory is built. */
  readonly catalog: RemoteNodeCatalog
  /** Returns the local helper. Evaluated on every call, so a restart is visible. */
  readonly localHelper: () => SloHelperProcess
  /** The local helper's status, which the local node's view follows (§5.5). */
  readonly localStatus: () => HelperStatus
  /**
   * The failure the local node shows while its helper is not running. Defaults to the Reconnect failure of §5.5.
   * The runtime passes the failure of the helper's last exit, such as `helper_already_running` (113.a.2.11 §5).
   */
  readonly localFailure?: () => NodeFailure
  /** The ssh executable and leading arguments of every remote node. */
  readonly ssh: ProcessCommand
  readonly clock: () => Date
  /** Receives each remote node's view when its state, failure or planned attempt time changes. */
  readonly onNodeStatus: (view: NodeView) => void
  /** Receives the history frames of every remote helper. Other frame kinds of a remote helper are not forwarded. */
  readonly onHelperEvent: (frame: HelperEventFrame) => void
  /** Overrides the production waits of every remote connection. Tests pass short values. */
  readonly timings?: RemoteNodeTimings
}

/**
 * The directory of nodes. Connections are built from the catalog when the directory is built; a node
 * added later gets its connection at once. Removing a node stops its connection before the call resolves.
 */
export class NodeDirectory {
  private readonly options: NodeDirectoryOptions
  private readonly localFailure: () => NodeFailure
  /** One connection per saved remote node, by node id. A removed node leaves this map before it disconnects. */
  private readonly connections: Map<string, RemoteNodeConnection> = new Map<string, RemoteNodeConnection>()

  constructor(options: NodeDirectoryOptions) {
    this.options = options
    this.localFailure = options.localFailure ?? ((): NodeFailure => LOCAL_HELPER_STOPPED_FAILURE)
    for (const row of options.catalog.list()) {
      this.connections.set(row.nodeId, this.buildConnection({ row }))
    }
  }

  /** Starts a connection for every saved node. A node that fails is retried by its own connection. */
  connectSavedNodes(): void {
    for (const connection of this.connections.values()) {
      connection.connect()
    }
  }

  /**
   * Returns the view of the local node. Its state follows the local helper: connected when the helper runs,
   * otherwise failed with the Reconnect message (§5.5).
   *
   * @returns {NodeView} The local node's view.
   */
  localView(): NodeView {
    const isHelperRunning: boolean = this.options.localStatus() === 'connected'
    return {
      nodeId: LOCAL_NODE_ID,
      kind: 'local',
      label: LOCAL_NODE_LABEL,
      target: null,
      state: isHelperRunning ? 'connected' : 'failed',
      failure: isHelperRunning ? null : this.localFailure(),
      nextAttemptAt: null,
      sessionsReadAt: null
    }
  }

  /**
   * Returns every node in sidebar order: the local node first, then the remote nodes by label, then by node id.
   *
   * @returns {NodeView[]} One view per node.
   */
  listNodes(): NodeView[] {
    const remoteViews: NodeView[] = this.remoteConnectionsInListOrder().map(
      (connection: RemoteNodeConnection): NodeView => connection.view()
    )
    return [this.localView(), ...remoteViews]
  }

  /**
   * Saves a new remote node and starts connecting to it. The connection publishes its first view, `connecting`,
   * through `onNodeStatus` before this call returns.
   *
   * @param {AddRemoteNodeInput} input - The address the user typed.
   * @returns {NodeView} The new node's view, in state `connecting`.
   * @throws {DesktopBridgeError} The errors of {@link RemoteNodeCatalog.add}; nothing is connected then.
   */
  addRemoteNode(input: AddRemoteNodeInput): NodeView {
    const row: RemoteNodeRow = this.options.catalog.add(input)
    const connection: RemoteNodeConnection = this.buildConnection({ row })
    this.connections.set(row.nodeId, connection)
    connection.connect()
    return connection.view()
  }

  /**
   * Forgets a remote node: deletes its row, then stops its connection. The node's `disconnected` view is
   * published before this call resolves, so the window drops the node after that view.
   *
   * @param {RemoteNodeReferenceInput} input - The node to remove.
   * @throws {DesktopBridgeError} `node_not_found` when no remote node has that id.
   */
  async removeRemoteNode({ nodeId }: RemoteNodeReferenceInput): Promise<void> {
    const connection: RemoteNodeConnection = this.connectionOf({ nodeId })
    this.options.catalog.remove({ nodeId })
    this.connections.delete(nodeId)
    await connection.disconnect()
  }

  /**
   * Connects a remote node now. Also the Retry action. Does nothing when the node is connecting or connected.
   *
   * @param {RemoteNodeReferenceInput} input - The node to connect.
   * @throws {DesktopBridgeError} `node_not_found` when no remote node has that id.
   */
  connectRemoteNode({ nodeId }: RemoteNodeReferenceInput): void {
    this.connectionOf({ nodeId }).connect()
  }

  /**
   * Disconnects a remote node and stops its automatic retries until it is connected again.
   *
   * @param {RemoteNodeReferenceInput} input - The node to disconnect.
   * @throws {DesktopBridgeError} `node_not_found` when no remote node has that id.
   */
  async disconnectRemoteNode({ nodeId }: RemoteNodeReferenceInput): Promise<void> {
    await this.connectionOf({ nodeId }).disconnect()
  }

  /**
   * Returns the helper that answers requests for a node.
   *
   * @param {{ nodeId: NodeId }} input - The node the request is for.
   * @returns {SloHelperProcess} The local helper, or the helper of the connected remote node.
   * @throws {DesktopBridgeError} `node_not_found` for an unknown node, `node_not_connected` for a remote node
   * that is not connected.
   */
  helperFor({ nodeId }: { readonly nodeId: NodeId }): SloHelperProcess {
    if (nodeId === LOCAL_NODE_ID) return this.options.localHelper()
    return this.connectionOf({ nodeId }).helper()
  }

  /**
   * Returns the sessions of every connected remote node, in node order. Synchronous: a node that is still
   * connecting or is slow contributes nothing and delays nothing.
   *
   * @returns {SidebarSession[]} Each session with its node's id and `hostedByThisDesktop: false`.
   */
  remoteSessions(): SidebarSession[] {
    return this.remoteConnectionsInListOrder().flatMap(
      (connection: RemoteNodeConnection): SidebarSession[] => connection.sessions()
    )
  }

  /**
   * Disconnects every remote node, in parallel. Resolves once every child has exited. Called on quit.
   * A failing node does not stop the others, so this never rejects.
   */
  async closeAll(): Promise<void> {
    const disconnects: Promise<void>[] = [...this.connections.values()].map(
      (connection: RemoteNodeConnection): Promise<void> => connection.disconnect()
    )
    await Promise.allSettled(disconnects)
  }

  private buildConnection({ row }: { readonly row: RemoteNodeRow }): RemoteNodeConnection {
    return new RemoteNodeConnection({
      node: row,
      ssh: this.options.ssh,
      clock: this.options.clock,
      onChange: (view: NodeView): void => {
        this.options.onNodeStatus(view)
      },
      // Sign-in runs on the local helper only (113.a.2.9 D8), so a remote helper's sign-in frame is not forwarded.
      onEvent: (frame: HelperEventFrame): void => {
        if (frame.kind === 'history') this.options.onHelperEvent(frame)
      },
      timings: this.options.timings
    })
  }

  private connectionOf({ nodeId }: { readonly nodeId: string }): RemoteNodeConnection {
    const connection: RemoteNodeConnection | undefined = this.connections.get(nodeId)
    if (connection === undefined) throw nodeNotFoundError()
    return connection
  }

  private remoteConnectionsInListOrder(): RemoteNodeConnection[] {
    return [...this.connections.values()].sort(compareByLabelThenNodeId)
  }
}

/**
 * Refuses a session action that names a remote node (113.a.2.9 §6, A16). An absent node id, or the local one, passes.
 *
 * @param {{ nodeId: NodeId | undefined }} input - The node id of the bridge input, if it had one.
 * @throws {DesktopBridgeError} `node_action_unsupported` when the node id names a remote node.
 */
export function ensureLocalNode({ nodeId }: { readonly nodeId: NodeId | undefined }): void {
  if (nodeId === undefined || nodeId === LOCAL_NODE_ID) return
  throw new DesktopBridgeError({ code: 'node_action_unsupported', message: NODE_ACTION_UNSUPPORTED_MESSAGE })
}

/** Sidebar order of remote nodes: label ignoring case and accents, then node id. */
function compareByLabelThenNodeId(left: RemoteNodeConnection, right: RemoteNodeConnection): number {
  const leftView: NodeView = left.view()
  const rightView: NodeView = right.view()
  return (
    leftView.label.localeCompare(rightView.label, undefined, { sensitivity: 'base' }) ||
    leftView.nodeId.localeCompare(rightView.nodeId)
  )
}
