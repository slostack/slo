import { describe, expect, it } from 'vitest'
import type { SessionRef } from '../src/shared/contract'
import type { SessionTab, SessionTabSet, TabStatus } from '../src/renderer/src/session/sessionTabs'
import { MAX_CONCURRENT_FOLLOWS, planTabFollows, type TabFollowPlan } from '../src/renderer/src/session/tabFollowPlanner'

/** 114 §5.3: which tabs of one root are followed under the node's budget. */

const REMOTE_NODE: string = 'b0000000-0000-4000-8000-000000000000'

function tab({
  id,
  status,
  updatedAt = '2026-12-01T10:00:00Z',
  depth = 1
}: {
  readonly id: string
  readonly status: TabStatus
  readonly updatedAt?: string
  readonly depth?: number
}): SessionTab {
  return {
    ref: { nodeId: 'local', sessionId: id },
    label: id,
    shortId: id,
    role: depth === 0 ? 'primary' : 'sub_agent',
    updatedAt,
    depth,
    parentSessionId: depth === 0 ? null : 'main',
    status,
    hasUnread: false,
    childCount: 0
  }
}

const MAIN: SessionTab = tab({ id: 'main', status: 'stopped', depth: 0 })

function idsOf(refs: readonly SessionRef[]): string[] {
  return refs.map((ref: SessionRef): string => ref.sessionId)
}

function plan({
  descendants,
  activeSessionId = 'main',
  currentlyFollowed = [],
  budget = MAX_CONCURRENT_FOLLOWS
}: {
  readonly descendants: readonly SessionTab[]
  readonly activeSessionId?: string
  readonly currentlyFollowed?: readonly SessionRef[]
  readonly budget?: number
}): TabFollowPlan {
  const tabSet: SessionTabSet = { main: MAIN, descendants }
  return planTabFollows({ tabSet, activeSessionId, currentlyFollowed, budget })
}

describe('planTabFollows', () => {
  it('follows the active tab first and Main second, whatever their status', () => {
    const stoppedChild: SessionTab = tab({ id: 'stopped-child', status: 'stopped' })

    expect(idsOf(plan({ descendants: [stoppedChild], activeSessionId: 'stopped-child' }).desired)).toEqual(['stopped-child', 'main'])
  })

  it('follows running tabs newest first, then other tabs that are not stopped, and never a stopped tab in the background', () => {
    const descendants: SessionTab[] = [
      tab({ id: 'idle', status: 'idle', updatedAt: '2026-12-01T12:00:00Z' }),
      tab({ id: 'old-running', status: 'running', updatedAt: '2026-12-01T09:00:00Z' }),
      tab({ id: 'done', status: 'done' }),
      tab({ id: 'new-running', status: 'running', updatedAt: '2026-12-01T11:00:00Z' }),
      tab({ id: 'stopped', status: 'stopped' })
    ]

    expect(idsOf(plan({ descendants }).desired)).toEqual(['main', 'new-running', 'old-running', 'idle'])
  })

  it('follows at most the budget', () => {
    const descendants: SessionTab[] = Array.from({ length: 12 }, (_: unknown, index: number): SessionTab =>
      tab({ id: `agent-${index}`, status: 'running' })
    )

    expect(plan({ descendants }).desired).toHaveLength(MAX_CONCURRENT_FOLLOWS)
    expect(plan({ descendants, budget: 3 }).desired).toHaveLength(3)
  })

  it('releases the least important follow when a new active tab needs a slot', () => {
    const descendants: SessionTab[] = [
      tab({ id: 'running-new', status: 'running', updatedAt: '2026-12-01T11:00:00Z' }),
      tab({ id: 'running-old', status: 'running', updatedAt: '2026-12-01T09:00:00Z' }),
      tab({ id: 'stopped', status: 'stopped' })
    ]
    const followed: SessionRef[] = [MAIN.ref, descendants[0].ref, descendants[1].ref]

    const switched: TabFollowPlan = plan({ descendants, activeSessionId: 'stopped', currentlyFollowed: followed, budget: 3 })

    expect(idsOf(switched.follow)).toEqual(['stopped'])
    expect(idsOf(switched.release)).toEqual(['running-old'])
  })

  it('changes nothing when the followed set already matches', () => {
    const descendants: SessionTab[] = [tab({ id: 'running', status: 'running' })]

    const unchanged: TabFollowPlan = plan({ descendants, currentlyFollowed: [MAIN.ref, descendants[0].ref] })

    expect(unchanged.follow).toEqual([])
    expect(unchanged.release).toEqual([])
  })

  it('does not count follows on another node against this node and releases them, since they left the view', () => {
    const remoteFollows: SessionRef[] = ['r1', 'r2', 'r3', 'r4', 'r5', 'r6'].map((sessionId: string): SessionRef => ({ nodeId: REMOTE_NODE, sessionId }))
    const descendants: SessionTab[] = [tab({ id: 'running', status: 'running' })]

    const crossNode: TabFollowPlan = plan({ descendants, currentlyFollowed: remoteFollows })

    expect(idsOf(crossNode.follow)).toEqual(['main', 'running'])
    expect(idsOf(crossNode.release)).toEqual(['r1', 'r2', 'r3', 'r4', 'r5', 'r6'])
  })
})
