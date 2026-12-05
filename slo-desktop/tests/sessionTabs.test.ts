import { describe, expect, it } from 'vitest'
import type { SidebarSession } from '../src/shared/contract'
import type { ChatTurnState } from '../src/renderer/src/chat/chatTranscript'
import { resolveSelection } from '../src/renderer/src/session/resolveSelection'
import {
  buildSessionTabSet,
  firstAgentTabOf,
  layoutTabRows,
  tabStatusOf,
  type SessionTab,
  type SessionTabRows,
  type SessionTabSet,
  type TabStatus
} from '../src/renderer/src/session/sessionTabs'
import { TabOrderBook } from '../src/renderer/src/session/tabOrderBook'

/** 114 §5.2: one root's tabs, their order, status and the two-row layout. */

const MAIN: string = '10000000-0000-4000-8000-000000000000'
const ORCHESTRATOR: string = '20000000-0000-4000-8000-000000000000'
const LINT: string = '30000000-0000-4000-8000-000000000000'
const IMPLEMENTER: string = '40000000-0000-4000-8000-000000000000'
const REVIEWER: string = '50000000-0000-4000-8000-000000000000'
const DEEP: string = '60000000-0000-4000-8000-000000000000'
const DEEPER: string = '70000000-0000-4000-8000-000000000000'
const ORPHAN: string = '80000000-0000-4000-8000-000000000000'
const MISSING: string = '90000000-0000-4000-8000-000000000000'
const OTHER_ROOT: string = 'a0000000-0000-4000-8000-000000000000'

/** A local session. Built here, not from the shared fixture, which imports the DOM app. */
function session({
  sessionId,
  parentSessionId = null,
  updatedAt = '2026-12-01T10:00:00Z',
  availability = 'live',
  activity = 'working'
}: {
  readonly sessionId: string
  readonly parentSessionId?: string | null
  readonly updatedAt?: string
  readonly availability?: SidebarSession['availability']
  readonly activity?: SidebarSession['activity']
}): SidebarSession {
  return {
    sessionId,
    nodeId: 'local',
    label: `label-${sessionId.slice(0, 2)}`,
    topicName: null,
    shortId: sessionId.slice(0, 8),
    projectPath: '/work',
    projectName: 'work',
    updatedAt,
    availability,
    activity,
    ownerKind: null,
    parentSessionId,
    sessionRole: parentSessionId === null ? 'primary' : 'sub_agent',
    hidden: false,
    hostedByThisDesktop: false
  }
}

/** Main → orchestrator (→ implementer, reviewer → deep → deeper) and lint. Siblings are listed newest first. */
const WORKFLOW: readonly SidebarSession[] = [
  session({ sessionId: MAIN }),
  session({ sessionId: LINT, parentSessionId: MAIN, updatedAt: '2026-12-01T10:05:00Z' }),
  session({ sessionId: ORCHESTRATOR, parentSessionId: MAIN, updatedAt: '2026-12-01T10:01:00Z' }),
  session({ sessionId: REVIEWER, parentSessionId: ORCHESTRATOR, updatedAt: '2026-12-01T10:04:00Z' }),
  session({ sessionId: IMPLEMENTER, parentSessionId: ORCHESTRATOR, updatedAt: '2026-12-01T10:03:00Z' }),
  session({ sessionId: DEEP, parentSessionId: REVIEWER }),
  session({ sessionId: DEEPER, parentSessionId: DEEP })
]

function tabSetOf({
  sessions,
  rootId = MAIN,
  tabOrder = new TabOrderBook()
}: {
  readonly sessions: readonly SidebarSession[]
  readonly rootId?: string
  readonly tabOrder?: TabOrderBook
}): SessionTabSet {
  const root: SidebarSession = sessions.find((candidate: SidebarSession): boolean => candidate.sessionId === rootId) as SidebarSession
  return buildSessionTabSet({
    root,
    sessions,
    statusOf: ({ session: listed }): TabStatus => tabStatusOf({ session: listed, lastTurnState: null }),
    unreadOf: (): boolean => false,
    tabOrder
  })
}

function idsOf(tabs: readonly SessionTab[] | null): string[] | null {
  return tabs === null ? null : tabs.map((tab: SessionTab): string => tab.ref.sessionId)
}

describe('buildSessionTabSet', () => {
  it('has only Main when the root has no children', () => {
    const tabSet: SessionTabSet = tabSetOf({ sessions: [session({ sessionId: MAIN })] })

    expect(tabSet.main.ref.sessionId).toBe(MAIN)
    expect(tabSet.main.depth).toBe(0)
    expect(tabSet.descendants).toEqual([])
  })

  it('lists descendants depth first, oldest sibling first, with depth, parent and child count', () => {
    const tabSet: SessionTabSet = tabSetOf({ sessions: WORKFLOW })

    expect(idsOf(tabSet.descendants)).toEqual([ORCHESTRATOR, IMPLEMENTER, REVIEWER, DEEP, DEEPER, LINT])
    expect(tabSet.descendants.map((tab: SessionTab): number => tab.depth)).toEqual([1, 2, 2, 3, 4, 1])
    expect(tabSet.descendants[0].parentSessionId).toBe(MAIN)
    expect(tabSet.descendants[0].childCount).toBe(2)
    expect(tabSet.main.childCount).toBe(2)
  })

  it('leaves out an orphan and sessions of other roots and nodes', () => {
    const tabSet: SessionTabSet = tabSetOf({
      sessions: [
        ...WORKFLOW,
        session({ sessionId: ORPHAN, parentSessionId: MISSING }),
        session({ sessionId: OTHER_ROOT }),
        { ...session({ sessionId: IMPLEMENTER.replace('4', '5'), parentSessionId: MAIN }), nodeId: 'b0000000-0000-4000-8000-000000000000' }
      ]
    })

    expect(idsOf(tabSet.descendants)).not.toContain(ORPHAN)
    expect(idsOf(tabSet.descendants)).not.toContain(OTHER_ROOT)
    expect(tabSet.descendants).toHaveLength(6)
  })

  it('shows each session of a cycle and a self-parent once', () => {
    const tabSet: SessionTabSet = tabSetOf({
      sessions: [
        session({ sessionId: MAIN, parentSessionId: LINT, updatedAt: '2026-12-01T09:00:00Z' }),
        session({ sessionId: LINT, parentSessionId: MAIN, updatedAt: '2026-12-01T11:00:00Z' }),
        session({ sessionId: ORCHESTRATOR, parentSessionId: ORCHESTRATOR })
      ]
    })

    expect(tabSet.main.ref.sessionId).toBe(MAIN)
    expect(idsOf(tabSet.descendants)).toEqual([LINT])
  })

  it('keeps tab order across rebuilds and appends a new tab instead of re-sorting by activity', () => {
    const tabOrder: TabOrderBook = new TabOrderBook()
    tabSetOf({ sessions: WORKFLOW, tabOrder })
    const busierImplementer: SidebarSession[] = WORKFLOW.map((listed: SidebarSession): SidebarSession =>
      listed.sessionId === IMPLEMENTER ? { ...listed, updatedAt: '2026-12-01T12:00:00Z' } : listed
    )
    const newChild: SidebarSession = session({ sessionId: OTHER_ROOT, parentSessionId: MAIN, updatedAt: '2026-12-01T09:00:00Z' })

    const rebuilt: SessionTabSet = tabSetOf({ sessions: [...busierImplementer, newChild], tabOrder })

    expect(idsOf(rebuilt.descendants)).toEqual([ORCHESTRATOR, IMPLEMENTER, REVIEWER, DEEP, DEEPER, LINT, OTHER_ROOT])
  })
})

describe('tabStatusOf', () => {
  const cases: readonly {
    readonly name: string
    readonly listed: SidebarSession
    readonly lastTurnState: ChatTurnState | null
    readonly status: TabStatus
  }[] = [
    { name: 'working', listed: session({ sessionId: MAIN, activity: 'working' }), lastTurnState: null, status: 'running' },
    { name: 'unknown activity', listed: session({ sessionId: MAIN, activity: 'unknown' }), lastTurnState: 'completed', status: 'running' },
    { name: 'idle', listed: session({ sessionId: MAIN, activity: 'idle' }), lastTurnState: null, status: 'idle' },
    { name: 'stopped, completed', listed: session({ sessionId: MAIN, availability: 'stopped' }), lastTurnState: 'completed', status: 'done' },
    { name: 'stopped, failed', listed: session({ sessionId: MAIN, availability: 'stopped' }), lastTurnState: 'failed', status: 'failed' },
    { name: 'stopped, aborted', listed: session({ sessionId: MAIN, availability: 'stopped' }), lastTurnState: 'aborted', status: 'stopped' },
    { name: 'stopped, not loaded', listed: session({ sessionId: MAIN, availability: 'stopped' }), lastTurnState: null, status: 'stopped' }
  ]
  for (const testCase of cases) {
    it(`maps ${testCase.name} to ${testCase.status}`, () => {
      expect(tabStatusOf({ session: testCase.listed, lastTurnState: testCase.lastTurnState })).toBe(testCase.status)
    })
  }
})

describe('layoutTabRows', () => {
  const tabSet: SessionTabSet = tabSetOf({ sessions: WORKFLOW })

  function rows(activeSessionId: string): SessionTabRows {
    return layoutTabRows({ tabSet, activeSessionId })
  }

  it('shows row one only when Main is active', () => {
    const layout: SessionTabRows = rows(MAIN)

    expect(idsOf(layout.rowOne)).toEqual([MAIN, ORCHESTRATOR, LINT])
    expect(layout.rowTwo).toBeNull()
    expect(layout.breadcrumb).toEqual([])
    expect(layout.selectedGroupId).toBe(MAIN)
  })

  it('shows the group children in row two when a depth-1 tab with children is active', () => {
    const layout: SessionTabRows = rows(ORCHESTRATOR)

    expect(idsOf(layout.rowTwo)).toEqual([IMPLEMENTER, REVIEWER])
    expect(layout.selectedGroupId).toBe(ORCHESTRATOR)
    expect(layout.groupOverview?.ref.sessionId).toBe(ORCHESTRATOR)
  })

  it('has no row two and no group overview when Main or a depth-1 tab without children is active', () => {
    expect(rows(LINT).rowTwo).toBeNull()
    expect(rows(LINT).groupOverview).toBeNull()
    expect(rows(LINT).selectedGroupId).toBe(LINT)
    expect(rows(MAIN).groupOverview).toBeNull()
  })

  it('shows the siblings and no breadcrumb when a depth-2 tab is active', () => {
    const layout: SessionTabRows = rows(REVIEWER)

    expect(idsOf(layout.rowTwo)).toEqual([IMPLEMENTER, REVIEWER])
    expect(layout.breadcrumb).toEqual([])
    expect(layout.selectedGroupId).toBe(ORCHESTRATOR)
    expect(layout.groupOverview?.ref.sessionId).toBe(ORCHESTRATOR)
  })

  it('shows a breadcrumb down to the row-two parent when a depth-3 or deeper tab is active', () => {
    expect(idsOf(rows(DEEP).rowTwo)).toEqual([DEEP])
    expect(idsOf(rows(DEEP).breadcrumb)).toEqual([REVIEWER])
    expect(idsOf(rows(DEEPER).breadcrumb)).toEqual([REVIEWER, DEEP])
    expect(rows(DEEPER).selectedGroupId).toBe(ORCHESTRATOR)
    expect(rows(DEEP).groupOverview).toBeNull()
  })

  it('falls back to Main for an active id that is not a tab', () => {
    expect(rows(MISSING).activeSessionId).toBe(MAIN)
  })

  it('counts every tab and overflows when a row holds nine tabs', () => {
    const eight: SidebarSession[] = Array.from({ length: 8 }, (_: unknown, index: number): SidebarSession =>
      session({ sessionId: `c000000${index}-0000-4000-8000-000000000000`, parentSessionId: MAIN })
    )
    const atLimit: SessionTabRows = layoutTabRows({ tabSet: tabSetOf({ sessions: [session({ sessionId: MAIN }), ...eight.slice(1)] }), activeSessionId: MAIN })
    const overLimit: SessionTabRows = layoutTabRows({ tabSet: tabSetOf({ sessions: [session({ sessionId: MAIN }), ...eight] }), activeSessionId: MAIN })

    expect(atLimit.totalCount).toBe(8)
    expect(atLimit.isOverflowing).toBe(false)
    expect(overLimit.totalCount).toBe(9)
    expect(overLimit.isOverflowing).toBe(true)
  })

  it('overflows when the root has nine tabs even though no row holds more than eight (114.b.D)', () => {
    const groupChildren: SidebarSession[] = Array.from({ length: 4 }, (_: unknown, index: number): SidebarSession =>
      session({ sessionId: `d000000${index}-0000-4000-8000-000000000000`, parentSessionId: ORCHESTRATOR, updatedAt: `2026-12-01T11:0${index}:00Z` })
    )
    const layout: SessionTabRows = layoutTabRows({ tabSet: tabSetOf({ sessions: [...WORKFLOW, ...groupChildren] }), activeSessionId: ORCHESTRATOR })

    expect(layout.totalCount).toBeGreaterThan(8)
    expect(layout.rowOne.length).toBeLessThanOrEqual(8)
    expect(layout.rowTwo?.length ?? 0).toBeLessThanOrEqual(8)
    expect(layout.isOverflowing).toBe(true)
  })
})

describe('firstAgentTabOf', () => {
  it('opens the first descendant that is not stopped, else the first descendant, else Main', () => {
    const stoppedFirst: SidebarSession[] = WORKFLOW.map((listed: SidebarSession): SidebarSession =>
      listed.sessionId === ORCHESTRATOR ? { ...listed, availability: 'stopped' } : listed
    )
    const allStopped: SidebarSession[] = WORKFLOW.map((listed: SidebarSession): SidebarSession => ({ ...listed, availability: 'stopped' }))

    expect(firstAgentTabOf({ tabSet: tabSetOf({ sessions: stoppedFirst }) }).ref.sessionId).toBe(IMPLEMENTER)
    expect(firstAgentTabOf({ tabSet: tabSetOf({ sessions: allStopped }) }).ref.sessionId).toBe(ORCHESTRATOR)
    expect(firstAgentTabOf({ tabSet: tabSetOf({ sessions: [session({ sessionId: MAIN })] }) }).ref.sessionId).toBe(MAIN)
  })
})

describe('resolveSelection', () => {
  it('selects a root as itself', () => {
    expect(resolveSelection({ ref: { nodeId: 'local', sessionId: MAIN }, sessions: WORKFLOW })).toEqual({
      root: WORKFLOW[0],
      activeSessionId: MAIN
    })
  })

  it('selects the root of a child with the child as the active tab', () => {
    const resolved = resolveSelection({ ref: { nodeId: 'local', sessionId: DEEPER }, sessions: WORKFLOW })

    expect(resolved?.root.sessionId).toBe(MAIN)
    expect(resolved?.activeSessionId).toBe(DEEPER)
  })

  it('selects an orphan as its own root', () => {
    const orphan: SidebarSession = session({ sessionId: ORPHAN, parentSessionId: MISSING })

    expect(resolveSelection({ ref: { nodeId: 'local', sessionId: ORPHAN }, sessions: [...WORKFLOW, orphan] })?.root).toBe(orphan)
  })

  it('returns null for a session that is not listed, or listed on another node', () => {
    expect(resolveSelection({ ref: { nodeId: 'local', sessionId: MISSING }, sessions: WORKFLOW })).toBeNull()
    expect(resolveSelection({ ref: { nodeId: 'b0000000-0000-4000-8000-000000000000', sessionId: MAIN }, sessions: WORKFLOW })).toBeNull()
  })
})
