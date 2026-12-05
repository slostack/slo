import type { HistoryFollowUpdate, NodeId, SessionRef, SloDesktopBridge } from '../../../shared/contract'
import { bridgeErrorCodeOf, describeError } from '../app/bridgeErrors'
import { sessionKeyOf } from '../nodes/sessionRef'
import { MAX_CONCURRENT_FOLLOWS } from './tabFollowPlanner'

/**
 * The one owner of the window's live follows (114 §5.3). It replaces the single `unsubscribeFollow` of 113:
 * callers say which sessions should be followed and the manager starts, stops and guards the subscriptions.
 * Which sessions *should* be followed is the planner's decision (`planTabFollows`).
 *
 * Every follow travels through the node's one helper (one helper per node, RESEARCH.md); the manager never
 * starts a process, it only asks for subscriptions, so the per-node budget is what keeps the helper under its cap.
 */

/** One update from a followed session. */
export interface FollowedUpdate {
  readonly session: SessionRef
  readonly update: HistoryFollowUpdate
}

/** Where a new follow starts: the transcript's last applied sequence, and the revision of the page it read, if any. */
export interface FollowPosition {
  readonly afterSequence: number
  readonly revision?: string
}

export interface ReconcileFollowsOptions {
  /** The sessions to follow after this call, most important first. */
  readonly follow: readonly SessionRef[]
  readonly resumeFrom: (session: SessionRef) => FollowPosition
  readonly onUpdate: (input: FollowedUpdate) => void
  /** A follow that could not start (a refusal at the minimum budget included). It is not retried until `retry`. */
  readonly onFailure: (input: { readonly session: SessionRef; readonly message: string }) => void
}

export interface ReconcileOutcome {
  /** True when a node refused a follow for its cap during this call; plan again under the lower budget. */
  readonly budgetLowered: boolean
}

export interface SessionFollowManagerOptions {
  readonly bridge: Pick<SloDesktopBridge, 'followSessionHistory'>
}

/** The lowest budget a refusal can bring a node to: the viewed tab keeps a slot. */
const MIN_FOLLOW_BUDGET: number = 1

/** One follow, from the moment it was asked for. */
interface FollowEntry {
  readonly session: SessionRef
  /** Identifies this follow. An answer or update carrying another version belongs to a released follow. */
  readonly version: number
  /** Null while the helper has not answered yet. */
  readonly unsubscribe: (() => void) | null
}

export class SessionFollowManager {
  private readonly bridge: SessionFollowManagerOptions['bridge']
  /** By `sessionKeyOf`: every follow asked for and not released. */
  private readonly entryBySessionKey: Map<string, FollowEntry> = new Map()
  /** By `sessionKeyOf`: follows the helper ended or refused. `reconcile` leaves them alone until `retry` or a node release. */
  private readonly haltedSessionKeys: Set<string> = new Set()
  /** Lowered budgets by node. A node without an entry has {@link MAX_CONCURRENT_FOLLOWS}. */
  private readonly budgetByNodeId: Map<NodeId, number> = new Map()
  private lastVersion: number = 0

  constructor({ bridge }: SessionFollowManagerOptions) {
    this.bridge = bridge
  }

  /**
   * Make the followed set equal to `follow`: start the missing follows and stop the extra ones. Idempotent.
   *
   * Every stop is sent before any start, so a node stays within its budget while the helper handles them in
   * order (114 §5.3 rule 1). Halted sessions are skipped. A start refused with `too_many_subscriptions` lowers
   * that node's budget by one instead of failing (rule 3).
   *
   * @param {ReconcileFollowsOptions} options - The sessions to follow and the callbacks for their updates.
   * @returns {Promise<ReconcileOutcome>} Whether a budget was lowered, once every start has been answered.
   */
  async reconcile({ follow, resumeFrom, onUpdate, onFailure }: ReconcileFollowsOptions): Promise<ReconcileOutcome> {
    const wantedKeys: ReadonlySet<string> = new Set(follow.map((session: SessionRef): string => sessionKeyOf(session)))
    for (const [sessionKey, entry] of [...this.entryBySessionKey]) {
      if (!wantedKeys.has(sessionKey)) this.release({ sessionKey, entry })
    }
    const missing: SessionRef[] = follow.filter((session: SessionRef): boolean => {
      const sessionKey: string = sessionKeyOf(session)
      return !this.entryBySessionKey.has(sessionKey) && !this.haltedSessionKeys.has(sessionKey)
    })
    const lowered: boolean[] = await Promise.all(
      missing.map((session: SessionRef): Promise<boolean> => this.start({ session, position: resumeFrom(session), onUpdate, onFailure }))
    )
    return { budgetLowered: lowered.includes(true) }
  }

  /** Stop every follow. Used when the selection is cleared and on dispose. */
  releaseAll(): void {
    for (const [sessionKey, entry] of [...this.entryBySessionKey]) this.release({ sessionKey, entry })
    this.haltedSessionKeys.clear()
  }

  /**
   * Stop the follows on one node, because its helper went away. The node's next helper is a new object, so its
   * budget and its halted follows start over.
   *
   * @param {object} input - The node.
   * @param {NodeId} input.nodeId - The node whose helper dropped.
   */
  releaseNode({ nodeId }: { readonly nodeId: NodeId }): void {
    for (const [sessionKey, entry] of [...this.entryBySessionKey]) {
      if (entry.session.nodeId === nodeId) this.release({ sessionKey, entry })
    }
    for (const sessionKey of [...this.haltedSessionKeys]) {
      if (sessionKey.startsWith(`${nodeId}:`)) this.haltedSessionKeys.delete(sessionKey)
    }
    this.budgetByNodeId.delete(nodeId)
  }

  /**
   * Let a halted session be followed again by the next `reconcile` (the user selected it again).
   *
   * @param {object} input - The session.
   * @param {SessionRef} input.session - The session to allow.
   */
  retry({ session }: { readonly session: SessionRef }): void {
    this.haltedSessionKeys.delete(sessionKeyOf(session))
  }

  /** True while a follow of the session is asked for or running. */
  isFollowing(session: SessionRef): boolean {
    return this.entryBySessionKey.has(sessionKeyOf(session))
  }

  /** The sessions followed now, in the order they were asked for. */
  followedSessions(): SessionRef[] {
    return [...this.entryBySessionKey.values()].map((entry: FollowEntry): SessionRef => entry.session)
  }

  /** How many follows are asked for or running, all nodes together. For tests and the performance budget. */
  followedCount(): number {
    return this.entryBySessionKey.size
  }

  /**
   * The follow budget of one node.
   *
   * @param {object} input - The node.
   * @param {NodeId} input.nodeId - The node.
   * @returns {number} {@link MAX_CONCURRENT_FOLLOWS}, less one per refusal since the node's helper last changed.
   */
  budgetFor({ nodeId }: { readonly nodeId: NodeId }): number {
    return this.budgetByNodeId.get(nodeId) ?? MAX_CONCURRENT_FOLLOWS
  }

  /** Ask for one follow. Resolves true when the node refused it for its cap. Never rejects. */
  private async start({
    session,
    position,
    onUpdate,
    onFailure
  }: {
    readonly session: SessionRef
    readonly position: FollowPosition
    readonly onUpdate: ReconcileFollowsOptions['onUpdate']
    readonly onFailure: ReconcileFollowsOptions['onFailure']
  }): Promise<boolean> {
    const sessionKey: string = sessionKeyOf(session)
    this.lastVersion += 1
    const version: number = this.lastVersion
    this.entryBySessionKey.set(sessionKey, { session, version, unsubscribe: null })
    try {
      const unsubscribe: () => void = await this.bridge.followSessionHistory({
        sessionId: session.sessionId,
        nodeId: session.nodeId,
        afterSequence: position.afterSequence,
        revision: position.revision,
        onUpdate: (update: HistoryFollowUpdate): void => this.routeUpdate({ sessionKey, version, update, onUpdate })
      })
      if (!this.isCurrent({ sessionKey, version })) {
        unsubscribe()
        return false
      }
      this.entryBySessionKey.set(sessionKey, { session, version, unsubscribe })
      return false
    } catch (error: unknown) {
      if (!this.isCurrent({ sessionKey, version })) return false
      this.entryBySessionKey.delete(sessionKey)
      const isCapRefusal: boolean = bridgeErrorCodeOf(error) === 'too_many_subscriptions'
      if (isCapRefusal && this.lowerBudget({ nodeId: session.nodeId })) return true
      this.haltedSessionKeys.add(sessionKey)
      onFailure({ session, message: describeError(error) })
      return false
    }
  }

  /** Hand an update of the current follow to the caller. A failed follow is over: the helper ended it. */
  private routeUpdate({
    sessionKey,
    version,
    update,
    onUpdate
  }: {
    readonly sessionKey: string
    readonly version: number
    readonly update: HistoryFollowUpdate
    readonly onUpdate: ReconcileFollowsOptions['onUpdate']
  }): void {
    const entry: FollowEntry | undefined = this.entryBySessionKey.get(sessionKey)
    if (entry === undefined || entry.version !== version) return
    if (update.kind === 'follow_failed') {
      this.release({ sessionKey, entry })
      this.haltedSessionKeys.add(sessionKey)
    }
    onUpdate({ session: entry.session, update })
  }

  /** Forget a follow and stop it. An answer still on its way finds the entry gone and unsubscribes itself. */
  private release({ sessionKey, entry }: { readonly sessionKey: string; readonly entry: FollowEntry }): void {
    this.entryBySessionKey.delete(sessionKey)
    entry.unsubscribe?.()
  }

  private isCurrent({ sessionKey, version }: { readonly sessionKey: string; readonly version: number }): boolean {
    return this.entryBySessionKey.get(sessionKey)?.version === version
  }

  /** Lower the node's budget by one, never below {@link MIN_FOLLOW_BUDGET}. Returns false when it was already at the minimum. */
  private lowerBudget({ nodeId }: { readonly nodeId: NodeId }): boolean {
    const previousBudget: number = this.budgetFor({ nodeId })
    if (previousBudget <= MIN_FOLLOW_BUDGET) return false
    const budget: number = previousBudget - 1
    this.budgetByNodeId.set(nodeId, budget)
    console.warn('[slo-desktop] follow budget lowered', { nodeId, budget })
    return true
  }
}
