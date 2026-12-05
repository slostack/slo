import type { AddRemoteNodeInput, NodeView, RemoteNodeReferenceInput, SidebarSession } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { AddNodePanel } from '../nodes/addNodeForm'
import { buildNodeHeader, isNodeActionControl, type NodeActionControl } from '../sidebar/nodeSection'
import type { SettingsNode, SettingsSection } from './settingsSection'

/**
 * The node operations the Remote nodes section asks of their one owner, `DesktopApp`, which keeps the node roster,
 * the follows and the selection consistent with each change (113.a.2.9 §7.1, §7.2).
 */
export interface RemoteNodeActions {
  /** Adds a node. Rejects with the helper's refusal, which the add-node panel shows in its form. */
  readonly addRemoteNode: (input: AddRemoteNodeInput) => Promise<void>
  /** Connect, or Retry after a failure. Reports its own failure, so it never rejects; the node's status event shows the result. */
  readonly connectRemoteNode: (input: RemoteNodeReferenceInput) => Promise<void>
  /** Disconnect. Reports its own failure, so it never rejects. */
  readonly disconnectRemoteNode: (input: RemoteNodeReferenceInput) => Promise<void>
  /** Remove: the node leaves the roster and a selection on it is cleared. Reports its own failure, so it never rejects. */
  readonly removeRemoteNode: (input: RemoteNodeReferenceInput) => Promise<void>
}

/** The node list as `DesktopApp` keeps it, pushed on every change so the section never reads it itself. */
export interface RemoteNodesState {
  readonly nodes: readonly NodeView[]
  /** Every listed session; a connected node's header counts its own. */
  readonly sessions: readonly SidebarSession[]
}

/**
 * The Remote nodes section of the Settings page (114.b.S): every SSH node with its state, failure and actions
 * (113.a.2.9 §7.1), and **Add remote node** (§7.2). It replaces the sidebar's node actions and Add button.
 *
 * Pure view over the roster: it draws what {@link showRemoteNodes} tells it and reports each choice to
 * {@link RemoteNodeActions}. It owns the add-node panel's form, not what adding a node does.
 */
export class RemoteSection implements SettingsSection {
  readonly element: HTMLElement
  private readonly addNodePanel: AddNodePanel
  /** One bridge-facing call per node action of `nodeSection.ts`, so a new action cannot go unhandled. */
  private readonly nodeActionHandlers: Readonly<Record<NodeActionControl, (input: RemoteNodeReferenceInput) => Promise<void>>>
  private readonly nodeList: HTMLElement = buildElement({ tagName: 'div', className: 'settings-remote__list' })
  /** The state last drawn, so a refresh that changed nothing keeps focus and hover. */
  private renderedSignature: string | null = null

  /**
   * Builds the section empty; {@link showRemoteNodes} fills it.
   *
   * @param {object} options - The section's owner.
   * @param {RemoteNodeActions} options.actions - The owner every add and node action is reported to.
   */
  constructor({ actions }: { readonly actions: RemoteNodeActions }) {
    this.addNodePanel = new AddNodePanel({ onSubmit: (input: AddRemoteNodeInput): Promise<void> => actions.addRemoteNode(input) })
    this.nodeActionHandlers = {
      'node-connect': actions.connectRemoteNode,
      'node-disconnect': actions.disconnectRemoteNode,
      'node-remove': actions.removeRemoteNode
    }
    const addButton: HTMLButtonElement = buildElement({
      tagName: 'button',
      className: 'btn btn--primary',
      text: 'Add remote node',
      attributes: { type: 'button', 'data-remote-action': 'add' }
    })
    addButton.addEventListener('click', (): void => this.addNodePanel.open())
    this.element = buildElement({
      tagName: 'section',
      className: 'settings-panel',
      attributes: { 'aria-label': 'Remote nodes' },
      children: [
        buildElement({ tagName: 'header', className: 'settings-panel__head', children: [buildElement({ tagName: 'h2', className: 'settings-heading', text: 'Remote nodes' }), addButton] }),
        buildElement({ tagName: 'p', className: 'settings-intro', text: 'Machines Slo reaches over SSH. Their sessions show in the sidebar while they are connected.' }),
        this.addNodePanel.element,
        this.nodeList
      ]
    })
    this.nodeList.addEventListener('click', (event: MouseEvent): void => this.runClickedNodeAction({ event }))
    this.showRemoteNodes({ nodes: [], sessions: [] })
  }

  /** The roster is pushed by {@link showRemoteNodes}; remote nodes do not depend on the chosen node. */
  async showNode(_options: { readonly node: SettingsNode }): Promise<void> {
    return undefined
  }

  /** Draws every SSH node of the roster with its actions; does nothing when the remote part of the roster is unchanged. */
  showRemoteNodes({ nodes, sessions }: RemoteNodesState): void {
    const remoteNodes: readonly NodeView[] = nodes.filter((node: NodeView): boolean => node.kind === 'ssh')
    const remoteNodeIds: ReadonlySet<string> = new Set(remoteNodes.map((node: NodeView): string => node.nodeId))
    const remoteSessions: readonly SidebarSession[] = sessions.filter((session: SidebarSession): boolean => remoteNodeIds.has(session.nodeId))
    const signature: string = JSON.stringify({ remoteNodes, remoteSessions })
    if (signature === this.renderedSignature) return
    this.renderedSignature = signature
    this.nodeList.replaceChildren(...buildRemoteNodeHeaders({ remoteNodes, remoteSessions }))
  }

  private runClickedNodeAction({ event }: { readonly event: MouseEvent }): void {
    const target: Element | null = event.target instanceof Element ? event.target : null
    const button: HTMLElement | null = target?.closest<HTMLElement>('button[data-control]') ?? null
    const control: string | undefined = button?.dataset.control
    const nodeId: string | undefined = button?.dataset.nodeId
    if (!isNodeActionControl(control) || nodeId === undefined) return
    void this.nodeActionHandlers[control]({ nodeId })
  }
}

/** The header of each remote node, with the sessions it lists, or the empty note when there is none. */
function buildRemoteNodeHeaders({
  remoteNodes,
  remoteSessions
}: {
  readonly remoteNodes: readonly NodeView[]
  readonly remoteSessions: readonly SidebarSession[]
}): HTMLElement[] {
  if (remoteNodes.length === 0) return [buildElement({ tagName: 'p', className: 'settings-intro', text: 'No remote nodes yet.' })]
  return remoteNodes.map(
    (node: NodeView): HTMLElement =>
      buildNodeHeader({ node, sessions: remoteSessions.filter((session: SidebarSession): boolean => session.nodeId === node.nodeId) })
  )
}
