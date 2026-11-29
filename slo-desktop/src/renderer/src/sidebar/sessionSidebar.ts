import {
  SIDEBAR_WIDTH_DEFAULT_PX,
  clampSidebarWidthPx,
  type LocalSessionSummary,
  type SessionActivity,
  type SidebarSession
} from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'

/**
 * Local ▸ project ▸ session tree (113.a.2.1 §7.2), with the 113.a.2.3 and 113.a.2.4 controls: a state
 * label per row, **Hide** on stopped rows, the **Show hidden** list, **New session** and the resizer.
 *
 * Pure view: `DesktopApp` owns the data and every decision and passes the state in. The view only
 * reports what the user asked for, through the callbacks in `SessionSidebarOptions`.
 */

export interface SessionSidebarOptions {
  readonly onSelect: (input: { readonly sessionId: string }) => void
  readonly onHide: (input: { readonly sessionId: string }) => void
  readonly onRestoreHidden: (input: { readonly sessionId: string }) => void
  readonly onToggleHidden: () => void
  readonly onNewSession: () => void
  /** Fired once per drag, on pointer release. Width changes during the drag do not call it. */
  readonly onResizeEnd: (input: { readonly widthPx: number }) => void
}

export interface SessionSidebarState {
  readonly sessions: readonly SidebarSession[]
  readonly selectedSessionId: string | null
  /** Shown above the list when the last refresh failed. The previous list stays visible. */
  readonly errorMessage: string | null
  readonly isStartingSession: boolean
  readonly showHidden: boolean
  /** Read only while `showHidden` is true. */
  readonly hiddenSessions: readonly LocalSessionSummary[]
}

interface ProjectGroup {
  readonly projectPath: string
  readonly projectName: string
  readonly sessions: readonly SidebarSession[]
}

interface ResizeGesture {
  readonly pointerId: number
  readonly startClientX: number
  readonly startWidthPx: number
  latestWidthPx: number
}

const LOCAL_NODE_COLLAPSE_KEY: string = 'node:local'
const ACTIVITY_GLYPH_CLASS: Record<SessionActivity, string> = {
  working: 'st--working',
  idle: 'st--idle',
  unknown: 'st--unknown'
}
/** A stopped session is not running, so its glyph is the neutral hollow circle whatever its activity. */
const STOPPED_GLYPH_CLASS: string = 'st--idle'

/** The row label: `stopped`, or the availability with the activity word when the activity is known. */
export function describeSessionState({ session }: { readonly session: LocalSessionSummary }): string {
  if (session.availability === 'stopped') return 'stopped'
  if (session.activity === 'unknown') return session.availability
  return `${session.availability} · ${session.activity}`
}

export class SessionSidebar {
  readonly element: HTMLElement
  private readonly options: SessionSidebarOptions
  private readonly scrollElement: HTMLElement
  private readonly newSessionButton: HTMLButtonElement
  private readonly showHiddenButton: HTMLButtonElement
  private readonly resizerElement: HTMLElement
  /** Collapse state survives re-renders. Keys are `node:local` or `project:<path>`. */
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
      attributes: { 'aria-label': 'Local sessions' }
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
              className: 'slo-brand',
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
        buildElement({ tagName: 'div', className: 'side-foot', children: [this.showHiddenButton] }),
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
   * focus on a row control is moved back to the rebuilt control for the same session.
   */
  render(state: SessionSidebarState): void {
    const signature: string = JSON.stringify(state)
    if (signature === this.renderedSignature) return
    this.renderedSignature = signature
    const focusedControl: string | null = this.focusedScrollControl()
    const hiddenNodes: HTMLElement[] = state.showHidden ? [this.buildHiddenSection({ state })] : []
    this.scrollElement.replaceChildren(this.buildLocalNode({ state }), ...hiddenNodes)
    this.restoreScrollFocus({ control: focusedControl })
    this.newSessionButton.disabled = state.isStartingSession
    this.newSessionButton.textContent = state.isStartingSession ? 'Starting…' : 'New session'
    this.showHiddenButton.setAttribute('aria-pressed', String(state.showHidden))
    this.showHiddenButton.classList.toggle('is-on', state.showHidden)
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
    const sessionId: string | undefined = button.dataset.sessionId
    switch (button.dataset.control) {
      case 'session':
        if (sessionId !== undefined) this.options.onSelect({ sessionId })
        return
      case 'hide':
        if (sessionId !== undefined) this.options.onHide({ sessionId })
        return
      case 'restore':
        if (sessionId !== undefined) this.options.onRestoreHidden({ sessionId })
        return
      case 'toggle-hidden':
        this.options.onToggleHidden()
        return
      case 'new-session':
        this.options.onNewSession()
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

  private buildLocalNode({ state }: { readonly state: SessionSidebarState }): HTMLElement {
    const bodyNodes: Node[] = []
    if (state.errorMessage !== null) {
      bodyNodes.push(buildElement({ tagName: 'p', className: 'side-error', text: `Could not refresh sessions: ${state.errorMessage}` }))
    }
    if (state.sessions.length === 0) bodyNodes.push(buildEmptyState())
    const projectNodes: HTMLElement[] = groupSessionsByProject({ sessions: state.sessions }).map(
      (group: ProjectGroup): HTMLElement => this.buildProjectNode({ group, selectedSessionId: state.selectedSessionId })
    )

    return buildElement({
      tagName: 'details',
      className: 'node',
      attributes: this.disclosureAttributes({ collapseKey: LOCAL_NODE_COLLAPSE_KEY }),
      children: [
        buildElement({
          tagName: 'summary',
          className: 'node__head',
          children: [
            buildElement({ tagName: 'span', className: 'node__name', text: 'Local' }),
            buildElement({ tagName: 'span', className: 'count', text: String(state.sessions.length) })
          ]
        }),
        ...bodyNodes,
        ...projectNodes
      ]
    })
  }

  private buildProjectNode({
    group,
    selectedSessionId
  }: {
    readonly group: ProjectGroup
    readonly selectedSessionId: string | null
  }): HTMLElement {
    return buildElement({
      tagName: 'details',
      className: 'project',
      attributes: this.disclosureAttributes({ collapseKey: `project:${group.projectPath}` }),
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
          children: group.sessions.map((session: SidebarSession): HTMLElement =>
            this.buildSessionRow({ session, isSelected: session.sessionId === selectedSessionId })
          )
        })
      ]
    })
  }

  /** A row is a selectable button plus, on stopped rows only, the **Hide** button in `.row-actions`. */
  private buildSessionRow({ session, isSelected }: { readonly session: SidebarSession; readonly isSelected: boolean }): HTMLElement {
    const buttonAttributes: Record<string, string> = {
      type: 'button',
      'data-control': 'session',
      'data-session-id': session.sessionId,
      'data-status': session.activity
    }
    if (isSelected) buttonAttributes['aria-current'] = 'true'

    const rowNodes: Node[] = [
      buildElement({
        tagName: 'button',
        className: 'session',
        attributes: buttonAttributes,
        children: [
          buildElement({
            tagName: 'span',
            className: `st ${glyphClassOf({ session })}`,
            attributes: { 'aria-hidden': 'true' }
          }),
          buildElement({ tagName: 'span', className: 'session__title', text: session.label }),
          buildElement({ tagName: 'span', className: 'session__state', text: describeSessionState({ session }) })
        ]
      })
    ]
    if (session.availability === 'stopped') {
      rowNodes.push(buildElement({ tagName: 'span', className: 'row-actions', children: [this.buildHideButton({ session })] }))
    }
    return buildElement({
      tagName: 'li',
      className: 'session-row',
      attributes: { 'data-availability': session.availability },
      children: rowNodes
    })
  }

  private buildHideButton({ session }: { readonly session: SidebarSession }): HTMLButtonElement {
    return buildElement({
      tagName: 'button',
      className: 'mini-btn',
      attributes: {
        type: 'button',
        'data-control': 'hide',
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

/** Identifies a control across re-renders: its action and the session it acts on. */
function controlKeyOf({ button }: { readonly button: HTMLButtonElement }): string {
  return `${button.dataset.control ?? ''}:${button.dataset.sessionId ?? ''}`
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

/** Groups by project path, keeping the order in which the helper listed the sessions. */
function groupSessionsByProject({ sessions }: { readonly sessions: readonly SidebarSession[] }): ProjectGroup[] {
  const sessionsByProjectPath: Map<string, SidebarSession[]> = new Map()
  for (const session of sessions) {
    const projectSessions: SidebarSession[] = sessionsByProjectPath.get(session.projectPath) ?? []
    projectSessions.push(session)
    sessionsByProjectPath.set(session.projectPath, projectSessions)
  }
  return [...sessionsByProjectPath.entries()].map(
    ([projectPath, projectSessions]: [string, SidebarSession[]]): ProjectGroup => ({
      projectPath,
      projectName: projectSessions[0].projectName,
      sessions: projectSessions
    })
  )
}
