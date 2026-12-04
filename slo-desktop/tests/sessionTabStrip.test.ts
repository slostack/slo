// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import type { SessionTab, SessionTabRows, TabStatus } from '../src/renderer/src/session/sessionTabs'
import { SessionTabStrip } from '../src/renderer/src/session/sessionTabStrip'

/** 114 §5.1, design §1 variant B: the two-row strip, its keyboard and its overflow menu. */

function tab({
  id,
  depth = 1,
  status = 'running',
  hasUnread = false,
  childCount = 0,
  role = 'sub_agent'
}: {
  readonly id: string
  readonly depth?: number
  readonly status?: TabStatus
  readonly hasUnread?: boolean
  readonly childCount?: number
  readonly role?: SessionTab['role']
}): SessionTab {
  return {
    ref: { nodeId: 'local', sessionId: id },
    label: `label ${id}`,
    shortId: `${id}-short`,
    role,
    updatedAt: '2026-12-01T10:00:00Z',
    depth,
    parentSessionId: depth === 0 ? null : 'main',
    status,
    hasUnread,
    childCount
  }
}

const MAIN: SessionTab = tab({ id: 'main', depth: 0, role: 'primary', childCount: 2 })
const ORCHESTRATOR: SessionTab = tab({ id: 'orch', childCount: 2, role: 'headless' })
const LINT: SessionTab = tab({ id: 'lint', status: 'done' })
const REVIEWER: SessionTab = tab({ id: 'review', depth: 2, hasUnread: true })
const TESTER: SessionTab = tab({ id: 'test', depth: 2, status: 'failed' })
const ALL_TABS: readonly SessionTab[] = [MAIN, ORCHESTRATOR, LINT, REVIEWER, TESTER]

function rows(overrides: Partial<SessionTabRows> = {}): SessionTabRows {
  return {
    rowOne: [MAIN, ORCHESTRATOR, LINT],
    rowTwo: null,
    breadcrumb: [],
    groupOverview: null,
    selectedGroupId: 'main',
    activeSessionId: 'main',
    totalCount: 5,
    isOverflowing: false,
    ...overrides
  }
}

let mounted: HTMLElement | null = null

afterEach(() => {
  mounted?.remove()
  mounted = null
})

function mountStrip(): { readonly strip: SessionTabStrip; readonly activated: string[] } {
  const activated: string[] = []
  const strip: SessionTabStrip = new SessionTabStrip({ onActivate: ({ sessionId }: { readonly sessionId: string }): void => void activated.push(sessionId) })
  mounted = strip.element
  document.body.append(strip.element)
  return { strip, activated }
}

function tabButtons(strip: SessionTabStrip, row: number): HTMLButtonElement[] {
  const lists: HTMLElement[] = [...strip.element.querySelectorAll<HTMLElement>('[role="tablist"]')]
  return [...(lists[row]?.querySelectorAll<HTMLButtonElement>('[role="tab"]') ?? [])]
}

describe('SessionTabStrip', () => {
  it('is hidden when the root has no sub-agents', () => {
    const { strip } = mountStrip()

    strip.render({ allTabs: ALL_TABS, rows: rows({ rowOne: [MAIN], totalCount: 1 }) })

    expect(strip.element.hidden).toBe(true)
  })

  it('draws row one with Main, role tags, short ids, the child count, and the active tab selected', () => {
    const { strip } = mountStrip()

    strip.render({ allTabs: ALL_TABS, rows: rows() })

    const rowOne: HTMLButtonElement[] = tabButtons(strip, 0)
    expect(strip.element.hidden).toBe(false)
    expect(rowOne.map((button: HTMLButtonElement): string | undefined => button.dataset.sessionId)).toEqual(['main', 'orch', 'lint'])
    expect(rowOne[0].textContent).toContain('Main')
    expect(rowOne[1].textContent).toContain('headless')
    expect(rowOne[1].textContent).toContain('orch-short')
    expect(rowOne[1].textContent).toContain('· 2')
    expect(rowOne.map((button: HTMLButtonElement): string | null => button.getAttribute('aria-selected'))).toEqual(['true', 'false', 'false'])
    expect(rowOne[2].querySelector('.tab__dot')?.getAttribute('data-status')).toBe('done')
    expect(strip.element.querySelectorAll('[role="tablist"]')).toHaveLength(1)
  })

  it('draws row two with the breadcrumb, marks the group and shows the unread dot', () => {
    const { strip } = mountStrip()

    strip.render({ allTabs: ALL_TABS, rows: rows({ rowTwo: [REVIEWER, TESTER], breadcrumb: [ORCHESTRATOR], selectedGroupId: 'orch', activeSessionId: 'test' }) })

    expect(tabButtons(strip, 1).map((button: HTMLButtonElement): string | undefined => button.dataset.sessionId)).toEqual(['review', 'test'])
    expect(tabButtons(strip, 1)[1].getAttribute('aria-selected')).toBe('true')
    expect(tabButtons(strip, 0)[1].classList.contains('is-group')).toBe(true)
    expect(tabButtons(strip, 1)[0].querySelector('.tab__unread')).not.toBeNull()
    expect(tabButtons(strip, 1)[1].querySelector('.tab__unread')).toBeNull()
    expect(strip.element.querySelector('.tabs__crumb')?.getAttribute('data-session-id')).toBe('orch')
  })

  it('starts row two with the group overview tab, selected while the group itself is active (114.b.D)', () => {
    const { strip, activated } = mountStrip()

    strip.render({ allTabs: ALL_TABS, rows: rows({ rowTwo: [REVIEWER, TESTER], groupOverview: ORCHESTRATOR, selectedGroupId: 'orch', activeSessionId: 'orch' }) })
    const rowTwo: HTMLButtonElement[] = tabButtons(strip, 1)
    rowTwo[1].click()
    tabButtons(strip, 1)[0].click()

    expect(rowTwo.map((button: HTMLButtonElement): string | undefined => button.dataset.sessionId)).toEqual(['orch', 'review', 'test'])
    expect(rowTwo[0].textContent).toBe('overview')
    expect(rowTwo.map((button: HTMLButtonElement): string | null => button.getAttribute('aria-selected'))).toEqual(['true', 'false', 'false'])
    expect(activated).toEqual(['review', 'orch'])
  })

  it('reports a click on a tab or a breadcrumb', () => {
    const { strip, activated } = mountStrip()
    strip.render({ allTabs: ALL_TABS, rows: rows({ rowTwo: [REVIEWER, TESTER], breadcrumb: [ORCHESTRATOR], selectedGroupId: 'orch', activeSessionId: 'test' }) })

    tabButtons(strip, 0)[2].click()
    strip.element.querySelector<HTMLButtonElement>('.tabs__crumb')?.click()

    expect(activated).toEqual(['lint', 'orch'])
  })

  it('moves along a row with the arrow keys, Home and End', () => {
    const { strip, activated } = mountStrip()
    strip.render({ allTabs: ALL_TABS, rows: rows({ activeSessionId: 'orch', selectedGroupId: 'orch' }) })
    const press = (key: string): void => {
      tabButtons(strip, 0)[1].dispatchEvent(new KeyboardEvent('keydown', { key, bubbles: true }))
    }

    press('ArrowRight')
    press('ArrowLeft')
    press('End')
    press('Home')

    expect(activated).toEqual(['lint', 'main', 'lint', 'main'])
  })

  it('offers "All N" when a row overflows, listing every tab with its status', () => {
    const { strip, activated } = mountStrip()
    strip.render({ allTabs: ALL_TABS, rows: rows({ rowTwo: [REVIEWER, TESTER], selectedGroupId: 'orch', activeSessionId: 'review', isOverflowing: true }) })
    const allButton: HTMLButtonElement | null = strip.element.querySelector<HTMLButtonElement>('[data-control="all-tabs"]')

    allButton?.click()
    const items: HTMLButtonElement[] = [...strip.element.querySelectorAll<HTMLButtonElement>('[role="menuitem"]')]
    items[4].click()

    expect(allButton?.textContent).toBe('All 5 ▾')
    expect(items.map((item: HTMLButtonElement): string | undefined => item.dataset.sessionId)).toEqual(['main', 'orch', 'lint', 'review', 'test'])
    expect(items[4].querySelector('.tab__dot')?.getAttribute('data-status')).toBe('failed')
    expect(activated).toEqual(['test'])
  })
})
