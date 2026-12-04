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
import { isSameSessionRef } from '../nodes/sessionRef'
import { buildNodeHeader } from './nodeSection'
import { SIDEBAR_ACTIVITY_WINDOW_DAYS, isRootShown } from './sessionRecency'
import { listSidebarRoots, type SidebarRoot } from './sessionTree'

/**
 * The sidebar tree (113.a.2.1 §7.2, 113.a.2.9 §7.1): one section per node, then that node's project
 * groups and session rows. Only top-level sessions have rows; a root with sub-agents carries an "N agents"
 * badge, and its sub-agents open as tabs in the chat (114 §5.5, replacing the nested rows of 113.a.2.12 §4). It keeps the 113.a.2.3 and
 * 113.a.2.4 controls (a state label per row, **Hide** on local stopped rows, the **Show hidden** list,
 * **New session**, the resizer) and adds the node actions and **Add remote node**.
 *
 * Pure view: `DesktopApp` owns the data and every decision and passes the state in. The view only
 * reports what the user asked for, through the callbacks in `SessionSidebarOptions`.
 */

export interface SessionSidebarOptions {
  /** A row was chosen. The reference names the session's node, so the same id on two nodes is two rows. */
  readonly onSelect: (input: SessionRef) => void
  /** A row's "N agents" badge was chosen: open that root with its first agent tab (114 §5.5). */
  readonly onOpenAgents: (input: SessionRef) => void
  /** **Hide** on a local stopped row. Remote rows have no Hide control. */
  readonly onHide: (input: SessionRef) => void
  readonly onRestoreHidden: (input: { readonly sessionId: string }) => void
  readonly onToggleHidden: () => void
  readonly onNewSession: () => void
  /** Opens the provider sign-in dialog (113.a.2.8 A1). */
  readonly onOpenProviders: () => void
  /** Opens the add-remote-node panel (113.a.2.9 §7.2). */
  readonly onAddNode: () => void
  /** Opens the Settings page on its Environment section (114.b.S). */
  readonly onOpenSettings: () => void
  /** Opens the Settings page on its User skills section (114.b.S). */
  readonly onOpenUserSkills: () => void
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
  /** The selected root. A sub-agent is never selected here: its root is (114 §5.6). */
  readonly selectedSession: SessionRef | null
  /** Shown above the local node's list when the last refresh failed. The previous list stays visible. */
  readonly errorMessage: string | null
  readonly isStartingSession: boolean
  readonly showHidden: boolean
  /** Read only while `showHidden` is true. */
  readonly hiddenSessions: readonly LocalSessionSummary[]
  /** 114.b.S2: the render instant (ms since the epoch); roots quiet for 40 days before it lose their rows. */
  readonly nowMs: number
}

interface ProjectGroup {
  readonly projectPath: string
  readonly projectName: string
  /** The roots whose own session lives in this project. Their sub-agents count in the badge, whatever their project. */
  readonly roots: readonly SidebarRoot[]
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
  private readonly settingsButton: HTMLButtonElement
  private readonly userSkillsButton: HTMLButtonElement
  private readonly showHiddenButton: HTMLButtonElement
  private readonly resizerElement: HTMLElement
  /** Collapse state survives re-renders. Keys follow `nodeCollapseKeyOf` and `projectCollapseKeyOf`. */
  private readonly collapsedKeys: Set<string> = new Set()
  private renderedSignature: string | null = null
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
    // 114.b.S
    this.settingsButton = buildElement({
      tagName: 'button',
      className: 'btn btn--ghost',
      attributes: { type: 'button', 'data-control': 'settings' },
      text: 'Settings'
    })
    this.userSkillsButton = buildElement({
      tagName: 'button',
      className: 'btn btn--ghost',
      attributes: { type: 'button', 'data-control': 'user-skills' },
      text: 'User skills'
    })
    this.showHiddenButton = buildElement({
      tagName: 'button',
      className: 'btn btn--ghost',
      attributes: { type: 'button', 'data-control': 'toggle-hidden', 'aria-pressed': 'false' },
      text: 'Show hidden'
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
          children: [this.providersButton, this.addNodeButton, this.showHiddenButton, this.settingsButton, this.userSkillsButton]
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
    this.drawNodeSections({ state })
    this.newSessionButton.disabled = state.isStartingSession
    this.newSessionButton.textContent = state.isStartingSession ? 'Starting…' : 'New session'
    this.showHiddenButton.setAttribute('aria-pressed', String(state.showHidden))
    this.showHiddenButton.classList.toggle('is-on', state.showHidden)
  }

  /** Replaces the node sections and keeps keyboard focus on the control it had, when that control still exists. */
  private drawNodeSections({ state }: { readonly state: SessionSidebarState }): void {
    const focusedControl: string | null = this.focusedScrollControl()
    this.scrollElement.replaceChildren(...this.buildNodeSections({ state }))
    this.restoreScrollFocus({ control: focusedControl })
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
      case 'open-agents':
        if (nodeId !== undefined && sessionId !== undefined) this.options.onOpenAgents({ nodeId, sessionId })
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
      case 'new-session':
        this.options.onNewSession()
        return
      case 'providers':
        this.options.onOpenProviders()
        return
      case 'add-node':
        this.options.onAddNode()
        return
      case 'settings':
        this.options.onOpenSettings()
        return
      case 'user-skills':
        this.options.onOpenUserSkills()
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
    return this.buildProjectNodes({ nodeId: node.nodeId, sessions, state })
  }

  private buildLocalBody({ sessions, state }: { readonly sessions: readonly SidebarSession[]; readonly state: SessionSidebarState }): Node[] {
    const bodyNodes: Node[] = []
    if (state.errorMessage !== null) {
      bodyNodes.push(buildElement({ tagName: 'p', className: 'side-error', text: `Could not refresh sessions: ${state.errorMessage}` }))
    }
    if (sessions.length === 0) bodyNodes.push(buildEmptyState())
    return [...bodyNodes, ...this.buildProjectNodes({ nodeId: LOCAL_NODE_ID, sessions, state })]
  }

  /**
   * The node's project groups of shown roots (114.b.S2: quiet roots leave, see `isRootShown`), then a note with how
   * many roots were left out when any were.
   */
  private buildProjectNodes({
    nodeId,
    sessions,
    state
  }: {
    readonly nodeId: string
    readonly sessions: readonly SidebarSession[]
    readonly state: SessionSidebarState
  }): HTMLElement[] {
    const roots: readonly SidebarRoot[] = listSidebarRoots({ sessions })
    const shownRoots: readonly SidebarRoot[] = roots.filter((root: SidebarRoot): boolean =>
      isRootShown({ root, nowMs: state.nowMs, isSelected: isSameSessionRef({ left: state.selectedSession, right: root.session }) })
    )
    const projectNodes: HTMLElement[] = groupRootsByProject({ roots: shownRoots }).map(
      (group: ProjectGroup): HTMLElement => this.buildProjectNode({ nodeId, group, selectedSession: state.selectedSession })
    )
    const quietRootCount: number = roots.length - shownRoots.length
    return quietRootCount === 0 ? projectNodes : [...projectNodes, buildQuietRootsNote({ quietRootCount })]
  }

  private buildProjectNode({
    nodeId,
    group,
    selectedSession
  }: {
    readonly nodeId: string
    readonly group: ProjectGroup
    readonly selectedSession: SessionRef | null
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
          children: group.roots.map((root: SidebarRoot): HTMLElement => this.buildSessionRow({ root, selectedSession }))
        })
      ]
    })
  }

  /**
   * A row is a selectable button, then the "N agents" badge when the root has sub-agents, then, on local stopped
   * rows only, the **Hide** button in `.row-actions`. A remote stopped row cannot be resumed here, so it has no
   * Hide control either (113.a.2.9 §2.2). The badge is its own button, so its click never selects the row.
   */
  private buildSessionRow({ root, selectedSession }: { readonly root: SidebarRoot; readonly selectedSession: SessionRef | null }): HTMLElement {
    const session: SidebarSession = root.session
    const rowNodes: Node[] = [this.buildSessionButton({ root, isSelected: isSameSessionRef({ left: selectedSession, right: session }) })]
    if (root.agentCount > 0) rowNodes.push(buildAgentBadge({ root }))
    if (session.availability === 'stopped' && session.nodeId === LOCAL_NODE_ID) {
      rowNodes.push(buildElement({ tagName: 'span', className: 'row-actions', children: [this.buildHideButton({ session })] }))
    }
    return buildElement({
      tagName: 'li',
      className: 'session-row',
      attributes: { 'data-availability': session.availability },
      children: rowNodes
    })
  }

  /** The selectable button of a row: the state glyph, the label, the short id with its tags, and the status chip. */
  private buildSessionButton({ root, isSelected }: { readonly root: SidebarRoot; readonly isSelected: boolean }): HTMLButtonElement {
    const session: SidebarSession = root.session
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
              children: [buildElement({ tagName: 'span', className: 'session__id', text: session.shortId }), ...rowTagsOf({ root })]
            })
          ]
        }),
        buildElement({ tagName: 'span', className: 'session__state', text: describeSessionState({ session }) })
      ]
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

/** 114.b.S2: says how many roots of a node the 40-day window left out, so a missing session is not a surprise. */
function buildQuietRootsNote({ quietRootCount }: { readonly quietRootCount: number }): HTMLElement {
  const sessionsText: string = quietRootCount === 1 ? '1 older session' : `${quietRootCount} older sessions`
  return buildElement({
    tagName: 'p',
    className: 'side-note',
    text: `${sessionsText} not shown (no activity in ${SIDEBAR_ACTIVITY_WINDOW_DAYS} days).`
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
 * Groups the roots by the project of their own session, keeping the order of the roots. A sub-agent counts in
 * its root's badge, so a sub-agent in another project still belongs to that root (113.a.2.12 §4).
 */
function groupRootsByProject({ roots }: { readonly roots: readonly SidebarRoot[] }): ProjectGroup[] {
  const rootsByProjectPath: Map<string, SidebarRoot[]> = new Map()
  for (const root of roots) {
    const projectRoots: SidebarRoot[] = rootsByProjectPath.get(root.session.projectPath) ?? []
    projectRoots.push(root)
    rootsByProjectPath.set(root.session.projectPath, projectRoots)
  }
  return [...rootsByProjectPath.entries()].map(
    ([projectPath, projectRoots]: [string, SidebarRoot[]]): ProjectGroup => ({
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

/**
 * The "N agents" badge of a root (singular "1 agent"), with a small dot while any agent runs. Its own button, so
 * the sidebar's click handler finds it before the row.
 */
function buildAgentBadge({ root }: { readonly root: SidebarRoot }): HTMLButtonElement {
  const session: SidebarSession = root.session
  const countText: string = `${root.agentCount} ${root.agentCount === 1 ? 'agent' : 'agents'}`
  const children: Node[] = []
  if (root.hasRunningAgent) children.push(buildElement({ tagName: 'span', className: 'session-row__badge-dot', attributes: { 'aria-hidden': 'true' } }))
  children.push(document.createTextNode(countText))
  return buildElement({
    tagName: 'button',
    className: root.hasRunningAgent ? 'session-row__badge has-running' : 'session-row__badge',
    attributes: {
      type: 'button',
      'data-control': 'open-agents',
      'data-node-id': session.nodeId,
      'data-session-id': session.sessionId,
      'aria-label': `Open ${countText} of ${session.label}`,
      title: 'Open the first sub-agent'
    },
    children
  })
}

/**
 * The muted tags of a row: its role when it is not primary, then the missing parent of an orphan root.
 * Both are plain text, set through `textContent` by `buildElement`.
 */
function rowTagsOf({ root }: { readonly root: SidebarRoot }): HTMLElement[] {
  const tagTexts: string[] = []
  const roleTagText: string | undefined = ROLE_TAG_TEXT[root.session.sessionRole]
  if (roleTagText !== undefined) tagTexts.push(roleTagText)
  if (root.orphanParentId !== null) tagTexts.push(`parent ${root.orphanParentId.slice(0, SHORT_ID_LENGTH)}`)
  return tagTexts.map(
    (tagText: string): HTMLElement => buildElement({ tagName: 'span', className: 'session__tag', text: tagText })
  )
}
