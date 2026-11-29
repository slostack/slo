/**
 * Runs the `slo session-host` children the desktop starts, one per session (113.a.2.4 §2.2, §7.4).
 *
 * A host crash affects only its own session. The supervisor owns the start handshake, the stop
 * escalation and the notice for a host that stops without being asked. The wire shape lives in
 * `hostContract.ts`.
 */
import { statSync } from 'node:fs'
import { isAbsolute } from 'node:path'
import type { HostStartResult, HostStoppedNotice } from '../../shared/contract'
import { defaultHelperCommand, type HelperCommand } from '../helper/sloHelperProcess'
import { LineProcess } from '../process/lineProcess'
import { encodeHostShutdownFrame, parseHostFrame, type HostFrame, type HostStopReason } from './hostContract'

/** A host that has not sent its first frame after this long fails with `host_timeout`. */
export const HOST_START_TIMEOUT_MS = 60_000

/** Time a host has to exit after `shutdown` (and the end of its stdin) before SIGTERM. */
export const HOST_SHUTDOWN_GRACE_MS = 10_000

/** Time a host has to exit after SIGTERM before SIGKILL. */
export const HOST_TERMINATE_GRACE_MS = 5_000

/** The waits the supervisor uses. Tests shorten them; production uses the constants above. */
export interface SessionHostTimings {
  readonly startTimeoutMs: number
  readonly shutdownGraceMs: number
  readonly terminateGraceMs: number
}

const PRODUCTION_TIMINGS: SessionHostTimings = {
  startTimeoutMs: HOST_START_TIMEOUT_MS,
  shutdownGraceMs: HOST_SHUTDOWN_GRACE_MS,
  terminateGraceMs: HOST_TERMINATE_GRACE_MS
}

/** Starts a host for a new session in a folder, or for a stopped session by id. */
export type HostStartInput =
  | { readonly mode: 'new'; readonly workdir: string }
  | { readonly mode: 'resume'; readonly sessionId: string; readonly workdir: string }

/**
 * What a start can produce. `cancelled` belongs to the folder picker in main, so the supervisor
 * never returns it.
 */
export type HostStartOutcome = Exclude<HostStartResult, { readonly outcome: 'cancelled' }>

export interface SessionHostSupervisorOptions {
  /** Executable and leading arguments. The supervisor appends `session-host` and its own flags. */
  readonly command: HelperCommand
  /** Receives a notice when a hosted session stops without a stop request from the desktop. */
  readonly onHostStopped: (notice: HostStoppedNotice) => void
  /** Overrides the production waits. Tests use short values instead of fake timers. */
  readonly timings?: SessionHostTimings
}

const HOST_NAME = 'slo-session-host'
const WORKDIR_INVALID_MESSAGE = 'The project folder does not exist or is not an absolute path.'
const HOST_TIMEOUT_MESSAGE = 'The session host did not report in time.'
const HOST_EXITED_MESSAGE = 'The session host exited before it was ready.'
const HOST_STOPPED_BEFORE_READY_MESSAGE = 'The session host was stopped before it was ready.'
const HOST_MISMATCH_MESSAGE = 'The session host reported a different session than the one requested.'
/** The stop reason reported when a hosted session exits without a `stopped` frame. */
const CRASHED_REASON = 'crashed'

/**
 * Returns the command that starts a host. It uses the helper's executable (`SLO_DESKTOP_SLO_PATH`
 * overrides the `slo` binary on PATH) and no helper subcommand.
 *
 * @returns {HelperCommand} Executable with no leading arguments.
 */
export function defaultSessionHostCommand(): HelperCommand {
  return { executable: defaultHelperCommand().executable, args: [] }
}

/**
 * Owns the session host children. At most one host runs per session id.
 *
 * Hosts are children of Electron main. The Python helper never starts a process.
 */
export class SessionHostSupervisor {
  private readonly command: HelperCommand
  private readonly onHostStopped: (notice: HostStoppedNotice) => void
  private readonly timings: SessionHostTimings
  /** Every child that has not exited, including hosts still starting. */
  private readonly runs = new Set<SessionHostRun>()

  constructor(options: SessionHostSupervisorOptions) {
    this.command = options.command
    this.onHostStopped = options.onHostStopped
    this.timings = options.timings ?? PRODUCTION_TIMINGS
  }

  /**
   * Starts a host and resolves once it reports `ready`, `owned_elsewhere` or `failed`, or once it
   * times out or exits first.
   *
   * A `resume` start for a session that already has a host returns the first call's promise, so
   * concurrent starts share one child. A folder that is not an absolute path to an existing
   * directory fails with `workdir_invalid` and spawns nothing.
   *
   * @param {HostStartInput} input - The mode, the project folder, and the session id when resuming.
   * @returns {Promise<HostStartOutcome>} The start result. It never rejects.
   */
  start(input: HostStartInput): Promise<HostStartOutcome> {
    if (input.mode === 'resume') {
      const existingRun: SessionHostRun | undefined = this.findRunForSession({ sessionId: input.sessionId })
      if (existingRun !== undefined) return existingRun.outcome
    }
    if (!isExistingDirectory({ path: input.workdir })) {
      const invalidWorkdir: HostStartOutcome = {
        outcome: 'failed',
        code: 'workdir_invalid',
        message: WORKDIR_INVALID_MESSAGE
      }
      return Promise.resolve(invalidWorkdir)
    }
    const run = new SessionHostRun({
      input,
      command: this.command,
      timings: this.timings,
      onEnded: (ended: RunEnded): void => {
        this.handleRunEnded(ended)
      }
    })
    this.runs.add(run)
    return run.start()
  }

  /**
   * Asks the host for one session to shut down and waits for it to exit. Does nothing when no host
   * runs for the session.
   *
   * @param {{ sessionId: string }} input - The session whose host should stop.
   */
  async stop(input: { readonly sessionId: string }): Promise<void> {
    await this.findRunForSession({ sessionId: input.sessionId })?.stop()
  }

  /**
   * Stops every host in parallel, including hosts still starting. Resolves when each has exited.
   */
  async stopAll(): Promise<void> {
    await Promise.all(
      [...this.runs].map((run: SessionHostRun): Promise<void> => run.stop())
    )
  }

  /**
   * Returns the ids of the sessions that have a ready host.
   *
   * @returns {ReadonlySet<string>} Session ids with a host that reported `ready` and has not exited.
   */
  hostedSessionIds(): ReadonlySet<string> {
    const sessionIds: string[] = [...this.runs]
      .map((run: SessionHostRun): string | null => run.hostedSessionId())
      .filter((sessionId: string | null): sessionId is string => sessionId !== null)
    return new Set(sessionIds)
  }

  private findRunForSession({ sessionId }: { readonly sessionId: string }): SessionHostRun | undefined {
    return [...this.runs].find((run: SessionHostRun): boolean => run.isForSession({ sessionId }))
  }

  private handleRunEnded({ run, unexpectedStop }: RunEnded): void {
    this.runs.delete(run)
    if (unexpectedStop !== null) this.onHostStopped(unexpectedStop)
  }
}

interface RunEnded {
  readonly run: SessionHostRun
  /** Set only when a hosted session ended without a stop request from the desktop. */
  readonly unexpectedStop: HostStoppedNotice | null
}

type RunState =
  | { readonly phase: 'starting' }
  | { readonly phase: 'hosting'; readonly sessionId: string }
  | { readonly phase: 'finished' }

interface SessionHostRunOptions {
  readonly input: HostStartInput
  readonly command: HelperCommand
  readonly timings: SessionHostTimings
  readonly onEnded: (ended: RunEnded) => void
}

/**
 * One `slo session-host` child and its start handshake.
 *
 * `outcome` settles once: at the first `ready`, `owned_elsewhere` or `failed` frame, at the start
 * timeout, or at exit. Later frames only record the host's stop reason.
 */
class SessionHostRun {
  readonly outcome: Promise<HostStartOutcome>
  private resolveOutcome: (outcome: HostStartOutcome) => void = () => undefined
  private readonly process: LineProcess
  /** The session a resume start asked for. Null for a new session, which gets its id from `ready`. */
  private readonly requestedSessionId: string | null
  private readonly timings: SessionHostTimings
  private readonly onEnded: (ended: RunEnded) => void
  private state: RunState = { phase: 'starting' }
  private stopRequested = false
  private reportedStopReason: HostStopReason | null = null
  private startTimer: ReturnType<typeof setTimeout> | null = null

  constructor({ input, command, timings, onEnded }: SessionHostRunOptions) {
    this.outcome = new Promise<HostStartOutcome>((resolve: (outcome: HostStartOutcome) => void): void => {
      this.resolveOutcome = resolve
    })
    this.requestedSessionId = input.mode === 'resume' ? input.sessionId : null
    this.timings = timings
    this.onEnded = onEnded
    this.process = new LineProcess({
      name: HOST_NAME,
      // No `cwd`: the host starts in the desktop's folder, as the helper does, so a folder-sensitive
      // `slo` (a pyenv shim reading `.python-version`) resolves to the same Slo. It enters `--workdir` itself.
      command: { executable: command.executable, args: [...command.args, ...sessionHostArgs(input)] },
      onMessage: (message: unknown): void => {
        this.receiveMessage(message)
      },
      onExit: (): void => {
        this.handleExit()
      }
    })
  }

  /** Spawns the child and arms the start timeout. The returned promise is `outcome`. */
  start(): Promise<HostStartOutcome> {
    this.process.start()
    this.startTimer = setTimeout((): void => {
      this.handleStartTimeout()
    }, this.timings.startTimeoutMs)
    return this.outcome
  }

  isForSession({ sessionId }: { readonly sessionId: string }): boolean {
    return this.requestedSessionId === sessionId || this.hostedSessionId() === sessionId
  }

  hostedSessionId(): string | null {
    return this.state.phase === 'hosting' ? this.state.sessionId : null
  }

  /**
   * Asks a ready host to shut down by a `shutdown` frame. Closing stdin also asks it to stop, because
   * the host treats the end of stdin as a shutdown trigger. Waits for the exit, sending SIGTERM and
   * then SIGKILL if the host does not exit in time.
   */
  async stop(): Promise<void> {
    this.stopRequested = true
    if (this.state.phase === 'hosting') this.process.writeMessage(encodeHostShutdownFrame())
    await this.process.stop({
      graceMs: this.timings.shutdownGraceMs,
      killAfterMs: this.timings.terminateGraceMs
    })
  }

  private receiveMessage(message: unknown): void {
    const frame: HostFrame | null = parseHostFrame(message)
    if (frame === null) {
      console.error(`[${HOST_NAME}] dropped a frame that does not match the protocol`)
      return
    }
    this.handleFrame(frame)
  }

  private handleFrame(frame: HostFrame): void {
    switch (frame.kind) {
      case 'ready':
        this.handleReady({ sessionId: frame.sessionId })
        return
      case 'owned_elsewhere':
        this.settleStart({ outcome: 'owned_elsewhere', sessionId: frame.sessionId })
        return
      case 'failed':
        this.settleStart({ outcome: 'failed', code: frame.code, message: frame.message })
        return
      case 'stopped':
        this.reportedStopReason = frame.reason
        return
      default: {
        const unhandledFrame: never = frame
        throw new Error(`Unhandled session host frame: ${String(unhandledFrame)}`)
      }
    }
  }

  private handleReady({ sessionId }: { readonly sessionId: string }): void {
    if (this.requestedSessionId !== null && sessionId !== this.requestedSessionId) {
      // The host now holds a lease for another session, so it is asked to stop rather than left running.
      this.settleStart({ outcome: 'failed', code: 'host_protocol_error', message: HOST_MISMATCH_MESSAGE })
      void this.stop()
      return
    }
    if (this.stopRequested) {
      this.settleStart({ outcome: 'failed', code: 'host_exited', message: HOST_STOPPED_BEFORE_READY_MESSAGE })
      return
    }
    this.settleStart({ outcome: 'ready', sessionId })
  }

  private handleStartTimeout(): void {
    this.startTimer = null
    this.settleStart({ outcome: 'failed', code: 'host_timeout', message: HOST_TIMEOUT_MESSAGE })
    // SIGTERM first so the host can release its lease, then SIGKILL if it keeps running.
    void this.process.stop({ graceMs: 0, killAfterMs: this.timings.terminateGraceMs })
  }

  /** Resolves `outcome` once. Later calls do nothing, so only the first decisive frame counts. */
  private settleStart(outcome: HostStartOutcome): void {
    if (this.state.phase !== 'starting') return
    this.clearStartTimer()
    this.state = outcome.outcome === 'ready' ? { phase: 'hosting', sessionId: outcome.sessionId } : { phase: 'finished' }
    this.resolveOutcome(outcome)
  }

  private handleExit(): void {
    const unexpectedStop: HostStoppedNotice | null = this.unexpectedStopNotice()
    this.settleStart({ outcome: 'failed', code: 'host_exited', message: HOST_EXITED_MESSAGE })
    this.state = { phase: 'finished' }
    this.onEnded({ run: this, unexpectedStop })
  }

  /** The notice for a hosted session that ended without a stop request. Null otherwise. */
  private unexpectedStopNotice(): HostStoppedNotice | null {
    if (this.state.phase !== 'hosting' || this.stopRequested) return null
    return { sessionId: this.state.sessionId, reason: this.reportedStopReason ?? CRASHED_REASON }
  }

  private clearStartTimer(): void {
    if (this.startTimer !== null) clearTimeout(this.startTimer)
    this.startTimer = null
  }
}

/** Arguments after the executable: `session-host --workdir <path>`, plus `--resume <id>` when resuming. */
function sessionHostArgs(input: HostStartInput): string[] {
  const newSessionArgs: string[] = ['session-host', '--workdir', input.workdir]
  switch (input.mode) {
    case 'new':
      return newSessionArgs
    case 'resume':
      return [...newSessionArgs, '--resume', input.sessionId]
  }
}

/** True when `path` is absolute and names an existing directory. Symbolic links are followed. */
function isExistingDirectory({ path }: { readonly path: string }): boolean {
  if (!isAbsolute(path)) return false
  try {
    return statSync(path).isDirectory()
  } catch {
    return false
  }
}
