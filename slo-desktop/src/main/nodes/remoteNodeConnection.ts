/**
 * One remote node reached over SSH (113.a.2.9 §5). It owns the `ssh … slo desktop-helper` child, the
 * probe that proves the login and the remote Slo, the session poll, the automatic retries and the state
 * the sidebar shows.
 *
 * Callers ask the connection to connect or disconnect. They never set its state. Every attempt has a
 * generation number. The callbacks of an attempt that has ended check it and do nothing, so a late exit,
 * answer or stderr line cannot change the state of a newer attempt.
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
import { classifyNodeExit, classifyProbeError } from './nodeFailure'
import { buildRemoteHelperCommand, formatNodeTarget } from './sshCommand'

/** A probe without an answer after this long fails with `timeout`. ssh may need its full connect timeout first. */
export const NODE_PROBE_TIMEOUT_MS: number = 20_000

/** Interval between two session list reads while the node is connected. */
export const REMOTE_SESSION_POLL_MS: number = 5_000

/** Delays before the automatic attempts. After the last delay, the last one repeats. */
export const RECONNECT_DELAYS_MS: readonly number[] = [2_000, 5_000, 15_000, 30_000, 60_000]

/** Characters of stderr kept for the current attempt. Older text is dropped. */
export const STDERR_TAIL_MAX_CHARS: number = 4_096

/** The waits of a connection. Tests pass short real values; production uses the constants above. */
export interface RemoteNodeTimings {
  readonly probeTimeoutMs: number
  readonly sessionPollMs: number
  readonly reconnectDelaysMs: readonly number[]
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
}

const PRODUCTION_TIMINGS: RemoteNodeTimings = {
  probeTimeoutMs: NODE_PROBE_TIMEOUT_MS,
  sessionPollMs: REMOTE_SESSION_POLL_MS,
  reconnectDelaysMs: RECONNECT_DELAYS_MS
}

const NODE_NOT_CONNECTED_MESSAGE: string = 'This node is not connected.'
const NODE_LOG_NAME: string = 'slo-node'

interface FailedConnectionState {
  readonly phase: 'failed'
  readonly failure: NodeFailure
  /** Time of the planned automatic attempt. Null when the failure does not retry. */
  readonly nextAttemptAt: Date | null
}

/** The state the connection is in. Only the connection changes it. */
type ConnectionState =
  | { readonly phase: 'disconnected' }
  | { readonly phase: 'connecting' }
  | { readonly phase: 'connected'; readonly sessions: readonly SidebarSession[] }
  | FailedConnectionState

/**
 * Keeps one node connected: spawns the child, probes it, polls its sessions, and retries after a
 * retryable failure. `connect` and `disconnect` are the only ways in; `view` and `sessions` are the reads.
 */
export class RemoteNodeConnection {
  readonly nodeId: string
  private readonly node: RemoteNodeRow
  private readonly helperCommand: ProcessCommand
  private readonly clock: () => Date
  private readonly onChange: (view: NodeView) => void
  private readonly onEvent: (frame: HelperEventFrame) => void
  private readonly timings: RemoteNodeTimings
  private state: ConnectionState = { phase: 'disconnected' }
  /** UTC ISO-8601 time of the last successful session list. Null before the first one. */
  private sessionsReadAt: string | null = null
  /** Increases when an attempt begins and when it ends. Callbacks of any other number are stale. */
  private generation: number = 0
  /** The helper of the current attempt. Null once that attempt has ended. */
  private currentHelper: SloHelperProcess | null = null
  /** Helpers that have not reported their exit yet. `disconnect` waits for all of them. */
  private readonly liveHelpers: Set<SloHelperProcess> = new Set<SloHelperProcess>()
  private stderrTail: string = ''
  /** Failed attempts since the last success. It picks the next retry delay. */
  private retryCount: number = 0
  private retryTimer: ReturnType<typeof setTimeout> | null = null
  private pollTimer: ReturnType<typeof setTimeout> | null = null
  /** The state, failure and planned time last published. Equal values are not published again. */
  private publishedSignature: string

  constructor(options: RemoteNodeConnectionOptions) {
    this.nodeId = options.node.nodeId
    this.node = options.node
    this.helperCommand = buildRemoteHelperCommand({ ssh: options.ssh, node: options.node })
    this.clock = options.clock
    this.onChange = options.onChange
    this.onEvent = options.onEvent
    this.timings = options.timings ?? PRODUCTION_TIMINGS
    this.publishedSignature = signatureOf({ view: this.view() })
  }

  /**
   * Starts an attempt to reach the node. Does nothing while the node is connecting or connected.
   * From `failed`, including a planned retry, the attempt starts now and the planned retry is cancelled.
   */
  connect(): void {
    if (this.state.phase === 'connecting' || this.state.phase === 'connected') return
    this.clearRetryTimer()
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
    await this.stopLiveHelpers()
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

  private beginAttempt(): void {
    this.generation += 1
    this.stderrTail = ''
    this.state = { phase: 'connecting' }
    this.startHelper({ generation: this.generation })
    this.publishIfChanged()
  }

  /** Spawns the child and sends the probe. Every callback of the child and the probe carries the generation. */
  private startHelper({ generation }: { readonly generation: number }): void {
    const helper: SloHelperProcess = new SloHelperProcess({
      command: this.helperCommand,
      onEvent: (frame: HelperEventFrame): void => {
        if (generation === this.generation) this.onEvent(frame)
      },
      onExit: (exit: ProcessExit): void => {
        this.liveHelpers.delete(helper)
        this.recordChildExit({ generation, exit })
      },
      onStderr: (chunk: string): void => {
        this.recordStderr({ generation, chunk })
      }
    })
    this.currentHelper = helper
    this.liveHelpers.add(helper)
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

  /** Retires the current attempt. Its callbacks are stale from now on, and its poll stops. */
  private endAttempt(): void {
    this.generation += 1
    this.currentHelper = null
    this.clearPollTimer()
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
    this.retryCount = 0
    this.state = { phase: 'connected', sessions: this.toSidebarSessions({ sessions }) }
    this.sessionsReadAt = this.clock().toISOString()
    this.schedulePoll({ generation })
    this.publishIfChanged()
  }

  /**
   * A probe that fails with a classified error ends the attempt, and its child is stopped. An unavailable
   * helper has no failure of its own: the child's exit classifies the attempt.
   */
  private recordProbeFailure({ generation, error }: { readonly generation: number; readonly error: unknown }): void {
    if (generation !== this.generation) return
    const failure: NodeFailure | null = classifyProbeError({ error, stderrTail: this.stderrTail })
    if (failure === null) return
    this.endAttempt()
    void this.stopLiveHelpers()
    this.enterFailed({ failure })
  }

  /**
   * The child exited, or ssh itself did not start. A connected node that loses its child is
   * `connection_lost`; the rules of §5.3 classify the rest.
   */
  private recordChildExit({ generation, exit }: { readonly generation: number; readonly exit: ProcessExit }): void {
    if (generation !== this.generation) return
    const failure: NodeFailure = classifyNodeExit({
      exitCode: exit.code,
      spawnErrorCode: exit.spawnErrorCode,
      stderrTail: this.stderrTail,
      wasConnected: this.state.phase === 'connected'
    })
    this.endAttempt()
    this.enterFailed({ failure })
  }

  private enterFailed({ failure }: { readonly failure: NodeFailure }): void {
    const nextAttemptAt: Date | null = this.planRetry({ failure })
    this.state = { phase: 'failed', failure, nextAttemptAt }
    this.publishIfChanged()
  }

  /** Arms the timer of the next automatic attempt. Returns its time, or null when the failure does not retry. */
  private planRetry({ failure }: { readonly failure: NodeFailure }): Date | null {
    if (!failure.willRetry) return null
    const delayMs: number = this.nextRetryDelayMs()
    this.retryCount += 1
    this.retryTimer = setTimeout((): void => {
      this.retryTimer = null
      this.beginAttempt()
    }, delayMs)
    return new Date(this.clock().getTime() + delayMs)
  }

  /** The delay after `retryCount` failures. The last configured delay repeats. */
  private nextRetryDelayMs(): number {
    const delays: readonly number[] = this.timings.reconnectDelaysMs
    return delays[Math.min(this.retryCount, delays.length - 1)]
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
  private async stopLiveHelpers(): Promise<void> {
    await Promise.all([...this.liveHelpers].map((helper: SloHelperProcess): Promise<void> => helper.stop()))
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

  private clearPollTimer(): void {
    if (this.pollTimer !== null) clearTimeout(this.pollTimer)
    this.pollTimer = null
  }
}

function signatureOf({ view }: { readonly view: NodeView }): string {
  return JSON.stringify({ state: view.state, failure: view.failure, nextAttemptAt: view.nextAttemptAt })
}
