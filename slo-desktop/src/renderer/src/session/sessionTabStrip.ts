import '../styles/tabs.css'
import type { SessionRole } from '../../../shared/contract'
import { buildElement } from '../dom/buildElement'
import type { SessionTab, SessionTabRows, TabStatus } from './sessionTabs'

/**
 * The two-row tab strip of design variant B (114 §5.1). Row one is Main and the root's direct children; row two
 * shows the selected group's "overview" tab and its sub-agents, or a breadcrumb when the active tab is deep.
 * "All N ▾" lists every tab when the root has more than eight. A view only: `DesktopApp` decides the rows and acts
 * on `onActivate`.
 */

export interface SessionTabStripOptions {
  /** A tab, breadcrumb or menu entry was chosen. */
  readonly onActivate: (input: { readonly sessionId: string }) => void
}

export interface SessionTabStripState {
  /** The layout to draw, or null when no session is open. */
  readonly rows: SessionTabRows | null
  /** Every tab of the root, Main first, for the "All N" menu. */
  readonly allTabs: readonly SessionTab[]
}

const MAIN_TAB_LABEL: string = 'Main'
/** The label of a group's own tab at the start of row two (design §1 B). */
const GROUP_OVERVIEW_LABEL: string = 'overview'
const STATUS_GLYPH_CLASS: Record<TabStatus, string> = {
  running: 'st--working',
  idle: 'st--idle',
  done: 'st--done',
  failed: 'st--failed',
  stopped: 'st--idle'
}
/** The muted role tag of a tab or a spawn chip, as in the sidebar. A primary session has none. */
export const ROLE_TAG_TEXT: Readonly<Partial<Record<SessionRole, string>>> = { headless: 'headless', sub_agent: 'sub-agent' }

/** Keys that move along one row, by the index they lead to. */
const KEY_TARGET_INDEX: Readonly<Record<string, (input: { readonly index: number; readonly count: number }) => number>> = {
  ArrowRight: ({ index, count }) => (index + 1) % count,
  ArrowLeft: ({ index, count }) => (index - 1 + count) % count,
  Home: () => 0,
  End: ({ count }) => count - 1
}

export class SessionTabStrip {
  readonly element: HTMLElement
  private readonly onActivate: SessionTabStripOptions['onActivate']
  private renderedSignature: string | null = null
  private isMenuOpen: boolean = false
  private renderedState: SessionTabStripState | null = null

  constructor({ onActivate }: SessionTabStripOptions) {
    this.onActivate = onActivate
    this.element = buildElement({ tagName: 'nav', className: 'session-tabs', attributes: { 'aria-label': 'Session and sub-agents' } })
    this.element.hidden = true
    this.element.addEventListener('click', (event: MouseEvent): void => this.handleClick({ event }))
    this.element.addEventListener('keydown', (event: KeyboardEvent): void => this.handleKeyDown({ event }))
  }

  /**
   * Draw the strip. It rebuilds only when the state changed, and keeps keyboard focus on the same tab.
   *
   * @param {SessionTabStripState} state - The rows and every tab. Hidden while the root has no sub-agents.
   */
  render(state: SessionTabStripState): void {
    const signature: string = JSON.stringify({ state, isMenuOpen: this.isMenuOpen })
    if (signature === this.renderedSignature) return
    this.renderedSignature = signature
    this.renderedState = state
    const rows: SessionTabRows | null = state.rows
    this.element.hidden = rows === null || rows.totalCount <= 1
    if (rows === null) {
      this.element.replaceChildren()
      return
    }
    const focusedSessionId: string | null = this.focusedSessionId()
    this.element.replaceChildren(...this.buildRows({ rows, allTabs: state.allTabs }))
    this.restoreFocus({ sessionId: focusedSessionId })
  }

  private buildRows({ rows, allTabs }: { readonly rows: SessionTabRows; readonly allTabs: readonly SessionTab[] }): HTMLElement[] {
    const rowOneChildren: HTMLElement[] = rows.rowOne.map((tab: SessionTab): HTMLElement => buildTab({ tab, rows, isRowOne: true }))
    const elements: HTMLElement[] = [
      buildElement({
        tagName: 'div',
        className: 'tabs',
        attributes: { role: 'tablist', 'aria-label': 'Session and sub-agents' },
        children: rowOneChildren
      })
    ]
    if (rows.isOverflowing) elements[0].append(buildAllTabsButton({ count: rows.totalCount, isOpen: this.isMenuOpen }))
    if (rows.rowTwo !== null) elements.push(buildRowTwo({ rows, rowTwo: rows.rowTwo }))
    if (rows.isOverflowing && this.isMenuOpen) elements.push(buildAllTabsMenu({ allTabs, activeSessionId: rows.activeSessionId }))
    return elements
  }

  private handleClick({ event }: { readonly event: MouseEvent }): void {
    const target: EventTarget | null = event.target
    const control: HTMLElement | null = target instanceof Element ? target.closest<HTMLElement>('[data-session-id], [data-control]') : null
    if (control === null) return
    if (control.dataset.control === 'all-tabs') {
      this.toggleMenu()
      return
    }
    const sessionId: string | undefined = control.dataset.sessionId
    if (sessionId === undefined) return
    this.isMenuOpen = false
    this.onActivate({ sessionId })
  }

  /** ←/→ wrap along the row, Home/End jump to its ends; the chosen tab is activated (automatic activation). */
  private handleKeyDown({ event }: { readonly event: KeyboardEvent }): void {
    const targetIndexOf = KEY_TARGET_INDEX[event.key]
    const target: EventTarget | null = event.target
    if (targetIndexOf === undefined || !(target instanceof HTMLElement) || target.getAttribute('role') !== 'tab') return
    const rowTabs: HTMLElement[] = [...(target.closest('[role="tablist"]')?.querySelectorAll<HTMLElement>('[role="tab"]') ?? [])]
    const nextTab: HTMLElement | undefined = rowTabs[targetIndexOf({ index: rowTabs.indexOf(target), count: rowTabs.length })]
    const sessionId: string | undefined = nextTab?.dataset.sessionId
    if (sessionId === undefined) return
    event.preventDefault()
    nextTab?.focus()
    this.onActivate({ sessionId })
  }

  private toggleMenu(): void {
    this.isMenuOpen = !this.isMenuOpen
    if (this.renderedState !== null) this.render(this.renderedState)
  }

  private focusedSessionId(): string | null {
    const focused: Element | null = this.element.ownerDocument.activeElement
    return focused instanceof HTMLElement && this.element.contains(focused) ? (focused.dataset.sessionId ?? null) : null
  }

  private restoreFocus({ sessionId }: { readonly sessionId: string | null }): void {
    if (sessionId === null) return
    const tab: HTMLElement | undefined = [...this.element.querySelectorAll<HTMLElement>('[role="tab"]')].find(
      (candidate: HTMLElement): boolean => candidate.dataset.sessionId === sessionId
    )
    tab?.focus()
  }
}

/** One tab button: status dot, role tag, label, short id, child count (row one) and the unread dot. */
function buildTab({ tab, rows, isRowOne }: { readonly tab: SessionTab; readonly rows: SessionTabRows; readonly isRowOne: boolean }): HTMLElement {
  const sessionId: string = tab.ref.sessionId
  const isActive: boolean = sessionId === rows.activeSessionId
  const isGroup: boolean = isRowOne && !isActive && sessionId === rows.selectedGroupId
  const roleTag: string | undefined = ROLE_TAG_TEXT[tab.role]
  const children: Node[] = [buildStatusDot({ status: tab.status })]
  if (roleTag !== undefined) children.push(buildElement({ tagName: 'span', className: 'tab__role', text: roleTag }))
  children.push(buildElement({ tagName: 'span', className: 'tab__label', text: tab.depth === 0 ? MAIN_TAB_LABEL : tab.label }))
  if (tab.depth > 0) children.push(buildElement({ tagName: 'span', className: 'tab__sid', text: tab.shortId }))
  if (isRowOne && tab.depth > 0 && tab.childCount > 0) children.push(buildElement({ tagName: 'span', className: 'tab__count', text: `· ${tab.childCount}` }))
  if (tab.hasUnread) children.push(buildElement({ tagName: 'span', className: 'tab__unread', attributes: { title: 'New output' } }))
  return buildElement({
    tagName: 'button',
    className: isGroup ? 'tab is-group' : 'tab',
    attributes: {
      type: 'button',
      role: 'tab',
      'aria-selected': String(isActive),
      tabindex: isActive ? '0' : '-1',
      'data-session-id': sessionId,
      title: `${tab.label} · ${tab.status}`
    },
    children
  })
}

function buildRowTwo({ rows, rowTwo }: { readonly rows: SessionTabRows; readonly rowTwo: readonly SessionTab[] }): HTMLElement {
  const crumbs: HTMLElement[] = rows.breadcrumb.map(
    (tab: SessionTab): HTMLElement =>
      buildElement({
        tagName: 'button',
        className: 'tabs__crumb',
        attributes: { type: 'button', 'data-session-id': tab.ref.sessionId, title: tab.label },
        text: `${tab.label} ›`
      })
  )
  return buildElement({
    tagName: 'div',
    className: 'tabs tabs--sub',
    attributes: { role: 'tablist', 'aria-label': 'Sub-agents of the selected group' },
    children: [
      ...crumbs,
      ...(rows.groupOverview === null ? [] : [buildGroupOverviewTab({ group: rows.groupOverview, rows })]),
      ...rowTwo.map((tab: SessionTab): HTMLElement => buildTab({ tab, rows, isRowOne: false }))
    ]
  })
}

/** The group's own tab in row two: plain "overview", selected while the group itself is viewed. */
function buildGroupOverviewTab({ group, rows }: { readonly group: SessionTab; readonly rows: SessionTabRows }): HTMLElement {
  const isActive: boolean = group.ref.sessionId === rows.activeSessionId
  return buildElement({
    tagName: 'button',
    className: 'tab tab--overview',
    attributes: {
      type: 'button',
      role: 'tab',
      'aria-selected': String(isActive),
      tabindex: '-1',
      'data-session-id': group.ref.sessionId,
      title: `${group.label} · ${group.status}`
    },
    text: GROUP_OVERVIEW_LABEL
  })
}

function buildAllTabsButton({ count, isOpen }: { readonly count: number; readonly isOpen: boolean }): HTMLElement {
  return buildElement({
    tagName: 'button',
    className: 'btn btn--ghost tabs__all',
    attributes: { type: 'button', 'data-control': 'all-tabs', 'aria-haspopup': 'menu', 'aria-expanded': String(isOpen) },
    text: `All ${count} ▾`
  })
}

function buildAllTabsMenu({ allTabs, activeSessionId }: { readonly allTabs: readonly SessionTab[]; readonly activeSessionId: string }): HTMLElement {
  return buildElement({
    tagName: 'div',
    className: 'tabs-menu',
    attributes: { role: 'menu', 'aria-label': 'All tabs' },
    children: allTabs.map(
      (tab: SessionTab): HTMLElement =>
        buildElement({
          tagName: 'button',
          className: tab.ref.sessionId === activeSessionId ? 'tabs-menu__item is-active' : 'tabs-menu__item',
          attributes: { type: 'button', role: 'menuitem', 'data-session-id': tab.ref.sessionId },
          children: [
            buildStatusDot({ status: tab.status }),
            buildElement({ tagName: 'span', className: 'tab__label', text: tab.depth === 0 ? MAIN_TAB_LABEL : tab.label }),
            buildElement({ tagName: 'span', className: 'tab__sid', text: tab.status })
          ]
        })
    )
  })
}

function buildStatusDot({ status }: { readonly status: TabStatus }): HTMLElement {
  return buildElement({
    tagName: 'span',
    className: `st tab__dot ${STATUS_GLYPH_CLASS[status]}`,
    attributes: { 'aria-hidden': 'true', 'data-status': status }
  })
}
