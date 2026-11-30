import {
  LOCAL_NODE_ID,
  SIDEBAR_WIDTH_DEFAULT_PX,
  clampSidebarWidthPx,
  type LocalSessionSummary,
  type NodeView,
  type RemoteNodeReferenceInput,
  type SessionActivity,
  type SessionRef,
  type SessionRole,
  type SidebarSession
} from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import { isSameSessionRef, sessionKeyOf } from '../nodes/sessionRef'
import { buildNodeHeader } from './nodeSection'
import { buildSessionForest, listAncestorSessionIds, listVisibleSessionTreeNodes, type SessionTreeNode } from './sessionTree'
import { isTreeNodeExpandedByDefault, listVisibleSessionForest } from './sessionVisibility'

/**
 * The sidebar tree (113.a.2.1 §7.2, 113.a.2.9 §7.1): one section per node, then that node's project
 * groups and session rows. A row's child sessions nest under it (113.a.2.12 §4). It keeps the 113.a.2.3 and
 * 113.a.2.4 controls (a state label per row, **Hide** on local stopped rows, the **Show hidden** list,
 * **New session**, the resizer) and adds the node actions and **Add remote node**.
 *
 * Pure view: `DesktopApp` owns the data and every decision and passes the state in. The view only
 * reports what the user asked for, through the callbacks in `SessionSidebarOptions`.
 */

export interface SessionSidebarOptions {
  /** A row was chosen. The reference names the session's node, so the same id on two nodes is two rows. */
  readonly onSelect: (input: SessionRef) => void
  /** **Hide** on a local stopped row. Remote rows have no Hide control. */
  readonly onHide: (input: SessionRef) => void
  readonly onRestoreHidden: (input: { readonly sessionId: string }) => void
  readonly onToggleHidden: () => void
  readonly onNewSession: () => void
  /** Opens the provider sign-in dialog (113.a.2.8 A1). */
  readonly onOpenProviders: () => void
  /** Opens the add-remote-node panel (113.a.2.9 §7.2). */
  readonly onAddNode: () => void
  readonly onConnectNode: (input: RemoteNodeReferenceInput) => void
  readonly onDisconnectNode: (input: RemoteNodeReferenceInput) => void
  readonly onRemoveNode: (input: RemoteNodeReferenceInput) => void
  /** Fired once per drag, on pointer release. Width changes during the drag do not call it. */
  readonly onResizeEnd: (input: { readonly widthPx: number }) => void
}

export interface SessionSidebarState {
  /** Every node in list order: the local node first, then remote nodes by label (113.a.2.9 §7.1). */
  readonly nodes: readonly NodeView[]
  readonly sessions: readonly SidebarSession[]
  readonly selectedSession: SessionRef | null
  /** Shown above the local node's list when the last refresh failed. The previous list stays visible. */
  readonly errorMessage: string | null
  readonly isStartingSession: boolean
  readonly showHidden: boolean
  /** Read only while `showHidden` is true. */
  readonly hiddenSessions: readonly LocalSessionSummary[]
}

interface ProjectGroup {
  readonly projectPath: string
  readonly projectName: string
  /** The roots whose own session lives in this project. Their children draw under them, whatever their project. */
  readonly roots: readonly SessionTreeNode[]
}

/** What the rows of one node need to know about the selection. */
interface NodeSelection {
  readonly selectedSession: SessionRef | null
  /** The ancestors of the selected session on this node. Empty when the selection is a root or on another node. */
  readonly ancestorSessionIds: ReadonlySet<string>
}

interface ResizeGesture {
  readonly pointerId: number
  readonly startClientX: number
  readonly startWidthPx: number
  latestWidthPx: number
}

/** The local node as the sidebar draws it before the node list has arrived: connected, like the local helper at startup. */
const CONNECTED_LOCAL_NODE: NodeView = {
  nodeId: LOCAL_NODE_ID,
  kind: 'local',
  label: 'Local',
  target: null,
  state: 'connected',
  failure: null,
  nextAttemptAt: null,
  sessionsReadAt: null
}

const ACTIVITY_GLYPH_CLASS: Record<SessionActivity, string> = {
  working: 'st--working',
  idle: 'st--idle',
  unknown: 'st--unknown'
}
/** A stopped session is not running, so its glyph is the neutral hollow circle whatever its activity. */
const STOPPED_GLYPH_CLASS: string = 'st--idle'

/** The muted role tag of a row (113.a.2.12 §4). A primary session has none. */
const ROLE_TAG_TEXT: Readonly<Partial<Record<SessionRole, string>>> = { headless: 'headless', sub_agent: 'sub-agent' }
/** Characters of a parent id shown in the orphan hint. Same cut as the helper's `short_id` (113.a.2.7). */
const SHORT_ID_LENGTH: number = 8
/** The deepest indent step. Rows deeper than this keep this indent, so the text column keeps its room (113.a.2.12 §4). */
const MAX_INDENT_DEPTH: number = 5
/** Marks a collapsed parent row that hides the selected session, so the selection stays findable (113.a.2.12 §4). */
const HOLDS_SELECTION_CLASS: string = 'session-row--holds-selection'

/** The row label: `stopped`, or the availability with the activity word when the activity is known. */
export function describeSessionState({ session }: { readonly session: LocalSessionSummary }): string {
  if (session.availability === 'stopped') return 'stopped'
  if (session.activity === 'unknown') return session.availability
  return `${session.availability} · ${session.activity}`
}

/**
 * The brand's class names. macOS draws the traffic lights over the top-left corner, so the brand moves right of them.
 * The bridge has no platform field, so the user agent identifies macOS (Electron keeps the `Macintosh` token).
 */
function brandClassName({ userAgent }: { readonly userAgent: string }): string {
  return /\bMacintosh\b/.test(userAgent) ? 'slo-brand slo-brand--window-controls-inset' : 'slo-brand'
}

export class SessionSidebar {
  readonly element: HTMLElement
  private readonly options: SessionSidebarOptions
  private readonly scrollElement: HTMLElement
  private readonly newSessionButton: HTMLButtonElement
  private readonly providersButton: HTMLButtonElement
  private readonly addNodeButton: HTMLButtonElement
  private readonly showHiddenButton: HTMLButtonElement
  private readonly hideFinishedSubAgentsButton: HTMLButtonElement
  private readonly resizerElement: HTMLElement
  /** Collapse state survives re-renders. Keys follow `nodeCollapseKeyOf` and `projectCollapseKeyOf`. */
  private readonly collapsedKeys: Set<string> = new Set()
  /**
   * The user's expand or collapse choice for a parent row, by `sessionKeyOf`. A choice overrides the default rule
   * (`isTreeNodeExpandedByDefault`) for the window's life. Not persisted (113.a.2.12 §4).
   */
  private readonly treeExpansionBySessionKey: Map<string, boolean> = new Map()
  /** True when finished sub-agents are hidden. Off by default, so every session shows. Kept for the window's life, not persisted. */
  private hideFinishedSubAgents: boolean = false
  /** The selection whose ancestors were last expanded, by `sessionKeyOf`. A refresh with the same selection expands nothing. */
  private revealedSelectionKey: string | null = null
  private renderedSignature: string | null = null
  private renderedState: SessionSidebarState | null = null
  private currentWidthPx: number = SIDEBAR_WIDTH_DEFAULT_PX
  private resizeGesture: ResizeGesture | null = null

  constructor(options: SessionSidebarOptions) {
    this.options = options
    this.newSessionButton = buildElement({
      tagName: 'button',
      className: 'btn btn--primary',
      attributes: { type: 'button', 'data-control': 'new-session' },
      text: 'New session'
    })
    this.scrollElement = buildElement({
      tagName: 'nav',
      className: 'side-scroll',
      attributes: { 'aria-label': 'Sessions by node' }
    })
    this.providersButton = buildElement({
      tagName: 'button',
      className: 'btn btn--ghost',
      attributes: { type: 'button', 'data-control': 'providers' },
      text: 'Providers'
    })
    this.addNodeButton = buildElement({
      tagName: 'button',
      className: 'btn btn--ghost',
      attributes: { type: 'button', 'data-control': 'add-node' },
      text: 'Add remote node'
    })
    this.showHiddenButton = buildElement({
      tagName: 'button',
      className: 'btn btn--ghost',
      attributes: { type: 'button', 'data-control': 'toggle-hidden', 'aria-pressed': 'false' },
      text: 'Show hidden'
    })
    this.hideFinishedSubAgentsButton = buildElement({
      tagName: 'button',
      className: 'btn btn--ghost',
      attributes: { type: 'button', 'data-control': 'toggle-finished-sub-agents', 'aria-pressed': 'false' },
      text: 'Hide finished sub-agents'
    })
    this.resizerElement = buildElement({
      tagName: 'div',
      className: 'resizer',
      attributes: { 'aria-hidden': 'true' }
    })
    this.element = buildElement({
      tagName: 'aside',
      className: 'sidebar',
      attributes: { 'aria-label': 'Sessions' },
      children: [
        buildElement({
          tagName: 'div',
          className: 'side-top drag',
          children: [
            buildElement({
              tagName: 'div',
              className: brandClassName({ userAgent: navigator.userAgent }),
              attributes: { 'aria-label': 'Slo' },
              children: [
                buildElement({
                  tagName: 'img',
                  className: 'slo-brand__mark',
                  attributes: { src: '/slo-mark.svg', alt: 'Slo' }
                }),
                buildElement({ tagName: 'span', className: 'slo-brand__wordmark', text: 'slo' })
              ]
            }),
            this.newSessionButton
          ]
        }),
        this.scrollElement,
        buildElement({
          tagName: 'div',
          className: 'side-foot',
          children: [this.providersButton, this.addNodeButton, this.showHiddenButton, this.hideFinishedSubAgentsButton]
        }),
        this.resizerElement
      ]
    })
    this.element.addEventListener('click', (event: Event): void => this.handleClick({ event }))
    this.element.addEventListener('toggle', (event: Event): void => this.rememberCollapseState({ event }), true)
    this.resizerElement.addEventListener('pointerdown', (event: PointerEvent): void => this.startResize({ event }))
    this.resizerElement.addEventListener('pointermove', (event: PointerEvent): void => this.moveResize({ event }))
    this.resizerElement.addEventListener('pointerup', (event: PointerEvent): void => this.endResize({ event }))
    this.resizerElement.addEventListener('pointercancel', (event: PointerEvent): void => this.endResize({ event }))
  }

  /**
   * Rebuilds the tree only when the input changed, so a 5 s refresh does not reset hover. Keyboard
   * focus on a row control is moved back to the rebuilt control for the same session and node.
   */
  render(state: SessionSidebarState): void {
    const signature: string = JSON.stringify(state)
    if (signature === this.renderedSignature) return
    this.renderedSignature = signature
    this.renderedState = state
    this.revealNewSelection({ state })
    this.drawNodeSections({ state })
    this.newSessionButton.disabled = state.isStartingSession
    this.newSessionButton.textContent = state.isStartingSession ? 'Starting…' : 'New session'
    this.showHiddenButton.setAttribute('aria-pressed', String(state.showHidden))
    this.showHiddenButton.classList.toggle('is-on', state.showHidden)
  }

  /**
   * Flips the finished sub-agent filter and draws the list again. The button keeps its label and shows the state
   * through `aria-pressed`, as **Show hidden** does.
   */
  private toggleHideFinishedSubAgents(): void {
    this.hideFinishedSubAgents = !this.hideFinishedSubAgents
    this.hideFinishedSubAgentsButton.setAttribute('aria-pressed', String(this.hideFinishedSubAgents))
    this.hideFinishedSubAgentsButton.classList.toggle('is-on', this.hideFinishedSubAgents)
    if (this.renderedState !== null) this.drawNodeSections({ state: this.renderedState })
  }

  /** Replaces the node sections and keeps keyboard focus on the control it had, when that control still exists. */
  private drawNodeSections({ state }: { readonly state: SessionSidebarState }): void {
    const focusedControl: string | null = this.focusedScrollControl()
    this.scrollElement.replaceChildren(...this.buildNodeSections({ state }))
    this.restoreScrollFocus({ control: focusedControl })
  }

  /**
   * Expands every ancestor of a newly selected session, so its row shows however it was selected: a click,
   * a restored selection or a notification (113.a.2.12 §4). It runs once per selection: it drops the user's
   * earlier choice for each ancestor, so the default rule expands them. A parent the user collapses afterwards
   * stays collapsed, and its row marks the hidden selection.
   */
  private revealNewSelection({ state }: { readonly state: SessionSidebarState }): void {
    const selectedSession: SessionRef | null = state.selectedSession
    const selectionKey: string | null = selectedSession === null ? null : sessionKeyOf(selectedSession)
    if (selectionKey === this.revealedSelectionKey) return
    this.revealedSelectionKey = selectionKey
    if (selectedSession === null) return
    const nodeSessions: SidebarSession[] = sessionsOfNode({ sessions: state.sessions, nodeId: selectedSession.nodeId })
    const selection: NodeSelection = selectionOnNode({
      nodeId: selectedSession.nodeId,
      roots: buildSessionForest({ sessions: nodeSessions }),
      selectedSession
    })
    for (const sessionId of selection.ancestorSessionIds) {
      this.treeExpansionBySessionKey.delete(sessionKeyOf({ nodeId: selectedSession.nodeId, sessionId }))
    }
  }

  /** Records the opposite of what the parent row shows, then draws the list again from the last state. */
  private toggleChildren({
    nodeId,
    sessionId,
    isExpanded
  }: {
    readonly nodeId: string
    readonly sessionId: string
    readonly isExpanded: boolean
  }): void {
    this.treeExpansionBySessionKey.set(sessionKeyOf({ nodeId, sessionId }), !isExpanded)
    if (this.renderedState !== null) this.drawNodeSections({ state: this.renderedState })
  }

  /** Applies a sidebar width to the app grid. Called from preferences on start and during a drag. */
  setWidthPx({ widthPx }: { readonly widthPx: number }): void {
    this.currentWidthPx = clampSidebarWidthPx({ widthPx })
    this.element.ownerDocument.documentElement.style.setProperty('--sidebar-w', `${this.currentWidthPx}px`)
  }

  private focusedScrollControl(): string | null {
    const focused: Element | null = this.element.ownerDocument.activeElement
    if (!(focused instanceof HTMLButtonElement) || !this.scrollElement.contains(focused)) return null
    return controlKeyOf({ button: focused })
  }

  private restoreScrollFocus({ control }: { readonly control: string | null }): void {
    if (control === null) return
    const button: HTMLButtonElement | undefined = [
      ...this.scrollElement.querySelectorAll<HTMLButtonElement>('button[data-control]')
    ].find((candidate: HTMLButtonElement): boolean => controlKeyOf({ button: candidate }) === control)
    button?.focus()
  }

  private handleClick({ event }: { readonly event: Event }): void {
    const target: EventTarget | null = event.target
    if (!(target instanceof Element)) return
    const button: HTMLButtonElement | null = target.closest<HTMLButtonElement>('button[data-control]')
    if (button === null) return
    const nodeId: string | undefined = button.dataset.nodeId
    const sessionId: string | undefined = button.dataset.sessionId
    switch (button.dataset.control) {
      case 'session':
        if (nodeId !== undefined && sessionId !== undefined) this.options.onSelect({ nodeId, sessionId })
        return
      case 'toggle-children':
        if (nodeId !== undefined && sessionId !== undefined) {
          this.toggleChildren({ nodeId, sessionId, isExpanded: button.getAttribute('aria-expanded') === 'true' })
        }
        return
      case 'hide':
        if (nodeId !== undefined && sessionId !== undefined) this.options.onHide({ nodeId, sessionId })
        return
      case 'restore':
        if (sessionId !== undefined) this.options.onRestoreHidden({ sessionId })
        return
      case 'node-connect':
        if (nodeId !== undefined) this.options.onConnectNode({ nodeId })
        return
      case 'node-disconnect':
        if (nodeId !== undefined) this.options.onDisconnectNode({ nodeId })
        return
      case 'node-remove':
        if (nodeId !== undefined) this.options.onRemoveNode({ nodeId })
        return
      case 'toggle-hidden':
        this.options.onToggleHidden()
        return
      case 'toggle-finished-sub-agents':
        this.toggleHideFinishedSubAgents()
        return
      case 'new-session':
        this.options.onNewSession()
        return
      case 'providers':
        this.options.onOpenProviders()
        return
      case 'add-node':
        this.options.onAddNode()
        return
      default:
        return
    }
  }

  private rememberCollapseState({ event }: { readonly event: Event }): void {
    const target: EventTarget | null = event.target
    if (!(target instanceof HTMLDetailsElement)) return
    const collapseKey: string | undefined = target.dataset.collapseKey
    if (collapseKey === undefined) return
    if (target.open) this.collapsedKeys.delete(collapseKey)
    else this.collapsedKeys.add(collapseKey)
  }

  /**
   * One section per node, in list order. The **Show hidden** list follows the local node, as it always did.
   * Without a local view yet, the local section still shows, drawn from a connected local view.
   */
  private buildNodeSections({ state }: { readonly state: SessionSidebarState }): HTMLElement[] {
    return nodesToDraw({ nodes: state.nodes }).flatMap((node: NodeView): HTMLElement[] => {
      const section: HTMLElement = this.buildNodeSection({ node, state })
      const isLocal: boolean = node.nodeId === LOCAL_NODE_ID
      return isLocal && state.showHidden ? [section, this.buildHiddenSection({ state })] : [section]
    })
  }

  /** A `details` section: a disclosure row, the node header (its own state, actions and failure), then the node's body. */
  private buildNodeSection({ node, state }: { readonly node: NodeView; readonly state: SessionSidebarState }): HTMLElement {
    const sessions: SidebarSession[] = sessionsOfNode({ sessions: state.sessions, nodeId: node.nodeId })
    return buildElement({
      tagName: 'details',
      className: 'node',
      attributes: this.disclosureAttributes({ collapseKey: nodeCollapseKeyOf({ node }) }),
      children: [
        // The disclosure is a separate element: the header holds buttons, and a button inside a summary is fragile (113.a.2.9 §7.1).
        buildElement({ tagName: 'summary', className: 'node-disclosure', attributes: { 'aria-label': node.label } }),
        buildNodeHeader({ node, sessions }),
        ...this.buildNodeBody({ node, sessions, state })
      ]
    })
  }

  /**
   * What a node lists under its header. A remote node that is not connected lists nothing: its header
   * says why. The local node lists its refresh error, its empty state and its project groups.
   */
  private buildNodeBody({
    node,
    sessions,
    state
  }: {
    readonly node: NodeView
    readonly sessions: readonly SidebarSession[]
    readonly state: SessionSidebarState
  }): Node[] {
    if (node.nodeId === LOCAL_NODE_ID) return this.buildLocalBody({ sessions, state })
    if (node.state !== 'connected') return []
    if (sessions.length === 0) return [buildElement({ tagName: 'p', className: 'side-empty', text: 'No sessions on this node.' })]
    return this.buildProjectNodes({ nodeId: node.nodeId, sessions, selectedSession: state.selectedSession })
  }

  private buildLocalBody({ sessions, state }: { readonly sessions: readonly SidebarSession[]; readonly state: SessionSidebarState }): Node[] {
    const bodyNodes: Node[] = []
    if (state.errorMessage !== null) {
      bodyNodes.push(buildElement({ tagName: 'p', className: 'side-error', text: `Could not refresh sessions: ${state.errorMessage}` }))
    }
    if (sessions.length === 0) bodyNodes.push(buildEmptyState())
    return [...bodyNodes, ...this.buildProjectNodes({ nodeId: LOCAL_NODE_ID, sessions, selectedSession: state.selectedSession })]
  }

  private buildProjectNodes({
    nodeId,
    sessions,
    selectedSession
  }: {
    readonly nodeId: string
    readonly sessions: readonly SidebarSession[]
    readonly selectedSession: SessionRef | null
  }): HTMLElement[] {
    const selectedSessionId: string | null = selectedSession?.nodeId === nodeId ? selectedSession.sessionId : null
    const roots: readonly SessionTreeNode[] = listVisibleSessionForest({
      roots: buildSessionForest({ sessions }),
      hideFinishedSubAgents: this.hideFinishedSubAgents,
      selectedSessionId
    })
    const selection: NodeSelection = selectionOnNode({ nodeId, roots, selectedSession })
    return groupRootsByProject({ roots }).map(
      (group: ProjectGroup): HTMLElement => this.buildProjectNode({ nodeId, group, selection })
    )
  }

  private buildProjectNode({
    nodeId,
    group,
    selection
  }: {
    readonly nodeId: string
    readonly group: ProjectGroup
    readonly selection: NodeSelection
  }): HTMLElement {
    return buildElement({
      tagName: 'details',
      className: 'project',
      attributes: this.disclosureAttributes({ collapseKey: projectCollapseKeyOf({ nodeId, projectPath: group.projectPath }) }),
      children: [
        buildElement({
          tagName: 'summary',
          className: 'project__head',
          attributes: { title: group.projectPath },
          children: [buildElement({ tagName: 'span', className: 'project__name', text: group.projectName })]
        }),
        buildElement({
          tagName: 'ul',
          className: 'sessions',
          children: this.buildSessionRows({ roots: group.roots, selection })
        })
      ]
    })
  }

  /**
   * The visible rows of a project group, depth first. A collapsed parent keeps its own row and hides its
   * descendants (113.a.2.12 §4).
   */
  private buildSessionRows({
    roots,
    selection
  }: {
    readonly roots: readonly SessionTreeNode[]
    readonly selection: NodeSelection
  }): HTMLElement[] {
    return listVisibleSessionTreeNodes({
      roots,
      isExpanded: ({ node }: { readonly node: SessionTreeNode }): boolean => this.isTreeNodeExpanded({ node, selection })
    }).map((node: SessionTreeNode): HTMLElement => this.buildSessionRow({ node, selection }))
  }

  /**
   * Tells whether a parent row shows its children. The user's choice wins. Without one, the default rule applies:
   * expanded when the selection is on its path or a descendant is in progress (isTreeNodeExpandedByDefault).
   */
  private isTreeNodeExpanded({ node, selection }: { readonly node: SessionTreeNode; readonly selection: NodeSelection }): boolean {
    const explicitChoice: boolean | undefined = this.treeExpansionBySessionKey.get(sessionKeyOf(node.session))
    if (explicitChoice !== undefined) return explicitChoice
    return isTreeNodeExpandedByDefault({
      node,
      holdsSelection: selection.ancestorSessionIds.has(node.session.sessionId)
    })
  }

  /**
   * A row is a selectable button plus, on local stopped rows only, the **Hide** button in `.row-actions`.
   * A remote stopped row cannot be resumed here, so it has no Hide control either (113.a.2.9 §2.2).
   * A parent row also gets its disclosure toggle. The toggle follows the button in the DOM, so it paints on top.
   * Only visible rows are built, so a collapsed ancestor of the selection is the row that hides it, and it is marked.
   */
  private buildSessionRow({ node, selection }: { readonly node: SessionTreeNode; readonly selection: NodeSelection }): HTMLElement {
    const session: SidebarSession = node.session
    const isExpanded: boolean = this.isTreeNodeExpanded({ node, selection })
    const holdsHiddenSelection: boolean = !isExpanded && selection.ancestorSessionIds.has(session.sessionId)
    const isSelected: boolean = isSameSessionRef({ left: selection.selectedSession, right: session })
    const rowNodes: Node[] = [this.buildSessionButton({ node, isSelected })]
    if (node.children.length > 0) rowNodes.push(this.buildTreeToggle({ node, isExpanded, holdsHiddenSelection }))
    if (session.availability === 'stopped' && session.nodeId === LOCAL_NODE_ID) {
      rowNodes.push(buildElement({ tagName: 'span', className: 'row-actions', children: [this.buildHideButton({ session })] }))
    }
    return buildElement({
      tagName: 'li',
      className: rowClassNameOf({ depth: node.depth, holdsHiddenSelection }),
      attributes: { 'data-availability': session.availability },
      children: rowNodes
    })
  }

  /** The selectable button of a row: the state glyph, the label, the short id with its tags, and the status chip. */
  private buildSessionButton({ node, isSelected }: { readonly node: SessionTreeNode; readonly isSelected: boolean }): HTMLButtonElement {
    const session: SidebarSession = node.session
    const buttonAttributes: Record<string, string> = {
      type: 'button',
      'data-control': 'session',
      'data-node-id': session.nodeId,
      'data-session-id': session.sessionId,
      'data-status': session.activity,
      title: session.sessionId
    }
    if (isSelected) buttonAttributes['aria-current'] = 'true'
    return buildElement({
      tagName: 'button',
      className: 'session',
      attributes: buttonAttributes,
      children: [
        buildElement({
          tagName: 'span',
          className: `st ${glyphClassOf({ session })}`,
          attributes: { 'aria-hidden': 'true' }
        }),
        buildElement({
          tagName: 'span',
          className: 'session__text',
          children: [
            buildElement({ tagName: 'span', className: 'session__title', text: session.label }),
            buildElement({
              tagName: 'span',
              className: 'session__meta',
              children: [
                buildElement({ tagName: 'span', className: 'session__id', text: session.shortId }),
                ...rowTagsOf({ node }),
                ...hiddenChildHintOf({ node })
              ]
            })
          ]
        }),
        buildElement({ tagName: 'span', className: 'session__state', text: describeSessionState({ session }) })
      ]
    })
  }

  /**
   * `▾ N` while a parent's children show and `▸ N` while they are hidden. N counts the direct children.
   * The accessible name says the action, the count and, on a collapsed row that hides the selection, that it does.
   */
  private buildTreeToggle({
    node,
    isExpanded,
    holdsHiddenSelection
  }: {
    readonly node: SessionTreeNode
    readonly isExpanded: boolean
    readonly holdsHiddenSelection: boolean
  }): HTMLButtonElement {
    const session: SidebarSession = node.session
    return buildElement({
      tagName: 'button',
      className: 'tree-toggle',
      attributes: {
        type: 'button',
        'data-control': 'toggle-children',
        'data-node-id': session.nodeId,
        'data-session-id': session.sessionId,
        'aria-expanded': String(isExpanded),
        'aria-label': describeTreeToggle({ node, isExpanded, holdsHiddenSelection }),
        title: isExpanded ? 'Hide child sessions' : 'Show child sessions'
      },
      text: `${isExpanded ? '▾' : '▸'} ${node.children.length}`
    })
  }

  private buildHideButton({ session }: { readonly session: SidebarSession }): HTMLButtonElement {
    return buildElement({
      tagName: 'button',
      className: 'mini-btn',
      attributes: {
        type: 'button',
        'data-control': 'hide',
        'data-node-id': session.nodeId,
        'data-session-id': session.sessionId,
        'aria-label': `Hide ${session.label}`,
        title: 'Hide session'
      },
      text: '×'
    })
  }

  /** The **Show hidden** list. Its rows are dimmed and each one offers **Restore**. */
  private buildHiddenSection({ state }: { readonly state: SessionSidebarState }): HTMLElement {
    const bodyNodes: Node[] =
      state.hiddenSessions.length === 0
        ? [buildElement({ tagName: 'p', className: 'side-empty', text: 'No hidden sessions.' })]
        : [
            buildElement({
              tagName: 'ul',
              className: 'sessions',
              children: state.hiddenSessions.map((session: LocalSessionSummary): HTMLElement => buildHiddenRow({ session }))
            })
          ]
    return buildElement({
      tagName: 'section',
      className: 'side-hidden',
      attributes: { 'aria-label': 'Hidden sessions' },
      children: [
        buildElement({
          tagName: 'div',
          className: 'side-label',
          children: [
            buildElement({ tagName: 'span', text: 'Hidden' }),
            buildElement({ tagName: 'span', className: 'count', text: String(state.hiddenSessions.length) })
          ]
        }),
        ...bodyNodes
      ]
    })
  }

  private disclosureAttributes({ collapseKey }: { readonly collapseKey: string }): Record<string, string> {
    const isOpen: boolean = !this.collapsedKeys.has(collapseKey)
    return isOpen ? { open: '', 'data-collapse-key': collapseKey } : { 'data-collapse-key': collapseKey }
  }

  private startResize({ event }: { readonly event: PointerEvent }): void {
    if (event.button !== 0) return
    event.preventDefault()
    this.resizerElement.setPointerCapture(event.pointerId)
    this.resizeGesture = {
      pointerId: event.pointerId,
      startClientX: event.clientX,
      startWidthPx: this.currentWidthPx,
      latestWidthPx: this.currentWidthPx
    }
    this.resizerElement.classList.add('is-dragging')
  }

  private moveResize({ event }: { readonly event: PointerEvent }): void {
    const gesture: ResizeGesture | null = this.resizeGesture
    if (gesture === null || gesture.pointerId !== event.pointerId) return
    gesture.latestWidthPx = clampSidebarWidthPx({ widthPx: gesture.startWidthPx + event.clientX - gesture.startClientX })
    this.setWidthPx({ widthPx: gesture.latestWidthPx })
  }

  private endResize({ event }: { readonly event: PointerEvent }): void {
    const gesture: ResizeGesture | null = this.resizeGesture
    if (gesture === null || gesture.pointerId !== event.pointerId) return
    this.resizeGesture = null
    this.resizerElement.classList.remove('is-dragging')
    this.options.onResizeEnd({ widthPx: gesture.latestWidthPx })
  }
}

/** The nodes to draw. The local node is always drawn first, so startup looks as it did before the node list arrived. */
function nodesToDraw({ nodes }: { readonly nodes: readonly NodeView[] }): readonly NodeView[] {
  return nodes.some((node: NodeView): boolean => node.nodeId === LOCAL_NODE_ID) ? nodes : [CONNECTED_LOCAL_NODE, ...nodes]
}

/** Collapse key of a node section. The local node keeps `node:local` (113.a.2.9 §7.1). */
function nodeCollapseKeyOf({ node }: { readonly node: NodeView }): string {
  return `node:${node.nodeId}`
}

/** Collapse key of a project group. Local projects keep `project:<path>`; remote ones are scoped to their node. */
function projectCollapseKeyOf({ nodeId, projectPath }: { readonly nodeId: string; readonly projectPath: string }): string {
  return nodeId === LOCAL_NODE_ID ? `project:${projectPath}` : `project:${nodeId}:${projectPath}`
}

/** Identifies a control across re-renders: its action, its node and the session it acts on. */
function controlKeyOf({ button }: { readonly button: HTMLButtonElement }): string {
  return `${button.dataset.control ?? ''}:${button.dataset.nodeId ?? ''}:${button.dataset.sessionId ?? ''}`
}

function glyphClassOf({ session }: { readonly session: SidebarSession }): string {
  return session.availability === 'stopped' ? STOPPED_GLYPH_CLASS : ACTIVITY_GLYPH_CLASS[session.activity]
}

function buildHiddenRow({ session }: { readonly session: LocalSessionSummary }): HTMLElement {
  return buildElement({
    tagName: 'li',
    className: 'session-row is-dimmed',
    attributes: { 'data-availability': session.availability },
    children: [
      buildElement({ tagName: 'span', className: 'session__title', text: session.label, attributes: { title: session.projectPath } }),
      buildElement({ tagName: 'span', className: 'session__state', text: describeSessionState({ session }) }),
      buildElement({
        tagName: 'button',
        className: 'btn restore-btn',
        attributes: { type: 'button', 'data-control': 'restore', 'data-session-id': session.sessionId },
        text: 'Restore'
      })
    ]
  })
}

function buildEmptyState(): HTMLElement {
  return buildElement({
    tagName: 'p',
    className: 'side-empty',
    children: [
      'No Slo sessions yet. Choose New session, or run ',
      buildElement({ tagName: 'code', text: 'slo' }),
      ' in a terminal.'
    ]
  })
}

/**
 * Groups the roots by the project of their own session, keeping the order of the roots. A child draws under
 * its root, so a child in another project still shows under that root (113.a.2.12 §4).
 */
function groupRootsByProject({ roots }: { readonly roots: readonly SessionTreeNode[] }): ProjectGroup[] {
  const rootsByProjectPath: Map<string, SessionTreeNode[]> = new Map()
  for (const root of roots) {
    const projectRoots: SessionTreeNode[] = rootsByProjectPath.get(root.session.projectPath) ?? []
    projectRoots.push(root)
    rootsByProjectPath.set(root.session.projectPath, projectRoots)
  }
  return [...rootsByProjectPath.entries()].map(
    ([projectPath, projectRoots]: [string, SessionTreeNode[]]): ProjectGroup => ({
      projectPath,
      projectName: projectRoots[0].session.projectName,
      roots: projectRoots
    })
  )
}

/** The sessions one node lists, in the order of the whole list. */
function sessionsOfNode({ sessions, nodeId }: { readonly sessions: readonly SidebarSession[]; readonly nodeId: string }): SidebarSession[] {
  return sessions.filter((session: SidebarSession): boolean => session.nodeId === nodeId)
}

/** The selection as one node's rows see it. A selection on another node gives this node no ancestors to mark. */
function selectionOnNode({
  nodeId,
  roots,
  selectedSession
}: {
  readonly nodeId: string
  readonly roots: readonly SessionTreeNode[]
  readonly selectedSession: SessionRef | null
}): NodeSelection {
  if (selectedSession === null || selectedSession.nodeId !== nodeId) return { selectedSession, ancestorSessionIds: new Set() }
  return { selectedSession, ancestorSessionIds: new Set(listAncestorSessionIds({ roots, sessionId: selectedSession.sessionId })) }
}

/**
 * The classes of a row: its indent step, plus the mark of a collapsed parent that hides the selected session.
 * Rows past `MAX_INDENT_DEPTH` share the deepest step.
 */
function rowClassNameOf({ depth, holdsHiddenSelection }: { readonly depth: number; readonly holdsHiddenSelection: boolean }): string {
  const depthClassName: string = `session-row session-row--depth-${Math.min(depth, MAX_INDENT_DEPTH)}`
  return holdsHiddenSelection ? `${depthClassName} ${HOLDS_SELECTION_CLASS}` : depthClassName
}

/**
 * The muted `+K hidden` hint of a parent whose finished sub-agents are filtered out. Empty when none are hidden.
 * It stays on a parent with no visible children, so the parent still says that something is hidden.
 */
function hiddenChildHintOf({ node }: { readonly node: SessionTreeNode }): HTMLElement[] {
  if (node.hiddenChildCount === 0) return []
  return [buildElement({ tagName: 'span', className: 'tree-hidden-hint', text: `+${node.hiddenChildCount} hidden` })]
}

/** The accessible name of a parent row's toggle, such as `Expand Build, 2 child sessions, 1 hidden, contains the selected session`. */
function describeTreeToggle({
  node,
  isExpanded,
  holdsHiddenSelection
}: {
  readonly node: SessionTreeNode
  readonly isExpanded: boolean
  readonly holdsHiddenSelection: boolean
}): string {
  const childCount: number = node.children.length
  const nameParts: string[] = [
    `${isExpanded ? 'Collapse' : 'Expand'} ${node.session.label}`,
    `${childCount} child ${childCount === 1 ? 'session' : 'sessions'}`
  ]
  if (node.hiddenChildCount > 0) nameParts.push(`${node.hiddenChildCount} hidden`)
  if (holdsHiddenSelection) nameParts.push('contains the selected session')
  return nameParts.join(', ')
}

/**
 * The muted tags of a row: its role when it is not primary, then the missing parent of an orphan root.
 * Both are plain text, set through `textContent` by `buildElement`.
 */
function rowTagsOf({ node }: { readonly node: SessionTreeNode }): HTMLElement[] {
  const tagTexts: string[] = []
  const roleTagText: string | undefined = ROLE_TAG_TEXT[node.session.sessionRole]
  if (roleTagText !== undefined) tagTexts.push(roleTagText)
  if (node.orphanParentId !== null) tagTexts.push(`parent ${node.orphanParentId.slice(0, SHORT_ID_LENGTH)}`)
  return tagTexts.map(
    (tagText: string): HTMLElement => buildElement({ tagName: 'span', className: 'session__tag', text: tagText })
  )
}
