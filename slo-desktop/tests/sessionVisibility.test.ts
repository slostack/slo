import { describe, expect, it } from 'vitest'
import type { SessionActivity, SessionAvailability, SessionRole, SidebarSession } from '../src/shared/contract'
import { buildSessionForest, type SessionTreeNode } from '../src/renderer/src/sidebar/sessionTree'
import { isSessionInProgress, isTreeNodeExpandedByDefault, listVisibleSessionForest } from '../src/renderer/src/sidebar/sessionVisibility'

/** Finished sub-agents show by default. When the user hides them, primary and headless sessions still show, and the selection and its path never hide. */

const PRIMARY_ID: string = '11111111-1111-4111-8111-111111111111'
const HEADLESS_ID: string = '22222222-2222-4222-8222-222222222222'
const SUB_AGENT_ID: string = '33333333-3333-4333-8333-333333333333'
const SIBLING_ID: string = '44444444-4444-4444-8444-444444444444'
const DEEP_ID: string = '55555555-5555-4555-8555-555555555555'
const ROOT_SUB_AGENT_ID: string = '66666666-6666-4666-8666-666666666666'
const UPDATED_AT: string = '2026-11-28T10:00:00Z'

/** A local session. Built here, not from the shared fixture, which imports the DOM app. */
function sessionWith({
  sessionId,
  availability = 'live',
  activity = 'idle',
  sessionRole = 'primary',
  parentSessionId = null
}: {
  readonly sessionId: string
  readonly availability?: SessionAvailability
  readonly activity?: SessionActivity
  readonly sessionRole?: SessionRole
  readonly parentSessionId?: string | null
}): SidebarSession {
  return {
    sessionId,
    nodeId: 'local',
    label: sessionId.slice(0, 4),
    topicName: null,
    shortId: sessionId.slice(0, 8),
    projectPath: '/work/slo',
    projectName: 'slo',
    updatedAt: UPDATED_AT,
    availability,
    activity,
    ownerKind: availability === 'live' ? 'tui' : null,
    parentSessionId,
    sessionRole,
    hidden: false,
    hostedByThisDesktop: false
  }
}

function visibleForest({
  sessions,
  hideFinishedSubAgents = true,
  selectedSessionId = null
}: {
  readonly sessions: readonly SidebarSession[]
  readonly hideFinishedSubAgents?: boolean
  readonly selectedSessionId?: string | null
}): readonly SessionTreeNode[] {
  return listVisibleSessionForest({
    roots: buildSessionForest({ sessions }),
    hideFinishedSubAgents,
    selectedSessionId
  })
}

function idsOf({ nodes }: { readonly nodes: readonly SessionTreeNode[] }): string[] {
  return nodes.map((node: SessionTreeNode): string => node.session.sessionId)
}

describe('isSessionInProgress', () => {
  it('WHEN a session is live and working THEN it is in progress', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, activity: 'working' }) })).toBe(true)
  })

  it('WHEN a session is live or headless with unknown activity THEN it is in progress, so a session that may run stays visible', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, activity: 'unknown' }) })).toBe(true)
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, availability: 'headless', activity: 'unknown' }) })).toBe(true)
  })

  it('WHEN a session is live and idle THEN it is finished', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, activity: 'idle' }) })).toBe(false)
  })

  it('WHEN a session is stopped THEN it is finished, whatever its activity says', () => {
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, availability: 'stopped', activity: 'working' }) })).toBe(false)
    expect(isSessionInProgress({ session: sessionWith({ sessionId: PRIMARY_ID, availability: 'stopped', activity: 'unknown' }) })).toBe(false)
  })
})

describe('listVisibleSessionForest', () => {
  it('WHEN a sub-agent is finished THEN it is hidden and its parent counts it as hidden', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID })
      ]
    })

    expect(idsOf({ nodes: forest })).toEqual([PRIMARY_ID])
    expect(forest[0].children).toEqual([])
    expect(forest[0].hiddenChildCount).toBe(1)
  })

  it('WHEN a sub-agent is in progress THEN it stays visible', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, activity: 'working', sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID })
      ]
    })

    expect(idsOf({ nodes: forest[0].children })).toEqual([SUB_AGENT_ID])
    expect(forest[0].hiddenChildCount).toBe(0)
  })

  it('WHEN a finished sub-agent is a root without a listed parent THEN it is hidden', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: ROOT_SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID })
      ]
    })

    expect(forest).toEqual([])
  })

  it('WHEN a primary or headless session is finished THEN it always stays visible', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID, availability: 'stopped' }),
        sessionWith({ sessionId: HEADLESS_ID, availability: 'stopped', sessionRole: 'headless', parentSessionId: PRIMARY_ID })
      ]
    })

    expect(idsOf({ nodes: forest })).toEqual([PRIMARY_ID])
    expect(idsOf({ nodes: forest[0].children })).toEqual([HEADLESS_ID])
  })

  it('WHEN a finished sub-agent has an in-progress descendant THEN the path to it stays visible and its finished sibling stays hidden', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID }),
        sessionWith({ sessionId: DEEP_ID, activity: 'working', sessionRole: 'sub_agent', parentSessionId: SUB_AGENT_ID }),
        sessionWith({ sessionId: SIBLING_ID, sessionRole: 'sub_agent', parentSessionId: SUB_AGENT_ID })
      ]
    })

    expect(idsOf({ nodes: forest[0].children })).toEqual([SUB_AGENT_ID])
    expect(idsOf({ nodes: forest[0].children[0].children })).toEqual([DEEP_ID])
    expect(forest[0].children[0].hiddenChildCount).toBe(1)
  })

  it('WHEN a finished sub-agent has only finished descendants THEN the whole branch is hidden', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID }),
        sessionWith({ sessionId: DEEP_ID, sessionRole: 'sub_agent', parentSessionId: SUB_AGENT_ID })
      ]
    })

    expect(forest[0].children).toEqual([])
    expect(forest[0].hiddenChildCount).toBe(1)
  })

  it('WHEN the selected session is a finished sub-agent THEN it stays visible with its ancestors', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID }),
        sessionWith({ sessionId: DEEP_ID, sessionRole: 'sub_agent', parentSessionId: SUB_AGENT_ID })
      ],
      selectedSessionId: DEEP_ID
    })

    expect(idsOf({ nodes: forest[0].children })).toEqual([SUB_AGENT_ID])
    expect(idsOf({ nodes: forest[0].children[0].children })).toEqual([DEEP_ID])
  })

  it('WHEN finished sub-agents are not hidden THEN every session is kept and no child is counted as hidden', () => {
    const forest: readonly SessionTreeNode[] = visibleForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID })
      ],
      hideFinishedSubAgents: false
    })

    expect(idsOf({ nodes: forest[0].children })).toEqual([SUB_AGENT_ID])
    expect(forest[0].hiddenChildCount).toBe(0)
  })

  it('WHEN the filter runs THEN the forest it was given is not changed', () => {
    const roots: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID })
      ]
    })

    listVisibleSessionForest({ roots, hideFinishedSubAgents: true, selectedSessionId: null })

    expect(roots[0].children).toHaveLength(1)
    expect(roots[0].hiddenChildCount).toBe(0)
  })
})

describe('isTreeNodeExpandedByDefault', () => {
  it('WHEN every descendant is finished and the selection is elsewhere THEN the parent starts collapsed', () => {
    const [primary]: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID, availability: 'stopped' }),
        sessionWith({ sessionId: SUB_AGENT_ID, availability: 'stopped', sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID })
      ]
    })

    expect(isTreeNodeExpandedByDefault({ node: primary, holdsSelection: false })).toBe(false)
  })

  it('WHEN a descendant at any depth is in progress THEN the parent starts expanded', () => {
    const [primary]: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID }),
        sessionWith({ sessionId: DEEP_ID, activity: 'working', sessionRole: 'sub_agent', parentSessionId: SUB_AGENT_ID })
      ]
    })

    expect(isTreeNodeExpandedByDefault({ node: primary, holdsSelection: false })).toBe(true)
  })

  it('WHEN the selection is on the parent path THEN the parent starts expanded, even with finished children only', () => {
    const [primary]: readonly SessionTreeNode[] = buildSessionForest({
      sessions: [
        sessionWith({ sessionId: PRIMARY_ID }),
        sessionWith({ sessionId: SUB_AGENT_ID, sessionRole: 'sub_agent', parentSessionId: PRIMARY_ID })
      ]
    })

    expect(isTreeNodeExpandedByDefault({ node: primary, holdsSelection: true })).toBe(true)
  })
})
