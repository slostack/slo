import { randomUUID } from 'node:crypto'
import type { CatalogDatabase, RemoteNodeRow } from '../catalog/catalogDatabase'
import {
  AddRemoteNodeInputSchema,
  DesktopBridgeError,
  MAX_REMOTE_NODES,
  type AddRemoteNodeInput,
  type RemoteNodeReferenceInput
} from '../../shared/contract'

/** The same text `bridgeRequest.ts` answers for a payload that fails its schema. */
const INVALID_REQUEST_MESSAGE = 'The request does not match the bridge contract.'
const NODE_ALREADY_ADDED_MESSAGE = 'This node is already in the list.'
const NODE_LIMIT_REACHED_MESSAGE = `You can add at most ${MAX_REMOTE_NODES} remote nodes.`
const NODE_NOT_FOUND_MESSAGE = 'This node is not in the list.'

/** Inputs for {@link RemoteNodeCatalog}. */
export interface RemoteNodeCatalogOptions {
  readonly database: CatalogDatabase
  /** Supplies `createdAt` for a new node. */
  readonly clock: () => Date
  /** Supplies the id of a new node. Defaults to a random UUID. */
  readonly newNodeId?: () => string
}

/**
 * Owns the saved remote nodes: validates a new address, enforces the node limit and the
 * one-target-once rule, and removes nodes. The database only stores rows.
 *
 * Every method is synchronous, so the count in `add` and the insert that follows cannot interleave
 * with another `add` in the Electron main process.
 */
export class RemoteNodeCatalog {
  private readonly database: CatalogDatabase
  private readonly clock: () => Date
  private readonly newNodeId: () => string

  constructor({ database, clock, newNodeId = randomUUID }: RemoteNodeCatalogOptions) {
    this.database = database
    this.clock = clock
    this.newNodeId = newNodeId
  }

  /**
   * Return the saved remote nodes in stored order: `createdAt`, then `nodeId`.
   *
   * @returns {RemoteNodeRow[]} Every saved node. Empty when none is saved.
   */
  list(): RemoteNodeRow[] {
    return this.database.listRemoteNodeRows()
  }

  /**
   * Validate an address and save it as a new remote node. Callers do not check the limit or the duplicate rule first.
   *
   * The label is trimmed by the schema before it is stored. Nothing is written when any check fails.
   *
   * @param {AddRemoteNodeInput} input - The address the user typed. Re-validated here, so a payload
   * that skipped the form is refused too.
   * @returns {RemoteNodeRow} The saved node, with its new `nodeId` and `createdAt`.
   * @throws {DesktopBridgeError} `invalid_request` when the input fails `AddRemoteNodeInputSchema`,
   * `node_limit_reached` when `MAX_REMOTE_NODES` nodes are already saved, and `node_already_added` when
   * another node has the same host (case-insensitive), port and user.
   */
  add(input: AddRemoteNodeInput): RemoteNodeRow {
    const addRemoteNodeInput: AddRemoteNodeInput = parseAddRemoteNodeInput({ input })
    this.ensureBelowRemoteNodeLimit()
    const remoteNodeRow: RemoteNodeRow = this.buildRemoteNodeRow({ input: addRemoteNodeInput })
    const insertOutcome: 'inserted' | 'duplicate' = this.database.insertRemoteNodeRow(remoteNodeRow)
    if (insertOutcome === 'duplicate') {
      throw new DesktopBridgeError({ code: 'node_already_added', message: NODE_ALREADY_ADDED_MESSAGE })
    }
    return remoteNodeRow
  }

  /**
   * Forget a saved remote node. Nothing on the remote machine changes.
   *
   * @param {RemoteNodeReferenceInput} input - Id of the node to forget.
   * @throws {DesktopBridgeError} `node_not_found` when no saved node has that id.
   */
  remove({ nodeId }: RemoteNodeReferenceInput): void {
    const wasDeleted: boolean = this.database.deleteRemoteNodeRow({ nodeId })
    if (!wasDeleted) throw nodeNotFoundError()
  }

  /**
   * Throw when the saved nodes already fill the limit. Passing the check means the next node may be saved.
   *
   * @throws {DesktopBridgeError} `node_limit_reached` when `MAX_REMOTE_NODES` nodes are saved.
   */
  private ensureBelowRemoteNodeLimit(): void {
    if (this.database.countRemoteNodeRows() < MAX_REMOTE_NODES) return
    throw new DesktopBridgeError({ code: 'node_limit_reached', message: NODE_LIMIT_REACHED_MESSAGE })
  }

  /**
   * Assemble the row for a new node. The id and the creation time come from the injected sources.
   *
   * @param {{ input: AddRemoteNodeInput }} options - A validated address.
   * @returns {RemoteNodeRow} A row that is not stored yet.
   */
  private buildRemoteNodeRow({ input }: { input: AddRemoteNodeInput }): RemoteNodeRow {
    return {
      nodeId: this.newNodeId(),
      label: input.label,
      sshHost: input.sshHost,
      sshPort: input.sshPort,
      sshUser: input.sshUser,
      identityFile: input.identityFile,
      sloPath: input.sloPath,
      createdAt: this.clock().toISOString()
    }
  }
}

/**
 * Build the error for a node id that names no saved node. The catalog owns the saved nodes, so it owns
 * this wording (113.a.2.9 §11.2); the node directory throws the same error for a request it cannot route.
 *
 * @returns {DesktopBridgeError} `node_not_found` with the fixed message.
 */
export function nodeNotFoundError(): DesktopBridgeError {
  return new DesktopBridgeError({ code: 'node_not_found', message: NODE_NOT_FOUND_MESSAGE })
}

/**
 * Parse the renderer's address with the shared schema. Returns the parsed value, which has the label trimmed.
 *
 * @throws {DesktopBridgeError} `invalid_request` when the input fails `AddRemoteNodeInputSchema`.
 */
function parseAddRemoteNodeInput({ input }: { input: AddRemoteNodeInput }): AddRemoteNodeInput {
  const parsed = AddRemoteNodeInputSchema.safeParse(input)
  if (!parsed.success) {
    throw new DesktopBridgeError({ code: 'invalid_request', message: INVALID_REQUEST_MESSAGE })
  }
  return parsed.data
}
