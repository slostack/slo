// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { DesktopBridgeError, type HistoryFollowUpdate, type SessionRef } from '../src/shared/contract'
import { SessionFollowManager, type FollowedUpdate, type ReconcileOutcome } from '../src/renderer/src/session/sessionFollowManager'
import { MAX_CONCURRENT_FOLLOWS } from '../src/renderer/src/session/tabFollowPlanner'
import { createScriptedBridge, type ScriptedDesktopBridge } from './fixtures/scriptedDesktopBridge'

/** 114 §5.3: one owner for every follow of the window, through the real bridge boundary (scripted). */

const REMOTE_NODE: string = 'b0000000-0000-4000-8000-000000000000'
const MAIN: SessionRef = { nodeId: 'local', sessionId: '10000000-0000-4000-8000-000000000000' }
const CHILD: SessionRef = { nodeId: 'local', sessionId: '20000000-0000-4000-8000-000000000000' }
const OTHER: SessionRef = { nodeId: 'local', sessionId: '30000000-0000-4000-8000-000000000000' }
const REMOTE: SessionRef = { nodeId: REMOTE_NODE, sessionId: '40000000-0000-4000-8000-000000000000' }

const EVENTS_UPDATE: HistoryFollowUpdate = {
  kind: 'history_events',
  page: { sessionId: CHILD.sessionId, events: [], lastSequence: 3, revision: 'rev-2', earlierOmitted: false },
  error: null
}

afterEach(() => {
  vi.restoreAllMocks()
})

interface Recorded {
  readonly updates: FollowedUpdate[]
  readonly failures: { readonly session: SessionRef; readonly message: string }[]
}

function reconcileWith({
  manager,
  follow,
  recorded
}: {
  readonly manager: SessionFollowManager
  readonly follow: readonly SessionRef[]
  readonly recorded: Recorded
}): Promise<ReconcileOutcome> {
  return manager.reconcile({
    follow,
    resumeFrom: (): { readonly afterSequence: number } => ({ afterSequence: 0 }),
    onUpdate: (update: FollowedUpdate): void => {
      recorded.updates.push(update)
    },
    onFailure: (failure: { readonly session: SessionRef; readonly message: string }): void => {
      recorded.failures.push(failure)
    }
  })
}

function setup(): { readonly scripted: ScriptedDesktopBridge; readonly manager: SessionFollowManager; readonly recorded: Recorded } {
  const scripted: ScriptedDesktopBridge = createScriptedBridge({ sessions: [] })
  return { scripted, manager: new SessionFollowManager({ bridge: scripted.bridge }), recorded: { updates: [], failures: [] } }
}

describe('SessionFollowManager.reconcile', () => {
  it('starts missing follows and stops extra ones, every stop before any start', async () => {
    const { scripted, manager, recorded } = setup()
    await reconcileWith({ manager, follow: [MAIN, CHILD], recorded })

    await reconcileWith({ manager, follow: [MAIN, OTHER], recorded })

    expect(scripted.openFollowSessionIds()).toEqual([MAIN.sessionId, OTHER.sessionId])
    expect(scripted.followLog).toEqual([`start:${MAIN.sessionId}`, `start:${CHILD.sessionId}`, `stop:${CHILD.sessionId}`, `start:${OTHER.sessionId}`])
    expect(manager.followedCount()).toBe(2)
  })

  it('does nothing when the followed set already matches', async () => {
    const { scripted, manager, recorded } = setup()
    await reconcileWith({ manager, follow: [MAIN], recorded })

    await reconcileWith({ manager, follow: [MAIN], recorded })

    expect(scripted.callsTo('followSessionHistory')).toHaveLength(1)
  })

  it('drops an answer that arrives after its follow was released, and unsubscribes it', async () => {
    const { scripted, manager, recorded } = setup()
    let answer: () => void = (): void => undefined
    scripted.script.followSessionHistory = (): Promise<void> => new Promise<void>((resolve: () => void): void => {
      answer = resolve
    })
    const starting: Promise<ReconcileOutcome> = reconcileWith({ manager, follow: [CHILD], recorded })
    await vi.waitFor(() => expect(scripted.callsTo('followSessionHistory')).toHaveLength(1))

    manager.releaseAll()
    answer()
    await starting
    scripted.emitFollowUpdateTo({ sessionId: CHILD.sessionId, update: EVENTS_UPDATE })

    expect(scripted.openFollowCount()).toBe(0)
    expect(manager.isFollowing(CHILD)).toBe(false)
    expect(recorded.updates).toEqual([])
  })

  it('lowers the node budget on too_many_subscriptions instead of failing the tab', async () => {
    const { scripted, manager, recorded } = setup()
    const warn = vi.spyOn(console, 'warn').mockImplementation((): void => undefined)
    scripted.script.followSessionHistory = async ({ sessionId }): Promise<void> => {
      if (sessionId === OTHER.sessionId) throw new DesktopBridgeError({ code: 'too_many_subscriptions', message: 'Too many.' })
    }

    const outcome: ReconcileOutcome = await reconcileWith({ manager, follow: [MAIN, OTHER], recorded })

    expect(outcome.budgetLowered).toBe(true)
    expect(manager.budgetFor({ nodeId: 'local' })).toBe(MAX_CONCURRENT_FOLLOWS - 1)
    expect(manager.budgetFor({ nodeId: REMOTE_NODE })).toBe(MAX_CONCURRENT_FOLLOWS)
    expect(recorded.failures).toEqual([])
    expect(manager.isFollowing(OTHER)).toBe(false)
    expect(warn).toHaveBeenCalledWith('[slo-desktop] follow budget lowered', { nodeId: 'local', budget: MAX_CONCURRENT_FOLLOWS - 1 })
  })

  it('reports another start failure once and does not retry it until asked', async () => {
    const { scripted, manager, recorded } = setup()
    scripted.script.followSessionHistory = async (): Promise<void> => {
      throw new DesktopBridgeError({ code: 'session_not_found', message: 'No session has that id.' })
    }
    await reconcileWith({ manager, follow: [CHILD], recorded })
    await reconcileWith({ manager, follow: [CHILD], recorded })

    expect(recorded.failures).toEqual([{ session: CHILD, message: 'No session has that id.' }])
    expect(scripted.callsTo('followSessionHistory')).toHaveLength(1)

    manager.retry({ session: CHILD })
    await reconcileWith({ manager, follow: [CHILD], recorded })
    expect(scripted.callsTo('followSessionHistory')).toHaveLength(2)
  })

  it('routes each update to its own session, and ends a follow the helper failed', async () => {
    const { scripted, manager, recorded } = setup()
    await reconcileWith({ manager, follow: [MAIN, CHILD], recorded })
    const failed: HistoryFollowUpdate = { kind: 'follow_failed', page: null, error: { code: 'history_unavailable', message: 'gone' } }

    scripted.emitFollowUpdateTo({ sessionId: CHILD.sessionId, update: EVENTS_UPDATE })
    scripted.emitFollowUpdateTo({ sessionId: MAIN.sessionId, update: failed })

    expect(recorded.updates).toEqual([
      { session: CHILD, update: EVENTS_UPDATE },
      { session: MAIN, update: failed }
    ])
    expect(manager.isFollowing(MAIN)).toBe(false)
    expect(scripted.openFollowSessionIds()).toEqual([CHILD.sessionId])
  })
})

describe('SessionFollowManager release', () => {
  it('releaseNode stops only that node and restores its budget', async () => {
    const { scripted, manager, recorded } = setup()
    vi.spyOn(console, 'warn').mockImplementation((): void => undefined)
    scripted.script.followSessionHistory = async ({ sessionId }): Promise<void> => {
      if (sessionId === OTHER.sessionId) throw new DesktopBridgeError({ code: 'too_many_subscriptions', message: 'Too many.' })
    }
    await reconcileWith({ manager, follow: [MAIN, REMOTE, OTHER], recorded })

    manager.releaseNode({ nodeId: 'local' })

    expect(scripted.openFollowSessionIds()).toEqual([REMOTE.sessionId])
    expect(manager.budgetFor({ nodeId: 'local' })).toBe(MAX_CONCURRENT_FOLLOWS)
  })

  it('releaseAll stops every follow', async () => {
    const { scripted, manager, recorded } = setup()
    await reconcileWith({ manager, follow: [MAIN, CHILD, REMOTE], recorded })

    manager.releaseAll()

    expect(scripted.openFollowCount()).toBe(0)
    expect(manager.followedCount()).toBe(0)
  })
})
