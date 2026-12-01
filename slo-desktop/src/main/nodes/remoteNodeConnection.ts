/**
 * One remote node reached over SSH (113.a.2.9 §5, 113.a.2.11 §5). It runs the capability probe that proves the
 * node's Slo can run a desktop helper, then the `ssh … slo desktop-helper` child, polls its sessions, retries
 * after a retryable failure, and holds the state the sidebar shows.
 *
 * Callers ask the connection to connect or disconnect. They never set its state. Every attempt has a generation
 * number. The callbacks of an attempt that has ended check it and do nothing, so a late exit, answer or stderr
 * line cannot change the state of a newer attempt.
 *
 * One child at a time (113.a.2.11 §5): a probe or a helper starts only when no child of this node is alive.
 * Before that start, the live children are stopped and their exit is awaited. This is the only place a child
 * is started, so the node never has two children at once, whichever retry, connect or disconnect caused it.
 */
import type { HelperEventFrame } from '../helper/helperContract'
import { SloHelperProcess } from '../helper/sloHelperProcess'
import type { RemoteNodeRow } from '../catalog/catalogDatabase'
import type { ProcessCommand, ProcessExit } from '../process/lineProcess'
import {
  DesktopBridgeError,
  type LocalSessionSummary,
  type NodeFailure,
  type NodeView,
  type SidebarSession
} from '../../shared/contract'
import { CapabilityProbe, type CapabilityProbeResult } from './capabilityProbe'
import { classifyCapabilityProbe, classifyNodeExit, classifyProbeError } from './nodeFailure'
import { buildRemoteCapabilityProbeCommand, buildRemoteHelperCommand, formatNodeTarget } from './sshCommand'

/** A probe without an answer after this long fails with `timeout`. ssh may need its full connect timeout first. */
export const NODE_PROBE_TIMEOUT_MS: number = 20_000

/**
 * The capability probe gets this long to exit before it is killed and the attempt fails with `timeout`
 * (113.a.2.11 §5). It covers ssh's connect timeout and the remote shell's start-up.
 */
export const CAPABILITY_PROBE_TIMEOUT_MS: number = 15_000

/** Interval between two session list reads while the node is connected. */
export const REMOTE_SESSION_POLL_MS: number = 5_000

/** Delays before the automatic attempts. After the last delay, the last one repeats. */
export const RECONNECT_DELAYS_MS: readonly number[] = [2_000, 5_000, 15_000, 30_000, 60_000]

/**
 * Automatic attempts in a row before the node stays `failed` with no next attempt (113.a.2.11 §5). A connect
 * from the user, or the one at launch, starts a new run. So does a connection that held for
 * {@link STABLE_CONNECTION_MS}.
 */
export const MAX_AUTOMATIC_ATTEMPTS: number = 5

/**
 * How long a node must stay connected before its automatic attempts count from zero again. A node that connects
 * and drops sooner keeps its count, so a helper that answers once and then dies cannot be started without end
 * (113.a.2.11 §5). It equals the longest reconnect delay.
 */
export const STABLE_CONNECTION_MS: number = 60_000

/**
 * How long after this connection stopped its own helper an exit 75 still gets one retry (113.a.2.11 §5). A helper
 * holds its instance lock until its process exits, which can be a moment after its ssh child has ended.
 */
export const OWN_STOP_GRACE_MS: number = 10_000

/** The delay before that one retry. It gives the stopped helper time to exit and free its lock. */
export const HELPER_RELEASE_RETRY_DELAY_MS: number = 3_000

/** Characters of stderr kept for the current child. Older text is dropped. */
export const STDERR_TAIL_MAX_CHARS: number = 4_096

/** The waits of a connection. Tests pass short real values; production uses the constants above. */
export interface RemoteNodeTimings {
  readonly capabilityProbeTimeoutMs: number
  readonly probeTimeoutMs: number
  readonly sessionPollMs: number
  readonly reconnectDelaysMs: readonly number[]
  /** Milliseconds a node must stay connected before its automatic attempts count from zero again. */
  readonly stableConnectionMs: number
  /** Milliseconds after this connection's own stop of its helper in which an exit 75 gets one retry. */
  readonly ownStopGraceMs: number
  /** Milliseconds before that one retry. */
  readonly helperReleaseRetryDelayMs: number
}

/** Inputs for {@link RemoteNodeConnection}. */
export interface RemoteNodeConnectionOptions {
  /** The saved node. Its address is validated when the connection is built. */
  readonly node: RemoteNodeRow
  /** The ssh executable and leading arguments. Tests pass a fake ssh here. */
  readonly ssh: ProcessCommand
  readonly clock: () => Date
  /** Called when the state, the failure or the planned attempt time changes. A poll alone does not call it. */
  readonly onChange: (view: NodeView) => void
  /** Receives the event frames of the current attempt's helper, unchanged. */
  readonly onEvent: (frame: HelperEventFrame) => void
  /** Overrides the production waits. */
  readonly timings?: RemoteNodeTimings
  /** Automatic attempts in a row before the node stays failed. Defaults to {@link MAX_AUTOMATIC_ATTEMPTS}. */
  readonly maxAutomaticAttempts?: number
}

const PRODUCTION_TIMINGS: RemoteNodeTimings = {
  capabilityProbeTimeoutMs: CAPABILITY_PROBE_TIMEOUT_MS,
  probeTimeoutMs: NODE_PROBE_TIMEOUT_MS,
  sessionPollMs: REMOTE_SESSION_POLL_MS,
  reconnectDelaysMs: RECONNECT_DELAYS_MS,
  stableConnectionMs: STABLE_CONNECTION_MS,
  ownStopGraceMs: OWN_STOP_GRACE_MS,
  helperReleaseRetryDelayMs: HELPER_RELEASE_RETRY_DELAY_MS
}

const NODE_NOT_CONNECTED_MESSAGE: string = 'This node is not connected.'
const NODE_LOG_NAME: string = 'slo-node'

interface FailedConnectionState {
  readonly phase: 'failed'
  readonly failure: NodeFailure
  /** Time of the planned automatic attempt. Null when the failure does not retry, or the cap was reached. */
  readonly nextAttemptAt: Date | null
}

/** The state the connection is in. Only the connection changes it. */
type ConnectionState =
  | { readonly phase: 'disconnected' }
  | { readonly phase: 'connecting' }
  | { readonly phase: 'connected'; readonly sessions: readonly SidebarSession[] }
  | FailedConnectionState

/** A child process of this node: the capability probe or the helper. Both stop the same way. */
interface NodeChild {
  stop(): Promise<void>
}

/**
 * Keeps one node connected: runs the capability probe, starts the helper child, polls its sessions, and retries
 * after a retryable failure. `connect` and `disconnect` are the only ways in; `view` and `sessions` are the reads.
 */
export class RemoteNodeConnection {
  readonly nodeId: string
  private readonly node: RemoteNodeRow
  private readonly capabilityProbeCommand: ProcessCommand
  private readonly helperCommand: ProcessCommand
  private readonly clock: () => Date
  private readonly onChange: (view: NodeView) => void
  private readonly onEvent: (frame: HelperEventFrame) => void
  private readonly timings: RemoteNodeTimings
  private readonly maxAutomaticAttempts: number
  private state: ConnectionState = { phase: 'disconnected' }
  /** UTC ISO-8601 time of the last successful session list. Null before the first one. */
  private sessionsReadAt: string | null = null
  /** Increases when an attempt begins and when it ends. Callbacks of any other number are stale. */
  private generation: number = 0
  /** The helper of the current attempt. Null once that attempt has ended. */
  private currentHelper: SloHelperProcess | null = null
  /**
   * Children that have not reported their exit. A child starts only when this set is empty, so the node never
   * has two children alive. `disconnect` waits for all of them.
   */
  private readonly liveChildren: Set<NodeChild> = new Set<NodeChild>()
  /** Children this connection asked to stop that have not reported their exit. */
  private readonly childrenBeingStopped: Set<NodeChild> = new Set<NodeChild>()
  /**
   * Epoch milliseconds when a helper that this connection stopped itself last exited. Null when there was none, or
   * once an exit 75 has read it: the one retry it allows is used, or was refused (113.a.2.11 §5).
   */
  private ownHelperStopAtMs: number | null = null
  private stderrTail: string = ''
  /**
   * Automatic attempts scheduled since the last connect call or the last connection that held for the stable
   * time. It picks the next delay and enforces the cap. Nothing else sets it back to zero.
   */
  private automaticAttemptsInARow: number = 0
  private retryTimer: ReturnType<typeof setTimeout> | null = null
  /** Armed while connected. When it fires, the connection has held long enough to start a new run of attempts. */
  private stableConnectionTimer: ReturnType<typeof setTimeout> | null = null
  private pollTimer: ReturnType<typeof setTimeout> | null = null
  /** The state, failure and planned time last published. Equal values are not published again. */
  private publishedSignature: string

  constructor(options: RemoteNodeConnectionOptions) {
    this.nodeId = options.node.nodeId
    this.node = options.node
    this.capabilityProbeCommand = buildRemoteCapabilityProbeCommand({ ssh: options.ssh, node: options.node })
    this.helperCommand = buildRemoteHelperCommand({ ssh: options.ssh, node: options.node })
    this.clock = options.clock
    this.onChange = options.onChange
    this.onEvent = options.onEvent
    this.timings = options.timings ?? PRODUCTION_TIMINGS
    this.maxAutomaticAttempts = options.maxAutomaticAttempts ?? MAX_AUTOMATIC_ATTEMPTS
    this.publishedSignature = signatureOf({ view: this.view() })
  }

  /**
   * Starts an attempt to reach the node. Does nothing while the node is connecting or connected.
   * From `failed`, including a planned retry, the attempt starts now and the planned retry is cancelled. A connect
   * starts a new run of automatic attempts, so the cap counts from here.
   */
  connect(): void {
    if (this.state.phase === 'connecting' || this.state.phase === 'connected') return
    this.clearRetryTimer()
    this.automaticAttemptsInARow = 0
    this.beginAttempt()
  }

  /**
   * Cancels the planned retry and the poll, and stops every child. The node stays `disconnected` until
   * `connect` is called again. Resolves once every child has exited.
   */
  async disconnect(): Promise<void> {
    this.clearRetryTimer()
    this.endAttempt()
    this.state = { phase: 'disconnected' }
    this.publishIfChanged()
    await this.stopLiveChildren()
  }

  /**
   * Returns the node's state as the sidebar shows it.
   *
   * @returns {NodeView} The current view. `nodeId` is the saved node's id, and `target` is `[user@]host[:port]`.
   */
  view(): NodeView {
    const failedState: FailedConnectionState | null = this.state.phase === 'failed' ? this.state : null
    return {
      nodeId: this.nodeId,
      kind: 'ssh',
      label: this.node.label,
      target: formatNodeTarget({ node: this.node }),
      state: this.state.phase,
      failure: failedState?.failure ?? null,
      nextAttemptAt: failedState?.nextAttemptAt?.toISOString() ?? null,
      sessionsReadAt: this.sessionsReadAt
    }
  }

  /**
   * Returns the sessions of the last successful list, each with this node's id and `hostedByThisDesktop: false`.
   *
   * @returns {SidebarSession[]} The sessions, or an empty list unless the node is connected.
   */
  sessions(): SidebarSession[] {
    if (this.state.phase !== 'connected') return []
    return [...this.state.sessions]
  }

  /**
   * Returns the helper of the current connection, for requests to this node.
   *
   * @returns {SloHelperProcess} The helper of the connected attempt.
   * @throws {DesktopBridgeError} `node_not_connected` unless the node is connected.
   */
  helper(): SloHelperProcess {
    const connectedHelper: SloHelperProcess | null = this.state.phase === 'connected' ? this.currentHelper : null
    if (connectedHelper === null) {
      throw new DesktopBridgeError({ code: 'node_not_connected', message: NODE_NOT_CONNECTED_MESSAGE })
    }
    return connectedHelper
  }

  /** Starts a new attempt. Its capability probe starts as soon as no child of this node is alive. */
  private beginAttempt(): void {
    this.endAttempt()
    const generation: number = this.generation
    this.state = { phase: 'connecting' }
    this.publishIfChanged()
    this.startWhenNoChildIsAlive({
      generation,
      start: (): void => {
        this.startCapabilityProbe({ generation })
      }
    })
  }

  /**
   * Runs `start` for an attempt once no child of this node is alive (113.a.2.11 §5). When none is alive, `start`
   * runs at once. Otherwise the live children are stopped, and the check repeats after their exit, so `start`
   * never runs next to a live child. Nothing runs once the attempt has ended.
   */
  private startWhenNoChildIsAlive({
    generation,
    start
  }: {
    readonly generation: number
    readonly start: () => void
  }): void {
    if (generation !== this.generation) return
    if (this.liveChildren.size === 0) {
      start()
      return
    }
    void this.stopLiveChildren().then((): void => {
      this.startWhenNoChildIsAlive({ generation, start })
    })
  }

  /** Spawns the capability probe for this attempt. Its answer decides whether the helper starts. */
  private startCapabilityProbe({ generation }: { readonly generation: number }): void {
    const probe: CapabilityProbe = new CapabilityProbe({
      command: this.capabilityProbeCommand,
      timeoutMs: this.timings.capabilityProbeTimeoutMs,
      onStderr: (chunk: string): void => {
        this.recordStderr({ generation, chunk })
      },
      onExit: (result: CapabilityProbeResult): void => {
        this.liveChildren.delete(probe)
        this.childrenBeingStopped.delete(probe)
        this.recordCapabilityAnswer({ generation, result })
      }
    })
    this.stderrTail = ''
    this.liveChildren.add(probe)
    probe.start()
  }

  /**
   * A probe that does not prove a desktop helper ends the attempt, and no helper starts. A probe that does prove
   * it starts the helper. Every probe failure is classified (113.a.2.11 §5).
   */
  private recordCapabilityAnswer({
    generation,
    result
  }: {
    readonly generation: number
    readonly result: CapabilityProbeResult
  }): void {
    if (generation !== this.generation) return
    const failure: NodeFailure | null = classifyCapabilityProbe({ result, stderrTail: this.stderrTail })
    if (failure !== null) {
      this.failAttempt({ failure })
      return
    }
    this.startWhenNoChildIsAlive({ generation, start: (): void => this.startHelper({ generation }) })
  }

  /** Spawns the helper child and sends the probe request `list_sessions`. Every callback carries the generation. */
  private startHelper({ generation }: { readonly generation: number }): void {
    const helper: SloHelperProcess = new SloHelperProcess({
      command: this.helperCommand,
      onEvent: (frame: HelperEventFrame): void => {
        if (generation === this.generation) this.onEvent(frame)
      },
      onExit: (exit: ProcessExit): void => {
        this.liveChildren.delete(helper)
        if (this.childrenBeingStopped.delete(helper)) this.ownHelperStopAtMs = this.clock().getTime()
        this.recordChildExit({ generation, exit })
      },
      onStderr: (chunk: string): void => {
        this.recordStderr({ generation, chunk })
      }
    })
    this.stderrTail = ''
    this.currentHelper = helper
    this.liveChildren.add(helper)
    helper.start()
    void helper
      .request({ operation: 'list_sessions', payload: {}, timeoutMs: this.timings.probeTimeoutMs })
      .then(
        (sessions: LocalSessionSummary[]): void => {
          this.recordProbeAnswer({ generation, sessions })
        },
        (error: unknown): void => {
          this.recordProbeFailure({ generation, error })
        }
      )
  }

  /** Retires the current attempt. Its callbacks are stale from now on, and its poll and stable-time wait stop. */
  private endAttempt(): void {
    this.generation += 1
    this.currentHelper = null
    this.clearPollTimer()
    this.clearStableConnectionTimer()
  }

  private recordStderr({ generation, chunk }: { readonly generation: number; readonly chunk: string }): void {
    if (generation !== this.generation) return
    this.stderrTail = `${this.stderrTail}${chunk}`.slice(-STDERR_TAIL_MAX_CHARS)
  }

  private recordProbeAnswer({
    generation,
    sessions
  }: {
    readonly generation: number
    readonly sessions: readonly LocalSessionSummary[]
  }): void {
    if (generation !== this.generation) return
    this.state = { phase: 'connected', sessions: this.toSidebarSessions({ sessions }) }
    this.sessionsReadAt = this.clock().toISOString()
    this.schedulePoll({ generation })
    this.scheduleStableConnection()
    this.publishIfChanged()
  }

  /**
   * Starts a new run of automatic attempts once this connection has held for the stable time. A connection that
   * ends sooner clears the timer in `endAttempt`, so its attempt still counts toward the cap.
   */
  private scheduleStableConnection(): void {
    this.stableConnectionTimer = setTimeout((): void => {
      this.stableConnectionTimer = null
      this.automaticAttemptsInARow = 0
    }, this.timings.stableConnectionMs)
  }

  /**
   * A list request that fails with a classified error ends the attempt, and its child is stopped. An unavailable
   * helper has no failure of its own: the child's exit classifies the attempt.
   */
  private recordProbeFailure({ generation, error }: { readonly generation: number; readonly error: unknown }): void {
    if (generation !== this.generation) return
    const failure: NodeFailure | null = classifyProbeError({ error, stderrTail: this.stderrTail })
    if (failure === null) return
    this.failAttempt({ failure })
  }

  /**
   * The helper exited, or ssh itself did not start. A connected node that loses its child is `connection_lost`;
   * the rules of §5.3 classify the rest. An exit 75 right after this connection stopped its own helper gets one
   * retry, because that helper may still hold the lock while it exits (113.a.2.11 §5).
   */
  private recordChildExit({ generation, exit }: { readonly generation: number; readonly exit: ProcessExit }): void {
    if (generation !== this.generation) return
    const failure: NodeFailure = classifyNodeExit({
      exitCode: exit.code,
      spawnErrorCode: exit.spawnErrorCode,
      stderrTail: this.stderrTail,
      wasConnected: this.state.phase === 'connected'
    })
    if (failure.kind === 'helper_already_running' && this.takeOwnStopRetry()) {
      this.failAttempt({
        failure: { ...failure, willRetry: true },
        retryDelayMs: this.timings.helperReleaseRetryDelayMs
      })
      return
    }
    this.failAttempt({ failure })
  }

  /**
   * Reports whether an exit 75 may be retried once: only when this connection stopped its own helper within the
   * grace time. Reading it uses it up, so a second exit 75 is final until the connection stops a helper again.
   */
  private takeOwnStopRetry(): boolean {
    const stoppedAtMs: number | null = this.ownHelperStopAtMs
    this.ownHelperStopAtMs = null
    return stoppedAtMs !== null && this.clock().getTime() - stoppedAtMs <= this.timings.ownStopGraceMs
  }

  /**
   * Ends the attempt as failed. A child that is still running is stopped here, and the next attempt waits
   * for its exit before it starts anything (113.a.2.11 §5).
   */
  private failAttempt({
    failure,
    retryDelayMs
  }: {
    readonly failure: NodeFailure
    /** The delay before the retry. Defaults to the next reconnect delay. */
    readonly retryDelayMs?: number
  }): void {
    this.endAttempt()
    void this.stopLiveChildren()
    this.enterFailed({ failure, retryDelayMs })
  }

  /**
   * Shows the failure. A retryable failure whose attempt is not planned, because the cap was reached, is shown as
   * not retrying, so the sidebar does not promise a retry that will not come.
   */
  private enterFailed({
    failure,
    retryDelayMs
  }: {
    readonly failure: NodeFailure
    readonly retryDelayMs?: number
  }): void {
    const nextAttemptAt: Date | null = this.planRetry({ failure, retryDelayMs })
    const shownFailure: NodeFailure =
      nextAttemptAt === null && failure.willRetry ? { ...failure, willRetry: false } : failure
    this.state = { phase: 'failed', failure: shownFailure, nextAttemptAt }
    this.publishIfChanged()
  }

  /**
   * Arms the timer of the next automatic attempt. Returns its time, or null when the failure does not retry or the
   * automatic attempts in a row have reached the cap.
   */
  private planRetry({
    failure,
    retryDelayMs
  }: {
    readonly failure: NodeFailure
    readonly retryDelayMs?: number
  }): Date | null {
    if (!failure.willRetry || this.automaticAttemptsInARow >= this.maxAutomaticAttempts) return null
    const delayMs: number = retryDelayMs ?? this.nextRetryDelayMs()
    this.automaticAttemptsInARow += 1
    this.retryTimer = setTimeout((): void => {
      this.retryTimer = null
      this.beginAttempt()
    }, delayMs)
    return new Date(this.clock().getTime() + delayMs)
  }

  /** The delay before the next automatic attempt. The last configured delay repeats. */
  private nextRetryDelayMs(): number {
    const delays: readonly number[] = this.timings.reconnectDelaysMs
    return delays[Math.min(this.automaticAttemptsInARow, delays.length - 1)]
  }

  private schedulePoll({ generation }: { readonly generation: number }): void {
    this.pollTimer = setTimeout((): void => {
      this.pollTimer = null
      this.pollSessions({ generation })
    }, this.timings.sessionPollMs)
  }

  /** Reads the session list. Only one read is in flight, because the next one is scheduled when this one settles. */
  private pollSessions({ generation }: { readonly generation: number }): void {
    const helper: SloHelperProcess | null = this.currentHelper
    if (generation !== this.generation || helper === null) return
    void helper.request({ operation: 'list_sessions', payload: {} }).then(
      (sessions: LocalSessionSummary[]): void => {
        this.recordPollAnswer({ generation, sessions })
      },
      (error: unknown): void => {
        this.recordPollFailure({ generation, error })
      }
    )
  }

  /**
   * A poll replaces the list and its read time. It publishes nothing, because the node's state did not
   * change (§5.5).
   */
  private recordPollAnswer({
    generation,
    sessions
  }: {
    readonly generation: number
    readonly sessions: readonly LocalSessionSummary[]
  }): void {
    if (generation !== this.generation) return
    this.state = { phase: 'connected', sessions: this.toSidebarSessions({ sessions }) }
    this.sessionsReadAt = this.clock().toISOString()
    this.schedulePoll({ generation })
  }

  /** A failed poll keeps the last list and is logged. The next poll is still scheduled. */
  private recordPollFailure({ generation, error }: { readonly generation: number; readonly error: unknown }): void {
    if (generation !== this.generation) return
    const errorCode: string = error instanceof DesktopBridgeError ? error.code : 'unknown'
    console.error(`[${NODE_LOG_NAME}] session list failed: ${errorCode}`)
    this.schedulePoll({ generation })
  }

  private toSidebarSessions({ sessions }: { readonly sessions: readonly LocalSessionSummary[] }): SidebarSession[] {
    return sessions.map((session: LocalSessionSummary): SidebarSession => ({
      ...session,
      nodeId: this.nodeId,
      hidden: false,
      hostedByThisDesktop: false
    }))
  }

  /** Stops every child that has not reported its exit. Resolves once each has exited. */
  private async stopLiveChildren(): Promise<void> {
    const children: NodeChild[] = [...this.liveChildren]
    children.forEach((child: NodeChild): void => {
      this.childrenBeingStopped.add(child)
    })
    await Promise.all(children.map((child: NodeChild): Promise<void> => child.stop()))
  }

  /** Publishes the view only when its state, failure or planned attempt time differs from the last one published. */
  private publishIfChanged(): void {
    const view: NodeView = this.view()
    const signature: string = signatureOf({ view })
    if (signature === this.publishedSignature) return
    this.publishedSignature = signature
    this.onChange(view)
  }

  private clearRetryTimer(): void {
    if (this.retryTimer !== null) clearTimeout(this.retryTimer)
    this.retryTimer = null
  }

  private clearStableConnectionTimer(): void {
    if (this.stableConnectionTimer !== null) clearTimeout(this.stableConnectionTimer)
    this.stableConnectionTimer = null
  }

  private clearPollTimer(): void {
    if (this.pollTimer !== null) clearTimeout(this.pollTimer)
    this.pollTimer = null
  }
}

function signatureOf({ view }: { readonly view: NodeView }): string {
  return JSON.stringify({ state: view.state, failure: view.failure, nextAttemptAt: view.nextAttemptAt })
}
