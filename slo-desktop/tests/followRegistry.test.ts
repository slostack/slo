import { describe, expect, it, vi } from 'vitest'
import { FollowRegistry } from '../src/main/ipc/followRegistry'
import { LOCAL_NODE_ID, type NodeId } from '../src/shared/contract'

/** Follow subscriptions live in a helper until they are stopped, so a window that goes away must release its own. */

interface StartedFollow {
  readonly subscriptionId: string
}

interface StoppedFollow {
  readonly nodeId: NodeId
  readonly subscriptionId: string
}

/** Stands in for a helper process. The registry only keeps it and hands it back, so its identity is all that matters. */
interface FakeHelper {
  readonly name: string
}

const LOCAL_HELPER: FakeHelper = { name: 'local helper' }
const REMOTE_HELPER: FakeHelper = { name: 'remote helper of the first connection' }

/** A stop callback that records every subscription and the node it was asked to stop on. It stands in for the helper request. */
function recordingStop(): { readonly stopSubscription: (input: StoppedFollow) => Promise<void>; readonly stopped: StoppedFollow[] } {
  const stopped: StoppedFollow[] = []
  return {
    stopped,
    stopSubscription: async ({ nodeId, subscriptionId }: StoppedFollow): Promise<void> => {
      stopped.push({ nodeId, subscriptionId })
    }
  }
}

function stoppedSubscriptionIds({ stopped }: { readonly stopped: readonly StoppedFollow[] }): string[] {
  return stopped.map((follow: StoppedFollow): string => follow.subscriptionId).sort()
}

const FIRST_ID: string = '9b8a7f6e-5d4c-4b3a-8291-0f1e2d3c4b51'
const SECOND_ID: string = '9b8a7f6e-5d4c-4b3a-8291-0f1e2d3c4b52'
const REMOTE_NODE_ID: string = '4b7e0c52-7d6e-4a8f-9d3e-1c2b3a4f5e60'

describe('FollowRegistry', () => {
  it('stops every subscription a window still holds when the window releases them', async () => {
    const stop = recordingStop()
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({ stopSubscription: stop.stopSubscription })
    await registry.track({ nodeId: LOCAL_NODE_ID, helper: LOCAL_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: FIRST_ID }) })
    await registry.track({ nodeId: LOCAL_NODE_ID, helper: LOCAL_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: SECOND_ID }) })

    await registry.releaseAll()

    expect(stoppedSubscriptionIds({ stopped: stop.stopped })).toEqual([FIRST_ID, SECOND_ID].sort())
  })

  it('stops each subscription on the node that started it when two nodes hold follows (113.a.2.9 A14)', async () => {
    const stop = recordingStop()
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({ stopSubscription: stop.stopSubscription })
    await registry.track({ nodeId: LOCAL_NODE_ID, helper: LOCAL_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: FIRST_ID }) })
    await registry.track({ nodeId: REMOTE_NODE_ID, helper: REMOTE_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: SECOND_ID }) })

    await registry.releaseAll()

    expect([...stop.stopped].sort((left, right) => left.subscriptionId.localeCompare(right.subscriptionId))).toEqual([
      { nodeId: LOCAL_NODE_ID, subscriptionId: FIRST_ID },
      { nodeId: REMOTE_NODE_ID, subscriptionId: SECOND_ID }
    ])
  })

  it('holds six subscriptions of one window across two nodes and stops each in its own helper (114.a.3)', async () => {
    const stop = recordingStop()
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({ stopSubscription: stop.stopSubscription })
    const subscriptionIds: string[] = Array.from({ length: 6 }, (_: unknown, index: number): string => `9b8a7f6e-5d4c-4b3a-8291-0f1e2d3c4c0${index}`)
    for (const [index, subscriptionId] of subscriptionIds.entries()) {
      const isLocal: boolean = index < 4
      await registry.track({
        nodeId: isLocal ? LOCAL_NODE_ID : REMOTE_NODE_ID,
        helper: isLocal ? LOCAL_HELPER : REMOTE_HELPER,
        start: async (): Promise<StartedFollow> => ({ subscriptionId })
      })
    }

    expect(subscriptionIds.map((subscriptionId: string) => registry.followOf({ subscriptionId })?.helper)).toEqual([
      LOCAL_HELPER,
      LOCAL_HELPER,
      LOCAL_HELPER,
      LOCAL_HELPER,
      REMOTE_HELPER,
      REMOTE_HELPER
    ])

    await registry.releaseAll()

    expect(stoppedSubscriptionIds({ stopped: stop.stopped })).toEqual([...subscriptionIds].sort())
    expect(stop.stopped.filter((follow: StoppedFollow): boolean => follow.nodeId === REMOTE_NODE_ID)).toHaveLength(2)
  })

  it('reports the node and the helper that started a subscription until the subscription is forgotten', async () => {
    const stop = recordingStop()
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({ stopSubscription: stop.stopSubscription })
    await registry.track({ nodeId: REMOTE_NODE_ID, helper: REMOTE_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: FIRST_ID }) })

    expect(registry.followOf({ subscriptionId: FIRST_ID })).toEqual({ nodeId: REMOTE_NODE_ID, helper: REMOTE_HELPER })
    expect(registry.followOf({ subscriptionId: SECOND_ID })).toBeNull()

    registry.forget({ subscriptionId: FIRST_ID })

    expect(registry.followOf({ subscriptionId: FIRST_ID })).toBeNull()
  })

  it('WHEN a window releases its follows THEN each stop names the helper that started the follow, not only its node', async () => {
    const stoppedOn: FakeHelper[] = []
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({
      stopSubscription: async ({ helper }: { readonly helper: FakeHelper }): Promise<void> => {
        stoppedOn.push(helper)
      }
    })
    await registry.track({ nodeId: REMOTE_NODE_ID, helper: REMOTE_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: FIRST_ID }) })

    await registry.releaseAll()

    expect(stoppedOn).toEqual([REMOTE_HELPER])
  })

  it('forgets a subscription the renderer stopped itself, so a later release does not stop it again', async () => {
    const stop = recordingStop()
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({ stopSubscription: stop.stopSubscription })
    await registry.track({ nodeId: LOCAL_NODE_ID, helper: LOCAL_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: FIRST_ID }) })
    registry.forget({ subscriptionId: FIRST_ID })

    await registry.releaseAll()

    expect(stop.stopped).toEqual([])
  })

  it('stops a subscription that answers after the window released its subscriptions, on the node that started it', async () => {
    const stop = recordingStop()
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({ stopSubscription: stop.stopSubscription })
    let answerFollow: (started: StartedFollow) => void = () => undefined
    const pendingFollow: Promise<StartedFollow> = registry.track({
      nodeId: REMOTE_NODE_ID,
      helper: REMOTE_HELPER,
      start: (): Promise<StartedFollow> =>
        new Promise<StartedFollow>((resolve: (started: StartedFollow) => void): void => {
          answerFollow = resolve
        })
    })

    await registry.releaseAll()
    answerFollow({ subscriptionId: FIRST_ID })
    await pendingFollow

    expect(stop.stopped).toEqual([{ nodeId: REMOTE_NODE_ID, subscriptionId: FIRST_ID }])
  })

  it('keeps tracking subscriptions made after a release, for the reloaded page', async () => {
    const stop = recordingStop()
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({ stopSubscription: stop.stopSubscription })
    await registry.releaseAll()
    await registry.track({ nodeId: LOCAL_NODE_ID, helper: LOCAL_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: SECOND_ID }) })

    await registry.releaseAll()

    expect(stop.stopped).toEqual([{ nodeId: LOCAL_NODE_ID, subscriptionId: SECOND_ID }])
  })

  it('keeps releasing the other subscriptions when one stop fails, and does not throw', async () => {
    const stoppedIds: string[] = []
    const registry: FollowRegistry<FakeHelper> = new FollowRegistry<FakeHelper>({
      stopSubscription: async ({ subscriptionId }: StoppedFollow): Promise<void> => {
        if (subscriptionId === FIRST_ID) throw new Error('helper unavailable')
        stoppedIds.push(subscriptionId)
      }
    })
    const consoleError = vi.spyOn(console, 'error').mockImplementation(() => undefined)
    await registry.track({ nodeId: LOCAL_NODE_ID, helper: LOCAL_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: FIRST_ID }) })
    await registry.track({ nodeId: LOCAL_NODE_ID, helper: LOCAL_HELPER, start: async (): Promise<StartedFollow> => ({ subscriptionId: SECOND_ID }) })

    await expect(registry.releaseAll()).resolves.toBeUndefined()

    expect(stoppedIds).toEqual([SECOND_ID])
    expect(consoleError).toHaveBeenCalledTimes(1)
    consoleError.mockRestore()
  })
})
