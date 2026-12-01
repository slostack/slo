/**
 * The follow subscriptions one window holds in the helpers (113.a.2.1 §6.5, 113.a.2.9 §6). A helper keeps a
 * subscription until it is stopped, and a window that closes, reloads or crashes cannot stop its own. This
 * registry remembers the node and the helper of each subscription, so the window's owner can stop every one
 * of them where it started.
 *
 * A subscription belongs to one helper process. A remote node gets a new helper on every connection, so a
 * subscription of an earlier connection is already gone, and the node's new helper must not be asked to stop it.
 *
 * This module imports nothing from `electron`, so tests can load it without the Electron binary.
 */
import type { NodeId } from '../../shared/contract'

/** Where a subscription lives: the node, and the helper of that node that started it. */
export interface HeldFollow<THelper> {
  readonly nodeId: NodeId
  readonly helper: THelper
}

export interface FollowRegistryOptions<THelper> {
  /**
   * Stops one subscription in the helper that started it. A failure is logged and never thrown: a helper drops
   * every subscription when it exits, so a failed stop leaves nothing running that outlives the helper.
   */
  readonly stopSubscription: (input: HeldFollow<THelper> & { readonly subscriptionId: string }) => Promise<void>
}

interface StartedFollow {
  readonly subscriptionId: string
}

/**
 * The subscriptions of one window, where each one lives, and the stop that releases them. `THelper` is the
 * helper type of the caller; the registry only keeps it and hands it back.
 */
export class FollowRegistry<THelper> {
  private readonly stopSubscription: FollowRegistryOptions<THelper>['stopSubscription']
  /** Keys are the subscriptions this window holds; each value is the node and helper that hold it. */
  private readonly followBySubscriptionId: Map<string, HeldFollow<THelper>> = new Map<string, HeldFollow<THelper>>()
  /**
   * Counts releases. A follow request that started before a release belongs to a page that is gone,
   * so its subscription is stopped as soon as it is answered.
   */
  private releaseCount: number = 0

  constructor({ stopSubscription }: FollowRegistryOptions<THelper>) {
    this.stopSubscription = stopSubscription
  }

  /**
   * Runs one follow request and keeps its subscription, with the node and helper that answer it, until it is
   * forgotten or released.
   *
   * @param {HeldFollow<THelper> & { start: () => Promise<TStarted> }} input - The node and helper the request
   * goes to, and the request itself.
   * @returns {Promise<TStarted>} The answer of the request, unchanged.
   */
  async track<TStarted extends StartedFollow>({
    nodeId,
    helper,
    start
  }: HeldFollow<THelper> & { readonly start: () => Promise<TStarted> }): Promise<TStarted> {
    const releaseCountAtStart: number = this.releaseCount
    const started: TStarted = await start()
    if (releaseCountAtStart !== this.releaseCount) {
      await this.stopOne({ nodeId, helper, subscriptionId: started.subscriptionId })
      return started
    }
    this.followBySubscriptionId.set(started.subscriptionId, { nodeId, helper })
    return started
  }

  /**
   * Returns where a subscription this window still holds was started.
   *
   * @returns {HeldFollow<THelper> | null} The node and helper, or null when the subscription is unknown or was forgotten.
   */
  followOf({ subscriptionId }: { readonly subscriptionId: string }): HeldFollow<THelper> | null {
    return this.followBySubscriptionId.get(subscriptionId) ?? null
  }

  /** Forgets a subscription that was stopped by its own request, so a later release does not stop it again. */
  forget({ subscriptionId }: { readonly subscriptionId: string }): void {
    this.followBySubscriptionId.delete(subscriptionId)
  }

  /**
   * Stops every subscription this window holds, each in the helper that started it. Called when the window
   * closes, reloads, or its renderer process is gone. Each stop is attempted, even when an earlier one fails.
   */
  async releaseAll(): Promise<void> {
    this.releaseCount += 1
    const held: [string, HeldFollow<THelper>][] = [...this.followBySubscriptionId]
    this.followBySubscriptionId.clear()
    await Promise.all(
      held.map(
        ([subscriptionId, follow]: [string, HeldFollow<THelper>]): Promise<void> =>
          this.stopOne({ ...follow, subscriptionId })
      )
    )
  }

  private async stopOne(follow: HeldFollow<THelper> & { readonly subscriptionId: string }): Promise<void> {
    try {
      await this.stopSubscription(follow)
    } catch (error: unknown) {
      console.error('[slo-desktop] could not stop a history follow', error)
    }
  }
}
