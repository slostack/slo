import { describe, expect, it } from 'vitest'
import type { SidebarSession } from '../src/shared/contract'
import {
  buildSessionForest,
  listAncestorSessionIds,
  listVisibleSessionTreeNodes,
  type SessionTreeNode
} from '../src/renderer/src/sidebar/sessionTree'

/** 113.a.2.12 §4: a session nests under its parent when the parent is in the same list, at any depth. */

const PRIMARY_ID: string = '11111111-1111-4111-8111-111111111111'
const HEADLESS_ID: string = '22222222-2222-4222-8222-222222222222'
const SUB_AGENT_ID: string = '33333333-3333-4333-8333-333333333333'
const DEEP_SUB_AGENT_ID: string = '44444444-4444-4444-8444-444444444444'
const MISSING_PARENT_ID: string = '55555555-5555-4555-8555-555555555555'
const EARLIER: string = '2026-11-28T09:00:00Z'
const LATER: string = '2026-11-28T11:00:00Z'
const LATEST: string = '2026-11-28T12:00:00Z'

/** A live local session. Built here, not from the shared fixture, which imports the DOM app. */
function sessionWith({
  sessionId,
  label,
  parentSessionId = null,
  updatedAt = EARLIER
}: {
  readonly sessionId: string
  readonly label: string
  readonly parentSessionId?: string | null
  readonly updatedAt?: string
}): SidebarSession {
  return {
    sessionId,
    nodeId: 'local',
    label,
    topicName: null,
    shortId: sessionId.slice(0, 8),
    projectPath: '/work/slo',
    projectName: 'slo',
    updatedAt,
    availability: 'live',
    activity: 'idle',
    ownerKind: 'tui',
    parentSessionId,
    sessionRole: 'primary',
    hidden: false,
    hostedByThisDesktop: false
  }
}

function labelsOf({ nodes }: { readonly nodes: readonly SessionTreeNode[] }): string[] {
  return nodes.map((node: SessionTreeNode): string => node.session.label)
}

describe('buildSessionForest (113.a.2.12 §4)', () => {
  it('WHEN a sub-agent names a listed headless run THEN it nests under that run at depth 1', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: SUB_AGENT_ID, label: 'Worker', parentSessionId: HEADLESS_ID }),
        sessionWith({ sessionId: HEADLESS_ID, label: 'Orchestrator' })
      ]
    })

    expect(labelsOf({ nodes: forest })).toEqual(['Orchestrator'])
    expect(labelsOf({ nodes: forest[0].children })).toEqual(['Worker'])
    expect(forest[0].children[0].depth).toBe(1)
  })

  it('WHEN a chain is three levels below its primary THEN each level nests one deeper, whatever the list order', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: DEEP_SUB_AGENT_ID, label: 'Deep', parentSessionId: SUB_AGENT_ID }),
        sessionWith({ sessionId: PRIMARY_ID, label: 'Primary' }),
        sessionWith({ sessionId: SUB_AGENT_ID, label: 'Sub-agent', parentSessionId: HEADLESS_ID }),
        sessionWith({ sessionId: HEADLESS_ID, label: 'Headless', parentSessionId: PRIMARY_ID })
      ]
    })

    expect(forest).toHaveLength(1)
    const headless: SessionTreeNode = forest[0].children[0]
    const subAgent: SessionTreeNode = headless.children[0]
    const deepSubAgent: SessionTreeNode = subAgent.children[0]
    expect([forest[0].depth, headless.depth, subAgent.depth, deepSubAgent.depth]).toEqual([0, 1, 2, 3])
    expect(deepSubAgent.session.sessionId).toBe(DEEP_SUB_AGENT_ID)
    expect(deepSubAgent.children).toEqual([])
  })

  it('WHEN a session names a parent that is not in the list THEN it is a root that records the missing parent', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [sessionWith({ sessionId: SUB_AGENT_ID, label: 'Orphan', parentSessionId: MISSING_PARENT_ID })]
    })

    expect(labelsOf({ nodes: forest })).toEqual(['Orphan'])
    expect(forest[0].depth).toBe(0)
    expect(forest[0].orphanParentId).toBe(MISSING_PARENT_ID)
  })

  it('WHEN a session has no parent THEN it is a root that records no orphan parent', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [sessionWith({ sessionId: PRIMARY_ID, label: 'Primary' })]
    })

    expect(forest[0].orphanParentId).toBeNull()
  })

  it('WHEN two sessions name each other THEN each shows once and the older session becomes the root', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: HEADLESS_ID, label: 'Newer', parentSessionId: PRIMARY_ID, updatedAt: LATER }),
        sessionWith({ sessionId: PRIMARY_ID, label: 'Older', parentSessionId: HEADLESS_ID, updatedAt: EARLIER })
      ]
    })

    expect(labelsOf({ nodes: forest })).toEqual(['Older'])
    expect(forest[0].orphanParentId).toBeNull()
    expect(labelsOf({ nodes: forest[0].children })).toEqual(['Newer'])
    expect(forest[0].children[0].children).toEqual([])
  })

  it('WHEN a session names itself as its parent THEN it is a root and the walk ends', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [sessionWith({ sessionId: PRIMARY_ID, label: 'Self', parentSessionId: PRIMARY_ID })]
    })

    expect(labelsOf({ nodes: forest })).toEqual(['Self'])
    expect(forest[0].children).toEqual([])
  })

  it('WHEN a child hangs off a two-session cycle THEN every session appears exactly once under the cycle', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: SUB_AGENT_ID, label: 'Child', parentSessionId: HEADLESS_ID, updatedAt: LATEST }),
        sessionWith({ sessionId: HEADLESS_ID, label: 'Headless', parentSessionId: PRIMARY_ID, updatedAt: LATER }),
        sessionWith({ sessionId: PRIMARY_ID, label: 'Primary', parentSessionId: HEADLESS_ID, updatedAt: EARLIER })
      ]
    })

    const visible: readonly SessionTreeNode[] = listVisibleSessionTreeNodes({ roots: forest, isExpanded: (): boolean => true })
    expect(labelsOf({ nodes: visible }).sort()).toEqual(['Child', 'Headless', 'Primary'])
    expect(visible).toHaveLength(3)
  })

  it('WHEN siblings are listed in any order THEN each sibling group is sorted by updatedAt, newest first', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID, label: 'Parent' }),
        sessionWith({ sessionId: HEADLESS_ID, label: 'Older child', parentSessionId: PRIMARY_ID, updatedAt: EARLIER }),
        sessionWith({ sessionId: SUB_AGENT_ID, label: 'Newer child', parentSessionId: PRIMARY_ID, updatedAt: LATER })
      ]
    })

    expect(labelsOf({ nodes: forest[0].children })).toEqual(['Newer child', 'Older child'])
  })

  it('WHEN roots arrive in the sidebar order of main THEN they keep that order, whatever their updatedAt', () => {
    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID, label: 'Live, older', updatedAt: EARLIER }),
        sessionWith({ sessionId: SUB_AGENT_ID, label: 'Child', parentSessionId: PRIMARY_ID, updatedAt: LATEST }),
        sessionWith({ sessionId: HEADLESS_ID, label: 'Stopped, newer', updatedAt: LATER }),
        sessionWith({ sessionId: DEEP_SUB_AGENT_ID, label: 'Orphan, newest', parentSessionId: MISSING_PARENT_ID, updatedAt: LATEST })
      ]
    })

    expect(labelsOf({ nodes: forest })).toEqual(['Live, older', 'Stopped, newer', 'Orphan, newest'])
  })

  it('WHEN the sessions carry no parent fields THEN every session is a flat root at depth 0', () => {
    const legacyPrimary: Partial<SidebarSession> = { ...sessionWith({ sessionId: PRIMARY_ID, label: 'Legacy one' }) }
    const legacyHeadless: Partial<SidebarSession> = { ...sessionWith({ sessionId: HEADLESS_ID, label: 'Legacy two' }) }
    delete legacyPrimary.parentSessionId
    delete legacyPrimary.sessionRole
    delete legacyHeadless.parentSessionId
    delete legacyHeadless.sessionRole

    const forest: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [legacyPrimary as SidebarSession, legacyHeadless as SidebarSession]
    })

    expect(forest.map((node: SessionTreeNode): number => node.depth)).toEqual([0, 0])
    expect(forest.every((node: SessionTreeNode): boolean => node.children.length === 0 && node.orphanParentId === null)).toBe(true)
  })
})

describe('listVisibleSessionTreeNodes (113.a.2.12 §4)', () => {
  const forest: readonly SessionTreeNode[] = buildSessionForest({
    sessions: [
      sessionWith({ sessionId: PRIMARY_ID, label: 'Primary', updatedAt: LATEST }),
      sessionWith({ sessionId: HEADLESS_ID, label: 'Headless', parentSessionId: PRIMARY_ID, updatedAt: LATER }),
      sessionWith({ sessionId: SUB_AGENT_ID, label: 'Sub-agent', parentSessionId: HEADLESS_ID, updatedAt: EARLIER }),
      sessionWith({ sessionId: DEEP_SUB_AGENT_ID, label: 'Second child', parentSessionId: PRIMARY_ID, updatedAt: EARLIER })
    ]
  })

  it('WHEN every parent is expanded THEN rows come depth first, each child right after its parent', () => {
    const visible: readonly SessionTreeNode[] = listVisibleSessionTreeNodes({ roots: forest, isExpanded: (): boolean => true })

    expect(labelsOf({ nodes: visible })).toEqual(['Primary', 'Headless', 'Sub-agent', 'Second child'])
  })

  it('WHEN a parent is collapsed THEN its descendants are left out and the parent stays', () => {
    const visible: readonly SessionTreeNode[] = listVisibleSessionTreeNodes({
      roots: forest,
      isExpanded: ({ node }: { readonly node: SessionTreeNode }): boolean => node.session.sessionId !== PRIMARY_ID
    })

    expect(labelsOf({ nodes: visible })).toEqual(['Primary'])
  })
})

describe('listAncestorSessionIds (113.a.2.12 §4)', () => {
  const forest: readonly SessionTreeNode[] = buildSessionForest({
    sessions: [
      sessionWith({ sessionId: PRIMARY_ID, label: 'Primary' }),
      sessionWith({ sessionId: HEADLESS_ID, label: 'Headless', parentSessionId: PRIMARY_ID }),
      sessionWith({ sessionId: SUB_AGENT_ID, label: 'Sub-agent', parentSessionId: HEADLESS_ID })
    ]
  })

  it('WHEN the session is two levels deep THEN its ancestors come from the root down to its parent', () => {
    expect(listAncestorSessionIds({ roots: forest, sessionId: SUB_AGENT_ID })).toEqual([PRIMARY_ID, HEADLESS_ID])
  })

  it('WHEN the session is a root THEN it has no ancestors', () => {
    expect(listAncestorSessionIds({ roots: forest, sessionId: PRIMARY_ID })).toEqual([])
  })

  it('WHEN the session is not in the forest THEN it has no ancestors', () => {
    expect(listAncestorSessionIds({ roots: forest, sessionId: MISSING_PARENT_ID })).toEqual([])
  })
})
